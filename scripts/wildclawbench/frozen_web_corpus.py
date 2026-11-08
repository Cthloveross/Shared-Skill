"""Acquire auditable public HTTP responses; never generate task answers.

Acquisition is separate from the network-disabled replay server. A successful
download does not certify task coverage: that needs an explicit evidence audit.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
from html.parser import HTMLParser
import io
import ipaddress
import json
from pathlib import Path
import re
import socket
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


SCHEMA = "frozen-web-v1"
USER_AGENT = "SharedSkill-FrozenCorpus/1.0 (public research snapshot)"
OMIT_HEADERS = {"content-length", "content-encoding", "transfer-encoding",
                "set-cookie", "connection", "keep-alive", "proxy-authenticate"}


def canonical_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc or parts.username:
        raise ValueError(f"Expected an unauthenticated HTTP URL: {url}")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/",
                       urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True))), ""))


class PageParser(HTMLParser):
    """Extract searchable source text and real links without producing answers."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.parts = []
        self.links = []
        self.stack = []
        self.assets = []
        self.styles = []
        self.modules = []
        self.base = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append((tag, attrs.get("id")))
        for attr in ("href", "src"):
            if attrs.get(attr):
                self.links.append((attr, attrs[attr], tuple(x[1] for x in self.stack)))
        if tag == "base" and attrs.get("href") and self.base is None:
            self.base = attrs["href"]
        if attrs.get("style"):
            self.styles.append(attrs["style"])
        kinds = {"script": "script", "img": "image", "image": "image", "input": "image",
                 "source": "media", "video": "media", "audio": "media", "track": "media",
                 "iframe": "frame", "embed": "embed", "object": "embed"}
        if tag in kinds:
            attribute = "data" if tag == "object" else "href" if tag == "image" else "src"
            value = attrs.get(attribute) or (attrs.get("xlink:href") if tag == "image" else None)
            if value:
                self.assets.append((kinds[tag], value))
        if tag in {"img", "source"} and attrs.get("srcset"):
            self.assets.extend(("image", url) for url in _srcset(attrs["srcset"]))
        if tag == "video" and attrs.get("poster"):
            self.assets.append(("image", attrs["poster"]))
        if tag == "link" and attrs.get("href"):
            relations = set(attrs.get("rel", "").lower().split())
            if relations & {"stylesheet", "preload", "modulepreload", "icon", "apple-touch-icon", "manifest"}:
                kind = ("stylesheet" if "stylesheet" in relations else "manifest" if "manifest" in relations
                        else "script" if "modulepreload" in relations else attrs.get("as", "asset"))
                self.assets.append((kind, attrs["href"]))
            if attrs.get("imagesrcset"):
                self.assets.extend(("image", url) for url in _srcset(attrs["imagesrcset"]))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        tags = {x[0] for x in self.stack}
        if "title" in tags:
            self.title_parts.append(data)
        if not tags.intersection({"script", "style", "noscript"}):
            self.parts.append(data)
        if "style" in tags:
            self.styles.append(data)
        if "script" in tags:
            self.modules.append(data)


def _srcset(value: str) -> list[str]:
    urls = []
    while value.strip(" ,\t\r\n"):
        value = value.lstrip(" ,\t\r\n")
        match = re.match(r"\S+", value)
        token = match[0]
        value = value[len(token):]
        if not token.startswith("data:"):
            urls.extend(part for part in token.rstrip(",").split(",") if part)
        if not token.endswith(","):
            _, separator, value = value.partition(",")
            if not separator:
                break
    return urls


def public_dependency_url(url: str, *, resolve: bool = False) -> None:
    """An asset reference must not turn public-page acquisition into a local read."""
    canonical_url(url)
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (parsed.username or parsed.password or parsed.port not in {None, 80, 443}
            or "." not in host or host.endswith((".localhost", ".local", ".internal", ".test", ".invalid"))):
        raise ValueError("dependency origin is not public")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("dependency address is not public")
    if resolve:
        addresses = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                       type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
            raise ValueError("dependency DNS includes a nonpublic address")


def dependency_links(record: dict, body: bytes) -> list[tuple[str, str]]:
    """Extract subresources, without following anchors or guessed API routes."""
    content_type = record["content_type"].lower()
    base = record.get("final_url") or record["url"]
    _, _, parser = describe_body(body, content_type)
    if parser is None and "svg" in content_type:
        parser = PageParser()
        parser.feed(body.decode("utf-8", errors="replace"))
    assets, css, modules = [], [], []
    if parser:
        base = urljoin(base, parser.base) if parser.base else base
        assets.extend(parser.assets)
        css.extend(parser.styles)
        modules.extend(parser.modules)
    if "css" in content_type:
        css.append(body.decode("utf-8", errors="replace"))
    if "javascript" in content_type or urlsplit(base).path.endswith((".js", ".mjs")):
        modules.append(body.decode("utf-8", errors="replace"))
    for text in css:
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        for match in re.finditer(r'''url\(\s*(?:"([^"\n]*)"|'([^'\n]*)'|([^\s)]*))\s*\)''', text, re.I):
            assets.append(("css_resource", next(v for v in match.groups() if v is not None)))
        assets.extend(("stylesheet", match[1]) for match in re.finditer(r'''@import\s+["']([^"']+)["']''', text, re.I))
    for text in modules:
        patterns = [r'''\b(?:import|export)\s+(?:[^;\n"']*?\s+from\s*)?["']([^"']+)["']''',
                    r'''\bimport\s*\(\s*["']([^"']+)["']''',
                    r'''new\s+(?:Worker|SharedWorker)\s*\(\s*["']([^"']+)["']''',
                    r'''new\s+URL\s*\(\s*["']([^"']+)["']\s*,\s*import\.meta\.url''']
        for pattern in patterns:
            assets.extend(("module", match[1]) for match in re.finditer(pattern, text)
                          if match[1].startswith((".", "/", "http://", "https://")))
        try:
            mapping = json.loads(text)
        except (ValueError, TypeError):
            continue
        if isinstance(mapping, dict):
            imports = list(mapping.get("imports", {}).values()) if isinstance(mapping.get("imports"), dict) else []
            imports += [target for scope in mapping.get("scopes", {}).values() if isinstance(scope, dict)
                        for target in scope.values()] if isinstance(mapping.get("scopes"), dict) else []
            assets.extend(("module", target) for target in imports if isinstance(target, str))
    if record.get("dependency", {}).get("kind") == "manifest":
        try:
            data = json.loads(body)
            assets.extend(("image", item["src"]) for key in ("icons", "screenshots")
                          for item in data.get(key, []) if isinstance(item, dict) and isinstance(item.get("src"), str))
        except (ValueError, AttributeError):
            pass
    result, seen = [], set()
    for kind, raw in assets:
        if not raw.strip() or raw.lstrip().startswith(("#", "data:", "blob:", "javascript:")):
            continue
        raw = re.sub(r"\\([0-9a-fA-F]{1,6})\s?", lambda m: chr(int(m[1], 16)), raw)
        raw = re.sub(r"\\(.)", r"\1", raw)
        url = urljoin(base, raw)
        try:
            key = canonical_url(url)
        except ValueError:
            continue
        if key not in seen:
            result.append((kind, url))
            seen.add(key)
    return result


def describe_body(body: bytes, content_type: str) -> tuple[str, str, PageParser | None]:
    if not (content_type.startswith("text/") or any(x in content_type for x in ("json", "xml", "bibtex"))):
        return "", "", None
    charset = re.search(r"charset=([\w-]+)", content_type, re.I)
    try:
        source = body.decode(charset.group(1) if charset else "utf-8", errors="replace")
    except LookupError:
        source = body.decode("utf-8", errors="replace")
    if "html" not in content_type:
        return "", source, None
    parser = PageParser()
    parser.feed(source)
    return " ".join(" ".join(parser.title_parts).split()), " ".join(" ".join(parser.parts).split()), parser


def fetch(seed: dict, limits: dict) -> tuple[dict, bytes | None]:
    """curl enforces both transfer wall time and byte limits, including redirects."""
    started = time.monotonic()
    record = {"url": seed["url"], "task_ids": sorted(seed["task_ids"]),
              "captured_at": datetime.now(timezone.utc).isoformat(),
              "discovered_from": seed.get("discovered_from"),
              "discovery_response_sha256": seed.get("discovery_response_sha256"),
              "source_input": seed.get("source_input")}
    if seed.get("dependency"):
        record["dependency"] = seed["dependency"]
        try:
            public_dependency_url(seed["url"], resolve=True)
        except (OSError, ValueError) as exc:
            record.update(error="dependency_origin_unavailable", detail=str(exc)[:200])
            return record, None
    with tempfile.TemporaryDirectory(prefix="frozen-web-download-") as directory:
        body_path = Path(directory) / "body"
        headers_path = Path(directory) / "headers"
        command = ["curl", "--silent", "--show-error", "--globoff", "--location", "--compressed",
                   "--max-redirs", "5", "--proto", "=http,https", "--proto-redir", "=http,https",
                   "--max-time", str(limits["request_timeout_seconds"]),
                   "--max-filesize", str(limits["max_resource_bytes"]),
                   "--user-agent", USER_AGENT, "--dump-header", str(headers_path),
                   "--output", str(body_path), "--write-out", "%{url_effective}", seed["url"]]
        if seed.get("dependency"):
            command.remove("--location")  # Check each redirect origin before contacting it.
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=limits["request_timeout_seconds"] + 2, check=False)
        except subprocess.TimeoutExpired:
            record.update(error="request_timeout", elapsed_seconds=round(time.monotonic() - started, 3))
            return record, None
        if result.returncode:
            record.update(error=f"curl_exit_{result.returncode}", detail=result.stderr.strip()[:300],
                          elapsed_seconds=round(time.monotonic() - started, 3))
            return record, None
        body = body_path.read_bytes()
        if len(body) > limits["max_resource_bytes"]:
            record.update(error="decoded_body_too_large", bytes_received=len(body))
            return record, None
        raw_headers = headers_path.read_text(errors="replace")
        blocks = re.split(r"\r?\n\r?\n", raw_headers)
        responses = [x for x in blocks if re.match(r"HTTP/\S+ \d{3}", x)]
        if not responses:
            record.update(error="missing_http_status")
            return record, None
        lines = responses[-1].splitlines()
        status = int(lines[0].split()[1])
        headers = {}
        for line in lines[1:]:
            key, sep, value = line.partition(":")
            if sep and key.lower() not in OMIT_HEADERS:
                headers[key.lower()] = value.strip()
        content_type = headers.get("content-type", "application/octet-stream")
        if seed.get("dependency") and status in {301, 302, 303, 307, 308} and headers.get("location"):
            if seed.get("_redirect_depth", 0) >= 5:
                record.update(error="dependency_redirect_limit")
                return record, None
            remaining = limits["request_timeout_seconds"] - (time.monotonic() - started)
            if remaining <= 0:
                record.update(error="request_timeout")
                return record, None
            redirected, redirected_body = fetch({**seed, "url": urljoin(seed["url"], headers["location"]),
                                                  "_redirect_depth": seed.get("_redirect_depth", 0) + 1},
                                                 {**limits, "request_timeout_seconds": remaining})
            redirected.update(url=seed["url"], elapsed_seconds=round(time.monotonic() - started, 3))
            return redirected, redirected_body
        title, text, _ = describe_body(body, content_type)
        if seed.get("dependency") and "html" not in content_type:
            text = ""
        record.update(final_url=result.stdout, status=status, headers=headers,
                      content_type=content_type, title=title, text=text,
                      kind="page" if "html" in content_type else "download",
                      sha256=hashlib.sha256(body).hexdigest(), size_bytes=len(body),
                      elapsed_seconds=round(time.monotonic() - started, 3))
        return record, body


def discover(seed: dict, record: dict, body: bytes) -> list[dict]:
    """Follow explicitly bounded links/API pagination, not guessed task answers."""
    found = []

    def add(url, **options):
        url = urljoin(record.get("final_url") or record["url"], url)
        try:
            canonical_url(url)
        except ValueError:
            return
        found.append({"url": url, "task_ids": seed["task_ids"],
                      "discovered_from": record["url"], "discovery_response_sha256": record.get("sha256"),
                      **({"browser_dependencies": seed["browser_dependencies"]} if seed.get("browser_dependencies") else {}),
                      **options})

    if seed.get("paginate"):
        for url, relation in re.findall(r'<([^>]+)>;\s*rel="([^"]+)"', record["headers"].get("link", "")):
            if relation == "next":
                add(url, paginate=True, github_org=seed.get("github_org"))
    if seed.get("github_org"):
        for repo in json.loads(body):
            if not repo.get("fork") and repo["name"] != ".github" and repo.get("pushed_at", "9999") < seed["github_org"]["pushed_before"]:
                add(repo["contributors_url"] + "?per_page=100&page=1", paginate=True)
    if seed.get("follow"):
        _, _, parser = describe_body(body, record["content_type"])
        if parser:
            for rule in seed["follow"]:
                urls = []
                for attr, raw_url, scope in parser.links:
                    url = urljoin(record.get("final_url") or record["url"], raw_url)
                    if attr == rule.get("attribute", "href") and re.search(rule["pattern"], url) and (not rule.get("scope_id") or rule["scope_id"] in scope):
                        if url not in urls:
                            urls.append(url)
                for url in urls[:rule["limit"]]:
                    add(url)
    settings = seed.get("browser_dependencies")
    if settings:
        depth = seed.get("dependency", {}).get("depth", 0) + 1
        root = seed.get("dependency", {}).get("root_url", record["url"])
        for index, (kind, url) in enumerate(dependency_links(record, body)):
            error = None
            if depth > settings["max_depth"]:
                error = "dependency_depth_limit"
            elif index >= settings["max_children_per_resource"]:
                error = "dependency_children_limit"
            try:
                public_dependency_url(url)
            except ValueError:
                error = "dependency_nonpublic_origin"
            add(url, dependency={"kind": kind, "depth": depth, "root_url": root,
                                 "parent_url": record["url"], "parent_sha256": record.get("sha256")},
                **({"discovery_error": error} if error else {}))
    return found


def task_coverage(config: dict, resources: list[dict], failures: list[dict]) -> list[dict]:
    coverage = []
    for task in config["tasks"]:
        task_id = task["task_id"]
        captured = [r for r in resources if task_id in r["task_ids"] and 200 <= r["status"] < 300]
        missing = list(task.get("missing", []))
        required = task.get("required_urls", [])
        available = {canonical_url(r["url"]) for r in captured}
        missing.extend(f"Required URL absent or failed: {u}" for u in required if canonical_url(u) not in available)
        relevant_failures = [r for r in failures if task_id in r["task_ids"] and not r.get("resolved_by")]
        failed_responses = [r for r in resources if task_id in r["task_ids"] and not 200 <= r["status"] < 300]
        required_set = {canonical_url(url) for url in required}
        blocking_failures = [r for r in relevant_failures + failed_responses
                             if not task.get("audited_complete") or canonical_url(r["url"]) in required_set]
        if blocking_failures:
            missing.append(f"Acquisition failures: {len(relevant_failures)}; HTTP error responses: {len(failed_responses)}")
        evidence = task.get("completion_evidence", [])
        network_required = task["network_required"]
        compatibility = task.get("grading_compatibility", {
            "status": "unverified" if network_required else "not_required",
            "reason": "Captured public snapshot has not been checked against the task scoring contract."
            if network_required else "Task uses local services or supplied files; no internet snapshot."})
        if not network_required:
            status = "not_required"
        elif task.get("audited_complete") and evidence and required and not missing and compatibility["status"] == "verified":
            status = "complete"
        else:
            status = "partial" if captured else "blocked"
            if not missing:
                missing.append("Task-level source completeness has not been audited.")
        coverage.append({"task_id": task_id, "short_id": task["short_id"],
                         "network_required": network_required, "status": status,
                         "resource_count": len(captured), "missing": missing,
                         "required_urls": required,
                         "completion_evidence": evidence,
                         "public_inputs": task.get("public_inputs", []),
                         "acquisition_error_count": len(relevant_failures) + len(failed_responses),
                         "grading_compatibility": compatibility})
    return coverage


def validate_config(config: dict) -> None:
    if config.get("schema") != "frozen-web-acquisition-v1":
        raise ValueError("Unsupported acquisition schema")
    limits = config["limits"]
    for key in ("max_resources", "max_total_bytes", "max_resource_bytes", "wall_seconds", "request_timeout_seconds", "workers"):
        if not isinstance(limits.get(key), (int, float)) or limits[key] <= 0:
            raise ValueError(f"Positive limit required: {key}")
    if limits["workers"] > 8:
        raise ValueError("At most eight acquisition workers")
    dependencies = config.get("browser_dependencies")
    if dependencies is not None:
        if not isinstance(dependencies, dict) or dependencies.get("policy") != "public-page-assets-v1":
            raise ValueError("Unknown browser dependency acquisition policy")
        for key in ("max_depth", "max_children_per_resource"):
            if type(dependencies.get(key)) is not int or dependencies[key] <= 0:
                raise ValueError("Positive browser dependency limit required: " + key)
    ids = [t["task_id"] for t in config["tasks"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate task ids")
    for seed in config["seeds"]:
        canonical_url(seed["url"])
        if not seed.get("task_ids") or not set(seed["task_ids"]).issubset(ids):
            raise ValueError("Seed has unknown or missing task ids")
        for rule in seed.get("follow", []):
            re.compile(rule["pattern"])
            if not isinstance(rule["limit"], int) or rule["limit"] < 1:
                raise ValueError("Discovery limit must be positive")


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    temporary.replace(path)


def acquire(config: dict, destination: Path, *, extend: bool = False, progress=None, only_urls=None) -> dict:
    validate_config(config)
    selected_urls = {canonical_url(url) for url in only_urls} if only_urls is not None else None
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "bodies").mkdir(exist_ok=True)
    config_bytes = (json.dumps(config, sort_keys=True, ensure_ascii=False) + "\n").encode()
    config_digest = hashlib.sha256(config_bytes).hexdigest()
    manifest_path = destination / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    resources = manifest.get("resources", [])
    failures = manifest.get("failures", [])
    previous_rounds = manifest.get("acquisition_rounds", [])
    if not previous_rounds and manifest.get("acquisition"):
        previous_rounds = [{"config_sha256": manifest["config_sha256"],
                            "source_sha256": manifest.get("source_sha256"), **manifest["acquisition"]}]
    # Existing evidence is immutable and never re-fetched on resume.
    for record in resources:
        path = destination / record["path"]
        if not path.resolve().is_relative_to(destination.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"]:
            raise ValueError("Existing corpus body is missing or modified")
    config_path = destination / "acquisition-config.json"
    if config_path.exists() and json.loads(config_path.read_text()) != config:
        if not extend:
            raise ValueError("Frozen acquisition configuration differs; use a new artifact ID or explicit --extend")
        previous = json.loads(config_path.read_text())
        old_seeds = {canonical_url(s["url"]) for s in previous["seeds"]}
        if config["corpus_id"] != previous["corpus_id"] or not old_seeds.issubset({canonical_url(s["url"]) for s in config["seeds"]}):
            raise ValueError("Extension must preserve corpus identity and existing seeds")
        history = destination / "acquisition-history"
        history.mkdir(exist_ok=True)
        (history / f"config-{manifest['config_sha256']}.json").write_bytes(config_path.read_bytes())
    write_json(config_path, config)
    source_path = destination / "frozen_web_corpus.py"
    current_source = Path(__file__).read_bytes()
    if source_path.exists() and source_path.read_bytes() != current_source:
        history = destination / "acquisition-history"
        history.mkdir(exist_ok=True)
        previous_source = source_path.read_bytes()
        (history / f"source-{hashlib.sha256(previous_source).hexdigest()}.py").write_bytes(previous_source)
    source_path.write_bytes(current_source)
    for task in config["tasks"]:
        for item in task.get("public_inputs", []):
            source = Path(item["source_path"])
            body = source.read_bytes()
            if hashlib.sha256(body).hexdigest() != item["sha256"]:
                raise ValueError("Public task input digest mismatch")
            relative = Path(item["path"])
            if relative.is_absolute() or ".." in relative.parts or relative.parts[0] != "inputs":
                raise ValueError("Public input snapshot must be under inputs/")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
    indexed = {canonical_url(r["url"]): r for r in resources}
    previous_limits = manifest.get("acquisition", {}).get("limits", config["limits"])
    larger_cap = any(config["limits"][key] > previous_limits[key] for key in ("max_resource_bytes", "max_total_bytes"))
    retryable = {"host_circuit_open"} | ({"curl_exit_63", "decoded_body_too_large"} if larger_cap else set())
    attempted = {canonical_url(r["url"]) for r in resources + failures if r.get("error") not in retryable}
    pending = []
    queued = {}
    expansion = []
    expanded = set()

    def enqueue(seed):
        if config.get("browser_dependencies"):
            seed = {"browser_dependencies": config["browser_dependencies"], **seed}
        key = canonical_url(seed["url"])
        if key in indexed:
            indexed[key]["task_ids"] = sorted(set(indexed[key]["task_ids"]) | set(seed["task_ids"]))
        if key in queued:
            queued[key]["task_ids"] = sorted(set(queued[key]["task_ids"]) | set(seed["task_ids"]))
        if seed.get("discovery_error"):
            if key not in indexed and not any(r.get("url") == seed["url"] and r.get("error") == seed["discovery_error"]
                                             for r in failures):
                failures.append({"url": seed["url"], "task_ids": seed["task_ids"],
                                 "dependency": seed["dependency"], "error": seed["discovery_error"]})
            return
        if key in indexed and 200 <= indexed[key]["status"] < 300:
            identity = (key, json.dumps({k: v for k, v in seed.items()
                                        if k not in {"discovered_from", "discovery_response_sha256", "dependency"}},
                                       sort_keys=True), seed.get("dependency", {}).get("depth", 0))
            if identity not in expanded:
                expanded.add(identity)
                expansion.append((seed, indexed[key]))
        if key not in attempted and key not in queued:
            pending.append(seed)
            queued[key] = seed

    def expand_existing():
        while expansion:
            seed, old = expansion.pop(0)
            for child in discover(seed, old, (destination / old["path"]).read_bytes()):
                enqueue(child)

    for seed in config["seeds"]:
        enqueue(seed)
    if config.get("browser_dependencies"):
        for old in resources:
            if "html" in old["content_type"] and not old.get("dependency"):
                enqueue({"url": old["url"], "task_ids": old["task_ids"]})
    expand_existing()
    started = time.monotonic()
    limits = config["limits"]
    total_bytes = sum(r["size_bytes"] for r in resources)
    signatures = {}
    stopped_hosts = set()
    new_requests = 0
    stop_reason = "running"

    def save():
        tasks = task_coverage(config, resources, failures)
        acquisition = {"limits": limits, "new_requests": new_requests,
                       "resource_bytes": total_bytes, "pending_resources": len(pending),
                       "stop_reason": stop_reason,
                       "elapsed_seconds": round(time.monotonic() - started, 3)}
        if selected_urls is not None:
            acquisition["only_urls"] = sorted(selected_urls)
        rounds = previous_rounds + ([{"config_sha256": config_digest,
                                      "source_sha256": hashlib.sha256(current_source).hexdigest(),
                                      **acquisition}] if new_requests else [])
        value = {"schema": SCHEMA, "corpus_id": config["corpus_id"],
                 "config_sha256": config_digest, "source_policy": "public-task-prompts-inputs-and-public-responses-only",
                 "source_sha256": hashlib.sha256(current_source).hexdigest(),
                 "resources": sorted(resources, key=lambda r: canonical_url(r["url"])),
                 "failures": failures, "tasks": tasks, "search_routes": config["search_routes"],
                 "ready": all(t["status"] in {"complete", "not_required"} for t in tasks),
                 "acquisition": acquisition, "acquisition_rounds": rounds}
        if config.get("browser_dependencies"):
            unresolved = [r for r in failures if r.get("dependency") and not r.get("resolved_by")]
            unresolved += [r for r in resources if r.get("dependency") and not 200 <= r["status"] < 300]
            unresolved += [r for r in pending if r.get("dependency")]
            value["browser_dependencies"] = {**config["browser_dependencies"],
                "status": "blocked" if unresolved else "captured_not_browser_verified",
                "resource_count": sum(bool(r.get("dependency")) for r in resources),
                "unresolved": [{"url": r["url"], "error": r.get("error", "http_" + str(r["status"]) if r.get("status")
                                 else "pending_acquisition"), "task_ids": r["task_ids"]} for r in unresolved]}
            settings = config["browser_dependencies"]
            captured_urls = {canonical_url(row.get("final_url") or row["url"]) for row in resources}
            captured_urls.update(canonical_url(row["url"]) for row in resources)
            absent = {canonical_url(row["url"]) for row in unresolved} - captured_urls
            reviewed = {canonical_url(row["url"]) for row in settings.get("audited_auxiliary", [])
                        if row.get("classification") == "optional_render_asset"}
            inactive = {canonical_url(row["url"]) for row in settings.get("inactive_resources", [])
                        if row.get("classification") in {"inactive_script", "inactive_media"}}
            unaccounted = absent - reviewed - inactive
            audited = (settings.get("rendering_policy") == "captured-html-without-client-scripts-v1"
                       and not unaccounted)
            value["browser_dependencies"]["unaccounted_urls"] = sorted(unaccounted)
            if audited:
                value["browser_dependencies"]["status"] = "audited_static_partial_visual"
            else:
                value["ready"] = False  # Static discovery alone never certifies browser execution.
        write_json(manifest_path, value)
        if progress is not None:
            progress(acquisition)
        return value

    with ThreadPoolExecutor(max_workers=int(limits["workers"])) as pool:
        while pending:
            expand_existing()
            remaining_time = limits["wall_seconds"] - (time.monotonic() - started)
            available = int(limits["max_resources"]) - len(attempted)
            if remaining_time <= 2 or available <= 0 or total_bytes >= limits["max_total_bytes"]:
                stop_reason = "acquisition_budget_exhausted"
                break
            eligible = [seed for seed in pending if selected_urls is None or canonical_url(seed["url"]) in selected_urls]
            if not eligible:
                stop_reason = "selected_urls_complete"
                break
            batch = eligible[:min(int(limits["workers"]), available)]
            selected_batch = {canonical_url(seed["url"]) for seed in batch}
            pending = [seed for seed in pending if canonical_url(seed["url"]) not in selected_batch]
            active = []
            for seed in batch:
                host = urlsplit(seed["url"]).netloc
                if host in stopped_hosts:
                    failures.append({"url": seed["url"], "task_ids": seed["task_ids"], "error": "host_circuit_open",
                                     **({"dependency": seed["dependency"]} if seed.get("dependency") else {})})
                    attempted.add(canonical_url(seed["url"]))
                else:
                    active.append(seed)
            effective = {**limits, "request_timeout_seconds": min(limits["request_timeout_seconds"], remaining_time - 2),
                         "max_resource_bytes": min(limits["max_resource_bytes"], max(1, (limits["max_total_bytes"] - total_bytes) // max(1, len(active))))}
            futures = [(seed, pool.submit(fetch, seed, effective)) for seed in active]
            for seed, future in futures:
                record, body = future.result()
                new_requests += 1
                attempted.add(canonical_url(seed["url"]))
                host = urlsplit(seed["url"]).netloc
                # A particular file exceeding its cap is not a provider outage.
                error = record.get("error")
                status = record.get("status", 0)
                signature = error if error in {"request_timeout", "curl_exit_5", "curl_exit_6", "curl_exit_7", "curl_exit_28", "curl_exit_35", "curl_exit_52", "curl_exit_56"} else (f"http_{status}" if status == 429 or status >= 500 else None)
                previous, count = signatures.get(host, (None, 0))
                signatures[host] = (signature, count + 1 if signature and previous == signature else 1)
                if signature and signatures[host][1] >= 2:
                    stopped_hosts.add(host)
                if body is None:
                    failures.append(record)
                    continue
                record["path"] = f"bodies/{record['sha256']}.body"
                path = destination / record["path"]
                if not path.exists():
                    path.write_bytes(body)
                total_bytes += len(body)
                resources.append(record)
                indexed[canonical_url(seed["url"])] = record
                if 200 <= record["status"] < 300:
                    for failed in failures:
                        if canonical_url(failed["url"]) == canonical_url(seed["url"]) and failed.get("error") in retryable:
                            failed["resolved_by"] = record["sha256"]
                    for child in discover(seed, record, body):
                        enqueue(child)
                    expand_existing()
            save()
    if stop_reason == "running":
        stop_reason = "queue_exhausted"
    return save()


def deterministic_archive(destination: Path, archive_path: Path) -> str:
    """Byte-identical packaging for the same frozen manifest/config/source/bodies."""
    manifest = json.loads((destination / "manifest.json").read_text())
    names = {"manifest.json", "acquisition-config.json", "frozen_web_corpus.py"}
    names.update(r["path"] for r in manifest["resources"])
    names.update(item["path"] for task in manifest["tasks"] for item in task.get("public_inputs", []))
    names.update(str(p.relative_to(destination)) for p in (destination / "acquisition-history").glob("*"))
    with archive_path.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for name in sorted(names):
                path = destination / name
                if not path.resolve().is_relative_to(destination.resolve()):
                    raise ValueError("Archive path escapes corpus")
                body = path.read_bytes()
                info = tarfile.TarInfo(name)
                info.size = len(body)
                info.mode = 0o644
                info.mtime = 0
                archive.addfile(info, io.BytesIO(body))
    return hashlib.sha256(archive_path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--archive", action="store_true")
    parser.add_argument("--extend", action="store_true", help="Append an acquisition round, preserving earlier configs and response bodies")
    parser.add_argument("--only-url", action="append", help="Fetch only this queued URL; retain every other unresolved dependency")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    previous_progress = -1
    def progress(acquisition):
        nonlocal previous_progress
        bucket = acquisition["new_requests"] // 100
        if bucket != previous_progress or acquisition["stop_reason"] != "running":
            print(json.dumps({"acquisition_progress": acquisition}), flush=True)
            previous_progress = bucket
    manifest = acquire(config, args.destination, extend=args.extend, progress=progress, only_urls=args.only_url)
    if args.archive:
        digest = deterministic_archive(args.destination, args.destination / "corpus.tar.gz")
        print(json.dumps({"archive_sha256": digest}))
    print(json.dumps({"resources": len(manifest["resources"]), "failures": len(manifest["failures"]),
                      "ready": manifest["ready"], "coverage": {t["short_id"]: t["status"] for t in manifest["tasks"]}}))


if __name__ == "__main__":
    main()

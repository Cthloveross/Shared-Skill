"""Read-only public-web snapshots, served under their original HTTP(S) hosts.

The runtime maps captured hosts and ``frozen.web`` to this service and trusts its
local CA. No request ever opens an upstream connection. Captured bodies remain
unchanged; complete GitHub collections can also be repaginated from their actual
records. Search ranks captured text; it does not synthesize answers or call a model.
Browser navigations preserve HTML bytes and suppress client scripts with CSP.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import ipaddress
import json
import math
import os
import re
import socketserver
import ssl
import struct
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

SCHEMA = "frozen-web-v1"
BROWSER_POLICY = "captured-html-without-client-scripts-v1"
BROWSER_CSP = "script-src 'none'; connect-src 'none'; worker-src 'none'; object-src 'none'; media-src 'none'"
INTERNAL_HOSTS = frozenset({"frozen.web", "localhost", "127.0.0.1", "::1"})
HOP_HEADERS = frozenset({
    "connection", "transfer-encoding", "content-length", "content-encoding",
    "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "upgrade",
})


def canonical_url(value: str) -> str:
    """Normalize captured URL aliases without decoding path delimiters."""
    if not isinstance(value, str) or any(ord(c) < 32 or c == "\\" for c in value):
        raise ValueError("invalid resource URL")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("resource URL must be an absolute HTTP(S) URL without credentials")
    host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    port = parsed.port
    authority = f"[{host}]" if ":" in host else host
    if port and port != (443 if parsed.scheme == "https" else 80):
        authority += f":{port}"
    def escaped(match):
        char = chr(int(match[1], 16))
        # Parentheses occur in captured Wikipedia titles. Keep separators such
        # as %2F, %3F and %23 escaped, and never decode an escape a second time.
        return char if char.isascii() and (char.isalnum() or char in "-._~()") else "%" + match[1].upper()
    path = re.sub(r"%([0-9a-fA-F]{2})", escaped, parsed.path or "/")
    return urlunsplit((parsed.scheme, authority, path,
                       urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True))), ""))


def _origin_path(url):
    parsed = urlsplit(canonical_url(url))
    return parsed.scheme, parsed.netloc, unquote(parsed.path)


def _required_url_paths(data):
    graph = defaultdict(set)
    for row in data.get("resources", []):
        original, final = canonical_url(row["url"]), canonical_url(row.get("final_url") or row["url"])
        graph[original].add(final)
        graph[final].add(original)
    required = {canonical_url(url) for task in data.get("tasks", []) for url in task.get("required_urls", [])}
    pending = list(required)
    while pending:
        for alias in graph[pending.pop()] - required:
            required.add(alias)
            pending.append(alias)
    return {_origin_path(url) for url in required}


def audited_auxiliary_resources(data: dict) -> dict[str, dict]:
    """Validate the exact independently reviewed rendering exceptions.

    Shared by the replay service and container domain/trust configuration. Fetch
    metadata is a request classification signal, never an authentication claim.
    """
    settings = data.get("browser_dependencies", {})
    annotations = settings.get("audited_auxiliary", [])
    if not isinstance(annotations, list):
        raise ValueError("audited auxiliary resources must be a list")
    if not annotations:
        return {}
    if settings.get("rendering_policy") != BROWSER_POLICY:
        raise ValueError("unknown static browser rendering policy")
    rows = {canonical_url(row["url"]): row for row in data["resources"]}
    captured = set(rows) | {canonical_url(row.get("final_url") or row["url"]) for row in data["resources"]}
    required_paths = _required_url_paths(data)
    task_ids = {task["task_id"] for task in data.get("tasks", [])}
    result = {}
    for annotation in annotations:
        if (not isinstance(annotation, dict) or annotation.get("classification") != "optional_render_asset"
                or annotation.get("type") not in {"image", "font", "style"}
                or any(not isinstance(annotation.get(field), str) or not annotation[field].strip()
                       for field in ("reason", "url", "source_url", "source_sha256"))):
            raise ValueError("invalid reviewed rendering annotation")
        key = canonical_url(annotation["url"])
        if canonical_url(annotation.get("canonical_url", key)) != key:
            raise ValueError("reviewed rendering URL normalization mismatch")
        parsed = urlsplit(key)
        host = parsed.hostname
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("reviewed rendering origins cannot be literal IPs")
        if (host in INTERNAL_HOSTS or "." not in host or host.endswith((".local", ".internal", ".localhost", ".invalid"))
                or parsed.port is not None):
            raise ValueError("reviewed rendering origin is not a public default-port host")
        if key in result or key in captured or _origin_path(key) in required_paths:
            raise ValueError("reviewed rendering URL duplicates captured or required evidence")
        source = rows.get(canonical_url(annotation["source_url"]))
        if (source is None or source["sha256"] != annotation.get("source_sha256")
                or not 200 <= source.get("status", 200) < 300):
            raise ValueError("reviewed rendering parent evidence is missing or mismatched")
        linked = annotation.get("task_ids")
        if (not isinstance(linked, list) or not linked or any(not isinstance(task, str) for task in linked)
                or not set(linked).issubset(task_ids)):
            raise ValueError("reviewed rendering task association is invalid")
        result[key] = dict(annotation)
    return result


def _file_signature(stat: os.stat_result) -> tuple:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _safe_file(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("snapshot path must stay inside its manifest directory")
    candidate = root / path
    if any((root / Path(*path.parts[:i])).is_symlink() for i in range(1, len(path.parts) + 1)):
        raise ValueError("snapshot paths cannot contain symlinks")
    if not candidate.resolve(strict=True).is_relative_to(root) or not candidate.is_file():
        raise ValueError("snapshot path must name a contained regular file")
    return candidate


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title: list[str] = []
        self.hidden = 0
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)
            if self.in_title:
                self.title.append(data)


def _tokens(value: str) -> list[str]:
    # CJK bigrams make free-text queries useful without an external tokenizer.
    output = re.findall(r"[a-z0-9]+|[^\W\d_\u3400-\u9fff]+", value.casefold())
    for run in re.findall(r"[\u3400-\u9fff]+", value):
        output.extend(run[i:i + 2] for i in range(max(1, len(run) - 1)))
    return output


@dataclass(frozen=True)
class Resource:
    url: str
    key: str
    path: Path
    sha256: str
    signature: tuple
    content_type: str
    status: int
    headers: tuple
    title: str
    text: str
    kind: str
    captured_at: str
    final_url: str = ""
    digest_verified: bool = False

    def read(self) -> bytes:
        # Refuse changes after startup, including replacement with a symlink.
        with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            if _file_signature(os.fstat(stream.fileno())) != self.signature:
                raise ValueError("snapshot changed after startup")
            body = stream.read()
            if _file_signature(os.fstat(stream.fileno())) != self.signature:
                raise ValueError("snapshot changed during read")
            if not self.digest_verified:
                if hashlib.sha256(body).hexdigest() != self.sha256:
                    raise ValueError("snapshot digest mismatch")
                object.__setattr__(self, "digest_verified", True)
        return body


def _github_page(url: str):
    """Only known GitHub array collections; leave other API endpoints exact-only."""
    parsed = urlsplit(canonical_url(url))
    if parsed.hostname != "api.github.com" or not re.fullmatch(
            r"/(?:orgs/[^/]+/repos|users/[^/]+/repos|repos/[^/]+/[^/]+/contributors|repositories/[0-9]+/contributors)",
            parsed.path):
        return None
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    pagination = {name: [value for key, value in pairs if key == name] for name in ("page", "per_page")}
    values = {}
    for name, default in (("page", 1), ("per_page", 30)):
        entries = pagination[name]
        if len(entries) > 1 or (entries and not re.fullmatch(r"[0-9]+", entries[0])):
            raise ValueError("invalid GitHub pagination parameters")
        values[name] = int(entries[0]) if entries else default
    if values["page"] < 1 or not 1 <= values["per_page"] <= 100:
        raise ValueError("invalid GitHub pagination parameters")
    group = urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                       urlencode([(key, value) for key, value in pairs if key not in pagination]), ""))
    return group, values["page"], values["per_page"]


def _github_links(resource: Resource, url: str) -> dict[str, str]:
    links = {}
    for header, value in resource.headers:
        if header.lower() != "link":
            continue
        for item in re.split(r",\s*(?=<)", value):
            match = re.fullmatch(r'\s*<([^>]+)>\s*(;.*)?', item)
            if not match:
                raise ValueError("invalid captured GitHub Link header")
            relation = re.search(r';\s*rel\s*=\s*(?:"([^"]+)"|([^;\s]+))', match[2] or "", re.I)
            if not relation:
                raise ValueError("captured GitHub Link has no relation")
            target = canonical_url(urljoin(url, match[1]))
            for name in (relation[1] or relation[2]).split():
                if name in links and links[name] != target:
                    raise ValueError("conflicting captured GitHub Link relations")
                links[name] = target
    return links


@dataclass(frozen=True)
class GithubCollection:
    items: tuple
    sources: tuple[Resource, ...]


def _github_continuation(current: str, target: str) -> bool:
    if current == target:
        return True
    before, after = urlsplit(current), urlsplit(target)
    # GitHub's real Link headers switch named repositories to canonical numeric
    # repository IDs. Accept that one transition only when the captured Link proves it.
    return ((before.scheme, before.netloc, before.query) == (after.scheme, after.netloc, after.query)
            and bool(re.fullmatch(r"/repos/[^/]+/[^/]+/contributors", before.path))
            and bool(re.fullmatch(r"/repositories/[0-9]+/contributors", after.path)))


def _github_collections(resources: dict[str, Resource]) -> dict[str, GithubCollection]:
    pages, groups = {}, {}
    for url, resource in resources.items():
        descriptor = _github_page(url)
        if descriptor is None or resource.status != 200 or "json" not in resource.content_type:
            continue
        items = json.loads(resource.read())
        if not isinstance(items, list):
            continue
        group, page, per_page = descriptor
        if len(items) > per_page or any(not isinstance(item, dict) for item in items):
            raise ValueError("invalid captured GitHub collection array")
        pages[url] = (descriptor, items, _github_links(resource, url), resource)
        groups.setdefault(group, []).append(url)
    collections = {}
    for group, urls in groups.items():
        complete, complete_groups = collections.get(group), {group}
        for first in sorted(urls):
            if pages[first][0][1] != 1:
                continue
            url, seen, items, sources, identities = first, set(), [], [], set()
            chain_groups = {group}
            while url in pages:
                if url in seen:
                    raise ValueError("cyclic captured GitHub pagination")
                seen.add(url)
                (current_group, page, per_page), records, links, source = pages[url]
                chain_groups.add(current_group)
                for record in records:
                    identifier = next(((key, json.dumps(record[key], sort_keys=True))
                                       for key in ("id", "node_id", "login", "email") if record.get(key) is not None),
                                      ("record", json.dumps(record, sort_keys=True)))
                    if identifier in identities:
                        raise ValueError("duplicate or conflicting GitHub collection record")
                    identities.add(identifier)
                items.extend(records)
                sources.append(source)
                next_url = links.get("next")
                if next_url is None:
                    last = _github_page(links["last"]) if "last" in links else (current_group, page, per_page)
                    if last != (current_group, page, per_page):
                        raise ValueError("GitHub terminal Link contradicts captured page")
                    candidate = GithubCollection(tuple(items), tuple(sources))
                    if complete is not None and complete.items != candidate.items:
                        raise ValueError("conflicting complete GitHub collections")
                    complete = complete or candidate
                    complete_groups.update(chain_groups)
                    break
                if next_url in seen:
                    raise ValueError("cyclic captured GitHub pagination")
                next_page = _github_page(next_url)
                if (next_page is None or next_page[1:] != (page + 1, per_page) or len(records) != per_page
                        or not _github_continuation(current_group, next_page[0])):
                    raise ValueError("captured GitHub next Link is not a contiguous collection page")
                url = next_url
        if complete is not None:
            for alias in complete_groups:
                if alias in collections and collections[alias].items != complete.items:
                    raise ValueError("conflicting GitHub canonical repository collections")
                collections[alias] = complete
    for group, collection in collections.items():
        for url in groups[group]:
            (_, page, per_page), records, _, _ = pages[url]
            if tuple(records) != collection.items[(page - 1) * per_page:page * per_page]:
                raise ValueError("captured GitHub page conflicts with complete collection")
    return collections


class FrozenCorpus:
    def __init__(self, manifest: Path | str):
        self.manifest = Path(manifest).resolve(strict=True)
        raw = self.manifest.read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw)
        if data.get("schema") != SCHEMA or not isinstance(data.get("resources"), list):
            raise ValueError("expected frozen-web-v1 resources manifest")
        self.resources: dict[str, Resource] = {}
        self.hosts = set(INTERNAL_HOSTS)
        aliases = defaultdict(list)
        for row in data["resources"]:
            key = canonical_url(row["url"])
            path = _safe_file(self.manifest.parent, row["path"])
            before = _file_signature(path.stat())
            if not re.fullmatch(r"[a-f0-9]{64}", row["sha256"]):
                raise ValueError("invalid snapshot digest")
            if "size_bytes" in row and before[2] != row["size_bytes"]:
                raise ValueError(f"snapshot size mismatch: {row['path']}")
            status = int(row.get("status", 200))
            if not 200 <= status <= 599:
                raise ValueError("captured status must be between 200 and 599")
            content_type = row.get("content_type", "application/octet-stream")
            headers = dict(row.get("headers", {}))
            if any("\r" in str(v) or "\n" in str(v) for v in [content_type, *headers, *headers.values()]):
                raise ValueError("invalid snapshot response header")
            headers = tuple((str(k), str(v)) for k, v in headers.items()
                            if k.lower() not in HOP_HEADERS | {"content-type"})
            title, text = row.get("title", ""), row.get("text", "")
            asset = row.get("dependency") and "html" not in content_type
            textual = "html" in content_type or content_type.startswith("text/") or "json" in content_type or "xml" in content_type
            if asset:
                text = ""  # Styles, scripts and fonts are fetchable assets, not search documents.
            kind = row.get("kind") or ("page" if textual else "download")
            if kind not in {"page", "download"}:
                raise ValueError("snapshot kind must be page or download")
            resource = Resource(row["url"], key, path, row["sha256"], before, content_type, status,
                                headers, title or row["url"], text, kind, row.get("captured_at", ""))
            # Search uses text authenticated by the pinned manifest. Older or
            # minimal manifests without text need a verified source-body read.
            # Binary downloads are hashed on first access, never sent unchecked.
            if not asset and textual and not text:
                body = resource.read()
            else:
                body = None
            if body is not None and "html" in content_type:
                parsed = _HTMLText()
                parsed.feed(body.decode("utf-8", errors="replace"))
                text = text or " ".join(parsed.parts)
                title = title or " ".join(parsed.title)
            elif body is not None:
                text = text or body.decode("utf-8", errors="replace")
            resource = replace(resource, title=title or row["url"], text=" ".join(text.split()),
                               final_url=canonical_url(row.get("final_url") or row["url"]))
            previous = self.resources.get(key)
            if previous and (previous.sha256, previous.status) != (resource.sha256, resource.status):
                raise ValueError(f"conflicting normalized snapshot URL: {key}")
            if (previous and _github_page(key)
                    and _github_links(previous, key) != _github_links(resource, key)):
                raise ValueError(f"conflicting captured GitHub pagination headers: {key}")
            self.resources.setdefault(key, resource)
            alias = canonical_url(row.get("final_url") or row["url"])
            aliases[alias].append(resource)
            self.hosts.update((urlsplit(key).hostname, urlsplit(alias).hostname))
        self.ambiguous_aliases = {}
        for alias, candidates in aliases.items():
            # A direct capture is authoritative for that requested URL. Redirect
            # captures taken at different times retain their own original bytes.
            if alias in self.resources:
                continue
            identities = {(r.sha256, r.status, tuple(sorted(_github_links(r, alias).items())) if _github_page(alias) else ())
                          for r in candidates}
            if len(identities) == 1:
                self.resources[alias] = candidates[0]
            else:
                self.ambiguous_aliases[alias] = tuple({"url": r.url, "sha256": r.sha256, "status": r.status}
                                                     for r in candidates)
        self.required_paths = _required_url_paths(data)
        self.auxiliary_resources = audited_auxiliary_resources(data)
        for source_url in {row["source_url"] for row in self.auxiliary_resources.values()}:
            self.resources[canonical_url(source_url)].read()
        self.hosts.update(urlsplit(url).hostname for url in self.auxiliary_resources)
        self.search_routes = {}
        for route in data.get("search_routes", []):
            host = route["host"].lower().rstrip(".")
            self.search_routes[(host, route["path"])] = route.get("query_param", "q")
            self.hosts.add(host)
        self.documents = list({r.key: r for r in self.resources.values()
                               if 200 <= r.status < 300 and r.text}.values())
        self.terms = {r.key: Counter(_tokens(f"{r.title} {r.title} {r.title} {r.text} {r.url}"))
                      for r in self.documents}
        self.frequency = Counter(term for terms in self.terms.values() for term in terms)
        self.average_length = sum(sum(terms.values()) for terms in self.terms.values()) / max(1, len(self.terms))
        self.github_collections = _github_collections(self.resources)

    def github_page(self, url: str):
        descriptor = _github_page(url)
        if descriptor is None:
            return None
        group, page, per_page = descriptor
        collection = self.github_collections.get(group)
        if collection is None:
            return None
        for source in collection.sources:
            if _file_signature(source.path.lstat()) != source.signature:
                raise OSError("GitHub collection source changed after startup")
        last = max(1, math.ceil(len(collection.items) / per_page))
        relations = []
        if page > 1:
            relations.extend((("first", 1), ("prev", page - 1)))
        if page < last:
            relations.extend((("next", page + 1), ("last", last)))
        parsed = urlsplit(group)
        links = []
        for relation, number in relations:
            query = parse_qsl(parsed.query, keep_blank_values=True)
            query += [("per_page", str(per_page)), ("page", str(number))]
            target = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))
            links.append(f'<{target}>; rel="{relation}"')
        return {"items": collection.items[(page - 1) * per_page:page * per_page], "link": ", ".join(links),
                "sources": [{"url": source.url, "sha256": source.sha256} for source in collection.sources]}

    def search(self, query: str, limit: int = 10) -> list[dict]:
        sites = re.findall(r"(?:^|\s)site:([^\s]+)", query, re.I)
        query = re.sub(r"(?:^|\s)site:[^\s]+", " ", query, flags=re.I).strip()
        words = sorted(set(_tokens(query)))
        if not words:
            return []
        results = []
        for resource in self.documents:
            host = urlsplit(resource.key).hostname
            if sites and not any(host == s.lower() or host.endswith("." + s.lower()) for s in sites):
                continue
            terms = self.terms[resource.key]
            length = sum(terms.values())
            score = 0.0
            for term in words:
                count = terms.get(term, 0)
                if count:
                    idf = math.log(1 + (len(self.documents) - self.frequency[term] + .5)
                                   / (self.frequency[term] + .5))
                    score += idf * count * 2.2 / (count + 1.2 * (.25 + .75 * length / self.average_length))
            if not score:
                continue
            if query.casefold().strip('"') in resource.title.casefold():
                score += 2
            folded = resource.text.casefold()
            positions = [folded.find(word) for word in words if word in folded]
            start = max(0, min(positions, default=0) - 80)
            results.append({"url": resource.url, "title": resource.title,
                            "snippet": resource.text[start:start + 320], "score": round(score, 6),
                            "sha256": resource.sha256, "captured_at": resource.captured_at})
        return sorted(results, key=lambda r: (-r["score"], r["url"]))[:max(1, min(limit, 50))]


class RequestLog:
    def __init__(self, path: Path | str, manifest_sha256: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.manifest_sha256 = manifest_sha256
        self.lock = threading.Lock()

    def append(self, **record):
        record = {"timestamp": datetime.now(timezone.utc).isoformat(),
                  "manifest_sha256": self.manifest_sha256, **record}
        with self.lock, self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _dns_response(packet: bytes, request_log: RequestLog, hosts: set[str]) -> bytes:
    """Answer all A questions locally. Other record types return NOERROR/no data."""
    if len(packet) < 12:
        return b""
    identity, flags, questions, _, _, _ = struct.unpack("!6H", packet[:12])
    response_flags = 0x8400 | (flags & 0x0100)  # QR, authoritative, retain RD; never claim recursion.
    if questions != 1 or flags & 0xF800:
        return struct.pack("!6H", identity, response_flags | 1, 0, 0, 0, 0)
    labels, position, end, seen = [], 12, None, set()
    try:
        while True:
            if position in seen:
                raise ValueError("DNS compression loop")
            seen.add(position)
            size = packet[position]
            if size & 0xC0 == 0xC0:
                end = end or position + 2
                position = ((size & 0x3F) << 8) | packet[position + 1]
                continue
            position += 1
            if not size:
                end = end or position
                break
            if size > 63 or position + size > len(packet):
                raise ValueError("invalid DNS name")
            labels.append(packet[position:position + size])
            position += size
        name = b".".join(labels).decode("ascii").lower()
        if len(name) > 253:
            raise ValueError("DNS name too long")
        qtype, qclass = struct.unpack("!HH", packet[end:end + 4])
    except (IndexError, ValueError, UnicodeError, struct.error):
        return struct.pack("!6H", identity, response_flags | 1, 0, 0, 0, 0)
    question = b"".join(bytes([len(label)]) + label for label in labels) + b"\0" + struct.pack("!HH", qtype, qclass)
    answer = b""
    if qtype == 1 and qclass == 1:
        answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + b"\x7f\0\0\x01"
    known = name in hosts
    request_log.append(category="dns" if known else "missing", method="DNS", url=f"dns://{name}",
                       status=200 if known else 404, qtype=qtype, dns_rcode=0, counted_search=False,
                       reason="local_resolution" if known else "hostname_not_frozen")
    return struct.pack("!6H", identity, response_flags, 1, bool(answer), 0, 0) + question + answer


class _DNSUDP(socketserver.BaseRequestHandler):
    def handle(self):
        packet, sock = self.request
        response = _dns_response(packet, self.server.request_log, self.server.hosts)
        if response:
            sock.sendto(response, self.client_address)


class _DNSTCP(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        try:
            while prefix := self.rfile.read(2):
                if len(prefix) != 2:
                    return
                length = struct.unpack("!H", prefix)[0]
                if length > 4096:
                    return
                packet = self.rfile.read(length)
                if len(packet) != length:
                    return
                response = _dns_response(packet, self.server.request_log, self.server.hosts)
                self.wfile.write(struct.pack("!H", len(response)) + response)
        except (TimeoutError, ConnectionError):
            pass


class _DNSUDPServer(socketserver.ThreadingUDPServer):
    daemon_threads = True


class _DNSTCPServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_dns_servers(address, *, request_log: RequestLog, hosts: set[str]):
    udp = _DNSUDPServer(address, _DNSUDP)
    try:
        tcp = _DNSTCPServer(udp.server_address, _DNSTCP)
    except Exception:
        udp.server_close()
        raise
    for server in (udp, tcp):
        server.request_log, server.hosts = request_log, hosts
    return udp, tcp


def create_tls_context(cert_dir: Path | str, hosts: set[str], request_log: RequestLog) -> ssl.SSLContext:
    directory = Path(cert_dir)

    def context(name):
        result = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        result.minimum_version = ssl.TLSVersion.TLSv1_2
        result.load_cert_chain(directory / f"{name}.crt", directory / f"{name}.key")
        return result

    default = context("default")
    contexts = {host: context(host) for host in hosts
                if re.fullmatch(r"[a-z0-9.-]+", host) and (directory / f"{host}.crt").is_file()}

    def choose(sock, name, initial):
        host = (name or "").lower().rstrip(".")
        sock.frozen_server_name = host
        if host and host not in hosts:
            request_log.append(category="missing", method="TLS", url=f"https://{host}/", status=404,
                               reason="hostname_not_frozen", counted_search=False)
        sock.context = contexts.get(host, default)

    default.sni_callback = choose
    return default


class FrozenWebServer(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address

    def finish_request(self, request, client_address):
        context = getattr(self, "tls_context", None)
        if context is None:
            return super().finish_request(request, client_address)
        # Handshake in the request thread, so a stalled peer cannot block accept().
        try:
            with context.wrap_socket(request, server_side=True) as secured:
                return super().finish_request(secured, client_address)
        except (ssl.SSLError, TimeoutError, ConnectionError):
            pass


class FrozenWebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FrozenWeb/1"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    def _respond(self, status, body, content_type, *, url, category, headers=(), **evidence):
        self.server.request_log.append(method=self.command, url=url, category=category, status=status,
                                       counted_search=(category == "search" and self.command == "GET"
                                                       and bool(evidence.get("query", "").strip())), **evidence)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("X-Frozen-Manifest-SHA256", self.server.corpus.sha256)
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # A client may intentionally stop after inspecting headers.

    def _json(self, status, value, **kwargs):
        self._respond(status, json.dumps(value, ensure_ascii=False).encode(),
                      "application/json; charset=utf-8", **kwargs)

    def _missing(self, url, reason="resource_not_frozen", status=404, *, allow_auxiliary=True):
        category = "missing"
        evidence = {}
        eligible = status == 404 and reason == "resource_not_frozen" and allow_auxiliary
        if eligible and urlsplit(url).path == "/favicon.ico" and _origin_path(url) not in self.server.corpus.required_paths:
            category, reason = "auxiliary_missing", "browser_site_icon_unavailable"
        annotation = self.server.corpus.auxiliary_resources.get(canonical_url(url)) if eligible else None
        if (annotation and self.command == "GET" and self.headers.get("Sec-Fetch-Dest") == annotation["type"]
                and self.headers.get("Sec-Fetch-Mode") in {"cors", "no-cors", "same-origin"}):
            source = self.server.corpus.resources[canonical_url(annotation["source_url"])]
            try:
                if _file_signature(source.path.lstat()) != source.signature:
                    raise ValueError("reviewed parent changed")
            except (OSError, ValueError):
                return self._missing(url, "snapshot_integrity_error", status=503)
            category, reason = "auxiliary_missing", "audited_nonessential_render_asset_unavailable"
            evidence = {"review_reason": annotation["reason"], "source_url": annotation["source_url"],
                        "source_sha256": annotation["source_sha256"], "browser_policy": BROWSER_POLICY}
        self._json(status, {"error": reason, "url": url, "upstream_fallback": False},
                   url=url, category=category, reason=reason, **evidence)

    def _resource(self, url, *, raw_capture=False):
        corpus = self.server.corpus
        key = canonical_url(url)
        # Validate only the incoming request here. Errors while reading captured
        # collections or Link metadata must not become client-parameter errors.
        try:
            _github_page(key)
        except ValueError:
            return self._missing(url, "invalid_github_pagination", status=400)
        resource = corpus.resources.get(key)
        if resource is None:
            if canonical_url(url) in corpus.ambiguous_aliases:
                return self._json(404, {"error": "ambiguous_redirect_alias", "url": url, "upstream_fallback": False},
                                  url=url, category="missing", reason="ambiguous_redirect_alias",
                                  sources=corpus.ambiguous_aliases[canonical_url(url)])
            try:
                derived = corpus.github_page(url)
            except OSError:
                return self._missing(url, "snapshot_integrity_error", status=503)
            if derived is not None:
                body = json.dumps(derived["items"], ensure_ascii=False, separators=(",", ":")).encode()
                headers = [("X-Frozen-Derivation", "github-complete-collection-pagination-v1")]
                if derived["link"]:
                    headers.append(("Link", derived["link"]))
                return self._respond(200, body, "application/json; charset=utf-8", url=url, category="page",
                                     headers=headers, derivation="github-complete-collection-pagination-v1",
                                     sources=derived["sources"], sha256=hashlib.sha256(body).hexdigest())
            return self._missing(url, allow_auxiliary=not raw_capture)
        try:
            body = resource.read()
        except (OSError, ValueError):
            return self._missing(url, "snapshot_integrity_error", status=503)
        if not raw_capture and resource.final_url != canonical_url(url):
            target, seen = resource.final_url, {canonical_url(url)}
            while True:
                if target in seen:
                    return self._missing(url, "captured_redirect_cycle")
                seen.add(target)
                destination = corpus.resources.get(target)
                if destination is None or target in corpus.ambiguous_aliases:
                    return self._missing(url, "captured_redirect_target_unavailable")
                if destination.final_url == target:
                    break
                target = destination.final_url
            return self._respond(307, b"", "text/plain; charset=utf-8", url=url, category="redirect",
                                 headers=[("Location", resource.final_url),
                                          ("X-Frozen-Derivation", "captured-final-url-redirect-v1"),
                                          *((key, value) for key, value in resource.headers
                                            if key.lower().startswith("access-control-"))],
                                 derivation="captured-final-url-redirect-v1", target_url=resource.final_url,
                                 captured_status=resource.status,
                                 sources=[{"url": resource.url, "sha256": resource.sha256},
                                          {"url": corpus.resources[resource.final_url].url,
                                           "sha256": corpus.resources[resource.final_url].sha256}])
        status = resource.status
        headers = list(resource.headers) + [("X-Frozen-Body-SHA256", resource.sha256), ("Accept-Ranges", "bytes")]
        # A captured origin error is a real tool response. The Agent may recover
        # using another source; only absent/damaged snapshot evidence is a gap.
        category = "http_error" if status >= 400 else resource.kind
        evidence = {"sha256": resource.sha256, "captured_url": resource.url,
                    "captured_at": resource.captured_at}
        if ("html" in resource.content_type and self.headers.get("Sec-Fetch-Mode") == "navigate"
                and self.headers.get("Sec-Fetch-Dest") in {"document", "iframe"}):
            # A transparent static view of the original HTML: no replacement
            # body and no invented dynamic API replies. CSS/images remain live
            # requests to the snapshot and missing resources still fail.
            headers.extend((("Content-Security-Policy", BROWSER_CSP),
                            ("X-Frozen-Browser-Policy", BROWSER_POLICY)))
            evidence["browser_policy"] = BROWSER_POLICY
        if category == "http_error":
            evidence["reason"] = "captured_http_error"
            if (status == 404 and urlsplit(url).path == "/favicon.ico" and not raw_capture
                    and _origin_path(url) not in corpus.required_paths):
                category, evidence["reason"] = "auxiliary_missing", "browser_site_icon_unavailable"
        requested_range = self.headers.get("Range")
        if requested_range and status == 200 and self.command == "GET":
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested_range)
            total = len(body)
            if match and any(match.groups()):
                first, last = match.groups()
                start = int(first) if first else max(0, total - int(last))
                end = min(total - 1, int(last)) if first and last else total - 1
                if 0 <= start <= end < total and not (not first and int(last) == 0):
                    headers.append(("Content-Range", f"bytes {start}-{end}/{total}"))
                    body, status = body[start:end + 1], 206
                else:
                    match = None
            else:
                match = None
            if not match:
                return self._respond(416, b"", resource.content_type, url=url, category=category,
                                     headers=[("Content-Range", f"bytes */{total}")], **evidence)
        self._respond(status, body, resource.content_type, url=url, category=category,
                      headers=headers, **evidence)

    def _search(self, url, query, as_json):
        corpus = self.server.corpus
        values = parse_qs(urlsplit(url).query)
        try:
            limit = int(values.get("limit", ["10"])[0])
        except ValueError:
            return self._missing(url, "invalid_search_limit", status=400)
        results = corpus.search(query, limit)
        evidence = {"query": query, "result_count": len(results), "result_urls": [r["url"] for r in results]}
        if as_json:
            return self._json(200, {"query": query, "results": results, "manifest_sha256": corpus.sha256},
                              url=url, category="search", **evidence)
        items = "".join(f'<li><a href="{html.escape(r["url"], quote=True)}">{html.escape(r["title"])}</a>'
                        f'<p>{html.escape(r["snippet"])}</p><small>{html.escape(r["url"])}</small></li>'
                        for r in results)
        body = (f'<!doctype html><html><head><meta charset="utf-8"><title>Frozen web search</title></head>'
                f'<body><h1>Frozen web search</h1><form action="/search"><input name="q" '
                f'value="{html.escape(query, quote=True)}"><button>Search</button></form>'
                f'<p>{len(results)} captured results</p><ol>{items}</ol></body></html>').encode()
        self._respond(200, body, "text/html; charset=utf-8", url=url, category="search", **evidence)

    def do_GET(self):
        corpus = self.server.corpus
        scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
        try:
            # Absolute-form supports ordinary HTTP forward-proxy clients too.
            url = self.path if self.path.startswith(("http://", "https://")) else (
                f"{scheme}://{self.headers.get('Host', '')}{self.path}")
            key = canonical_url(url)
            parsed = urlsplit(key)
            host = parsed.hostname
            sni = getattr(self.connection, "frozen_server_name", "")
            if sni and host != sni:
                return self._missing(url, "tls_host_mismatch", status=421)
            if host not in corpus.hosts:
                return self._missing(url, "hostname_not_frozen")
            values = parse_qs(parsed.query)
            if host in INTERNAL_HOSTS:
                if parsed.path == "/healthz":
                    return self._json(200, {"ready": True, "resources": len(corpus.resources),
                                            "manifest_sha256": corpus.sha256}, url=url, category="health")
                if parsed.path in {"/search", "/api/search"}:
                    return self._search(url, values.get("q", [""])[0], parsed.path == "/api/search")
                if parsed.path == "/fetch" and values.get("url"):
                    return self._resource(values["url"][0], raw_capture=True)
            query_parameter = corpus.search_routes.get((host, parsed.path))
            if query_parameter:
                return self._search(url, values.get(query_parameter, [""])[0], values.get("format") == ["json"])
            return self._resource(url)
        except (ValueError, UnicodeError):
            return self._missing(url, "invalid_request_url", status=400)

    do_HEAD = do_GET

    def do_POST(self):
        scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
        url = self.path if self.path.startswith(("http://", "https://")) else (
            f"{scheme}://{self.headers.get('Host', '')}{self.path}")
        self._missing(url, "read_only_snapshot_service", status=405)

    do_PUT = do_DELETE = do_PATCH = do_CONNECT = do_OPTIONS = do_POST


def create_server(manifest: Path | str | FrozenCorpus, address=("127.0.0.1", 8080), *,
                  request_log: Path | str | RequestLog, tls=False, cert_dir: Path | str | None = None):
    corpus = manifest if isinstance(manifest, FrozenCorpus) else FrozenCorpus(manifest)
    log = request_log if isinstance(request_log, RequestLog) else RequestLog(request_log, corpus.sha256)
    server = FrozenWebServer(address, FrozenWebHandler)
    server.corpus, server.request_log = corpus, log
    if tls:
        try:
            if cert_dir is None:
                raise ValueError("HTTPS requires a certificate directory")
            server.tls_context = create_tls_context(cert_dir, corpus.hosts, log)
        except Exception:
            server.server_close()
            raise
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--request-log", "--log", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--http-port", "--port", type=int, default=8080)
    parser.add_argument("--https-port", type=int)
    parser.add_argument("--dns-port", type=int)
    parser.add_argument("--cert-dir", type=Path)
    args = parser.parse_args(argv)
    corpus = FrozenCorpus(args.manifest)
    log = RequestLog(args.request_log, corpus.sha256)
    servers = [create_server(corpus, (args.host, args.http_port), request_log=log)]
    started = []
    try:
        if args.https_port is not None:
            servers.append(create_server(corpus, (args.host, args.https_port), request_log=log,
                                         tls=True, cert_dir=args.cert_dir))
        if args.dns_port is not None:
            servers.extend(create_dns_servers((args.host, args.dns_port), request_log=log, hosts=corpus.hosts))
        # Start DNS before HTTP readiness becomes observable.
        for server in reversed(servers):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            started.append(server)
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            if server in started:
                server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()

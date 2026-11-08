"""Case-local deployment of an immutable public-web corpus and its TLS trust."""
from __future__ import annotations

import hashlib
import fcntl
import ipaddress
import json
import re
import subprocess
from pathlib import Path
from typing import Mapping
from urllib.parse import unquote, urlsplit, urlunsplit

from scripts.wildclawbench import environment

POLICY = "frozen-web-v1"
REQUEST_CLASSIFICATION_POLICY = "frozen-web-request-classification-v1"
ROOT = "/opt/sharedskill-frozen-web"
STATE = "/run/sharedskill-frozen-web"
RELAY_PORT = 18443


class FrozenWebError(RuntimeError):
    """An environment failure, never evidence of unsuccessful task reasoning."""


def _json(path: Path, value: object) -> None:
    environment._write_json(path, value)


def _docker(args, config, **kwargs):
    return environment._run(["docker", *args], config=config, **kwargs)


def validate(config: Mapping, *, require_complete: bool = True) -> dict | None:
    setting = config.get("frozen_web")
    if setting is None:
        return None
    if (not isinstance(setting, dict) or set(setting) != {"policy", "manifest", "sha256"}
            or setting["policy"] != POLICY or not isinstance(setting["manifest"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", str(setting["sha256"]))):
        raise FrozenWebError("Invalid frozen_web policy or exact manifest reference")
    path = Path(setting["manifest"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise FrozenWebError("Frozen web manifest must be an absolute regular file")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != setting["sha256"]:
        raise FrozenWebError("Frozen web manifest digest changed")
    manifest = json.loads(raw)
    tasks, resources = manifest.get("tasks"), manifest.get("resources")
    if (manifest.get("schema") != POLICY or not isinstance(tasks, list) or len(tasks) != 27
            or not isinstance(resources, list)):
        raise FrozenWebError("Frozen web requires the complete 27-task coverage manifest")
    task_ids = [row.get("task_id") for row in tasks if isinstance(row, dict)]
    if len(task_ids) != 27 or any(not isinstance(v, str) or not v for v in task_ids) or len(set(task_ids)) != 27:
        raise FrozenWebError("Frozen web task identities must be unique")
    definitions = config.get("target_specs")
    manifests = ([row.get("task_manifest") for row in definitions.values()]
                 if isinstance(definitions, dict) and definitions else
                 [config["task_manifest"]] if config.get("task_manifest") else [])
    if manifests:
        configured_ids = set()
        for reference in manifests:
            expected_digest = None
            if isinstance(reference, dict):
                if (set(reference) != {"path", "sha256"}
                        or not re.fullmatch(r"[0-9a-f]{64}", str(reference.get("sha256")))):
                    raise FrozenWebError("Frozen web task manifest reference is not authenticated")
                expected_digest, reference = reference["sha256"], reference["path"]
            if not isinstance(reference, str):
                raise FrozenWebError("Frozen web task definition lacks its manifest")
            roster_path = Path(reference)
            if not roster_path.is_absolute():
                roster_path = Path(config.get("experiment_root", ".")) / roster_path
            if roster_path.is_symlink() or not roster_path.is_file():
                raise FrozenWebError("Frozen web task roster must be a regular file")
            roster_bytes = roster_path.read_bytes()
            if expected_digest is not None and hashlib.sha256(roster_bytes).hexdigest() != expected_digest:
                raise FrozenWebError("Frozen web authoring task manifest digest changed")
            roster = json.loads(roster_bytes)
            rows = roster.get("tasks", []) if isinstance(roster, dict) else roster
            configured_ids.update(row["task_id"] for row in rows)
        if configured_ids != set(task_ids):
            raise FrozenWebError("Frozen web coverage differs from the exact configured task pool")
    domains = {"frozen.web"}
    counts = dict.fromkeys(task_ids, 0)
    for row in resources:
        try:
            url = urlsplit(row["url"])
            host = url.hostname.encode("idna").decode("ascii").lower()
            if (url.scheme not in {"http", "https"} or url.username or url.password
                    or url.port not in {None, 80 if url.scheme == "http" else 443}
                    or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)):
                raise ValueError("unsupported origin")
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                raise ValueError("literal public IP origins cannot be redirected by hosts")
            relative = Path(row["path"])
            source = path.parent / relative
            if (relative.is_absolute() or ".." in relative.parts or not relative.parts
                    or any((path.parent / Path(*relative.parts[:i])).is_symlink()
                           for i in range(1, len(relative.parts) + 1))
                    or not source.is_file() or not source.resolve().is_relative_to(path.parent.resolve())
                    or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
                raise ValueError("unsafe body")
            linked = row.get("task_ids", [])
            if not isinstance(linked, list) or any(identity not in counts for identity in linked):
                raise ValueError("unknown task association")
            status = row.get("status", 200)
            if type(status) is not int or not 200 <= status <= 599:
                raise ValueError("captured status must be an integer between 200 and 599")
            if status < 300:
                for identity in set(linked):
                    counts[identity] += 1
            domains.add(host)
            if row.get("final_url"):
                final = urlsplit(row["final_url"])
                final_host = final.hostname.encode("idna").decode("ascii").lower()
                if (final.scheme not in {"http", "https"} or final.username or final.password
                        or final.port not in {None, 80 if final.scheme == "http" else 443}
                        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", final_host)):
                    raise ValueError("unsupported redirect origin")
                try:
                    ipaddress.ip_address(final_host)
                except ValueError:
                    domains.add(final_host)
                else:
                    raise ValueError("literal redirect IP cannot be redirected by hosts")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise FrozenWebError("Invalid frozen web resource: " + str(exc)) from exc
    from scripts.wildclawbench.services.frozen_web import audited_auxiliary_resources
    try:
        auxiliary = audited_auxiliary_resources(manifest)
    except (ValueError, TypeError, KeyError) as error:
        raise FrozenWebError("Invalid frozen web auxiliary review: " + str(error)) from error
    # Only reviewed exact URLs get this policy. Resolving their origins does not
    # permit arbitrary requests on those hosts; the service still checks each URL.
    for url in auxiliary:
        domains.add(urlsplit(url).hostname.encode("idna").decode("ascii").lower())
    for route in manifest.get("search_routes", []):
        host = route.get("host", "")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
            raise FrozenWebError("Invalid frozen web search host")
        domains.add(host)
    missing = []
    for row in tasks:
        if type(row.get("network_required")) is not bool:
            raise FrozenWebError("Frozen web task network requirements must be explicit")
        network = row["network_required"]
        ready = (row.get("status") == "complete" and not row.get("missing")
                 and bool(row.get("completion_evidence")) and counts[row["task_id"]] > 0
                 and row.get("resource_count") == counts[row["task_id"]]
                 and row.get("grading_compatibility", {}).get("status") == "verified") if network else (
                     row.get("status") == "not_required")
        if not ready:
            missing.append(row["task_id"])
    if require_complete and missing:
        raise FrozenWebError("Frozen web coverage or grading compatibility incomplete: " + ", ".join(missing))
    if require_complete and any(row.get("grading_compatibility", {}).get("reference_policy") for row in tasks):
        from scripts.wildclawbench.grader_corrections import validate_frozen_references
        if validate_frozen_references(config) is None:
            raise FrozenWebError("Source-rebased tasks require their frozen private grading reference")
    captures = sorted(row["captured_at"] for row in resources if isinstance(row.get("captured_at"), str))
    source_date = manifest.get("source_date", manifest.get("captured_at")) or (
        captures[0] + " to " + captures[-1] if captures else "unspecified")
    return {"policy": POLICY, "manifest": str(path), "sha256": setting["sha256"],
            "domains": sorted(domains), "tasks": tasks, "ready": not missing, "incomplete_tasks": missing,
            "source_date": source_date}


def provenance(config: Mapping) -> dict | None:
    value = validate(config, require_complete=False)
    return ({key: value[key] for key in ("policy", "manifest", "sha256", "source_date", "ready",
                                        "incomplete_tasks")} if value else None)


def task_notice(config: Mapping, task_id: str) -> str:
    value = validate(config, require_complete=False)
    if value is None:
        return ""
    if task_id not in {row["task_id"] for row in value["tasks"]}:
        raise FrozenWebError("Task is absent from the frozen web coverage manifest")
    return ("This experiment uses an immutable local public-web snapshot (source date: "
            + str(value["source_date"]) + "). Original HTTP(S) URLs remain usable. "
            "Search captured sources at http://frozen.web/search?q=YOUR_QUERY; follow their original links "
            "and cite those source URLs. Browser pages retain captured text, links and images, but client scripts, "
            "live widgets and embedded audio/video playback are disabled; "
            "use visible links, downloads or captured public APIs instead. "
            "Programmatic HTTP returns the original captured response bytes. "
            "Public internet access is disabled. A missing snapshot response "
            "means the source is unavailable in this environment; do not invent its contents. "
            "Existing task-local services and supplied inputs remain available.")


def _certificates(directory: Path, domains: list[str], digest: str) -> None:
    expected = {"domains": domains, "manifest_sha256": digest}
    receipt = directory / "identity.json"
    if receipt.exists():
        if json.loads(receipt.read_text()) != expected or not all(
                (directory / name).is_file() for name in ("ca.crt", "default.crt", "default.key")):
            raise FrozenWebError("Frozen web TLS identity changed")
        return
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    extension = directory / "extensions.cnf"
    extension.write_text("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
                         "extendedKeyUsage=serverAuth\nsubjectAltName="
                         + ",".join("DNS:" + host for host in domains) + "\n")
    commands = [
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
         "-subj", "/CN=SharedSkill case-local frozen web CA", "-keyout", str(directory / "ca.key"),
         "-out", str(directory / "ca.crt"), "-addext", "basicConstraints=critical,CA:TRUE"],
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=frozen.web",
         "-keyout", str(directory / "default.key"), "-out", str(directory / "server.csr")],
        ["openssl", "x509", "-req", "-in", str(directory / "server.csr"), "-CA", str(directory / "ca.crt"),
         "-CAkey", str(directory / "ca.key"), "-CAcreateserial", "-days", "3650",
         "-extfile", str(extension), "-out", str(directory / "default.crt")],
    ]
    for command in commands:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
    for name in ("ca.key", "default.key"):
        (directory / name).chmod(0o600)
    # The issuing key is not needed by the running service.
    for name in ("ca.key", "ca.srl", "server.csr", "extensions.cnf"):
        (directory / name).unlink(missing_ok=True)
    _json(receipt, expected)


def docker_args(config: Mapping, output: Path) -> list[str]:
    value = validate(config)
    if value is None:
        return []
    cache = Path(config.get("shared_runtime_dir", output)).resolve() / "frozen-web-tls" / value["sha256"]
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    certs = cache / "identity"
    with (cache / "identity.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _certificates(certs, value["domains"], value["sha256"])
    service = Path(__file__).with_name("services") / "frozen_web.py"
    args = []
    for source, destination in ((Path(value["manifest"]).parent, ROOT + "/corpus"),
                                (certs, ROOT + "/certs"), (service, ROOT + "/service.py")):
        args += ["--mount", f"type=bind,src={source.resolve()},dst={destination},readonly"]
    for host in value["domains"]:
        args += ["--add-host", host + ":127.0.0.1"]
    for key, target in (("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt"),
                        ("REQUESTS_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt"),
                        ("CURL_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt"),
                        ("NODE_EXTRA_CA_CERTS", "/usr/local/share/ca-certificates/sharedskill-frozen-web.crt"),
                        ("AGENT_BROWSER_EXECUTABLE_PATH", "/usr/local/bin/sharedskill-frozen-browser")):
        args += ["--env", key + "=" + target]
    return args


_INSTALL = r'''
import json,os,shutil,subprocess,sys,time,urllib.request,shlex
from pathlib import Path
root=Path('/opt/sharedskill-frozen-web'); state=Path('/run/sharedskill-frozen-web')
if os.geteuid()!=0:raise RuntimeError('Frozen web preparation must remain root')
for executable in ('update-ca-certificates','certutil'):
    if not shutil.which(executable):raise RuntimeError('Locked task image lacks '+executable)
root.chmod(0o700);state.mkdir(mode=0o700,exist_ok=True);state.chmod(0o700)
ca=Path('/usr/local/share/ca-certificates/sharedskill-frozen-web.crt')
shutil.copyfile(root/'certs/ca.crt',ca);ca.chmod(0o644)
subprocess.run(['update-ca-certificates'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
nss=Path('/root/.pki/nssdb');nss.mkdir(parents=True,exist_ok=True)
if not (nss/'cert9.db').exists():
    subprocess.run(['certutil','-N','--empty-password','-d','sql:'+str(nss)],check=True)
subprocess.run(['certutil','-A','-d','sql:'+str(nss),'-n','SharedSkill Frozen Web','-t','C,,','-i',str(ca)],check=True)
for path in (nss.parent,nss,*nss.iterdir()):
    os.chown(path,10000,10000);path.chmod(0o700 if path.is_dir() else 0o600)
browser=Path('/usr/local/bin/sharedskill-frozen-browser')
for folder in ('/tmp/sharedskill-browser','/tmp/sharedskill-browser/config','/tmp/sharedskill-browser/cache'):
 path=Path(folder);path.mkdir(exist_ok=True);os.chown(path,10000,10000);path.chmod(0o700)
# Chrome145 polls ListAccounts even with browser sign-in disabled. Disable only
# its internal identity endpoint; Agent navigation retains the original URLs.
flags=['--gaia-url=http://127.0.0.1:9','--disable-background-networking','--disable-component-update','--disable-sync','--no-first-run',
 '--no-default-browser-check','--disable-default-apps','--disable-domain-reliability','--metrics-recording-only',
 '--disable-client-side-phishing-detection','--safebrowsing-disable-auto-update','--no-proxy-server',
 '--disable-features=NetworkTimeServiceQuerying,MediaRouter,OptimizationHints,AutofillServerCommunication']
browser.write_text('#!/bin/sh\nexport XDG_CONFIG_HOME=/tmp/sharedskill-browser/config\n'
 'export XDG_CACHE_HOME=/tmp/sharedskill-browser/cache\n'
 'exec /root/.cache/ms-playwright/chromium-1208/chrome-linux64/chrome '+
 ' '.join(shlex.quote(flag) for flag in flags)+' "$@"\n');browser.chmod(0o755)
policy={'BrowserSignin':0,'SyncDisabled':True,'DnsOverHttpsMode':'off','NetworkPredictionOptions':2,
 'SearchSuggestEnabled':False,'BackgroundModeEnabled':False,'MetricsReportingEnabled':False,
 'DefaultSearchProviderEnabled':False,'SafeBrowsingEnabled':False}
for folder in ('/etc/chromium/policies/managed','/etc/opt/chrome/policies/managed',
               '/etc/opt/chrome_for_testing/policies/managed'):
 path=Path(folder);path.mkdir(parents=True,exist_ok=True)
 (path/'sharedskill-frozen-web.json').write_text(json.dumps(policy))
command=['python3','-B',str(root/'service.py'),'--manifest',str(root/'corpus'/sys.argv[1]),
 '--request-log',str(state/'requests.jsonl'),'--host','127.0.0.1','--http-port','80','--https-port','443',
 '--cert-dir',str(root/'certs'),'--dns-port','53']
with (state/'service.log').open('wb') as log:
    process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
(state/'service.pid').write_text(str(process.pid))
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for attempt in range(100):
    if process.poll() is not None:raise RuntimeError('Frozen web service exited: '+(state/'service.log').read_text()[-2000:])
    try:
        with opener.open('http://127.0.0.1/healthz',timeout=.5) as response:health=json.load(response)
        if health.get('manifest_sha256')!=sys.argv[2]:raise RuntimeError('Frozen web health identity mismatch')
        Path('/etc/resolv.conf').write_text('nameserver 127.0.0.1\noptions timeout:1 attempts:1\n')
        print(json.dumps({'pid':process.pid,'uid':os.geteuid(),'manifest_sha256':sys.argv[2],
          'ready':True,'dns':'127.0.0.1','ca_trust':['system','curl','requests','node','chromium-nss']}));break
    except (OSError,ValueError):time.sleep(.1)
else:raise RuntimeError('Frozen web service readiness timeout')
'''


def install(container: str, output: Path, config: Mapping) -> dict | None:
    value = validate(config)
    if value is None:
        return None
    result = _docker(["exec", container, "python3", "-B", "-c", _INSTALL,
                      Path(value["manifest"]).name, value["sha256"]], config, timeout=60)
    receipt = {"policy": POLICY, **json.loads(result.stdout), "manifest": value["manifest"]}
    _json(Path(output) / "frozen-web-runtime.json", receipt)
    return receipt


def _request_url_key(url: str) -> tuple:
    from scripts.wildclawbench.services.frozen_web import canonical_url
    parsed = urlsplit(canonical_url(url))
    return parsed.scheme, parsed.netloc, unquote(parsed.path), parsed.query


def classify_requests(rows: list[dict], config: Mapping) -> dict:
    """Classify sealed request evidence; an unavailable lookup is not a corrupt corpus."""
    from scripts.wildclawbench.services.frozen_web import _github_page, canonical_url
    value = validate(config)
    if value is None:
        raise FrozenWebError("Request classification requires an authenticated frozen corpus")
    if (not isinstance(rows, list) or not rows
            or any(not isinstance(row, dict) or row.get("manifest_sha256") != value["sha256"] for row in rows)):
        raise FrozenWebError("Frozen web request evidence has an incorrect corpus identity")
    if any(not isinstance(row.get("category"), str)
           or row.get("reason") is not None and not isinstance(row["reason"], str) for row in rows):
        raise FrozenWebError("Frozen web request evidence has an invalid record shape")
    try:
        raw = Path(value["manifest"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != value["sha256"]:
            raise FrozenWebError("Frozen web manifest digest changed during request classification")
        manifest = json.loads(raw)
        registered = {_request_url_key(url) for row in manifest["resources"]
                      for url in (row["url"], row.get("final_url") or row["url"])}
        captured_errors = {(_request_url_key(row["url"]), row["status"], row["sha256"])
                           for row in manifest["resources"] if row.get("status", 200) >= 400}
        captures = {}
        for captured in manifest["resources"]:
            for alias in {captured["url"], captured.get("final_url") or captured["url"]}:
                captures.setdefault(canonical_url(alias), []).append((alias, captured))
        task = config.get("task", {})
        task_id = task.get("task_id") if isinstance(task, dict) else None
        task_id = task_id or config.get("task_id")
        tasks = [row for row in manifest["tasks"] if task_id is None or row["task_id"] == task_id]
        if not tasks:
            raise FrozenWebError("Request classification task is absent from the frozen corpus")
        required = {_request_url_key(url) for row in tasks for url in row.get("required_urls", [])}
        required_hosts = {urlsplit(url).hostname.encode("idna").decode("ascii").lower().rstrip(".")
                          for row in tasks for url in row.get("required_urls", [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise FrozenWebError("Frozen web classification manifest is invalid: " + str(error)) from error
    lookups, gaps = [], []
    normal = {"health", "dns", "page", "redirect", "search"}
    auxiliary_reasons = {"browser_site_icon_unavailable", "audited_nonessential_render_asset_unavailable"}
    delivered = {}
    for index, row in enumerate(rows):
        if (row.get("category") in {"page", "download"} and row.get("method") == "GET"
                and row.get("status") == 200 and row.get("sha256")):
            delivered.setdefault(canonical_url(row["url"]), []).append((index, row))
    for index, row in enumerate(rows):
        category, reason = row.get("category"), row.get("reason")
        if reason == "snapshot_integrity_error":
            raise FrozenWebError("Frozen web snapshot integrity failed: " + str(row.get("url")))
        if category in normal or category == "auxiliary_missing" and reason in auxiliary_reasons:
            continue
        if (category == "download" and reason is None and type(row.get("status")) is int
                and (200 <= row["status"] < 400 or row["status"] == 416)):
            continue
        if (category == "http_error" and reason == "captured_http_error"
                and type(row.get("status")) is int and 400 <= row["status"] <= 599):
            try:
                evidence = (_request_url_key(row.get("captured_url") or row["url"]), row["status"], row["sha256"])
                if _request_url_key(row["url"]) in registered and evidence in captured_errors:
                    continue
            except (KeyError, ValueError, TypeError, AttributeError, UnicodeError):
                pass
        record = {"request_index": index, **{key: row.get(key) for key in ("url", "method", "status", "reason", "category")}}
        classification = "blocked_request" if category == "blocked" else "unknown_request_category"
        if category == "missing":
            classification = "unclassified_missing_resource"
            method, status, url = row.get("method"), row.get("status"), row.get("url")
            try:
                parsed = urlsplit(url)
                host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
                is_dns = method == "DNS"
                if is_dns and (parsed.scheme != "dns" or parsed.path not in {"", "/"}
                               or parsed.query or parsed.username or parsed.password):
                    raise ValueError("invalid DNS request URL")
                key = None if is_dns else _request_url_key(url)
                if method in {"GET", "HEAD"} and status == 404 and reason == "resource_not_frozen":
                    normalized = canonical_url(url)
                    candidates = captures.get(normalized, [])
                    content = {(captured.get("status", 200), captured["sha256"]) for _, captured in candidates}
                    recovered = next(((later_index, later, captured) for alias, captured in candidates
                        if parsed.path != urlsplit(alias).path and len(content) == 1 and captured.get("status", 200) == 200
                        for later_index, later in delivered.get(normalized, [])
                        if later_index > index and later["sha256"] == captured["sha256"]
                        and later.get("captured_url")
                        and canonical_url(later.get("captured_url", "")) == canonical_url(captured["url"])), None)
                    if recovered is not None:
                        later_index, later, captured = recovered
                        lookups.append({**record, "classification": "percent_encoding_alias_recovered",
                            "recovered_request_index": later_index, "captured_url": captured["url"],
                            "sha256": later["sha256"]})
                        continue
                if key in required:
                    classification = "required_source_unavailable"
                elif key in registered:
                    classification = "registered_resource_unavailable"
                elif reason == "hostname_not_frozen" and host in required_hosts:
                    classification = "required_origin_unavailable"
                elif reason == "hostname_not_frozen" and host in value["domains"]:
                    classification = "registered_origin_unavailable"
                elif (type(status) is int and status == 400 and reason == "invalid_github_pagination"
                      and method in {"GET", "HEAD"} and host in value["domains"]):
                    try:
                        _github_page(url)
                    except ValueError:
                        lookups.append({**record, "classification": "invalid_request_parameters"})
                        continue
                elif (type(status) is int and status == 405 and reason == "read_only_snapshot_service"
                      and method in {"POST", "PUT", "DELETE", "PATCH", "CONNECT", "OPTIONS"}):
                    lookups.append({**record, "classification": "read_only_method_not_supported"})
                    continue
                elif (type(status) is int and status == 404 and method in {"GET", "HEAD", "DNS", "TLS"}
                      and reason in {"resource_not_frozen", "hostname_not_frozen"}
                      and (reason != "resource_not_frozen" or method in {"GET", "HEAD"})):
                    lookups.append({**record, "classification": "unregistered_lookup"})
                    continue
            except (ValueError, TypeError, AttributeError, UnicodeError):
                classification = "invalid_request_url"
        gaps.append({**record, "classification": classification})
    return {"policy": REQUEST_CLASSIFICATION_POLICY, "manifest_sha256": value["sha256"],
        "missing_urls": sorted({str(row.get("url")) for row in rows if row.get("category") in {"missing", "blocked"}}),
        "lookup_failures": lookups, "essential_gaps": gaps, "environment_error": bool(gaps)}


def collect(container: str, output: Path, config: Mapping, *, phase: str = "agent") -> dict | None:
    if config.get("frozen_web") is None:
        return None
    if phase not in {"agent", "grading"}:
        raise ValueError("Frozen web log phase must be agent or grading")
    prefix = "frozen-web" if phase == "agent" else "frozen-web-grading"
    destination = Path(output) / (prefix + "-requests.jsonl")
    try:
        _docker(["cp", container + ":" + STATE + "/requests.jsonl", str(destination)], config, timeout=30)
        rows = [json.loads(line) for line in destination.read_text().splitlines() if line.strip()]
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise FrozenWebError("Frozen web request evidence is unavailable") from exc
    classification = classify_requests(rows, config)
    receipt = {**classification, "policy": POLICY, "classification_policy": classification["policy"], "phase": phase,
               "request_log": str(destination), "request_log_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
               "requests": sum(row.get("category") != "health" for row in rows),
               "searches": sum(row.get("counted_search") is True for row in rows)}
    _json(Path(output) / (prefix + "-evidence.json"), receipt)
    if phase == "agent":
        _json(Path(output) / "agent-search-count.json", {
            "policy": "frozen-web-search-count-v1", "phase": "agent",
            "manifest_sha256": receipt["manifest_sha256"], "request_log_sha256": receipt["request_log_sha256"],
            "searches": receipt["searches"],
            "queries": [row.get("query", "") for row in rows if row.get("counted_search") is True]})
    return receipt


def install_search_evidence(container: str, output: Path, config: Mapping) -> None:
    """Restore the sealed Agent window, never infer counts from a grading replay."""
    value = validate(config)
    if value is None:
        return
    count = Path(output) / "agent-search-count.json"
    log = Path(output) / "frozen-web-requests.jsonl"
    data = json.loads(count.read_text())
    if (data.get("manifest_sha256") != value["sha256"] or data.get("phase") != "agent"
            or data.get("request_log_sha256") != hashlib.sha256(log.read_bytes()).hexdigest()):
        raise FrozenWebError("Sealed Agent search evidence changed")
    for source, name in ((count, "agent-search-count.json"), (log, "agent-requests.jsonl")):
        _docker(["cp", str(source), container + ":" + STATE + "/" + name], config, timeout=30)
        _docker(["exec", container, "chmod", "0444", STATE + "/" + name], config, timeout=15)


_RELAY = r'''
import selectors,socket,socketserver,sys
target=(sys.argv[2],int(sys.argv[3]))
class Relay(socketserver.BaseRequestHandler):
 def handle(self):
  with socket.create_connection(target,timeout=15) as upstream,selectors.DefaultSelector() as selected:
   self.request.settimeout(30);upstream.settimeout(30)
   selected.register(self.request,selectors.EVENT_READ,upstream)
   selected.register(upstream,selectors.EVENT_READ,self.request)
   while True:
    events=selected.select(900)
    if not events:return
    for key,_ in events:
     data=key.fileobj.recv(65536)
     if not data:return
     key.data.sendall(data)
class Server(socketserver.ThreadingTCPServer):
 allow_reuse_address=True
 daemon_threads=True
with Server((sys.argv[1],18443),Relay) as server:server.serve_forever()
'''


def start_relay(config: Mapping, network: dict, name: str, api_url: str) -> dict:
    """Expose exactly the configured local model endpoint to an internal bridge."""
    if validate(config) is None:
        raise FrozenWebError("Frozen web relay requires its explicit policy")
    target, declared = urlsplit(api_url), urlsplit(str(config["local_api_base_url"]))
    if (target.scheme != "http" or target.username or target.password or target.query or target.fragment
            or declared.hostname not in {"127.0.0.1", "localhost"}
            or target.hostname != config.get("outer_gateway") or target.port != declared.port
            or not target.port or not ipaddress.ip_address(target.hostname).is_private
            or not re.fullmatch(r"[a-f0-9]{64}", network.get("id", ""))
            or not re.fullmatch(r"sharedskill-(?:task|evolve)-[a-zA-Z0-9_-]+", name)):
        raise FrozenWebError("Frozen web relay requires one exact local model gateway target")
    relay_name = (name.replace("sharedskill-task-", "sharedskill-relay-", 1) if name.startswith("sharedskill-task-")
                  else name.replace("sharedskill-evolve-", "sharedskill-relay-evolve-", 1))
    receipt = {"container": relay_name, "run_id": network["run_id"], "network_id": network["id"],
               "target_host": target.hostname, "target_port": target.port}
    try:
        _docker(["run", "--detach", "--name", relay_name, "--network", "bridge",
                 "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true", "--read-only",
                 "--label", "org.sharedskill.run_id=" + network["run_id"],
                 "--label", "org.sharedskill.frozen_web_relay=" + POLICY,
                 environment.task_image(config), "tail", "-f", "/dev/null"], config, timeout=120)
        _docker(["network", "connect", network["id"], relay_name], config, timeout=30)
        inspected = json.loads(_docker(["inspect", relay_name], config, timeout=15).stdout)[0]
        attached = inspected["NetworkSettings"]["Networks"]
        if set(attached) != {"bridge", network["name"]} or attached[network["name"]]["NetworkID"] != network["id"]:
            raise FrozenWebError("Frozen web relay network attachment mismatch")
        address = attached[network["name"]]["IPAddress"]
        if not ipaddress.ip_address(address).is_private:
            raise FrozenWebError("Frozen web relay address is not private")
        _docker(["exec", "--detach", relay_name, "python3", "-B", "-c", _RELAY,
                 address, target.hostname, str(target.port)], config, timeout=15)
        probe = ("import socket,time,sys\nfor _ in range(100):\n try:\n"
                 "  s=socket.create_connection((sys.argv[1],18443),.2);s.close();break\n"
                 " except OSError:time.sleep(.05)\nelse:raise RuntimeError('Model relay did not bind')")
        _docker(["exec", relay_name, "python3", "-B", "-c", probe, address], config, timeout=15)
        return {**receipt, "container_id": inspected["Id"], "address": address, "relay_ip": address,
                "api_url": urlunsplit((target.scheme, f"model.frozen.internal:{RELAY_PORT}", target.path, "", ""))}
    except BaseException:
        cleanup_relay(config, receipt)
        raise


def cleanup_relay(config: Mapping, relay: dict) -> None:
    probe = _docker(["inspect", relay["container"]], config, timeout=15, check=False)
    if probe.returncode:
        if re.search(r"\bno such (?:object|container):\s*" + re.escape(relay["container"]) + r"\s*$",
                     probe.stderr, flags=re.IGNORECASE):
            return
        raise FrozenWebError("Cannot inspect frozen web relay before cleanup")
    item = json.loads(probe.stdout)[0]
    labels = item.get("Config", {}).get("Labels", {})
    if (labels.get("org.sharedskill.run_id") != relay["run_id"]
            or labels.get("org.sharedskill.frozen_web_relay") != POLICY
            or relay.get("container_id") and relay["container_id"] != item["Id"]):
        raise FrozenWebError("Refusing to remove a foreign frozen web relay")
    _docker(["rm", "--force", relay["container"]], config, timeout=30)


def cleanup_orphan_relays(config: Mapping, run_id: str) -> None:
    """After a bounded child dies, retire only its authenticated relay containers."""
    found = _docker(["ps", "--all", "--quiet", "--filter", "label=org.sharedskill.run_id=" + run_id,
                     "--filter", "label=org.sharedskill.frozen_web_relay=" + POLICY], config, timeout=15)
    for identifier in found.stdout.split():
        if not re.fullmatch(r"[a-f0-9]{12,64}", identifier):
            raise FrozenWebError("Docker returned an invalid relay container identity")
        item = json.loads(_docker(["inspect", identifier], config, timeout=15).stdout)[0]
        if not item["Id"].startswith(identifier):
            raise FrozenWebError("Docker relay identity changed during cleanup")
        cleanup_relay(config, {"container": item["Id"], "container_id": item["Id"], "run_id": run_id})

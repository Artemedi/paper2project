"""Copy project memories and research into immutable, line-addressable snapshots."""
from __future__ import annotations

from contextlib import contextmanager
from html.parser import HTMLParser
import http.client
import hashlib
import io
from pathlib import Path
import ipaddress
import json
import socket
import tempfile
import time
import urllib.parse
import urllib.request

from . import __version__
from .store import digest, dumps, identifier, loads, now, regular_file, slug, tree_entries
from .pdf import extract as extract_pdf

MAX_FILE = 32 * 1024 * 1024
MAX_MEMORY = 16 * 1024 * 1024
MAX_DOCUMENTS = 200
MAX_DISCOVERY = 20000


def plain_path(value):
    path = Path(value).absolute()
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        # /home -> /var/home is normal on Bazzite; resolve trusted parent aliases,
        # but reject symlinks inside an imported tree separately below.
        if path.is_symlink():
            raise ValueError("Input symlink is not allowed")
    return path.resolve()


def _files(root):
    if root.is_file():
        return [root]
    found = []
    for count, path in enumerate(tree_entries(root), 1):
        if count > MAX_DISCOVERY:
            raise ValueError("Input tree exceeds discovery limit")
        relative = path.relative_to(root)
        if len(relative.parts) > 32:
            raise ValueError("Input tree exceeds depth limit")
        if any(part.startswith(".") for part in relative.parts):
            continue
        if path.is_symlink():
            raise ValueError("Symlink in input tree: " + str(relative))
        if path.is_file() and path.suffix.lower() in {".md", ".markdown", ".txt"}:
            found.append(path)
            if len(found) > MAX_DOCUMENTS:
                raise ValueError("Input needs 1..200 text documents")
    return sorted(found)


def document_payloads(root, max_bytes):
    paths = _files(root)
    if not paths or len(paths) > MAX_DOCUMENTS:
        raise ValueError("Input needs 1..200 text documents")
    total = 0
    for path in paths:
        with regular_file(path) as stream:
            payload = stream.read(max_bytes - total + 1)
        total += len(payload)
        if total > max_bytes:
            raise ValueError("Input document set exceeds byte limit")
        text = payload.decode("utf-8-sig")
        if "\0" in text:
            raise ValueError("Binary document is not supported")
        name = path.name if root.is_file() else path.relative_to(root).as_posix()
        yield name, payload, text


@contextmanager
def _staged_objects(store):
    """Keep the exact bytes checked during import private until the entire input validates."""
    with tempfile.SpooledTemporaryFile(max_size=1 << 20, dir=store.root) as stream:
        offsets = {}

        def put(payload):
            key = digest(payload)
            if key not in offsets:
                offsets[key] = (stream.tell(), len(payload))
                stream.write(payload)
            return key

        yield put
        for key, (position, size) in offsets.items():
            stream.seek(position)
            payload = stream.read(size)
            if digest(payload) != key:
                raise ValueError("Staged import changed before publication")
            store.put(payload)


def _documents(put, root, prefix, max_bytes, *, require_text=False):
    docs = []
    has_text = False
    for name, payload, text in document_payloads(root, max_bytes):
        has_text = has_text or bool(text.strip())
        docs.append({"id": prefix + ":" + name, "path": name, "sha256": put(payload),
                     "text": put(text.encode()), "lines": len(text.splitlines()), "kind": "text"})
    if require_text and not has_text:
        raise ValueError("Research contains no text")
    return docs


def documents(store, root, *, prefix, max_bytes=MAX_MEMORY):
    with _staged_objects(store) as put:
        return _documents(put, root, prefix, max_bytes)


def validate_handoff_size(sources):
    if sum(plain_path(path).stat().st_size for path in sources) > MAX_FILE:
        raise ValueError("Qualified source bundle exceeds 32 MiB")


def validate_handoff_inputs(package, sources, inventory):
    validate_handoff_size(sources)
    package_root = plain_path(package)
    validate_package_inventory(package_root, inventory)
    if "references/paper.md" not in inventory:
        raise ValueError("Qualified package needs references/paper.md for research citations")
    for _ in document_payloads(package_root, MAX_FILE):
        pass


def import_projects(store, source, layout="auto", name=None, project_id=None):
    root = plain_path(source)
    if not root.exists():
        raise ValueError("Project memory path does not exist")
    if layout not in {"auto", "single", "catalog"}:
        raise ValueError("layout must be auto, single or catalog")
    single = root.is_file() or layout == "single" or (layout == "auto" and name is not None)
    if project_id and not single:
        raise ValueError("project_id requires single-project import")
    paths = [root] if single else sorted(p for p in root.iterdir() if not p.name.startswith(".") and (p.is_dir() or p.suffix.lower() in {".md", ".markdown", ".txt"}))
    if not paths or len(paths) > 100:
        raise ValueError("Catalogue needs 1..100 project memories")
    prepared = []
    seen = set()
    existing = {p["id"]: p for p in store.list("project")}
    with _staged_objects(store) as put:
        for path in paths:
            if path.is_symlink():
                raise ValueError("Project memory symlink is not allowed")
            title = name or (path.stem if path.is_file() else path.name)
            pid = identifier(project_id) if project_id else slug(title)
            if pid in seen:
                raise ValueError("Duplicate project identifiers; rename catalogue entries")
            seen.add(pid)
            old = existing.get(pid)
            if old and not project_id and old["name"] != title:
                raise ValueError(f"Project id {pid!r} already belongs to {old['name']!r}; names that differ only in case or punctuation collide, pass an explicit project id")
            docs = _documents(put, path, "project:" + pid, MAX_MEMORY)
            snap = {"kind":"project", "id":pid,"name":title,"documents":docs}
            if old and (assets := store.json(old["snapshot"]).get("assets")):
                snap["assets"] = assets
            revision = put(dumps(snap).encode())
            prepared.append({"id":pid,"name":title,"snapshot":revision,"updated_at":now(),
                             "revision":(old["revision"] + (old["snapshot"] != revision)) if old else 1,
                             "documents":len(docs)})
    for row in prepared:
        store.save("project",row["id"],row)
    return prepared


_BLOCKED_NETS = (
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("192.88.99.0/24"),
    ipaddress.ip_network("2002::/16"),
)


def check_address(address,hostname):
    """Refuse non-public destinations; applied to every address actually used for a connection."""
    ip = ipaddress.ip_address(address.split("%")[0])
    hostname = hostname.lower()
    fake_ip = ip in ipaddress.ip_network("198.18.0.0/15") and hostname in {
        "arxiv.org", "www.nature.com", "idp.nature.com", "static-content.springer-cdn.com",
        "raw.githubusercontent.com", "github.com"}
    embedded = None
    if ip.version == 6:
        embedded = ip.ipv4_mapped or (ipaddress.IPv4Address(ip.packed[-4:]) if any(
            ip in ipaddress.ip_network(net) for net in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96")) else None)
    if ip.version == 6 and ip in ipaddress.ip_network("fec0::/10"):
        raise ValueError("Private research network destination is not allowed")
    if ip.is_multicast or ip.is_reserved or any(ip in net for net in _BLOCKED_NETS if net.version == ip.version):
        raise ValueError("Private research network destination is not allowed")
    if (embedded is not None and not embedded.is_global) or (not ip.is_global and not fake_ip):
        raise ValueError("Private research network destination is not allowed")


def public_url(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None,443):
        raise ValueError("Research acquisition requires public HTTPS without credentials")
    for item in socket.getaddrinfo(parsed.hostname,443,type=socket.SOCK_STREAM):
        check_address(item[4][0],parsed.hostname)
    return parsed


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Resolve once, validate every address, then connect to a validated address: no second lookup can rebind it."""
    def __init__(self, host, port=None, deadline=None, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self.deadline = deadline

    def connect(self):
        infos = socket.getaddrinfo(self.host,self.port or 443,type=socket.SOCK_STREAM)
        for info in infos:
            check_address(info[4][0],self.host)
        last = None
        for info in infos:  # every address was validated above; try them in resolver order like a normal client
            conn_timeout = self.timeout
            if self.deadline is not None:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Research download exceeded total time limit")
                conn_timeout = remaining if conn_timeout is None else min(conn_timeout, remaining)
            try:
                sock = socket.create_connection((info[4][0],self.port or 443),conn_timeout,self.source_address)
                break
            except OSError as exc:
                last = exc
        else:
            raise last or OSError("no address to connect to")
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class PinnedHTTPS(urllib.request.HTTPSHandler):
    def __init__(self, deadline=None, **kwargs):
        super().__init__(**kwargs)
        self.deadline = deadline

    def https_open(self,req):
        return self.do_open(
            lambda host, **kw: PinnedHTTPSConnection(host, deadline=self.deadline, **kw),
            req,
            context=self._context,
        )


class Redirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, deadline=None):
        super().__init__()
        self.deadline = deadline

    def http_error_302(self, req, fp, code, msg, headers):
        # urllib drains the body with an unbounded read. The next request uses a fresh connection.
        fp.close()
        return super().http_error_302(req, io.BytesIO(), code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if self.deadline is not None and self.deadline - time.monotonic() <= 0:
            raise TimeoutError("Research download exceeded total time limit")
        public_url(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def full_response_length(response):
    """Reject explicit partial responses and check every advertised length, including combined fields."""
    headers = getattr(response, "headers", None)
    if getattr(response, "status", None) in (204, 205, 206) or (headers and "Content-Range" in headers):
        raise ValueError("Empty or partial HTTP response")
    if not headers or "Content-Length" not in headers:
        return None
    fields = headers.get_all("Content-Length") if hasattr(headers, "get_all") else [headers["Content-Length"]]
    parts = [part.strip() for field in fields for part in field.split(",")]
    if not all(part.isascii() and part.isdecimal() for part in parts):
        raise ValueError("Invalid HTTP Content-Length")
    sizes = {int(part) for part in parts}
    if len(sizes) != 1 or "Transfer-Encoding" in headers:
        raise ValueError("Conflicting HTTP response lengths")
    return sizes.pop()


def read_http_limited(response, max_bytes, deadline):
    expected = full_response_length(response)
    content = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Research download exceeded total time limit")
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is not None:
            sock.settimeout(min(30, remaining))
        block = (response.read1 if hasattr(response, "read1") else response.read)(
            min(65536, max_bytes + 1 - len(content)))
        if not block:
            remaining_len = getattr(response, "length", None)
            if remaining_len is not None and remaining_len > 0:
                raise http.client.IncompleteRead(bytes(content), remaining_len)
            if expected is not None and expected != len(content):
                raise ValueError("Incomplete research download")
            return bytes(content)
        content.extend(block)
        if len(content) > max_bytes:
            raise ValueError("Research download exceeds 32 MiB")


class TextHTML(HTMLParser):
    blocks = frozenset({"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li",
              "tr", "td", "th", "pre", "blockquote", "section", "article", "header", "footer",
              "aside", "main", "nav", "table", "ul", "ol", "dl", "dt", "dd", "figure", "figcaption", "hr",
              "title", "head", "body", "address", "details", "summary", "form", "fieldset", "legend",
              "caption", "hgroup", "thead", "tbody", "tfoot", "dialog", "menu", "search"})

    def __init__(self):
        super().__init__(); self.skip=0; self.parts=[]

    def boundary(self, tag):
        if tag in self.blocks and self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self,tag,attrs):
        if tag in {"script","style"}: self.skip+=1
        self.boundary(tag)
    def handle_endtag(self,tag):
        if tag in {"script","style"}: self.skip=max(0,self.skip-1)
        self.boundary(tag)
    def handle_data(self,data):
        if not self.skip: self.parts.append(data)


def import_research(store,source,title=None,research_id=None,origin=None):
    with _staged_objects(store) as put:
        row = _prepare_research(store, put, source, title, research_id, origin)
    return store.save("research", row["id"], row)


def _prepare_research(store, put, source, title, research_id, origin):
    rid = identifier(research_id) if research_id else slug(title or Path(urllib.parse.urlsplit(str(source)).path).stem or "research")
    location = str(source)
    provenance = {}
    requested = None
    if isinstance(origin, str) and origin.lower().startswith(("https://", "http://")):
        parts = urllib.parse.urlsplit(origin)
        if not parts.hostname or parts.username is not None or parts.password is not None:
            raise ValueError("Research origin URL needs a host and must not contain credentials")
        origin = parts._replace(query="", fragment="").geturl()
    if location.startswith(("https://","http://")):
        deadline = time.monotonic() + 90
        public_url(location)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Research download exceeded total time limit")
        request = urllib.request.Request(location, headers={"User-Agent": f"Paper2Project/{__version__}"})
        with urllib.request.build_opener(
            urllib.request.ProxyHandler({}), Redirect(deadline=deadline), PinnedHTTPS(deadline=deadline)
        ).open(request, timeout=min(30, max(0.001, remaining))) as response:
            final_url = response.url
            public_url(final_url)
            raw = read_http_limited(response, MAX_FILE, deadline)
            content_type = response.headers.get_content_type()
            charset = response.headers.get_content_charset() or "utf-8"
        if len(raw) > MAX_FILE:
            raise ValueError("Research download exceeds 32 MiB")
        url_parts = urllib.parse.urlsplit(location)
        final_parts = urllib.parse.urlsplit(final_url)
        requested = url_parts._replace(query="", fragment="").geturl()
        resolved = final_parts._replace(query="", fragment="").geturl()
        if origin and origin != requested:
            provenance["requested_url"] = requested
        if resolved != requested:
            provenance["resolved_url"] = resolved
        origin = origin or requested
        requested_pdf = (
            any(
                parts.path.lower().endswith(".pdf")
                or (parts.hostname == "arxiv.org" and parts.path.startswith("/pdf/"))
                for parts in (url_parts, final_parts)
            )
            or content_type == "application/pdf"
        )
        if requested_pdf and not raw.startswith(b"%PDF-"):
            raise ValueError("PDF source returned non-PDF content; possible access or CAPTCHA page")
        filename = Path(final_parts.path).name or Path(url_parts.path).name
        if filename in {"", ".", ".."}:
            filename = "research"
    else:
        path=plain_path(location)
        if path.is_dir():
            docs = _documents(put, path, "research:" + rid, MAX_FILE, require_text=True)
            return _research_record(store,put,rid,title or path.name,docs,origin or "local-reviewed-package",{"coverage":"IMPORTED_PACKAGE_REVIEW_NOT_ATTESTED"},bool(research_id))
        with regular_file(path) as stream:
            raw = stream.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE: raise ValueError("Research file missing or exceeds 32 MiB")
        filename=path.name;content_type="";charset="utf-8"
        if path.suffix.casefold() == ".pdf" and not raw.startswith(b"%PDF-"):
            raise ValueError("PDF source contains non-PDF content")
    limits=[]
    html_bytes = raw.removeprefix(b"\xef\xbb\xbf")
    if raw.startswith(b"%PDF-"):
        text=extract_pdf(raw)
        coverage="TEXT_EXTRACTED_NOT_VISUALLY_REVIEWED"
        limits=["Formatting, figures, equations, tables and separate supplements require source review."]
    elif "html" in content_type or html_bytes.lstrip().lower().startswith((b"<!doctype html",b"<html")):
        try:
            html=html_bytes.decode("utf-8" if len(html_bytes) != len(raw) else charset, errors="replace")
        except LookupError:
            html=html_bytes.decode("utf-8", errors="replace")
        parser=TextHTML();parser.feed(html.removeprefix("\ufeff"));parser.close();text="".join(parser.parts)
        coverage="HTML_TEXT_ONLY";limits=["HTML text extraction may omit figures, tables and supplementary material."]
    else:
        text=raw.decode("utf-8-sig");coverage="PROVIDED_TEXT_COMPLETENESS_UNATTESTED"
    text_bytes = text.encode()
    if len(text_bytes) > MAX_FILE or "\0" in text or not text.strip():
        raise ValueError("Invalid or oversized research text")
    original = put(raw)
    doc={"id":"research:"+rid+":"+filename,"path":filename,"sha256":original,"text":put(text_bytes),"lines":len(text.splitlines()),"kind":"research"}
    return _research_record(store,put,rid,title or filename,[doc],origin or "local-file",
                            {"coverage":coverage,"limitations":limits, **provenance},bool(research_id),
                            automatic_url=requested if not title else None)



def validate_package_inventory(package_root, inventory):
    present = set()
    for count, path in enumerate(tree_entries(package_root), 1):
        if count > MAX_DISCOVERY:
            raise ValueError("Qualified package exceeds inventory limit")
        if path.is_symlink():
            raise ValueError("Qualified package contains a symlink")
        if path.is_file():
            present.add(path.relative_to(package_root).as_posix())
        elif not path.is_dir():
            raise ValueError("Qualified package contains a special file")
    if present != set(inventory):
        raise ValueError("Qualified package inventory does not match its files")
    for name, expected in inventory.items():
        if not isinstance(name, str):
            raise ValueError("Qualified package contains an unsafe path")
        relative = Path(name)
        if (relative.is_absolute() or not relative.parts
                or any(part in {"", ".", ".."} for part in relative.parts)):
            raise ValueError("Qualified package contains an unsafe path")
        hasher = hashlib.sha256()
        with regular_file(package_root / relative) as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                hasher.update(block)
        if hasher.hexdigest() != expected:
            raise ValueError("Qualified package file changed after verification: " + name)

def import_reviewed_package(store, package, research_id, title, origin, qualification, inventory, sources):
    """Accept artifacts from the local Paper2Agent verifier, checking their pinned bytes."""
    try:
        captured, records = qualification["captured"], qualification["records"]
        report = loads(captured["verification.json"])
        review = loads(captured["independent-review.json"])
        manifest = loads(captured["source-manifest"])
        build = loads(captured["build.json"])
        fingerprint = digest(json.dumps(records, sort_keys=True).encode())
        valid = (
            all(digest(captured[name]) == records[name] for name in ("verification.json", "source-manifest", "build.json"))
            and review["decision"] == "PASS" and isinstance(review["reviewer"], str) and review["reviewer"].strip()
            and qualification["fingerprint"] == review["fingerprint"] == fingerprint
            and report["status"] == qualification["verification_status"]
            and report["status"] in {"reviewed", "reviewed_with_limitations"}
            and report["mechanical_ok"] is True and report["all_sources_agent_reviewed"] is True
            and manifest["full_text_status"] == "COMPLETE"
            and build["files"] == inventory
            and [(role, key) for _, role, key in sources] == [(e["role"], e["sha256"]) for e in manifest["sources"]]
            and sum(role == "main" for _, role, _ in sources) == 1
            and all(role in {"main", "supplement"} for _, role, _ in sources)
            and isinstance(qualification["limitations"], list)
            and all(isinstance(limit, str) for limit in qualification["limitations"])
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("Invalid qualified Paper2Agent receipt or source inventory")
    limitations = report.get("limitations") or (["Paper2Agent review recorded limitations; consult the source review."]
                                                 if report["status"] == "reviewed_with_limitations" else [])
    if limitations != qualification["limitations"]:
        raise ValueError("Qualified Paper2Agent limitations disagree with the verification record")
    primary = next(e for e in manifest["sources"] if e["role"] == "main")
    origin = primary.get("resolved_url") or primary.get("url") or origin or "local-reviewed-package"
    rid = identifier(research_id)
    package_root = plain_path(package)
    validate_handoff_inputs(package_root, [path for path, _, _ in sources], inventory)
    with _staged_objects(store) as put:
        docs = _documents(put, package_root, "research:" + rid, MAX_FILE, require_text=True)
        for doc in docs:
            doc["evidence_role"] = ("source_reference" if doc["path"] in
                                    {"references/paper.md", "references/supplement.md", "references/index.md"}
                                    else "package_scaffolding")
        expected_docs = {name: key for name, key in inventory.items()
                         if not any(part.startswith(".") for part in Path(name).parts)
                         and Path(name).suffix.lower() in {".md", ".markdown", ".txt"}}
        if expected_docs != {doc["path"]: doc["sha256"] for doc in docs}:
            raise ValueError("Paper2Agent package text changed after qualification")
        raw_sources = []
        total = 0
        for path, role, expected in sources:
            source = plain_path(path)
            with regular_file(source) as stream:
                payload = stream.read(MAX_FILE - total + 1)
            total += len(payload)
            if total > MAX_FILE:
                raise ValueError("Qualified source bundle exceeds 32 MiB")
            actual = put(payload)
            if actual != expected:
                raise ValueError("Paper2Agent source changed after qualification")
            raw_sources.append({"role": role, "sha256": actual})
        metadata = {"coverage": "PAPER2AGENT_REVIEW_RECORDED", "limitations": qualification["limitations"],
                    "qualification": {"fingerprint": qualification["fingerprint"],
                                      "verification_status": qualification["verification_status"],
                                      "review_digest": put(captured["independent-review.json"]),
                                      "manifest_digest": put(captured["source-manifest"]),
                                      "source_artifacts": raw_sources}}
        row = _research_record(store, put, rid, title, docs, origin, metadata, explicit=True)
    return store.save("research", rid, row)


def research_metadata(store, research):
    snapshot = store.json(research["snapshot"])
    origin = snapshot.get("origin")
    if isinstance(origin, str):
        try:
            parsed = urllib.parse.urlsplit(origin)
        except ValueError:
            parsed = urllib.parse.urlsplit("")
        if parsed.scheme in {"http", "https"} and parsed.hostname and not (parsed.username or parsed.password):
            origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        elif origin not in {"local-file", "local-reviewed-package"}:
            origin = "local-file"
    coverage = snapshot.get("coverage", "UNATTESTED")
    qualification = snapshot.get("qualification")
    limits = snapshot.get("limitations", [])
    if coverage == "PAPER2AGENT_REVIEW_RECORDED" and not all(
            (qualification or {}).get(field) for field in ("review_digest", "manifest_digest")):
        coverage = "PAPER2AGENT_LEGACY_REVIEW_UNVERIFIED"
        limits = [*limits, "This handoff predates verified receipt binding; import it again to establish current coverage."]
    evidence = None
    if qualification:
        objects = [(source["role"], source["sha256"]) for source in qualification.get("source_artifacts", [])]
        objects.extend((role, qualification.get(field)) for role, field in
                       (("review", "review_digest"), ("manifest", "manifest_digest")))
        unavailable = []
        for role, key in objects:
            try:
                store.blob(key)
            except (ValueError, OSError):
                unavailable.append({"role": role, "sha256": key})
        evidence = {"status": "UNAVAILABLE" if unavailable else "AVAILABLE", "unavailable": unavailable}
    provenance = {key: snapshot[key] for key in ("requested_url", "resolved_url") if key in snapshot}
    return {**research, **provenance, "origin": origin, "coverage": coverage,
            "limitations": limits, "qualification": qualification, "evidence": evidence}


def _research_record(store,put,rid,title,docs,origin,metadata,explicit=False,*,automatic_url=None):
    old=next((r for r in store.list("research") if r["id"]==rid),None)
    if old and old["name"]!=title and not explicit:
        previous = store.json(old["snapshot"]) if automatic_url else {}
        prior_url = previous.get("requested_url", previous.get("origin"))
        if isinstance(prior_url, str):  # Older snapshots included query parameters and fragments.
            prior_url = prior_url.partition("#")[0].partition("?")[0]
        if (not automatic_url or prior_url != automatic_url
                or len(previous["documents"]) != 1 or previous["documents"][0]["path"] != old["name"]):
            raise ValueError(f"Research id {rid!r} already belongs to {old['name']!r}; names that differ only in case or punctuation collide, pass an explicit research id")
    snap={"kind":"research","id":rid,"name":title,"documents":docs,"origin":origin,**metadata}
    revision=put(dumps(snap).encode())
    return {"id":rid,"name":title,"snapshot":revision,"updated_at":now(),"documents":len(docs)}

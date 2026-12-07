#!/usr/bin/env python3
"""Local helper for the option graph's agent (plans/graph_agent.md).

    export TRES_UNO_SRC=/path/to/Uno          # a full clone of UNO (default: ../Uno next to this checkout)
    export TRES_LLM_KEY=…                     # your ID for the model API: kept here, never sent to the page
    python -m tres.ui.serve [--port 8765] [--open]

The model API's base URL (OpenAI-compatible) comes from TRES_LLM_BASE_URL or the local, untracked
tres/ui/settings.local.json (see tres/ui/settings.py).

It serves the option graph page (``docs/``) on 127.0.0.1 and gives the page's agent:

* ``/api/health``: what is available (UNO clone and commit, model API configured / reachable);
* ``/api/uno/ls``, ``/api/uno/read``, ``/api/uno/grep``: read-only UNO source **at the commit the
  catalogue was built from** (``--commit`` overrides), whatever branch the clone has checked
  out, through git plumbing (``ls-tree``, ``show``, ``grep``) run without a shell;
* ``/api/tres/ls``, ``/api/tres/read``, ``/api/tres/grep``: TRES's own code the same way, at the
  commit checked out when the server started: committed files only, so nothing git ignores (the
  local settings, plans, CLAUDE.md) can be read;
* ``/api/llm/config``: which model API is in use (the address, never the key), the saved addresses,
  and (POST) setting the address and the key from the page;
* ``/api/web/search``, ``/api/web/read``: the web, through a search service (tres/ui/web.py;
  ``--no-web`` turns it off);
* ``/api/llm/models``, ``/api/llm/chat``: the model API, with the key added here (chat models only
  in the list: embedding models are left out).

Every ``/api`` call needs the session token printed in the start-up URL (the page keeps it in
``sessionStorage`` and drops it from the address bar), a ``Host`` of ``127.0.0.1:PORT`` or
``localhost:PORT``, and no foreign ``Origin``: other web pages open in the same browser cannot
use the helper. It writes only the git-ignored ``tres/ui/settings.local.json``, when you pick a
model API address in the page. A key typed into the page stays in this process's memory, until it
stops, and is never written anywhere; a new address drops the key. Standard library only.
"""
from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tres.core.search_space import CATALOG_PATH, load_catalog
from tres.core.utils import REPO_ROOT
from tres.ui import settings
from tres.ui.build_frontend import AGENTS_DIR, JS_DIR, LOGOS_DIR, OUT as PAGE, TEMPLATE, uno_commit
from tres.ui.web import Web, WebError

DOCS = REPO_ROOT / "docs"
READ_MAX_LINES = 400
GREP_MAX_MATCHES = 200
LS_MAX_ENTRIES = 500
GIT_TIMEOUT = 10
BODY_MAX = 2 * 1024 * 1024
IMPORT_MAX = 32 * 1024 * 1024          # a work bundle sent from another machine (base64)
LLM_TIMEOUT = 300
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".json": "application/json", ".svg": "image/svg+xml",
         ".png": "image/png", ".md": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8"}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- #
# UNO source, read-only, at one commit
# --------------------------------------------------------------------------- #
def clean_path(p: str | None, required: bool = False) -> str:
    """A repository-relative path, or ApiError 400. No .., no absolute paths, no options."""
    p = (p or "").strip()
    if p in ("", ".", "./"):
        if required:
            raise ApiError(400, "path is required")
        return ""
    if (len(p) > 300 or "\0" in p or "\\" in p or p.startswith(("/", "-", ":", "~"))
            or re.match(r"^[A-Za-z]:", p) or ".." in p.split("/")):
        raise ApiError(400, f"bad path {p!r}: give a path inside the UNO repository, e.g. uno/Uno.cpp")
    return p[2:] if p.startswith("./") else p


class UnoRepo:
    """git plumbing on a clone, always at one commit."""

    def __init__(self, path: str | os.PathLike | None, commit: str | None):
        self.path = Path(path).expanduser() if path else None
        self.requested = commit
        self.sha: str | None = None
        self.error: str | None = None
        if not self.path:
            self.error = ("no UNO clone found: put one at ../Uno next to this checkout, or start the helper "
                          "with --uno PATH or TRES_UNO_SRC")
        elif not self.path.is_dir():
            self.error = f"UNO clone not found at {self.path}"
        elif not commit:
            self.error = "no UNO commit: the catalogue names none; pass --commit"
        else:
            p = self._git("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", check=False)
            if p.returncode != 0:
                self.error = f"the UNO clone at {self.path} has no commit {commit}: fetch it (git fetch) or pass --uno"
            else:
                self.sha = p.stdout.strip()

    @property
    def ok(self) -> bool:
        return self.sha is not None

    def _git(self, *args: str, check: bool = True, timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
        try:
            p = subprocess.run(["git", "-C", str(self.path), "--no-pager", *args], capture_output=True,
                               text=True, errors="replace", timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise ApiError(504, f"git {args[0]} took longer than {timeout} s")
        except OSError as e:
            raise ApiError(500, f"cannot run git: {e}")
        if check and p.returncode != 0:
            raise ApiError(500, f"git {args[0]} failed: {p.stderr.strip()[:300]}")
        return p

    def _need(self) -> str:
        if not self.ok:
            raise ApiError(503, self.error or "UNO source not available")
        return self.sha

    def info(self) -> dict:
        out = {"configured": self.path is not None, "ok": self.ok, "commit": self.sha[:8] if self.sha else None}
        if self.requested and not self.ok:
            out["requested"] = self.requested
        if self.error:
            out["error"] = self.error
        return out

    def ls(self, path: str | None) -> dict:
        sha, p = self._need(), clean_path(path)
        target = self._git("cat-file", "-t", f"{sha}:{p}", check=False).stdout.strip() if p else "tree"
        if not target:
            raise ApiError(404, f"{p} does not exist at {sha[:8]}")
        args = ["ls-tree", sha, "--"] + ([p + "/" if target == "tree" else p] if p else [])
        entries = []
        for line in self._git(*args).stdout.splitlines():
            meta, _, name = line.partition("\t")
            kind = meta.split()[1] if len(meta.split()) > 1 else "?"
            entries.append({"name": name, "type": {"tree": "dir", "blob": "file"}.get(kind, kind)})
        out = {"path": p or ".", "commit": sha[:8], "entries": entries[:LS_MAX_ENTRIES]}
        if len(entries) > LS_MAX_ENTRIES:
            out["truncated"] = len(entries)
        return out

    def read(self, path: str | None, start=None, end=None) -> dict:
        sha, p = self._need(), clean_path(path, required=True)
        kind = self._git("cat-file", "-t", f"{sha}:{p}", check=False).stdout.strip()
        if not kind:
            raise ApiError(404, f"{p} does not exist at {sha[:8]}")
        if kind != "blob":
            raise ApiError(400, f"{p} is a directory: list it with uno_ls")
        raw = self._git("show", f"{sha}:{p}").stdout
        if "\0" in raw:
            raise ApiError(400, f"{p} is a binary file")
        lines = raw.splitlines()
        try:
            a = int(start) if start not in (None, "") else 1
            b = int(end) if end not in (None, "") else a + READ_MAX_LINES - 1
        except ValueError:
            raise ApiError(400, "from and to must be line numbers")
        a = max(1, a)
        b = min(len(lines), b)
        out = {"path": p, "commit": sha[:8], "total_lines": len(lines)}
        if b - a + 1 > READ_MAX_LINES:
            b = a + READ_MAX_LINES - 1
            out["truncated"] = f"at most {READ_MAX_LINES} lines per read"
        out.update({"from": a, "to": b, "text": "\n".join(f"{i}: {lines[i - 1]}" for i in range(a, b + 1))})
        if a > len(lines):
            out["text"] = ""
            out["note"] = f"the file has {len(lines)} lines"
        return out

    def grep(self, pattern: str | None, path: str | None) -> dict:
        sha, p = self._need(), clean_path(path)
        if not pattern or len(pattern) > 200:
            raise ApiError(400, "pattern must be 1–200 characters (extended regular expression)")
        proc = self._git("grep", "-n", "-I", "-E", "--no-color", "-e", pattern, sha, "--", *([p] if p else []),
                         check=False)
        if proc.returncode not in (0, 1):
            raise ApiError(400, f"grep failed: {proc.stderr.strip()[:300]}")
        matches = []
        prefix = sha + ":"
        lines = proc.stdout.splitlines()
        for line in lines[:GREP_MAX_MATCHES]:
            line = line[len(prefix):] if line.startswith(prefix) else line
            file, _, rest = line.partition(":")
            num, _, text = rest.partition(":")
            matches.append({"path": file, "line": int(num) if num.isdigit() else num, "text": text[:300]})
        out = {"pattern": pattern, "path": p or ".", "commit": sha[:8], "matches": matches}
        if len(lines) > GREP_MAX_MATCHES:
            out["truncated"] = f"{len(lines)} matches; showing the first {GREP_MAX_MATCHES}: narrow the path or pattern"
        return out


class TresRepo(UnoRepo):
    """TRES's own code, read-only: the committed files at the commit checked out when the server
    started. Files git ignores (local settings, plans, CLAUDE.md) are in no commit, so they can
    never be read."""

    def __init__(self, path: str | os.PathLike = REPO_ROOT):
        super().__init__(path, "HEAD")
        if not self.ok:
            self.error = f"TRES's code is not readable: {path} is not a git checkout with a commit"


# --------------------------------------------------------------------------- #
# The lab model API (OpenAI format), with the key added here
# --------------------------------------------------------------------------- #
class ModelApi:
    def __init__(self, base: str | None, key: str | None):
        self.base = (base or "").rstrip("/")
        self.key = key or ""

    @property
    def configured(self) -> bool:
        return bool(self.base and self.key)

    def scrub(self, text: str) -> str:
        return text.replace(self.key, "<key>") if self.key else text

    def open(self, method: str, path: str, body: bytes | None = None, timeout: float = LLM_TIMEOUT):
        """-> (status, response or None, error text). The caller reads and closes the response."""
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json, text/event-stream"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
            return resp.status, resp, ""
        except urllib.error.HTTPError as e:
            return e.code, None, self.scrub(e.read().decode("utf-8", "replace")[:2000])
        except (urllib.error.URLError, OSError) as e:
            return 502, None, self.scrub(f"cannot reach the model API: {getattr(e, 'reason', e)}")

    def models(self, timeout: float = 15) -> dict:
        status, resp, err = self.open("GET", "/models", timeout=timeout)
        if resp is None:
            raise ApiError(status if status >= 400 else 502, err or "model list failed")
        with resp:
            try:
                obj = json.loads(resp.read().decode("utf-8", "replace"))
            except ValueError:
                raise ApiError(502, "the model API sent a model list that is not JSON")
        items = (obj.get("data") or obj.get("models") or []) if isinstance(obj, dict) else obj
        if not isinstance(items, list):
            raise ApiError(502, "the model API sent a model list in an unknown shape")
        ids = sorted({m.get("id") if isinstance(m, dict) else m for m in items if m} - {None})
        return {"models": [i for i in ids if settings.is_chat_model(i)]}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    token: str
    port: int
    uno: UnoRepo
    llm: ModelApi
    quiet: bool = False
    llm_disabled: bool = False                     # --no-llm: no model API, no setup in the page
    key_from_env: bool = False
    tres: UnoRepo | None = None                    # TRES's own code (default: this checkout at HEAD)
    hosts: set = field(default_factory=set)
    public_port: int | None = None                 # the port the browser uses (an ssh forward)
    pool: str | None = None                        # the pool Mission Control shows first
    pool_roots: list | None = None                 # folders of pools (default: this checkout's pools/)
    new_pools_dir: str | None = None               # where new pools go (None: nowhere)
    pbs: dict | None = None                        # this machine's PBS settings (jobs; no runners here)
    hub: object | None = None                      # tres.ui.hub.Hub: the other machines (None: this one only)
    web: Web = field(default_factory=Web)          # the web, for the agent (off with --no-web)

    def __post_init__(self):
        port = self.public_port or self.port
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.tres is None:
            self.tres = TresRepo()
        from tres.ui.pool_api import PoolIndex
        self.pools = PoolIndex(self.pool, self.pool_roots, self.new_pools_dir, self.pbs)  # found again on every request

    @property
    def origins(self) -> set:
        return {f"http://{h}" for h in self.hosts}


def page_is_stale() -> bool:
    """True if the generated page is older than its template, JS files, pictures or the catalogue."""
    if not PAGE.exists():
        return True
    sources = [TEMPLATE, CATALOG_PATH, *JS_DIR.rglob("*.js"), *LOGOS_DIR.glob("*.svg"),
               *(f for f in AGENTS_DIR.rglob("*") if f.suffix in (".js", ".md") and "tests" not in f.parts)]
    return PAGE.stat().st_mtime < max(p.stat().st_mtime for p in sources if p.exists())


class Handler(BaseHTTPRequestHandler):
    server_version = "tres-serve"
    sys_version = ""

    @property
    def cfg(self) -> Config:
        return self.server.cfg

    # --- logging: method, path without the query (the token), status; never headers ----------
    def log_request(self, code="-", size="-"):
        if not self.cfg.quiet:
            sys.stderr.write(f"{self.command} {urllib.parse.urlsplit(self.path).path} {code}\n")

    def log_message(self, format, *args):
        if not self.cfg.quiet:
            sys.stderr.write(self.cfg.llm.scrub(format % args) + "\n")

    # --- responses ------------------------------------------------------------------------------
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj).encode(), "application/json")

    # --- dispatch -------------------------------------------------------------------------------
    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self) -> None:
        self.server.last_request = time.monotonic()            # for --idle-exit
        if self.headers.get("Host", "") not in self.cfg.hosts:
            return self._json(403, {"error": "this helper answers only to 127.0.0.1 / localhost"})
        u = urllib.parse.urlsplit(self.path)
        if not u.path.startswith("/api/"):
            if self.command != "GET":
                return self._json(405, {"error": "method not allowed"})
            return self._static(u.path)
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.cfg.origins:
            return self._json(403, {"error": "requests from other web pages are refused"})
        token = self.headers.get("X-TRES-Token", "")
        if not hmac.compare_digest(token.encode(), self.cfg.token.encode()):
            return self._json(401, {"error": "missing or wrong session token: open the URL the helper printed"})
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            self._api(self.command, u.path, q)
        except ApiError as e:
            self._json(e.status, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _api(self, method: str, path: str, q: dict) -> None:
        uno, llm = self.cfg.uno, self.cfg.llm
        m = re.fullmatch(r"/api/m/([A-Za-z0-9_.-]+)(/.*)", path)
        if m:                         # a machine's API: this helper is "local"; a hub passes the others on
            if m.group(1) != "local":
                return self._to_machine(m.group(1), method, m.group(2), q)
            path = "/api" + m.group(2)
        if method == "GET" and path == "/api/health":
            out = {"ok": True, "uno": uno.info(), "tres": self.cfg.tres.info(), "page_stale": page_is_stale(),
                   "pool": self.cfg.pools.default_root, "web": self.cfg.web.info(),
                   "llm": {"configured": llm.configured, "has_base": bool(llm.base), "has_key": bool(llm.key),
                           "disabled": self.cfg.llm_disabled}}
            if llm.configured and q.get("check_llm"):
                try:
                    out["llm"]["models"] = len(llm.models(timeout=5)["models"])
                    out["llm"]["reachable"] = True
                except ApiError as e:
                    out["llm"].update(reachable=False, error=str(e)[:300])
            return self._json(200, out)
        m = re.fullmatch(r"/api/(uno|tres)/(ls|read|grep)", path)
        if method == "GET" and m:
            repo = uno if m.group(1) == "uno" else self.cfg.tres
            if m.group(2) == "ls":
                return self._json(200, repo.ls(q.get("path")))
            if m.group(2) == "read":
                return self._json(200, repo.read(q.get("path"), q.get("from"), q.get("to")))
            return self._json(200, repo.grep(q.get("pattern"), q.get("path")))
        if path == "/api/llm/config":
            if method == "POST":
                self._set_llm(self._body_json(64 * 1024))
            elif method != "GET":
                raise ApiError(405, "GET or POST")
            return self._json(200, self._llm_config())
        if method == "GET" and path == "/api/pools":
            out = self.cfg.pools.list()
            if self.cfg.hub is not None and self.cfg.hub.names():
                more, machines = self.cfg.hub.pools()
                out["pools"] = out["pools"] + more
                out["machines"] = out["machines"] + machines
            return self._json(200, out)
        if method == "POST" and path in ("/api/pools", "/api/pools/trash", "/api/pools/restore"):
            from tres.ui.pool_api import ApiFail
            do = {"/api/pools": self.cfg.pools.create, "/api/pools/trash": self.cfg.pools.trash,
                  "/api/pools/restore": self.cfg.pools.restore}[path]
            try:
                return self._json(200, do(self._body_json(16 * 1024)))
            except ApiFail as e:
                raise ApiError(e.status, str(e))
        if method == "POST" and path == "/api/hub/push-problems":
            return self._json(200, self._push_problems(self._body_json(256 * 1024)))
        if method == "POST" and path == "/api/hub/send-pool":
            return self._json(200, self._send_pool(self._body_json(16 * 1024)))
        if path.startswith("/api/library/") and method == "GET":
            return self._json(200, self._library(path[len("/api/library/"):], q))
        if path in ("/api/selections", "/api/selections/delete"):
            return self._json(200, self._selections(method, path, q))
        if path.startswith("/api/pool/"):
            limit = IMPORT_MAX if path == "/api/pool/import-work" else 256 * 1024     # a work bundle can be larger
            body = self._body_json(limit) if method == "POST" else None
            status, out = self.cfg.pools.handle(method, path[len("/api/pool/"):], q, body)
            return self._json(status, out)
        if method == "POST" and path in ("/api/web/search", "/api/web/read"):
            do, body = self.cfg.web.search if path.endswith("search") else self.cfg.web.read, self._body_json(16 * 1024)
            if not isinstance(body, dict):
                raise ApiError(400, "the request body is not a JSON object")
            try:
                return self._json(200, do(body))
            except WebError as e:
                raise ApiError(e.status, str(e))
        if path.startswith("/api/llm/"):
            if self.cfg.llm_disabled:
                raise ApiError(503, "the model API is off (the helper was started with --no-llm)")
            if not llm.configured:
                raise ApiError(503, "the model API is not configured: set it up in the page's chat "
                                    "(or start the helper with TRES_LLM_BASE_URL and TRES_LLM_KEY)")
            if method == "GET" and path == "/api/llm/models":
                return self._json(200, llm.models())
            if method == "POST" and path == "/api/llm/chat":
                return self._chat()
        raise ApiError(404, f"no endpoint {method} {path}")

    # --- the hub: another machine's helper ---------------------------------------------------------
    def _to_machine(self, machine: str, method: str, rest: str, q: dict) -> None:
        from tres.ui.hub import Unreachable
        if self.cfg.hub is None:
            raise ApiError(404, f"no machine {machine!r} here (this helper is 'local')")
        body = json.dumps(self._body_json(256 * 1024)).encode() if method == "POST" else None
        query = urllib.parse.urlencode(q)
        try:
            status, data = self.cfg.hub.forward(machine, method, rest + (f"?{query}" if query else ""), body)
        except Unreachable as e:
            status = 404 if str(e).startswith("no machine") else 502
            raise ApiError(status, str(e))
        except PermissionError as e:
            raise ApiError(403, str(e))
        return self._send(status, data, "application/json")

    def _push_problems(self, body: dict) -> dict:
        """Send problem files a far machine's dry run said it is missing (Build), through the user's
        ssh connection (tres.core.push, rsync)."""
        from tres.ui.send import SendError, push_problem_files
        machine, paths = body.get("machine"), body.get("paths")
        try:
            n = push_problem_files(self.cfg.hub, machine, paths)
        except SendError as e:
            raise ApiError(e.status, str(e))
        return {"machine": machine, "sent": n, "files": len(paths)}

    def _send_pool(self, body: dict) -> dict:
        """A pool's work to another of the hub's machines (tres/ui/send.py), in either direction."""
        from tres.ui.pool_api import ApiFail, via_of
        from tres.ui.send import SendError, send_pool
        try:
            return send_pool(self.cfg.pools, self.cfg.hub, body, via=via_of(body))
        except (SendError, ApiFail) as e:
            raise ApiError(e.status, str(e))

    # --- Build: the problem library, the configuration space, saved selections -----------------
    def _library(self, what: str, q: dict) -> dict:
        from tres.ui import library
        try:
            if what == "sets":
                return {"sets": library.problem_sets()}
            if what == "problems":
                return {"set": q.get("set"), "problems": library.problems(q.get("set", ""))}
            if what == "space":
                return {**library.space(), "defaults": library.defaults()}
        except library.LibraryError as e:
            raise ApiError(400, str(e))
        raise ApiError(404, f"no endpoint /api/library/{what}")

    def _selections(self, method: str, path: str, q: dict) -> dict:
        """Saved Build selections: one JSON file each in settings.selections_dir() (mode 600)."""
        d = settings.selections_dir()
        name_ok = lambda n: isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", n)
        if method == "GET" and path == "/api/selections":
            if q.get("name"):
                f = d / f"{q['name']}.json"
                if not name_ok(q["name"]) or not f.is_file():
                    raise ApiError(404, "no such selection")
                return json.loads(f.read_text())
            out = []
            for f in sorted(d.glob("*.json")) if d.is_dir() else []:
                try:
                    out.append({"name": f.stem, "saved": json.loads(f.read_text()).get("saved")})
                except (OSError, ValueError):
                    continue
            return {"selections": out}
        if method != "POST":
            raise ApiError(405, "GET or POST")
        body = self._body_json(256 * 1024)
        name = body.get("name")
        if not name_ok(name):
            raise ApiError(400, "a selection's name: letters, digits, . _ - (up to 64)")
        f = d / f"{name}.json"
        if path == "/api/selections/delete":
            f.unlink(missing_ok=True)
            return {"deleted": name}
        spec = body.get("spec")
        if not isinstance(spec, dict):
            raise ApiError(400, "give the selection's spec (problems, configs, settings)")
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = d / f".{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps({"name": name, "saved": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                 "spec": spec}, indent=1) + "\n")
        os.replace(tmp, f)
        return {"saved": name}

    def _body_json(self, limit: int = BODY_MAX):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > limit:
            raise ApiError(413 if n > limit else 400, f"the request body must be 1 byte to {limit // 1024} KB")
        try:
            return json.loads(self.rfile.read(n))
        except ValueError:
            raise ApiError(400, "the request body is not JSON")

    def _llm_config(self) -> dict:
        """The model API in use (address, never the key) and the saved addresses."""
        llm = self.cfg.llm
        saved = settings.saved_base_urls()
        if llm.base and llm.base not in saved:
            saved.insert(0, llm.base)
        return {"disabled": self.cfg.llm_disabled, "base": llm.base or None, "saved": saved,
                "has_key": bool(llm.key), "key_from_env": bool(llm.key) and self.cfg.key_from_env,
                "configured": llm.configured}

    def _set_llm(self, body) -> None:
        """Set the address (checked, completed with /v1, saved locally) and/or the key (memory only).
        A new address drops the key, so a key is only ever sent where it was entered for."""
        if self.cfg.llm_disabled:
            raise ApiError(403, "the model API is off (the helper was started with --no-llm)")
        if not isinstance(body, dict) or not set(body) <= {"base_url", "key"} or not body:
            raise ApiError(400, "send base_url and/or key")
        llm = self.cfg.llm
        if "base_url" in body:
            try:
                url = settings.check_base_url(str(body["base_url"]))
            except ValueError as e:
                raise ApiError(400, str(e))
            base = settings.resolve_base(url)
            status = settings.reachable(base)
            if status not in (200, 401, 403):
                raise ApiError(400, f"no model list at {base}/models ("
                                    + (f"HTTP {status}" if status else "no answer: are you on the right network or VPN?")
                                    + "). Check the address; it is the part before /chat/completions.")
            if base != llm.base:
                llm.base, llm.key, self.cfg.key_from_env = base, "", False
            try:
                settings.save_base_url(base)
            except OSError as e:
                raise ApiError(500, f"could not save the address to {settings.LOCAL_FILE.name}: {e}")
        if "key" in body:
            key = body["key"]
            if not isinstance(key, str) or not key.strip() or len(key) > 4096 or any(ch in key for ch in "\r\n\0"):
                raise ApiError(400, "the key must be one line of text")
            if not llm.base:
                raise ApiError(400, "choose the API's address first")
            llm.key, self.cfg.key_from_env = key.strip(), False

    def _chat(self) -> None:
        """Forward one chat request to {base}/chat/completions and stream the reply back."""
        body = self._body_json()
        if not isinstance(body, dict) or not body.get("model") or not isinstance(body.get("messages"), list):
            raise ApiError(400, "the request needs model and messages")
        status, resp, err = self.cfg.llm.open("POST", "/chat/completions", json.dumps(body).encode())
        if resp is None:
            try:
                obj = json.loads(err)
            except ValueError:
                obj = {"error": err}
            if not isinstance(obj, dict):
                obj = {"error": obj}
            obj.setdefault("upstream_status", status)
            return self._json(status if 400 <= status < 600 else 502, obj)
        with resp:
            self.send_response(200)
            self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.close_connection = True               # the body ends when the stream ends
            while True:
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()

    def _static(self, path: str) -> None:
        if path in ("/", "/index.html"):
            f = PAGE
        else:
            f = (DOCS / urllib.parse.unquote(path).lstrip("/")).resolve()
            if DOCS.resolve() not in f.parents:
                return self._json(404, {"error": "not found"})
        if not f.is_file():
            return self._json(404, {"error": "not found"})
        ctype = TYPES.get(f.suffix.lower(), "application/octet-stream")
        extra = {"Content-Security-Policy": CSP} if f.suffix.lower() == ".html" else None
        self._send(200, f.read_bytes(), ctype, extra)


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The helper on a Unix socket: on a login node shared by many users, a socket file in a
    directory only its owner can open admits only them (plans: Mission Control, decision Q13)."""
    daemon_threads = True


def default_socket() -> Path:
    """/tmp/tres-<uid>/mc.sock: node-local, not the shared home (sockets on GPFS are unreliable).
    TRES_SOCKET_DIR moves it (the checks)."""
    return Path(os.environ.get("TRES_SOCKET_DIR") or f"/tmp/tres-{os.getuid()}") / "mc.sock"


def _socket_in_use(path: Path) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def make_server(cfg: Config, handler=Handler, socket_path=None):
    if socket_path:
        path = Path(socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        if path.exists():
            if _socket_in_use(path):
                raise OSError(f"another helper already listens on {path}")
            path.unlink()
        httpd = UnixHTTPServer(str(path), handler)
        os.chmod(path, 0o600)
    else:
        httpd = ThreadingHTTPServer(("127.0.0.1", cfg.port), handler)
        httpd.daemon_threads = True
    httpd.cfg = cfg
    return httpd


# --------------------------------------------------------------------------- #
# Running in the background: --ensure / --restart / --stop / --status
# --------------------------------------------------------------------------- #
def node_tag() -> str:
    """This machine, as of this boot: <short host name>-<8 hex of the kernel's boot id>. Every
    Improv login node calls itself improv.lcrc.anl.gov, so the host name alone would make the
    login nodes share one set of files in the shared home (found on Improv, 2026-12-05); the boot
    id also keeps a pid file from before a reboot from naming some other process."""
    host = socket.gethostname().split(".")[0]
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")[:8]
    except OSError:
        boot = ""
    return f"{host}-{boot}" if boot else host


def state_files() -> dict:
    """~/.tres/mc.<node tag>.{pid,log,token}: ordinary files, so they may live in the shared home."""
    d = Path.home() / ".tres"
    tag = node_tag()
    return {"dir": d, "pid": d / f"mc.{tag}.pid", "log": d / f"mc.{tag}.log",
            "token": d / f"mc.{tag}.token"}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _is_helper(pid: int) -> bool:
    """The process is a background helper (where /proc exists to tell), never some other one."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return False
    except OSError:
        return _alive(pid)                    # no /proc: trust the pid file
    return b"tres.ui.serve" in argv and b"--background-child" in argv


def _running_pid() -> int | None:
    f = state_files()["pid"]
    try:
        pid = int(f.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return pid if _alive(pid) and _is_helper(pid) else None


def _health(sock: Path, token: str, public_port: int) -> dict | None:
    """The helper's /api/health over its socket, or None if it does not answer."""
    class Conn(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect(str(sock))
    try:
        c = Conn("localhost", timeout=5)
        c.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{public_port}",
                                                 "X-TRES-Token": token})
        r = c.getresponse()
        body = r.read()
        return json.loads(body) if r.status == 200 else None
    except (OSError, ValueError):
        return None


def stop_background(wait: float = 10.0) -> bool:
    pid = _running_pid()
    if pid is None:
        return False
    os.kill(pid, signal.SIGTERM)
    t0 = time.time()
    while _alive(pid) and time.time() - t0 < wait:
        time.sleep(0.1)
    state_files()["pid"].unlink(missing_ok=True)
    state_files()["token"].unlink(missing_ok=True)      # the link dies with the helper
    return True


def _ensured(state: str, pid: int, sock: Path, token: str, public_port: int, health: dict,
             as_json: bool) -> None:
    if as_json:      # for a hub on another machine: where to forward to, and the token
        print(json.dumps({"state": state, "pid": pid, "socket": str(sock), "token": token,
                          "public_port": public_port, "node_tag": node_tag(),
                          "commit": ((health or {}).get("tres") or {}).get("commit")}))
        return
    print(f"Mission Control {'is running' if state == 'running' else 'started'} (pid {pid}): "
          f"http://127.0.0.1:{public_port}/?token={token}")
    if state != "running":
        print(f"  log: {state_files()['log']}")


def ensure_background(argv: list, sock: Path, public_port: int, as_json: bool = False) -> int:
    """Start the helper in the background unless it is already running; print the link (or,
    with as_json, one JSON line: state, pid, socket, token, public_port, node_tag, commit)."""
    f = state_files()
    pid = _running_pid()
    token = f["token"].read_text().strip() if f["token"].is_file() else ""
    health = _health(sock, token, public_port) if pid and token else None
    if health:
        _ensured("running", pid, sock, token, public_port, health, as_json)
        return 0
    if pid:
        stop_background()
    f["dir"].mkdir(parents=True, exist_ok=True)
    os.chmod(f["dir"], 0o700)
    child = [a for a in argv if a not in ("--ensure", "--restart", "--json")] + ["--background-child"]
    fd = os.open(f["log"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)                  # it holds the link with its token
    with os.fdopen(fd, "a") as log:
        proc = subprocess.Popen([sys.executable, "-m", "tres.ui.serve", *child], stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, start_new_session=True, cwd=str(REPO_ROOT))
    t0 = time.time()
    while time.time() - t0 < 20:
        token = f["token"].read_text().strip() if f["token"].is_file() else ""
        health = _health(sock, token, public_port) if token else None
        if health:
            _ensured("started", proc.pid, sock, token, public_port, health, as_json)
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    print(f"error: Mission Control did not start; see {f['log']}", file=sys.stderr)
    return 1


def pool_folders(pools_dirs: list, new_pools_dir: str | None, settings_dirs: list) -> tuple[list, str]:
    """The folders Mission Control finds pools in, and the one new pools go in. One rule for
    --pools-dir and the local settings' pools_dirs: new pools go in the first folder listed (the
    command line's before the settings'), unless --new-pools-dir names another; with none, in the
    checkout's pools/, which is always shown."""
    dirs = [*pools_dirs, *settings_dirs]
    roots = [REPO_ROOT / "pools", *dirs] + ([new_pools_dir] if new_pools_dir else [])
    return roots, new_pools_dir or (dirs or [str(REPO_ROOT / "pools")])[0]


def pbs_settings() -> dict | None:
    """This machine's PBS settings (`pbs` in the local settings); else, where qsub is on the PATH
    (a collaborator's helper on a cluster, with no settings of its own), a PBS machine all the
    same, so it never offers runners on a login node; its jobs take the pool's own limits."""
    import shutil
    p = settings.local_settings().get("pbs")
    if p:
        return p
    q = shutil.which(os.environ.get("TRES_QSUB", "qsub"))
    return {"detected": q} if q else None


def _make_hub(args):
    """The other machines (the local settings' machines, else cluster_*), unless --no-remote,
    TRES_HUB_NO_REMOTE=1 (every check sets it), or this is a background helper (a hub's far end)."""
    from tres.ui.hub import Hub, machines_from_settings
    if args.no_remote or args.background_child or os.environ.get("TRES_HUB_NO_REMOTE") == "1":
        return None
    machines = machines_from_settings()
    return Hub(machines) if machines else None


def show_status() -> int:
    """The background helpers' state files in ~/.tres (shared by every login node of a cluster):
    which node each belongs to, and whether this node's is running."""
    d = Path.home() / ".tres"
    tags = sorted({p.name[3:].rsplit(".", 1)[0] for p in d.glob("mc.*.*")}) if d.is_dir() else []
    if not tags:
        print("no Mission Control state files in ~/.tres")
        return 0
    here = node_tag()
    for tag in tags:
        pidf, tokf, logf = (d / f"mc.{tag}.{x}" for x in ("pid", "token", "log"))
        pid = pidf.read_text().strip() if pidf.is_file() else ""
        if tag == here:
            state = f"running (pid {_running_pid()})" if _running_pid() else "not running"
        else:
            state = f"on another node or an earlier boot (pid {pid or '-'}; check from that node)"
        seen = time.strftime("%Y-%m-%d %H:%M", time.localtime(logf.stat().st_mtime)) if logf.is_file() else "-"
        print(f"{tag}{' (this node)' if tag == here else ''}: {state}; token {'kept' if tokf.is_file() else 'none'}; "
              f"log last written {seen}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(allow_abbrev=False, description="Serve the option graph with its agent's helper (127.0.0.1 only).")
    ap.add_argument("--uno", help="a full clone of UNO (default: $TRES_UNO_SRC, uno_src in tres/ui/settings.local.json, "
                                  "or a clone named Uno next to this checkout)")
    ap.add_argument("--commit", help="UNO commit to read (default: the one the catalogue was built from)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-llm", action="store_true", help="no model API: graph and UNO only")
    ap.add_argument("--open", action="store_true",
                    help="also open the page in the default browser (by default it only prints the link)")
    ap.add_argument("--quiet", action="store_true", help="no request log")
    ap.add_argument("--socket", nargs="?", const=str(default_socket()), metavar="PATH",
                    help="listen on a Unix socket (default /tmp/tres-<uid>/mc.sock) instead of a port")
    ap.add_argument("--public-port", type=int, default=8800,
                    help="with --socket: the port your browser uses through the ssh forward")
    ap.add_argument("--pool", help="the pool Mission Control shows first (default: TRES_POOL or pool_dir); "
                                   "it also finds every pool in pools/ and those runners announced in ~/.tres/pools")
    ap.add_argument("--pools-dir", action="append", default=[], metavar="DIR",
                    help="also look for pools in DIR (each folder in it with a pool.json); repeatable. Build's "
                         "new pools go in the first one, as with pools_dirs in the local settings")
    ap.add_argument("--new-pools-dir", metavar="DIR",
                    help="where new pools go, if not there (default: the first --pools-dir, else the "
                         "first pools_dirs of the local settings, else this checkout's pools/)")
    ap.add_argument("--ensure", action="store_true",
                    help="with --socket: start in the background unless already running")
    ap.add_argument("--restart", action="store_true", help="stop the background helper, then --ensure")
    ap.add_argument("--stop", action="store_true", help="stop the background helper")
    ap.add_argument("--status", action="store_true",
                    help="list the background helpers' state files (one per login node and boot)")
    ap.add_argument("--json", action="store_true",
                    help="with --ensure: print one JSON line (socket, token, node, commit) for a hub")
    ap.add_argument("--idle-exit", type=float, metavar="SECONDS",
                    help="exit after this long without a request (default: 24 h in the background, "
                         "never in the foreground; 0 = never)")
    ap.add_argument("--no-remote", action="store_true",
                    help="show this machine's pools only (no hub: the local settings' machines are not reached)")
    ap.add_argument("--no-web", action="store_true", help="the chat's agent cannot search the web")
    ap.add_argument("--background-child", action="store_true", help=argparse.SUPPRESS)
    raw = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args(argv)
    if args.stop:
        print("stopped" if stop_background() else "not running")
        return 0
    if args.status:
        return show_status()
    if args.ensure or args.restart:
        if not args.socket:
            print("error: --ensure and --restart need --socket", file=sys.stderr)
            return 2
        if args.restart:
            stop_background()
        if "--socket" in raw and (raw.index("--socket") + 1 >= len(raw) or raw[raw.index("--socket") + 1].startswith("--")):
            raw.insert(raw.index("--socket") + 1, args.socket)
        return ensure_background(raw, Path(args.socket), args.public_port, as_json=args.json)

    cat = load_catalog()
    uno = UnoRepo(args.uno or settings.uno_src(), args.commit or uno_commit(cat))
    llm = ModelApi(None, None) if args.no_llm else ModelApi(settings.resolve_base(settings.llm_base_url()),
                                                            settings.llm_key())
    pool = args.pool or settings.pool_dir()
    roots, new_dir = pool_folders(args.pools_dir, args.new_pools_dir, settings.pools_dirs())
    cfg = Config(token=secrets.token_urlsafe(24), port=args.port, uno=uno, llm=llm, quiet=args.quiet,
                 llm_disabled=args.no_llm, key_from_env=bool(llm.key),
                 public_port=args.public_port if args.socket else None, pool=pool,
                 pool_roots=roots, new_pools_dir=new_dir, pbs=pbs_settings(), hub=_make_hub(args), web=Web(on=not args.no_web))
    try:
        httpd = make_server(cfg, socket_path=args.socket)
    except OSError as e:
        where = args.socket or f"127.0.0.1:{args.port}"
        print(f"error: cannot listen on {where} ({e})" + ("" if args.socket else "; try --port"),
              file=sys.stderr)
        return 1
    if args.background_child:
        f = state_files()
        f["dir"].mkdir(parents=True, exist_ok=True)
        f["pid"].write_text(f"{os.getpid()}\n")
        fd = os.open(f["token"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(cfg.token + "\n")

    def _term(*_):                  # any helper: SIGTERM and Ctrl-C stop it cleanly (its socket removed)
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)       # also when started with SIGINT ignored (setsid nohup ... &)
    port = args.public_port if args.socket else args.port
    url = f"http://127.0.0.1:{port}/?token={cfg.token}"
    print(f"TRES front end: {url}" + (f"  (listening on {args.socket})" if args.socket else ""))
    found = [cfg.pools.summary(k, p) for k, p in cfg.pools.paths().items()]     # the small files only: counting waits for the page
    print(f"  pools: {len(found)} found now ({sum(x['state'] == 'running' for x in found)} running)"
          + (f", {pool} first" if pool else "") + "; new ones are found while it runs")
    print(f"  UNO source: {f'{uno.path} at {uno.sha[:8]}' if uno.ok else 'not available: ' + str(uno.error)}")
    print(f"  TRES code for the agent: {f'committed files at {cfg.tres.sha[:8]}' if cfg.tres.ok else cfg.tres.error}")
    print("  model API: " + ("off (--no-llm)" if args.no_llm else
                             f"{llm.base} (key from TRES_LLM_KEY)" if llm.configured else
                             "not set up yet: the page's chat asks for the address and your key"
                             if not llm.base else f"{llm.base}; the page's chat asks for your key"))
    if page_is_stale():
        print("  warning: docs/index.html is older than its sources: run "
              "python -m tres.ui.build_frontend", file=sys.stderr)
    print("Ctrl-C to stop.", flush=True)
    if args.open:
        webbrowser.open(url)
    idle = args.idle_exit if args.idle_exit is not None else (86400.0 if args.background_child else 0.0)
    httpd.last_request = time.monotonic()
    if idle > 0:
        def _idle_watch():
            while True:
                time.sleep(min(60.0, max(0.2, idle / 10)))
                if time.monotonic() - httpd.last_request > idle:
                    print(f"no request for {idle:g} s: exiting (--idle-exit)", flush=True)
                    httpd.shutdown()
                    return
        threading.Thread(target=_idle_watch, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if cfg.hub is not None:
            cfg.hub.close()                       # the forwards (ssh -O cancel)
        if args.socket:
            Path(args.socket).unlink(missing_ok=True)
        if args.background_child:
            f = state_files()
            f["pid"].unlink(missing_ok=True)
            try:                                   # the link dies with this helper (not a newer one's)
                if f["token"].read_text().strip() == cfg.token:
                    f["token"].unlink()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

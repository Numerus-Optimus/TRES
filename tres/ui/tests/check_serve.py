"""Checks for tres/ui/serve.py: security, static files, UNO reads at the pinned commit, model
forwarding (python -m tres.ui.tests.check_serve).

The UNO part runs on a throwaway git repository made in a temp folder (two branches, the other
one checked out), so it does not depend on anyone's clone. With TRES_UNO_SRC set, one more check
reads the real clone (read-only): the FR solver state's citation at the catalogue's commit. The
clone is found as the helper finds it (TRES_UNO_SRC, the local settings file, or ../Uno).
The model part runs against the mock API: no real model is called.
"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import subprocess
import tempfile
import threading
import urllib.parse
from pathlib import Path

from tres.core.search_space import load_catalog
from tres.ui import build_frontend, serve, settings
from tres.ui.build_frontend import uno_commit
from tres.ui.tests.common import Checks, free_port, main_for
from tres.ui.tests.mock_llm import MockLLM

TOKEN = "tok-123"
KEY = "lab-key-9e8d7c"


def make_repo(root: Path) -> tuple[str, str]:
    """A git repo: pinned commit (src/a.cpp 1000 lines, a binary), then branch "other" checked out."""
    def git(*args):
        return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout
    git("init", "-q", "-b", "main")
    (root / "src").mkdir()
    (root / "src" / "a.cpp").write_text("".join(f"int x{i} = {i}; // marker {i}\n" for i in range(1, 1001)))
    (root / "src" / "b.txt").write_text("alpha\nbeta\n")
    (root / "blob.bin").write_bytes(b"\x00\x01\x02binary")
    git("add", ".")
    git("commit", "-q", "-m", "pinned")
    pinned = git("rev-parse", "HEAD").strip()
    git("checkout", "-q", "-b", "other")
    (root / "src" / "a.cpp").write_text("changed on another branch\n")
    git("commit", "-q", "-am", "other")
    return pinned, git("rev-parse", "HEAD").strip()


class Client:
    def __init__(self, port: int):
        self.port = port

    def __call__(self, method, path, token: str | None = TOKEN, host=None, origin=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        if token is not None:
            h["X-TRES-Token"] = token
        if origin:
            h["Origin"] = origin
        if body is not None:
            h["Content-Type"] = "application/json"
            body = json.dumps(body).encode() if not isinstance(body, bytes) else body
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw.decode("utf-8", "replace")
        return r.status, data, dict(r.getheaders())


def start(cfg: serve.Config):
    httpd = serve.make_server(cfg)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def run(ctx) -> Checks:
    c = Checks("serve")
    real_local = settings.LOCAL_FILE                 # never touch the real tres/ui/settings.local.json
    with tempfile.TemporaryDirectory(prefix="tres-settings-") as stmp:
        settings.LOCAL_FILE = Path(stmp) / "settings.local.json"
        try:
            _run(c)
        finally:
            settings.LOCAL_FILE = real_local
    _settings_checks(c)
    _picture_checks(c)
    return c


def _run(c: Checks) -> None:
    with tempfile.TemporaryDirectory(prefix="tres-serve-") as tmp:
        root = Path(tmp)
        pinned, head = make_repo(root)
        port = free_port()
        llm = MockLLM(key=KEY)
        llm.start()
        cfg = serve.Config(token=TOKEN, port=port, uno=serve.UnoRepo(root, pinned[:10]),
                           llm=serve.ModelApi(llm.base, KEY), quiet=True)
        httpd = start(cfg)
        get = Client(port)
        try:
            # --- security --------------------------------------------------------------------
            c("no token: 401", get("GET", "/api/health", token=None)[0] == 401)
            c("wrong token: 401", get("GET", "/api/health", token="nope")[0] == 401)
            c("foreign Host (DNS rebinding): 403", get("GET", "/api/health", host="evil.example:80")[0] == 403)
            c("foreign Host on static files too", get("GET", "/", host=f"evil.example:{port}")[0] == 403)
            c("foreign Origin: 403", get("GET", "/api/health", origin="http://evil.example")[0] == 403)
            c("own Origin accepted", get("GET", "/api/health", origin=f"http://localhost:{port}", host=f"localhost:{port}")[0] == 200)
            st, h, _ = get("GET", "/api/health")
            c("health", st == 200 and h["uno"]["ok"] and h["uno"]["commit"] == pinned[:8] and h["llm"]["configured"], h)
            c("health never shows the key or base URL", KEY not in json.dumps(h) and llm.base not in json.dumps(h))
            st, h, _ = get("GET", "/api/health?check_llm=1")
            c("health checks the model API on request", h["llm"].get("reachable") is True and h["llm"].get("models") == 3, h)

            # --- static ------------------------------------------------------------------------
            st, body, hd = get("GET", "/", token=None)
            c("page served at /", st == 200 and "UNO option dependencies" in body, st)
            c("page has a CSP and no referrer", "connect-src 'self'" in hd.get("Content-Security-Policy", "")
              and hd.get("Referrer-Policy") == "no-referrer", hd)
            c("vendored D3 served", get("GET", "/vendor/d3.min.js", token=None)[0] == 200)
            c("no path traversal", all(get("GET", p, token=None)[0] == 404 for p in
                                       ["/../README.md", "/%2e%2e/README.md", "/vendor/../../README.md", "/..%2fREADME.md"]))
            c("static is GET only", get("POST", "/", token=None, body={})[0] == 405)

            # --- UNO at the pinned commit, though another branch is checked out --------------------
            st, r, _ = get("GET", "/api/uno/ls")
            c("ls root", st == 200 and {"name": "src", "type": "dir"} in r["entries"], r)
            st, r, _ = get("GET", "/api/uno/ls?path=src")
            c("ls dir", st == 200 and [e["name"] for e in r["entries"]] == ["src/a.cpp", "src/b.txt"], r)
            st, r, _ = get("GET", "/api/uno/read?path=src/a.cpp&from=10&to=12")
            c("read: pinned commit, numbered lines", st == 200 and r["text"].splitlines() ==
              ["10: int x10 = 10; // marker 10", "11: int x11 = 11; // marker 11", "12: int x12 = 12; // marker 12"]
              and r["total_lines"] == 1000, r)
            st, r, _ = get("GET", "/api/uno/read?path=src/a.cpp")
            c("read: at most 400 lines by default", st == 200 and r["from"] == 1 and r["to"] == 400, {k: r.get(k) for k in ("from", "to")})
            st, r, _ = get("GET", "/api/uno/read?path=src/a.cpp&from=1&to=1000")
            c("read: a longer range is cut to 400", st == 200 and r["to"] == 400 and "truncated" in r)
            c("read: binary refused", get("GET", "/api/uno/read?path=blob.bin")[0] == 400)
            c("read: directory refused", get("GET", "/api/uno/read?path=src")[0] == 400)
            c("read: missing file 404", get("GET", "/api/uno/read?path=src/none.cpp")[0] == 404)
            bad = ["../x", "/etc/passwd", "-x", ":(top)src", "src\\a.cpp", "src/../src/a.cpp", "~/x", "C:/x"]
            res = {p: get("GET", "/api/uno/read?path=" + p.replace("\\", "%5C"))[0] for p in bad}
            c("read: bad paths refused", all(v == 400 for v in res.values()), res)
            st, r, _ = get("GET", "/api/uno/grep?pattern=marker%2099%24&path=src")
            c("grep", st == 200 and r["matches"] == [{"path": "src/a.cpp", "line": 99, "text": "int x99 = 99; // marker 99"}], r)
            st, r, _ = get("GET", "/api/uno/grep?pattern=marker")
            c("grep: at most 200 matches", st == 200 and len(r["matches"]) == 200 and "truncated" in r)
            c("grep: bad regex 400", get("GET", "/api/uno/grep?pattern=(")[0] == 400)
            st, r, _ = get("GET", "/api/uno/grep?pattern=-n")
            c("grep: a pattern starting with - is a pattern", st == 200 and r["matches"] == [], r)
            c("grep: bad path refused", get("GET", "/api/uno/grep?pattern=x&path=../")[0] == 400)
            c("unknown endpoint 404", get("GET", "/api/nope")[0] == 404)

            # --- TRES's own code: committed files only, never what git ignores ----------------------
            head = subprocess.run(["git", "-C", str(serve.REPO_ROOT), "rev-parse", "HEAD"], capture_output=True,
                                  text=True, check=True).stdout.strip()
            st, h, _ = get("GET", "/api/health")
            c("health: TRES code readable at HEAD", h["tres"]["ok"] and h["tres"]["commit"] == head[:8], h["tres"])
            st, r, _ = get("GET", "/api/tres/grep?pattern=--c-numeric%3A&path=tres/ui")
            page = r["matches"][0]["path"] if st == 200 and r["matches"] else ""
            c("tres grep: the page's colour variables", st == 200 and page.startswith("tres/ui/") and page.endswith(".html")
              and all(m["path"] == page for m in r["matches"]), r)
            line = r["matches"][0]["line"] if st == 200 and r["matches"] else 1
            st, r, _ = get("GET", f"/api/tres/read?path={page}&from={line}&to={line}")
            c("tres read: numbered lines", st == 200 and r["text"].startswith(f"{line}: ") and "--c-numeric" in r["text"], r)
            st, r, _ = get("GET", "/api/tres/ls?path=agents/graph_agent")
            c("tres ls", st == 200 and {"name": "agents/graph_agent/prompt.md", "type": "file"} in r["entries"], r)
            private = ["tres/ui/settings.local.json", "plans/graph_agent.md", "CLAUDE.md", ".crucible/crucible.db"]
            res = {f: get("GET", f"/api/tres/read?path={f}")[0] for f in private}
            c("tres: files git ignores cannot be read", all(v == 404 for v in res.values()), res)
            st, r, _ = get("GET", "/api/tres/grep?pattern=llm_base_url")
            c("tres grep: never finds the local settings file", st == 200 and not any(m["path"].endswith("settings.local.json")
              for m in r["matches"]), [m["path"] for m in r.get("matches", [])])
            c("tres: bad paths refused", get("GET", "/api/tres/read?path=../Uno/README.md")[0] == 400)

            # --- model API forwarding (mock) ------------------------------------------------------
            st, r, _ = get("GET", "/api/llm/models")
            c("models listed", st == 200 and r["models"] == sorted(["claude-test-1", "gpt-test-1", "gemini-test-1"]), r)
            n0 = len(llm.requests)
            st, body, hd = get("POST", "/api/llm/chat", body={"model": "gpt-test-1", "stream": True,
                                                                "messages": [{"role": "user", "content": "hi"}]})
            c("chat streamed through", st == 200 and "text/event-stream" in hd.get("Content-Type", "")
              and "data: [DONE]" in body, (st, str(body)[:200]))
            c("the key is added by the helper", llm.requests[n0]["auth"] == f"Bearer {KEY}", llm.requests[n0]["auth"])
            c("the key never reaches the page", KEY not in str(body))
            c("chat needs model and messages", get("POST", "/api/llm/chat", body={"model": "x"})[0] == 400)
            c("chat body must be JSON", get("POST", "/api/llm/chat", body=b"not json")[0] == 400)
            hc = http.client.HTTPConnection("127.0.0.1", port, timeout=30)   # announce a too-large body
            hc.putrequest("POST", "/api/llm/chat", skip_host=True)
            for k, v in {"Host": f"127.0.0.1:{port}", "X-TRES-Token": TOKEN,
                         "Content-Length": str(serve.BODY_MAX + 1)}.items():
                hc.putheader(k, v)
            hc.endheaders()
            c("chat body size limit", hc.getresponse().status == 413)
            hc.close()
            # an upstream error that echoes the key comes back scrubbed
            bad_cfg = serve.Config(token=TOKEN, port=free_port(), uno=cfg.uno, llm=serve.ModelApi(llm.base, "wrong-key-77"), quiet=True)
            bad_httpd = start(bad_cfg)
            st, r, _ = Client(bad_cfg.port)("POST", "/api/llm/chat", body={"model": "m", "messages": []})
            c("upstream error passed through, key scrubbed", st == 401 and "wrong-key-77" not in json.dumps(r) and "<key>" in json.dumps(r), r)
            bad_httpd.shutdown()
            bad_httpd.server_close()
            # without a configured API
            off = serve.Config(token=TOKEN, port=free_port(), uno=cfg.uno, llm=serve.ModelApi(None, None), quiet=True)
            off_httpd = start(off)
            st, r, _ = Client(off.port)("GET", "/api/llm/models")
            c("no model API: 503 with how to set it", st == 503 and "TRES_LLM_BASE_URL" in r["error"], r)
            off_httpd.shutdown()
            off_httpd.server_close()

            # --- setting the model API up from the page ------------------------------------------------
            st, r, _ = get("GET", "/api/llm/config")
            c("config: address in use, never the key", st == 200 and r["base"] == llm.base and r["has_key"]
              and KEY not in json.dumps(r), r)
            bad = {"x": 1}, {"base_url": "ftp://h/v1"}, {"base_url": "https://u:p@h.example/v1"}, {"key": "a\nb"}, {}
            res = [get("POST", "/api/llm/config", body=b)[0] for b in bad]
            c("config: bad requests refused", all(x == 400 for x in res), res)
            st, r, _ = get("POST", "/api/llm/config", body={"base_url": "http://127.0.0.1:9/v1"})
            c("config: an address with no model list is refused", st == 400 and "no answer" in r["error"], r)
            c("config: nothing changed by the refusals", cfg.llm.base == llm.base and cfg.llm.key == KEY)
            st, r, _ = get("POST", "/api/llm/config", body={"key": "another-key-5"})
            c("config: a key from the page goes to memory", st == 200 and r["has_key"] and cfg.llm.key == "another-key-5"
              and "another-key-5" not in json.dumps(r))
            other = MockLLM().start()                          # a second API, open model list
            try:
                st, r, _ = get("POST", "/api/llm/config", body={"base_url": other.base[:-len("/v1")]})
                c("config: a new address is completed with /v1 and drops the key", st == 200 and r["base"] == other.base
                  and not r["has_key"] and cfg.llm.key == "", r)
                saved = json.loads(settings.LOCAL_FILE.read_text())
                c("config: the address is saved locally, the key never", saved["llm_base_url"] == other.base
                  and other.base in saved["llm_base_urls"] and "another-key-5" not in json.dumps(saved) and KEY not in json.dumps(saved), saved)
                c("config: models need a key again", get("GET", "/api/llm/models")[0] == 503)
                st, r, _ = get("POST", "/api/llm/config", body={"base_url": llm.base, "key": KEY})
                c("config: address and key in one request", st == 200 and r["configured"] and cfg.llm.base == llm.base
                  and r["saved"][:2] == [llm.base, other.base], r)
            finally:
                other.stop()
            off = serve.Config(token=TOKEN, port=free_port(), uno=cfg.uno, llm=serve.ModelApi(None, None), quiet=True,
                               llm_disabled=True)
            off_httpd = start(off)
            oc = Client(off.port)
            c("--no-llm: health says so, setup refused", oc("GET", "/api/health")[1]["llm"]["disabled"] is True
              and oc("POST", "/api/llm/config", body={"key": "k"})[0] == 403 and oc("GET", "/api/llm/models")[0] == 503)
            off_httpd.shutdown()
            off_httpd.server_close()

            # --- a clone without the commit -------------------------------------------------------
            missing = serve.UnoRepo(root, "0123456789abcdef")
            c("missing commit reported", not missing.ok and "no commit" in missing.error, missing.error)
            c("no clone given reported", "TRES_UNO_SRC" in serve.UnoRepo(None, "abc").error)

            # --- the request log never shows the token or the key ---------------------------------
            cfg.quiet = False
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                get("GET", f"/?token={TOKEN}", token=None)
                get("GET", "/api/health")
                get("POST", "/api/llm/chat", body={"model": "gpt-test-1", "messages": [{"role": "user", "content": "x"}]})
            cfg.quiet = True
            log = buf.getvalue()
            c("log: no token, no key", log and TOKEN not in log and KEY not in log, log)
        finally:
            httpd.shutdown()
            httpd.server_close()
            llm.stop()

def _picture_checks(c: Checks) -> None:
    """Pictures built into the page (tres/ui/build_frontend.py)."""
    def made(path):
        try:
            return build_frontend.inline_pictures(f'url("__SVG:{path}__")')
        except (OSError, ValueError) as e:
            return type(e).__name__
    uri = made("logos/cat-running.svg")[len('url("'):-len('")')]
    c("a picture is built into the page, whole, with nothing in it that could end a style sheet", uri.startswith("data:image/svg+xml,") and not set('<>"#\n') & set(uri)
      and urllib.parse.unquote(uri.partition(",")[2]) == (build_frontend.LOGOS_DIR / "cat-running.svg").read_text(), uri[:80])
    c("... one that is not there stops the build", made("logos/no-such-cat.svg") == made("../x.svg") == "ValueError", made("logos/no-such-cat.svg"))
    page = build_frontend.OUT.read_text()
    c("... the built page has every picture", "__SVG:" not in page and page.count("data:image/svg+xml,") == build_frontend.TEMPLATE.read_text().count("__SVG:") == 3)


def _settings_checks(c: Checks) -> None:
    # --- where pools are found and where Build's new pools go: the first folder listed ----------------
    home = str(serve.REPO_ROOT / "pools")
    roots, new = serve.pool_folders([], None, [])
    c("no folders: new pools in the checkout's pools/, which is shown", new == home and roots == [serve.REPO_ROOT / "pools"])
    roots, new = serve.pool_folders(["/p/shared", "/p/old"], None, [])
    c("new pools in the first --pools-dir", new == "/p/shared" and roots[1:] == ["/p/shared", "/p/old"])
    c("the first --pools-dir comes before the settings' pools_dirs",
      serve.pool_folders(["/p/shared"], None, ["/s/mine"])[1] == "/p/shared")
    c("with no --pools-dir, the settings' first pools_dirs", serve.pool_folders([], None, ["/s/mine", "/s/b"])[1] == "/s/mine")
    roots, new = serve.pool_folders(["/p/shared"], "/p/elsewhere", ["/s/mine"])
    c("--new-pools-dir overrides, and is shown too", new == "/p/elsewhere" and "/p/elsewhere" in roots)

    # --- where the model API is: env, else the local file; a base given without /v1; chat models only ---
    saved_env, saved_file = os.environ.pop("TRES_LLM_BASE_URL", None), settings.LOCAL_FILE
    with tempfile.TemporaryDirectory(prefix="tres-settings-") as tmp:
        try:
            settings.LOCAL_FILE = Path(tmp) / "settings.local.json"
            c("no env, no local file: not configured", settings.llm_base_url() == "")
            settings.LOCAL_FILE.write_text(json.dumps({"llm_base_url": "https://lab.example/api/v1/"}))
            c("base URL from the local file", settings.llm_base_url() == "https://lab.example/api/v1")
            settings.LOCAL_FILE.write_text(json.dumps({"llm_base_url": "https://lab.example/api/v1/", "uno_src": "../SomeUno"}))
            saved_uno = os.environ.pop("TRES_UNO_SRC", None)
            c("uno_src from the local file, relative to the checkout",
              settings.uno_src() == str((settings.REPO_ROOT / "../SomeUno").resolve()))
            if saved_uno is not None:
                os.environ["TRES_UNO_SRC"] = saved_uno
            os.environ["TRES_LLM_BASE_URL"] = "https://other.example/v1"
            c("TRES_LLM_BASE_URL wins over the file", settings.llm_base_url() == "https://other.example/v1")
            del os.environ["TRES_LLM_BASE_URL"]
            modes = []
            old_umask = os.umask(0o002)                      # a group's: new files are 664
            try:
                for mode in (None, 0o640, 0o600, 0o664):
                    settings.LOCAL_FILE.unlink(missing_ok=True)
                    if mode is not None:
                        settings.LOCAL_FILE.write_text(json.dumps({"uno_src": "kept"}))
                        settings.LOCAL_FILE.chmod(mode)
                    settings.save_base_url("https://lab.example/api/v1")
                    modes.append((settings.LOCAL_FILE.stat().st_mode & 0o777, settings.local_settings().get("uno_src")))
            finally:
                os.umask(old_umask)
            c("saving an address keeps who may read and write the local file; a new one is the user's own",
              modes == [(0o600, None), (0o640, "kept"), (0o600, "kept"), (0o664, "kept")] and os.listdir(tmp) == ["settings.local.json"],
              ([(oct(m), k) for m, k in modes], os.listdir(tmp)))
            settings.LOCAL_FILE.write_text("{not json")
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                c("a broken local file is reported and ignored", settings.llm_base_url() == "" and "ignoring" in buf.getvalue())
        finally:
            settings.LOCAL_FILE = saved_file
            os.environ.pop("TRES_LLM_BASE_URL", None)
            if saved_env is not None:
                os.environ["TRES_LLM_BASE_URL"] = saved_env
    c("the local file is ignored by git", subprocess.run(["git", "check-ignore", "-q", str(settings.LOCAL_FILE)],
                                                          cwd=Path(settings.__file__).parent).returncode == 0)
    ex = json.loads(Path(settings.__file__).with_name("settings.local.example.json").read_text())
    c("the example file shows the format", set(ex) >= {"llm_base_url"})
    open_mock = MockLLM(models=["Claude Sonnet 5", "GPT-5", "Text Embedding 3 Small"]).start()   # no key: /models open
    try:
        root_url = open_mock.base[:-len("/v1")]
        c("a base without /v1 gets it when only /v1/models answers", settings.resolve_base(root_url) == open_mock.base)
        c("a base with /v1 is kept", settings.resolve_base(open_mock.base) == open_mock.base)
        c("an unreachable base is kept", settings.resolve_base("http://127.0.0.1:9", timeout=1) == "http://127.0.0.1:9")
        c("embedding models left out of the chat menu",
          serve.ModelApi(open_mock.base, "k").models()["models"] == ["Claude Sonnet 5", "GPT-5"])
    finally:
        open_mock.stop()

    # --- the real clone, read-only (if there is one) --------------------------------------------------
    src = settings.uno_src()
    if src:
        cat = load_catalog()
        commit = uno_commit(cat)
        ref = cat["solver_states"]["FR"]["ref"][0]                 # path:15-26
        path, lines = ref.split(":")
        a, b = (int(x) for x in lines.split("-"))
        repo = serve.UnoRepo(src, commit)
        if c("real clone has the catalogue's commit", repo.ok, repo.error):
            got = repo.read(path, a, b)["text"].splitlines()
            want = subprocess.run(["git", "-C", src, "show", f"{commit}:{path}"], capture_output=True,
                                  text=True, check=True).stdout.splitlines()[a - 1:b]
            c(f"real clone: {ref} reads as the catalogue cites", got == [f"{i}: {t}" for i, t in zip(range(a, b + 1), want)],
              got[:3])


if __name__ == "__main__":
    main_for(run)

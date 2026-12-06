"""Nothing private in what git would publish: python -m tres.ui.tests.run --only privacy

The repository is public. The strings that must never be in a tracked file or a commit message
are read at run time from this machine (so this check contains none of them):
  - the cluster project's name, from the local settings' cluster paths (/lcrc/project/<name>/...)
    or its PBS account;
  - the host of every model API address in the local settings (the lab's API);
  - this user's home folder and user name.
Every tracked file and the messages of the commits not yet on origin are searched; a failure
names the file or commit, never the string. Run before every push.
"""
from __future__ import annotations

import getpass
import json
import re
import subprocess
import urllib.parse
from pathlib import Path

from tres.ui import settings
from tres.ui.tests.common import Checks, main_for

REPO = Path(__file__).resolve().parents[3]
TRIVIAL = {"", "localhost", "127.0.0.1", "::1", "example.org", "example.com"}
# The repository's GitHub organisation has the cluster project's name, and LICENSE names it as the
# copyright holder (since the first commit): that one file may hold it.
ALLOWED = {"project name": {"LICENSE"}}


def private_strings() -> dict:
    """{kind: [strings]} from this machine's local settings and account."""
    try:
        # the real file next to settings.py (the page checks' test server swaps LOCAL_FILE)
        local = json.loads(Path(settings.__file__).with_name("settings.local.json").read_text())
    except (OSError, ValueError):
        local = {}
    projects = set()
    for k, v in local.items():
        if isinstance(v, str):
            m = re.match(r"^/lcrc/project/([^/]+)", v)
            if m:
                projects.add(m.group(1))
    acct = (local.get("pbs") or {}).get("account") if isinstance(local.get("pbs"), dict) else None
    if acct:
        projects.add(acct)
    hosts = set()
    urls = [local.get("llm_base_url")] + list(local.get("llm_base_urls") or [])
    for u in urls:
        if isinstance(u, str) and u:
            h = urllib.parse.urlsplit(u if "//" in u else "//" + u).hostname or ""
            if h not in TRIVIAL:
                hosts.add(h)
    me = {str(Path.home()), getpass.getuser()}
    return {"project name": sorted(projects), "model API host": sorted(hosts),
            "home folder or user name": sorted(x for x in me if len(x) >= 4)}


def git(*args) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True).stdout


def run(ctx) -> Checks:
    c = Checks("privacy")
    secret = private_strings()
    if not any(secret.values()):
        return c.skip("no local settings with private values on this machine")
    needles = [(kind, s.lower().encode()) for kind, ss in secret.items() for s in ss]
    hits: dict = {}
    for rel in git("ls-files", "-z").split("\0"):
        if not rel:
            continue
        try:
            data = (REPO / rel).read_bytes().lower()
        except OSError:
            continue
        for kind, n in needles:
            if n in data and rel not in ALLOWED.get(kind, ()):
                hits.setdefault(kind, []).append(rel)
    for kind in secret:
        c(f"no tracked file holds the {kind}", kind not in hits, sorted(set(hits.get(kind, [])))[:10])
    upstream = git("rev-parse", "--verify", "--quiet", "@{upstream}").strip()
    rng = f"{upstream}..HEAD" if upstream else "HEAD~50..HEAD"
    msgs = git("log", "--format=%H%x00%B%x01", rng)
    bad = []
    for rec in msgs.split("\x01"):
        if "\x00" not in rec:
            continue
        sha, body = rec.split("\x00", 1)
        if any(n in body.lower().encode() for _, n in needles):
            bad.append(sha.strip()[:10])
    c("no commit message not yet pushed holds any of them", not bad, bad[:10])
    return c


if __name__ == "__main__":
    main_for(run)

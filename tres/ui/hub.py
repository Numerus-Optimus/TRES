"""The hub: one page for every machine (plans/frontend.md, "The hub's link to a machine").

The helper the browser talks to (on the workstation) also reaches the helpers of other machines
(Improv) through the user's own ssh connection, and the page sees every machine's pools in one
list. For each machine of the local settings (`machines`, else the `cluster_*` keys):

  1. `ssh -O check HOST` (the user's ControlMaster; never a new login, never ssh-add);
  2. `ssh HOST 'cd CHECKOUT && PYTHON -m tres.ui.serve --socket [PATH] --ensure --json --no-llm
     --public-port PORT [--pools-dir DIR]'` (the machine's pools_dirs; new pools there go
     in the first): starts that machine's helper if needed and prints its
     socket, token (kept in this process's memory only), node and commit; a helper running older
     code than this hub is restarted (--restart);
  3. `ssh -O forward -L LOCAL.sock:REMOTE.sock HOST`: a Unix socket in a folder only this user can
     open (/tmp/tres-<uid>/hub-<pid>-<n>-<machine>.sock), never a TCP port. Each hub process has
     its own, so two helpers on one machine never take or remove each other's forward; the socket of
     a hub that died without closing is cancelled and removed by the next hub to link that machine;
  4. HTTP over it, with the Host the remote helper answers to and no Origin.

Only some routes are passed on (pool, pools, library, health); a machine that cannot be reached
shows as unreachable with its last known pools; a link is retried once on a failure, then not
before BACKOFF seconds. Commands are ssh (or $TRES_PUSH_SSH / $TRES_PUSH_CHECK, the checks'
stand-in, as tres.core.push uses). Stdlib only.
"""
from __future__ import annotations

import http.client
import itertools
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
from pathlib import Path

CHECK_S, ENSURE_S, FORWARD_S, CONNECT_S, READ_S = 5, 90, 10, 5, 60
ADD_S = 600                # adding work, or its dry run, when there is very much of it
BACKOFF = 30.0
PASSED_ON = re.compile(r"^/(pool|pools|library|health)(/|$|\?)")


SOCK_RE = re.compile(r"^hub-(?P<pid>\d+)-(?P<n>\d+)-(?P<machine>.+)\.sock$")
_serial = itertools.count()                # several hubs in one process (the checks) keep apart too


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class Unreachable(Exception):
    """A machine the hub cannot reach now, with why."""


class UnixConn(http.client.HTTPConnection):
    """HTTP over a Unix socket."""

    def __init__(self, path, timeout=READ_S):
        super().__init__("localhost", timeout=timeout)
        self._path = str(path)

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(CONNECT_S)
        s.connect(self._path)
        s.settimeout(self.timeout)
        self.sock = s


def local_commit() -> str | None:
    from tres.core.utils import REPO_ROOT
    try:
        return subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--short=8", "HEAD"], capture_output=True,
                              text=True, timeout=10).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


class Link:
    """One machine's link: its helper, the forward, the token."""

    def __init__(self, name: str, cfg: dict):
        self.name, self.cfg = name, cfg
        self.host = cfg.get("ssh_host") or name
        self.public_port = int(cfg.get("public_port") or 8800)
        self.sock_dir = Path(cfg.get("local_socket_dir") or f"/tmp/tres-{os.getuid()}")
        self.local_sock = self.sock_dir / f"hub-{os.getpid()}-{next(_serial)}-{name}.sock"     # this process's own
        self.backoff = float(cfg.get("backoff", BACKOFF))
        self.remote_sock = None
        self.token = None                  # in memory only
        self.info: dict = {}
        self.error: str | None = None
        self.failed_at = 0.0
        self.pools: list = []              # the last known pools (shown when unreachable)
        self.lock = threading.Lock()

    # ---- ssh ----
    def _ssh(self) -> list[str]:
        return shlex.split(os.environ.get("TRES_PUSH_SSH", "ssh -o BatchMode=yes {host}").replace("{host}", self.host))

    def _run(self, args: list[str], timeout: float) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Unreachable(f"ssh {self.host}: no answer in {timeout:g} s")
        except OSError as e:
            raise Unreachable(f"ssh: {e}")

    def _control(self, op: str, *extra) -> subprocess.CompletedProcess:
        base = os.environ.get("TRES_PUSH_CHECK", "ssh -O check {host}").replace("{host}", self.host)
        parts = shlex.split(base)
        i = parts.index("check") if "check" in parts else None
        if i is None:
            raise Unreachable("TRES_PUSH_CHECK must contain -O check")
        args = parts[:i] + [op] + list(extra) + parts[i + 1:]
        return self._run(args, CHECK_S if op == "check" else FORWARD_S)

    # ---- the link ----
    def connect(self) -> None:
        """Steps 1 to 3 (the caller holds self.lock)."""
        if self._control("check").returncode != 0:
            raise Unreachable(f"the ssh connection to {self.host} is closed: run `ssh {self.host}` in your terminal")
        cmd = self._ensure_cmd(restart=False)
        info = self._ensure(cmd)
        mine = local_commit()
        if mine and info.get("commit") and info["commit"] != mine[:len(info["commit"])]:
            info = self._ensure(self._ensure_cmd(restart=True))           # older code there: restart it
        self.info, self.token, self.remote_sock = info, info["token"], info["socket"]
        self.local_sock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.local_sock.parent, 0o700)
        self._sweep()
        if self.local_sock.exists() or self.local_sock.is_symlink():
            self._control("cancel", "-L", f"{self.local_sock}:{self.remote_sock}")
            self.local_sock.unlink(missing_ok=True)
        r = self._control("forward", "-L", f"{self.local_sock}:{self.remote_sock}")
        if r.returncode != 0:
            raise Unreachable(f"ssh -O forward to {self.host} failed: {(r.stderr or r.stdout).strip()[:200]}")
        self.error = None

    def _sweep(self) -> None:
        """Cancel and remove this machine's forwards left by hubs that died without closing (their
        process is gone). Another live hub's socket is never touched."""
        for p in self.sock_dir.glob("hub-*.sock"):
            m = SOCK_RE.match(p.name)
            if not m or m["machine"] != self.name or p == self.local_sock or _pid_alive(int(m["pid"])):
                continue
            try:
                self._control("cancel", "-L", f"{p}:{self.remote_sock}")
            except Unreachable:
                pass
            p.unlink(missing_ok=True)

    def _ensure_cmd(self, restart: bool) -> str:
        c = self.cfg
        args = ["-m", "tres.ui.serve", "--socket"] + ([c["socket"]] if c.get("socket") else []) + \
            ["--restart" if restart else "--ensure", "--json", "--no-llm", "--public-port", str(self.public_port)]
        for d in c.get("pools_dirs") or []:
            args += ["--pools-dir", d]
        return f"cd {shlex.quote(c['checkout'])} && {c.get('python', 'python3')} " + " ".join(shlex.quote(a) for a in args)

    def _ensure(self, cmd: str) -> dict:
        if self.cfg.get("login_shell", True):          # `module` is defined in a login shell
            cmd = f"bash -lc {shlex.quote(cmd)}"
        r = self._run(self._ssh() + [cmd], ENSURE_S)
        for line in reversed((r.stdout or "").strip().splitlines()):
            try:
                d = json.loads(line)
                if d.get("socket") and d.get("token"):
                    return d
            except ValueError:
                continue
        raise Unreachable(f"no helper on {self.host}: {(r.stderr or r.stdout).strip()[-300:]}")

    def close(self) -> None:
        if self.remote_sock:
            try:
                self._control("cancel", "-L", f"{self.local_sock}:{self.remote_sock}")
            except Unreachable:
                pass
        self.local_sock.unlink(missing_ok=True)

    # ---- requests ----
    def request(self, method: str, path: str, body: bytes | None = None, retry: bool = True) -> tuple[int, bytes]:
        """`path` is the remote helper's own, e.g. /api/pool/status?pool=KEY."""
        with self.lock:
            if self.token is None:
                if self.error and time.time() - self.failed_at < self.backoff:
                    raise Unreachable(self.error)
                try:
                    self.connect()
                except Unreachable as e:
                    self.error, self.failed_at = str(e), time.time()
                    raise
        sent = False
        try:
            c = UnixConn(self.local_sock, ADD_S if path.split("?")[0] == "/api/pool/add" else READ_S)
            c.connect()
            sent = True
            c.request(method, path, body=body, headers={"Host": f"127.0.0.1:{self.public_port}", "X-TRES-Token": self.token,
                                                         **({"Content-Type": "application/json"} if body else {})})
            r = c.getresponse()
            data = r.read()
            c.close()
            if r.status == 401 and retry:                        # restarted there: a new token
                with self.lock:
                    self.token = None
                return self.request(method, path, body, retry=False)
            return r.status, data
        except OSError as e:
            with self.lock:
                self.token = None
            if retry and (method == "GET" or not sent):
                return self.request(method, path, body, retry=False)
            raise Unreachable(f"{self.name}: {e}")


class Hub:
    """The machines this helper reaches, besides its own ("local")."""

    def __init__(self, machines: dict | None, allow_remote: bool = True):
        self.links = {n: Link(n, c) for n, c in (machines or {}).items() if c.get("checkout")} if allow_remote else {}

    def names(self) -> list[str]:
        return list(self.links)

    def forward(self, machine: str, method: str, rest: str, body: bytes | None) -> tuple[int, bytes]:
        """/api/m/<machine><rest> -> that machine's /api<rest>."""
        link = self.links.get(machine)
        if link is None:
            raise Unreachable(f"no machine {machine!r} (this helper knows: local{''.join(', ' + n for n in self.links)})")
        if not PASSED_ON.match(rest):
            raise PermissionError(f"/api/m/{machine}{rest.split('?')[0]} is not passed on to other machines")
        return link.request(method, "/api" + rest, body)

    def pools(self) -> tuple[list, list]:
        """Every remote machine's pools (as "machine": name) and the machines' states."""
        pools, machines = [], []
        for name, link in self.links.items():
            try:
                st, data = link.request("GET", "/api/pools")
                d = json.loads(data) if st == 200 else {}
                if st != 200:
                    raise Unreachable(d.get("error") or f"HTTP {st}")
                link.pools = [{**x, "machine": name} for x in d.get("pools", [])]
                pools += link.pools
                here = next((m for m in d.get("machines", []) if m.get("name") == "local"), {})
                machines.append({"name": name, "reachable": True, "node": link.info.get("node_tag"),
                                 "commit": link.info.get("commit"), "user": here.get("user"), "pbs": here.get("pbs"),
                                 "features": here.get("features") or []})
            except (Unreachable, ValueError) as e:
                pools += [{**x, "unreachable": True} for x in link.pools]
                machines.append({"name": name, "reachable": False, "error": str(e)})
        return pools, machines

    def close(self) -> None:
        for link in self.links.values():
            link.close()


def machines_from_settings() -> dict:
    """The local settings' machines; else one from the cluster_* keys (if a checkout is set)."""
    from tres.ui import settings
    local = settings.local_settings()
    m = local.get("machines")
    if isinstance(m, dict):
        return {k: v for k, v in m.items() if isinstance(v, dict)}
    if local.get("cluster_checkout"):
        c = settings.cluster_settings()
        return {c["cluster_host"]: {"ssh_host": c["cluster_host"], "checkout": c["cluster_checkout"],
                                    "python": c["cluster_python"]}}
    return {}

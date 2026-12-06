"""Send a pool's work to another machine (plans/send_pool.md): build a pool here, choose later
where it runs. The hub's helper (the one the page talks to) does it, between any two of its
machines ("local" = its own), in both directions:

  1. export the source's work (requests, order, first lists; never results);
  2. create the target pool, named like the source, in the target machine's folder for new pools
     (a pool of that name is reused only if it received work from this source before, or is
     empty and never run);
  3. check the import there: UNO label, configurations, problem files;
  4. problem files the target lacks go from this machine (rsync through the user's ssh
     connection, as Build's push does); a target here cannot fetch them: refused, with the list;
  5. import: the order's plan (tiers, park, first lists; never pause or stop) into a new pool,
     the target's own order kept when work is sent again;
  6. record it on both sides (the target's received.d/, the source's sent.d/).

The source pool stays as it was; the page marks it sent and asks before running it here too.
Stdlib only.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import urllib.parse

from tres.core.pool import node_name


class SendError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def push_problem_files(hub, machine: str, paths: list) -> int:
    """Send problem files (repo-relative) from this machine to a far one, through the user's ssh
    connection (tres.core.push, rsync). Returns how many were sent."""
    from tres.core import push
    from tres.core.pool import PoolError
    link = (hub.links if hub is not None else {}).get(machine)
    if link is None:
        raise SendError(404, f"no machine {machine!r} to push to")
    if not isinstance(paths, list) or not paths or len(paths) > 2000:
        raise SendError(400, "paths: the problem files (repo-relative), at most 2,000")
    remote = push.Remote({"cluster_host": link.host, "cluster_checkout": link.cfg["checkout"]})
    try:
        remote.check()
        with contextlib.redirect_stdout(io.StringIO()):
            return push.push_problems(remote, yes=True, dry=False, only=paths)
    except PoolError as e:
        raise SendError(409, str(e))


class Machines:
    """A machine's endpoints, as JSON: "local" through this helper's PoolIndex, any other through
    the hub's link to it. Errors come back as SendError with the machine named."""

    def __init__(self, pools, hub):
        self.pools, self.hub = pools, hub

    def known(self, machine: str) -> bool:
        return machine == "local" or (self.hub is not None and machine in self.hub.links)

    def call(self, machine: str, method: str, rest: str, q: dict | None = None, body: dict | None = None) -> dict:
        from tres.ui.pool_api import ApiFail
        if machine == "local":
            if rest == "/pools" and method == "POST":
                try:
                    return self.pools.create(body)
                except ApiFail as e:
                    raise SendError(e.status, f"here: {e}")
            status, out = self.pools.handle(method, rest[len("/pool/"):], q or {}, body)
        else:
            from tres.ui.hub import Unreachable
            query = urllib.parse.urlencode(q or {})
            try:
                status, data = self.hub.forward(machine, method, rest + (f"?{query}" if query else ""),
                                                json.dumps(body).encode() if body is not None else None)
            except Unreachable as e:
                raise SendError(502, str(e))
            try:
                out = json.loads(data)
            except ValueError:
                out = {"error": f"HTTP {status}"}
        if status != 200:
            raise SendError(status if status in (400, 403, 404, 409) else 502,
                            f"{machine}: {(out or {}).get('error') or f'HTTP {status}'}")
        return out


def parse_ref(ref) -> tuple[str, str]:
    if isinstance(ref, dict):
        return str(ref.get("machine") or "local"), str(ref.get("key") or "")
    s = str(ref or "")
    m, _, k = s.rpartition(":")
    return (m or "local"), k


def send_pool(pools, hub, body: dict, *, via: str, push=push_problem_files) -> dict:
    """POST /api/hub/send-pool {pool: "machine:key", to: machine, name?}: see the module's notes."""
    body = body or {}
    src_m, key = parse_ref(body.get("pool"))
    to = str(body.get("to") or "")
    machines = Machines(pools, hub)
    if not key or not re.fullmatch(r"[0-9a-f]{12}", key):
        raise SendError(400, "give the pool to send, as machine:key")
    if not machines.known(src_m):
        raise SendError(404, f"no machine {src_m!r}")
    if not machines.known(to):
        raise SendError(404, f"no machine {to!r} to send to (this helper knows: local"
                             + "".join(", " + n for n in (hub.links if hub is not None else {})) + ")")
    if to == src_m:
        raise SendError(400, f"the pool is on {to} already")
    name = body.get("name")
    st = machines.call(src_m, "GET", "/pool/status", {"pool": key})
    src_name, src_path = st.get("name") or key, st.get("pool")
    name = name or src_name
    exp = machines.call(src_m, "GET", "/pool/export-work", {"pool": key})
    if not exp.get("requests"):
        raise SendError(409, f"{src_m}:{src_name} has no work to send yet: add some first")

    target = machines.call(to, "POST", "/pools", body={"name": name, "reuse_from": key, "via": via})
    tkey, created = target["key"], not target.get("reused")
    check = {"bundle": exp["bundle"], "check": True, "via": via}
    chk = machines.call(to, "POST", "/pool/import-work", {"pool": tkey}, check)
    if chk.get("uno_missing"):
        raise SendError(409, f"{to}:{target['name']} has no UNO {', '.join(chk['uno_missing'])}: link one there first "
                             "(`pool uno --add PATH --label LABEL`)")
    if chk.get("errors"):
        raise SendError(409, f"configurations {to} cannot run: " + "; ".join(chk["errors"][:5]))
    if chk.get("problems_changed"):
        raise SendError(409, f"{len(chk['problems_changed'])} problem file(s) differ on {to} "
                             f"({', '.join(chk['problems_changed'][:5])}): bring them in line first")
    pushed = 0
    missing = chk.get("problems_missing") or []
    if missing:
        if to == "local":
            raise SendError(409, f"{len(missing)} problem file(s) are not on this machine "
                                 f"({', '.join(missing[:5])}{', ...' if len(missing) > 5 else ''}): "
                                 "make them here first (they are never copied from another machine)")
        pushed = push(hub, to, missing)
        chk = machines.call(to, "POST", "/pool/import-work", {"pool": tkey}, check)
        if chk.get("problems_missing") or chk.get("problems_changed"):
            raise SendError(409, f"problem files still missing on {to} after pushing them: "
                                 + ", ".join((chk.get("problems_missing") or chk.get("problems_changed") or [])[:5]))

    me = node_name()
    source = {"machine": src_m if src_m != "local" else me, "key": key, "name": src_name, "path": src_path}
    rep = machines.call(to, "POST", "/pool/import-work", {"pool": tkey},
                        {"bundle": exp["bundle"], "order": "plan" if created else "keep", "source": source, "via": via})
    dest = {"machine": to if to != "local" else me, "key": tkey, "name": target["name"], "path": target["path"]}
    machines.call(src_m, "POST", "/pool/sent", {"pool": key},
                  {"to": dest, "requests": rep["requests"], "already": rep["already"], "solves": rep["solves"], "via": via})
    return {"from": f"{src_m}:{key}", "to": f"{to}:{tkey}", "machine": to, "key": tkey, "name": target["name"],
            "path": target["path"], "created": created, "shared": bool(target.get("shared")),
            "requests": rep["requests"], "already": rep["already"], "solves": rep["solves"], "order": rep["order"],
            "problems_pushed": pushed}

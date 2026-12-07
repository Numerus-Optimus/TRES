"""A pool's work: every solve asked for, and which are done. No solve has a record (plans/database.md).

A solve = a problem (content hash) x a configuration x settings (UNO build, time limit, threads) x a repeat.
A request asks for whole products of these, so the work is kept as

  Slot   a problem with settings and a repeat. In it, a configuration is one solve.
  Round  in a slot, one time its solves were asked for (a normal request joins a solve's earlier round;
         `--again` starts one, named by its date and time): the configurations asked, and those done, as bits.

An attempt is a solve in a round, "<solve id>@<round>"; it is done when a results row names it. Rows are placed
by what they say (problem, settings, repeat, configuration, round), not by looking their id up.

`solves` and `attempts` give every solve as a record in a dict, as the engine before this one kept them: for
small pools, and for the checks. Above BY_HAND solves they refuse. Stdlib only.
"""
from __future__ import annotations

import csv
import itertools
import json
import sqlite3
import sys
from collections.abc import Mapping

from . import bits, snapshot
from .bits import NONE, Mask
from .configs import ConfigFile, Configs
from .pool import Done, Pool, PoolError, _complete_lines, _num, slot_id, solve_id

BY_HAND = 300_000             # more solves than this are never made into records
FIND_MAX = 1_000_000          # an id of a pool of format 1 is found by making them all, up to this many
ORPHANS_MAX = 1_000_000       # rows no request names yet, kept to look again when one arrives


class Round:
    __slots__ = ("slot", "name", "again", "asked", "_done", "n_done", "_pend")

    def __init__(self, slot: "Slot", name: str, again: bool):
        self.slot, self.name, self.again = slot, name, again
        self.asked, self._done, self.n_done, self._pend = NONE, None, 0, None

    def ask(self, part: Mask) -> None:
        self.asked = part if not self.asked.count else Mask(self.asked.value | part.value)
        self._pend = None
        if isinstance(self._done, set) and not self.asked.few:
            was, self._done = self._done, None
            for n in was:
                self._set(n)

    def _set(self, n: int) -> None:
        if self._done is None:
            self._done = set() if self.asked.few else bytearray((self.asked.width + 7) >> 3)
        if isinstance(self._done, set):
            self._done.add(n)
            return
        i = n >> 3
        if i >= len(self._done):
            self._done.extend(bytes((self.asked.width + 7 >> 3) - len(self._done)))
        self._done[i] |= 1 << (n & 7)

    def is_done(self, n: int) -> bool:
        d = self._done
        if d is None:
            return False
        if isinstance(d, set):
            return n in d
        i = n >> 3
        return i < len(d) and bool(d[i] >> (n & 7) & 1)

    def restore(self, part: bytes, value: int) -> None:
        """What is done, from a snapshot: as bytes and as bits."""
        self._done = set(bits.ones(value)) if self.asked.few else bytearray(part)
        self.n_done, self._pend = bits.count(value), None

    def mark(self, n: int) -> bool:
        """Configuration n is done; False if it was already."""
        if self.is_done(n):
            return False
        self._set(n)
        self.n_done += 1
        self._pend = None
        return True

    def done(self) -> int:
        d = self._done
        return 0 if d is None else bits.pack(d) if isinstance(d, set) else int.from_bytes(d, "little")

    def pend(self) -> int:
        """What was asked and is not done."""
        if self._pend is None:
            self._pend = self.asked.value & ~self.done()
        return self._pend


class Slot:
    __slots__ = ("sha", "skey", "repeat", "rounds", "named", "all", "ids", "id")

    def __init__(self, sha: str, skey: str, repeat: int):
        self.sha, self.skey, self.repeat = sha, skey, repeat
        self.rounds: list[Round] = []        # in the order requests were read
        self.named: list = []                # (the request's place in Work.requests, its configurations)
        self.all = NONE                      # every configuration asked for, in any round
        self.ids: dict = {}                  # number -> solve id (pools of format 1: a hash, made once)
        self.id = None                       # the first half of its solves' ids (format 2)

    def round(self, name: str) -> Round | None:
        return next((r for r in self.rounds if r.name == name), None)

    def find(self, name: str, n: int) -> Round | None:
        """The round a row or an attempt means. A request with an older date that arrives late (an import)
        can rename the round others have worked in: then the first one not started by `--again`, the
        first not done before others."""
        hit = None
        for r in self.rounds:
            if n in r.asked:
                if r.name == name:
                    return r
                if not r.again and (hit is None or hit.is_done(n)):
                    hit = r
        return hit

    def rounds_of(self, n: int) -> list:
        return [r for r in self.rounds if n in r.asked]

    def latest(self) -> list:
        """Its rounds, the newest first (by name: their date and time)."""
        return sorted(self.rounds, key=lambda r: r.name, reverse=True)

    def pend(self) -> int:
        """The solves with something left to run."""
        rs = self.rounds
        if len(rs) == 1:
            return rs[0].pend()
        out = 0
        for r in rs:
            out |= r.pend()
        return out


class Request:
    """What the engine keeps of a request."""

    __slots__ = ("id", "round", "again", "tags", "skey", "solves")

    def __init__(self, rid, req: dict, skey: str):
        self.id, self.round, self.again, self.skey = rid, req["round"], bool(req.get("again")), skey
        self.tags = frozenset(req.get("tags", []))
        self.solves = 0                      # how many it names


class _Done(Mapping):
    """The attempts that are done: is one, how many, and what is kept of each."""

    def __init__(self, work: "Work"):
        self._w = work

    def __contains__(self, attempt) -> bool:
        return attempt in self._w._records or self._w.is_done(attempt)

    def __len__(self) -> int:
        return self._w.n_done

    def __getitem__(self, attempt):
        return self._w._records[attempt]

    def __iter__(self):
        return iter(self._w._records)


class Work:
    """slim: of each done attempt keep a Done record (Mission Control); bits: keep none (runners); else its
    whole row (reports)."""

    def __init__(self, pool: Pool, *, read_results: bool = True, slim: bool = False, bits: bool = False):
        self.pool, self.slim, self.bits = pool, slim or bits, bits
        self.version = 0                     # +1 whenever requests or results change it
        self.epoch = 0                       # +1 whenever it is read from the start (its slots are others then)
        self._read(read_results)

    def _read(self, results: bool) -> int:
        """Read the pool from the start."""
        self._bindings = self.pool.uno_bindings()
        self._mine: set = set()              # attempts this process recorded (mark_done): not duplicates when read back
        self._reset()
        if self.bits and results:
            snapshot.load(self)
        n = self.load_requests()
        if results:
            self.read_results()
        return n

    def _reset(self) -> None:
        self.version += 1
        self.epoch += 1
        self.problems: dict = {}             # sha -> {"sha", "name", "paths": [..], "names": set()}
        self.configs = Configs()             # id -> {"label", "options", "preset_match"}
        self.settings: dict = {}             # key -> {"uno", "build", "time_limit", "threads"}
        self.slots: dict = {}                # (sha, settings key, repeat) -> Slot
        self._by_id: dict = {}               # Slot.id -> Slot (format 2)
        self.fmt = 1
        self.requests: list[Request] = []
        self.request_ids: list = []
        self._request_seen: set = set()      # the same ids, for membership (a list was quadratic)
        self._unread: set = set()            # the names of request files that could not be read
        self.rounds: set = set()             # every round named by a request
        self.errors: list = []
        self.n_solves = self.n_attempts = self.n_done = 0
        self.duplicates: dict = {}           # attempt -> extra row count
        self.snapshot = 0                    # how many were done in the newest snapshot (tres.core.snapshot)
        self.misfit = None                   # the snapshot that does not fit the pool
        self._records: dict = {}             # attempt -> what is kept of its first row
        self._orphans: dict = {}             # attempt -> (what its row says, what to keep): no request names it (yet)
        self._again: dict = {}               # attempt of these -> extra row count
        self._offsets: dict = {}
        self._headers: dict = {}
        self._unlinked: set = set()          # UNO labels of requests that no uno.d file links
        self._where: dict = {}               # a row's own words for its slot -> Slot
        self._ids: dict = {}                 # solve id -> (Slot, number), as far as asked for
        self._ids_at = -1
        self._dicts = (-1, {}, {})
        self.done = _Done(self)

    # ---- requests ----
    def load_requests(self) -> int:
        """Read request files not seen yet; return how many were new."""
        if self._unlinked and self._unlinked & set(self.pool.uno_bindings()):
            return max(1, self._read(True))                   # an UNO they name is linked now: their solves have other ids
        new = 0
        if not self.requests and self.pool.exists:
            self.fmt = self.pool.format
        for f in self.pool.request_files():
            if f.stem in self._request_seen:
                continue
            large = None
            try:                                              # if it cannot be read: again at the next look
                what = f"unreadable request {f.name}"
                req = json.loads(f.read_text())
                if req.get("configs_file"):
                    what = f"request {f.name}: its configurations cannot be read"
                    large = ConfigFile(self.pool.path("requests.d", req["configs_file"]))
            except (OSError, ValueError, sqlite3.Error, TypeError) as exc:
                self.errors = [*self.errors[-20:], f"{what}: {exc}"]
                self._unread.add(f.name)
                continue
            if f.name in self._unread and any(f"{rid}.json" > f.name for rid in self.request_ids):
                if large is not None:                         # later ones were read without it, and what they ask anew
                    large.close()                             # depends on it: from the start, all in their order
                return max(1, self._read(bool(self._offsets)))
            self.request_ids.append(f.stem)
            self._request_seen.add(f.stem)
            self._add(req, large)
            new += 1
        if new:
            self.version += 1
            self._where = {}
            self._adopt()
        return new

    def skey(self, st: dict) -> str:
        binding = self._bindings.get(st["uno"])
        if binding is None:
            self._bindings = self.pool.uno_bindings()
            binding = self._bindings.get(st["uno"])
        build = binding["build"] if binding else f"unlinked:{st['uno']}"
        return f"{build}|{float(st['time_limit']):g}|{int(st['threads'])}"

    @staticmethod
    def _items(req: dict):
        """(problem, config id, config, repeat) for every solve a request names: problems x configs
        x repeats, or exactly the `solves` it lists (a re-run: "repeats": 0, so older TRES, which
        knows no `solves`, expands nothing)."""
        if req.get("solves"):
            probs = {p["sha1"]: p for p in req["problems"]}
            for x in req["solves"]:
                p, c = probs.get(x["problem"]), req["configs"].get(x["config"])
                if p is not None and c is not None:
                    yield p, x["config"], c, int(x["repeat"])
            return
        for p in req["problems"]:
            for cid, c in req["configs"].items():
                for r in range(int(req.get("repeats", 1))):
                    yield p, cid, c, r

    def _parts(self, req: dict, mask_of, mask: Mask | None = None):
        """(problem, repeat, configurations) for what a request names; each (problem, repeat) once.
        mask: its configurations, when they are not in it (a large request)."""
        if req.get("solves"):
            lists: dict = {}
            for p, cid, _, r in self._items(req):
                lists.setdefault((p["sha1"], r), []).append(cid)
            for (sha, r), cids in lists.items():
                yield sha, r, mask_of(cids)
            return
        mask = mask_of(req["configs"]) if mask is None else mask
        for sha in dict.fromkeys(p["sha1"] for p in req["problems"]):
            for r in range(int(req.get("repeats", 1))):
                yield sha, r, mask

    @staticmethod
    def _asks(slot: Slot | None, req: dict, mask: Mask, memo: dict) -> Mask:
        """What a request asks anew in a slot: solves nobody asked for, or with `again` all it names."""
        if slot is None:
            return mask
        if req.get("again"):
            rd = slot.round(req["round"])
            had = NONE if rd is None else rd.asked
        else:
            had = slot.all
        if not had.count:
            return mask
        k = (id(mask), id(had))              # the problems of a request mostly have the same history
        if k not in memo:
            both = mask.value & had.value
            memo[k] = (mask if not both else Mask(mask.value & ~both), mask, had)
        return memo[k][0]

    def _add(self, req: dict, large: ConfigFile | None) -> None:
        st = req["settings"]
        skey = self.skey(st)
        build = skey.split("|", 1)[0]
        if build.startswith("unlinked:"):
            self._unlinked.add(st["uno"])
        self.settings.setdefault(skey, {"uno": st["uno"], "build": build, "time_limit": float(st["time_limit"]),
                                        "threads": int(st["threads"])})
        mask = self.configs.add_file(large) if large is not None else self.configs.add(req["configs"])
        for p in req["problems"]:
            rec = self.problems.setdefault(p["sha1"], {"sha": p["sha1"], "name": p["name"], "paths": [], "names": set()})
            if p["path"] not in rec["paths"]:
                rec["paths"].append(p["path"])
            rec["names"].add(p["name"])
        self.rounds.add(req["round"])
        no, me = len(self.requests), Request(req["id"], req, skey)
        self.requests.append(me)
        memo: dict = {}
        unions: dict = {}
        for sha, repeat, mask in self._parts(req, self.configs.known, mask):
            if not mask.count:
                continue
            key = (sha, skey, repeat)
            slot = self.slots.get(key)
            part = self._asks(slot, req, mask, memo)
            if slot is None:
                slot = self.slots[key] = Slot(sha, skey, repeat)
                if self.fmt >= 2:
                    slot.id = slot_id(sha, skey, repeat)
                    if self._by_id.setdefault(slot.id, slot) is not slot:
                        raise PoolError(f"two problems of this pool have the same short id ({slot.id}): put one of them into another pool")
            slot.named.append((no, mask))
            me.solves += mask.count
            if not part.count:
                continue
            rd = slot.round(req["round"])
            if rd is None:
                rd = Round(slot, req["round"], me.again)
                slot.rounds.append(rd)
            rd.ask(part)
            self.n_attempts += part.count
            if not slot.all.count:
                slot.all = part
                self.n_solves += part.count
            else:
                k = (id(slot.all), id(part))
                if k not in unions:
                    unions[k] = (Mask(slot.all.value | part.value), slot.all, part)
                self.n_solves += unions[k][0].count - slot.all.count
                slot.all = unions[k][0]

    def new_count(self, req: dict, configs_file=None) -> int:
        """How many solves a request would give a new attempt (nothing is changed). configs_file: the
        configurations of a large one."""
        skey, memo, n = self.skey(req["settings"]), {}, 0
        sizes: dict = {}

        def known(cids):
            m = self.configs.known(cids)
            sizes[id(m)] = (len(set(cids)), m)
            return m
        mask = None
        if configs_file is not None:
            f = ConfigFile(configs_file)
            mask = self.configs.known_file(f)
            sizes[id(mask)] = (len(f), mask)
            f.close()
        for sha, repeat, mask in self._parts(req, known, mask):
            n += sizes[id(mask)][0] - mask.count + self._asks(self.slots.get((sha, skey, repeat)), req, mask, memo).count
        return n

    def new_solves(self, req: dict) -> list[str]:
        """Their ids."""
        skey, out, seen = self.skey(req["settings"]), [], set()
        for p, cid, c, r in self._items(req):
            if (p["sha1"], cid, r) in seen:
                continue
            seen.add((p["sha1"], cid, r))
            slot, n = self.slots.get((p["sha1"], skey, r)), self.configs.number(cid)
            if slot is not None and n is not None and n in slot.all:
                rd = slot.round(req["round"])
                if not req.get("again") or (rd is not None and n in rd.asked):
                    continue
            out.append(solve_id(p["sha1"], c["options"], skey, r, self.fmt))
        return out

    # ---- solves and their ids ----
    def sid(self, slot: Slot, n: int) -> str:
        if self.fmt >= 2:
            return slot.id + self.configs.cid(n)
        s = slot.ids.get(n)
        if s is None:
            s = slot.ids[n] = sys.intern(solve_id(slot.sha, self.configs.at(n)["options"], slot.skey, slot.repeat))
            self._ids[s] = (slot, n)
        return s

    def place(self, sid: str):
        """(Slot, configuration number) of a solve, or None if the pool has no such solve."""
        if self.fmt >= 2:
            slot, n = self._by_id.get(sid[:12]), self.configs.number(sid[12:])
            return (slot, n) if slot is not None and n is not None and n in slot.all else None
        hit = self._ids.get(sid)
        if hit is None and self._ids_at != len(self.requests) and self.n_solves <= FIND_MAX:
            for s in self.slots.values():
                for n in s.all:
                    self.sid(s, n)
            self._ids_at = len(self.requests)
            hit = self._ids.get(sid)
        return hit

    def locate(self, attempt: str):
        """(Round, configuration number) of an attempt, or None."""
        sid, _, name = attempt.partition("@")
        p = self.place(sid)
        if p is None:
            return None
        rd = p[0].find(name, p[1]) if name in self.rounds else None      # (a round no request read so far names: not yet)
        return None if rd is None else (rd, p[1])

    def is_done(self, attempt: str) -> bool:
        p = self.locate(attempt)
        return p is not None and p[0].is_done(p[1])

    def record(self, slot: Slot, n: int) -> dict:
        """A solve as a record."""
        named = [self.requests[no] for no, mask in slot.named if n in mask]
        return {"id": self.sid(slot, n), "problem": slot.sha, "config": self.configs.cid(n), "settings": slot.skey,
                "repeat": slot.repeat, "tags": set().union(*(r.tags for r in named)),
                "rounds": [r.name for r in slot.rounds_of(n)], "requests": [r.id for r in named]}

    def left_in(self, slot_id: str, rnd: str, lo: str, hi: str) -> int:
        """How many attempts of a round of a slot, their configurations' ids between two, are not done (format 2)."""
        slot = self._by_id.get(slot_id)
        r = None if slot is None else slot.round(rnd)
        return 0 if r is None else bits.count(r.pend() & self.configs.between(lo, hi))

    def is_pending(self, sid: str) -> bool:
        """Whether a solve has an attempt left to run."""
        p = self.place(sid)
        return p is not None and any(not r.is_done(p[1]) for r in p[0].rounds_of(p[1]))

    def solve(self, sid: str) -> dict | None:
        p = self.place(sid)
        return None if p is None else self.record(*p)

    def _by_hand(self) -> tuple[dict, dict]:
        if self._dicts[0] != len(self.requests):
            if self.n_solves > BY_HAND:
                raise PoolError(f"{self.n_solves:,} solves are too many to list one by one (at most {BY_HAND:,})")
            solves, attempts = {}, {}
            for slot in self.slots.values():
                for n in slot.all:
                    r = self.record(slot, n)
                    solves[r["id"]] = r
                    for name in r["rounds"]:
                        attempts[sys.intern(f"{r['id']}@{name}")] = (r["id"], name)
            self._dicts = (len(self.requests), solves, attempts)
        return self._dicts[1:]

    @property
    def solves(self) -> dict:
        return self._by_hand()[0]

    @property
    def attempts(self) -> dict:
        return self._by_hand()[1]

    def pending(self) -> list[str]:
        """Every attempt to run."""
        if self.n_attempts - self.n_done > BY_HAND:
            raise PoolError(f"{self.n_attempts - self.n_done:,} solves are too many to list one by one (at most {BY_HAND:,})")
        return [f"{self.sid(rd.slot, n)}@{rd.name}" for s in self.slots.values() for rd in s.rounds for n in bits.ones(rd.pend())]

    # ---- results ----
    def _record(self, row: dict):
        if not self.slim:
            return row
        g = row.get
        return Done(sys.intern(g("category") or ""), bool(g("rewritten")), _num(g("cpu_time")),
                    _num(g("solve_time")), _num(g("wall_time")), _num(g("proc_cpu_time")), g("finished") or "",
                    sys.intern(g("node") or ""), sys.intern(g("job") or ""))

    def _row_place(self, said: tuple):
        """(Round, number) for what a row says of itself: problem, UNO build, time limit, threads,
        repeat, configuration, round."""
        key = said[:5]
        slot = self._where.get(key)
        if slot is None:
            try:
                slot = self.slots.get((key[0], f"{key[1]}|{float(key[2]):g}|{int(float(key[3]))}", int(float(key[4]))))
            except (TypeError, ValueError):
                slot = None
            if slot is None:
                return None
            self._where[key] = slot
        n = self.configs.number(said[5])
        rd = slot.find(said[6], n) if n is not None and said[6] in self.rounds else None
        return None if rd is None else (rd, n)

    def _adopt(self) -> None:
        """Requests arrived: rows read before the request that names them."""
        for a, (said, rec) in list(self._orphans.items()):
            p = self._row_place(said) if said else self.locate(a)
            if p is not None:
                del self._orphans[a]
                more = self._again.pop(a, 0)
                if p[0].mark(p[1]):
                    self.n_done += 1
                    if not self.bits:
                        self._records[a] = rec
                else:
                    more += 1
                if more:
                    self.duplicates[a] = self.duplicates.get(a, 0) + more

    def mark_done(self, attempt: str, row: dict) -> bool:
        """A row this process wrote itself (a runner's finished solve); False if already done."""
        p = self.locate(attempt)
        if p is None or not p[0].mark(p[1]):
            return False
        self.n_done += 1
        self.version += 1
        if not self.bits:
            self._records[attempt] = self._record(row)
        self._mine.add(attempt)
        return True

    def read_results(self, on_row=None) -> list:
        """Read rows added to any results file since the last call. Returns the new rows (slim: the
        attempts that became done, without duplicates; bits: how many did); `on_row(row)` is called with
        each new row as a dict, so callers can aggregate without keeping them."""
        new_rows, before = [], self.n_done
        for f in self.pool.results_files():
            off = self._offsets.get(f, 0)
            try:
                size = f.stat().st_size
            except OSError:
                continue
            if size <= off:
                continue
            state = {"tail": size - off}
            lines = _complete_lines(f, off, size, state)              # streamed, a block at a time
            rows = csv.reader(lines)
            if f not in self._headers:
                if off:                                   # read on from a snapshot
                    with open(f, newline="") as fh:
                        first = next(csv.reader(fh), None)
                else:
                    first = next(rows, None)
                if first is None:
                    continue
                self._headers[f] = (first, self._columns(first))
            header, (ia, say) = self._headers[f]
            width = len(header)
            if self.fmt >= 2 and self.bits and ia == 0 and on_row is None:
                self._first_column(lines, width)
                self._offsets[f] = size - state["tail"]
                continue
            say = None if self.fmt >= 2 else say
            for vals in rows:
                if len(vals) != width or ia is None or not vals[ia]:
                    continue
                a = vals[ia]
                row = None if self.bits and on_row is None else dict(zip(header, vals))
                if a in self._mine:               # this process's own row, read back from its file
                    self._mine.discard(a)
                    if on_row is not None:
                        on_row(row)
                    continue
                said = tuple(vals[i] for i in say) if say else None
                p = self._row_place(said) if say else self.locate(a)
                if p is None:                     # no request names it (yet)
                    self._orphan(a, said, None if self.bits else self._record(row))
                elif p[0].mark(p[1]):
                    self.n_done += 1
                    a = sys.intern(a) if not self.bits else a
                    if not self.bits:
                        self._records[a] = self._record(row)
                    if not self.bits:
                        new_rows.append(a if self.slim else row)
                else:
                    self.duplicates[a] = self.duplicates.get(a, 0) + 1
                    if not self.slim:
                        new_rows.append(row)
                if on_row is not None:
                    on_row(row)
            self._offsets[f] = size - state["tail"]    # up to the last complete line
        if self.n_done != before:
            self.version += 1
            snapshot.maybe(self)
        return self.n_done - before if self.bits else new_rows

    def _orphan(self, attempt: str, said, record) -> None:
        if attempt in self._orphans:
            self._again[attempt] = self._again.get(attempt, 0) + 1
        elif len(self._orphans) < ORPHANS_MAX:
            self._orphans[sys.intern(attempt)] = (said, record)

    def _first_column(self, lines, width: int) -> None:
        """Rows of which only the attempt matters (a runner's): several times as fast. A line counts only if
        it is a whole row: one with quotes goes to the csv reader, with the lines it may go on over."""
        commas = width - 1
        mine, locate = self._mine, self.locate
        for line in lines:
            if '"' in line:
                vals = next(csv.reader(itertools.chain([line], lines)), [])
                if len(vals) != width:
                    continue
                a = vals[0]
            elif line.count(",") != commas:
                continue
            else:
                a = line[:line.index(",")]
            if not a:
                continue
            if a in mine:
                mine.discard(a)
                continue
            p = locate(a)
            if p is None:
                self._orphan(a, None, None)
            elif p[0].mark(p[1]):
                self.n_done += 1
            else:
                self.duplicates[a] = self.duplicates.get(a, 0) + 1

    @staticmethod
    def _columns(header: list):
        """Where a results file says its attempts, and what places them."""
        at = {k: i for i, k in enumerate(header)}
        keys = ("problem_sha", "uno_build", "time_limit", "threads", "repeat", "config_id", "round")
        return at.get("attempt"), tuple(at[k] for k in keys) if all(k in at for k in keys) else None

"""What finished, in a database: an SQLite file per pool and machine, so that Mission Control and the reports need
not hold a pool's results in memory (plans/database.md).

The result files stay the truth, each with its one writer. The index is made from them alone: each batch of rows
and how far into the file it goes are saved in one transaction, so a process killed at any moment loses and repeats
nothing, and several processes (two helpers, a report) may read new rows into the same file at once. It can be
deleted at any time; it is then made again (about 100,000 rows a second).

It lies on a disk of this machine, never on one that machines share (SQLite is slow and unsafe there):
$TRES_INDEX_DIR, else ~/.tres/index if the home directory is on a local disk, else /tmp/tres-<uid>/index.

  solve    each solve that finished: its newest round's first row (slot, configuration) -> outcome, times, when
  slot     a problem in a comparability group (UNO build, time limit, threads, CPU model), with a repeat
  tally    per group and configuration: how many problems, outcomes, summed times: what the Results tab ranks
  prob     per group and problem: how many configurations have a result, how many solved it

In a tally a (problem, configuration) counts once: of its repeats the one with the newest round, then the first.
Stdlib only.
"""
from __future__ import annotations

import calendar
import collections
import csv
import functools
import itertools
import json
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

from .pool import Pool, pool_key

SCHEMA = 1
CATS = ("solved", "unsolved", "timeout", "invalid", "crash")
_CAT = {c: i for i, c in enumerate(CATS)}
BATCH = 5_000                 # rows per transaction
LOCAL_DISKS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "overlay", "apfs", "hfs"}

TABLES = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v);
CREATE TABLE IF NOT EXISTS src(no INTEGER PRIMARY KEY, name TEXT UNIQUE, off INTEGER, header TEXT);
CREATE TABLE IF NOT EXISTS grp(no INTEGER PRIMARY KEY, key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS slot(no INTEGER PRIMARY KEY, grp INTEGER, sha TEXT, skey TEXT, repeat INTEGER, UNIQUE(grp, sha, repeat));
CREATE TABLE IF NOT EXISTS round(no INTEGER PRIMARY KEY, name TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS solve(slot INTEGER, cid INTEGER, round INTEGER, cat INTEGER, rewritten INTEGER, cpu REAL, solve REAL, wall REAL,
                                 fin INTEGER, src INTEGER, PRIMARY KEY(slot, cid)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS solve_fin ON solve(cat, fin);
CREATE TABLE IF NOT EXISTS tally(grp INTEGER, cid INTEGER, n INTEGER, c0 INTEGER, c1 INTEGER, c2 INTEGER, c3 INTEGER, c4 INTEGER, rewritten INTEGER,
                                 cpu REAL, solve REAL, wall REAL, PRIMARY KEY(grp, cid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS prob(grp INTEGER, sha TEXT, name TEXT, n INTEGER, solved INTEGER, PRIMARY KEY(grp, sha)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS total(cat INTEGER PRIMARY KEY, n INTEGER);
"""


def _filesystem(path: Path) -> str:
    """The kind of disk a path is on ("" if that cannot be told)."""
    best, kind = "", ""
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            _, at, fs = line.split()[:3]
            at = at.replace("\\040", " ")
            if (str(path) + "/").startswith(at.rstrip("/") + "/") and len(at) >= len(best):
                best, kind = at, fs
    except (OSError, ValueError):
        pass
    return kind


def index_dir() -> Path | None:
    """Where this machine's indexes lie (made if needed), or None: no local disk is safe to use."""
    given = os.environ.get("TRES_INDEX_DIR")
    tries = [Path(given).expanduser()] if given else [Path.home() / ".tres" / "index"] + [
        Path(d) / f"tres-{os.getuid()}" / "index" for d in ("/tmp", "/var/tmp")]
    for d in tries:
        top = d
        while not top.exists():
            top = top.parent
        kind = _filesystem(top.resolve())
        if not given and kind and kind not in LOCAL_DISKS:
            continue
        try:
            for x in ([d.parent, d] if d.parent.name.startswith("tres-") else [d]):
                x.mkdir(mode=0o700, parents=True, exist_ok=True)
                st = os.lstat(x)
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                    raise OSError(f"{x} is not this user's folder")
            os.chmod(d, 0o700)
            return d
        except OSError:
            continue
    return None


def group_key(row: dict) -> str:
    """What makes solves comparable: the same UNO build, time limit, threads and CPU model."""
    try:
        tl = float(row.get("time_limit") or "")
    except ValueError:
        return "?"
    return f"{row.get('uno_build')}|{tl:g}|{row.get('threads')}|{row.get('cpu_model')}"


def _num(v: str):
    try:
        return float(v) if v else None
    except ValueError:
        return None


@functools.lru_cache(maxsize=64)
def _day(text: str) -> int:
    return calendar.timegm(time.strptime(text, "%Y-%m-%d"))


def _when(text: str) -> int:
    """2026-12-07T03:33:46Z as seconds (0 if it is something else)."""
    try:
        return _day(text[:10]) + 3600 * int(text[11:13]) + 60 * int(text[14:16]) + int(text[17:19])
    except ValueError:
        return 0


class Index:
    """A pool's finished solves. Open it, then sync() to read the rows that are new."""

    def __init__(self, pool: Pool, path: Path | str | None = None):
        self.pool = pool
        if path is None:
            d = index_dir()
            path = ":memory:" if d is None else d / f"{pool_key(pool.root)}.db"
        self.path = str(path)
        self._lock = threading.RLock()
        self._open()

    # ---- the file ----
    def _identity(self) -> str:
        m = self.pool.meta()
        return json.dumps([SCHEMA, str(self.pool.root), m.get("created"), m.get("seed")])

    def _connect(self) -> None:
        self.db = sqlite3.connect(self.path, timeout=60, isolation_level=None, check_same_thread=False)
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA cache_size=-32768;")

    def _open(self, again: bool = False) -> None:
        try:
            self._connect()
            self.db.execute("BEGIN IMMEDIATE")
            for stmt in TABLES.split(";"):
                if stmt.strip():
                    self.db.execute(stmt)
            was = self.meta("identity")
            if was is None:
                self.db.execute("INSERT INTO meta VALUES('identity', ?), ('version', 0)", (self._identity(),))
            self.db.execute("COMMIT")
            fits = was is None or was == self._identity()
        except sqlite3.DatabaseError:                   # damaged, or not a database
            if again:
                raise
            fits = False
        if not fits:                                    # another pool's, or an older TRES's: made again
            self.db.close()
            self._remove()
            return self._open(True)
        if self.path != ":memory:":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        self._groups: dict = {}                         # key -> its number
        self._slots: dict = {}                          # (group, sha, repeat) -> its number
        self._siblings: dict = {}                       # (group, sha) -> [(repeat, slot number)]
        self._rounds: dict = {}                         # name -> its number
        self._names: dict = {}                          # number -> name
        self._seen = None                               # the version this process last read or made

    def _remove(self) -> None:
        for x in ("", "-wal", "-shm"):
            try:
                os.unlink(self.path + x)
            except OSError:
                pass

    def close(self, remove: bool = False) -> None:
        with self._lock:
            self.db.close()
            if remove:
                self._remove()

    def meta(self, k: str):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return None if r is None else r[0]

    @property
    def version(self) -> int:
        """Changes whenever what the index holds does."""
        return self.q1("SELECT v FROM meta WHERE k='version'")[0]

    def q(self, sql: str, args=()) -> list:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    def q1(self, sql: str, args=()):
        with self._lock:
            return self.db.execute(sql, args).fetchone()

    # ---- reading the result files ----
    def behind(self) -> tuple[int, int]:
        """(bytes read, bytes there are) of the result files."""
        off = dict(self.q("SELECT name, off FROM src"))
        have = there = 0
        for f in self.pool.results_files():
            try:
                size = f.stat().st_size
            except OSError:
                continue
            have, there = have + min(size, off.get(f.name, 0)), there + size
        return have, there

    def sync(self, budget: float | None = None) -> bool:
        """Read the rows that are new, for at most `budget` seconds; whether that was all of them."""
        end = None if budget is None else time.monotonic() + budget
        for f in self.pool.results_files():
            while True:
                with self._lock:                        # (given back between batches: questions are answered meanwhile)
                    n = self._batch(f)
                if n is None:                           # a file is shorter than it was: read everything again
                    return self.sync(budget)
                if not n:
                    break
                if end is not None and time.monotonic() >= end:
                    return False
        return True

    def _batch(self, f: Path):
        """One transaction: the next rows of a file. -> bytes read (0: none are new), None: start again."""
        db = self.db
        try:
            size = f.stat().st_size
        except OSError:
            return 0
        got = db.execute("SELECT off FROM src WHERE name=?", (f.name,)).fetchone()
        if got is not None and size == got[0]:
            return 0
        db.execute("BEGIN IMMEDIATE")
        try:
            got = db.execute("SELECT no, off, header FROM src WHERE name=?", (f.name,)).fetchone()    # (another process may have read on)
            no, off, header = got or (None, 0, None)
            if self.meta("version") != self._seen:      # another process has read rows: slots of its own, maybe
                self._slots, self._siblings = {}, {}
            if size < off:
                db.execute("ROLLBACK")
                db.close()
                self._remove()
                self._open()
                return None
            read = 0

            def lines():                                # the csv reader takes a line at a time, more only within a row:
                nonlocal read                           # after a row, `read` is where the next one starts
                fh.seek(off)
                for raw in fh:
                    if not raw.endswith(b"\n"):
                        return                          # a row being written
                    read += len(raw)
                    yield raw.decode("utf-8", "replace")
            with open(f, "rb") as fh:
                rows = csv.reader(lines())
                if header is None:
                    header = next(rows, None)
                    if header is None:
                        db.execute("ROLLBACK")
                        return 0
                    no = db.execute("INSERT INTO src(name, off, header) VALUES(?, 0, ?)", (f.name, json.dumps(header))).lastrowid
                else:
                    header = json.loads(header)
                new = self._take(itertools.islice(rows, BATCH), header, no)
            if not read:
                db.execute("ROLLBACK")
                return 0
            db.execute("UPDATE src SET off=? WHERE no=?", (off + read, no))
            if new:
                db.execute("UPDATE meta SET v=v+1 WHERE k='version'")
            self._seen = self.meta("version")
            db.execute("COMMIT")
            return read
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            self._groups, self._slots, self._siblings, self._rounds, self._names = {}, {}, {}, {}, {}
            raise

    # ---- numbers for names ----
    def _no(self, table: str, name: str, kept: dict) -> int:
        n = kept.get(name)
        if n is None:
            col = "key" if table == "grp" else "name"
            got = self.db.execute(f"SELECT no FROM {table} WHERE {col}=?", (name,)).fetchone()
            n = got[0] if got else self.db.execute(f"INSERT INTO {table}({col}) VALUES(?)", (name,)).lastrowid
            kept[name] = n
        return n

    def _slot(self, grp: int, sha: str, skey: str, repeat: int, name: str) -> int:
        k = (grp, sha, repeat)
        n = self._slots.get(k)
        if n is None:
            got = self.db.execute("SELECT no FROM slot WHERE grp=? AND sha=? AND repeat=?", k).fetchone()
            n = got[0] if got else self.db.execute("INSERT INTO slot(grp, sha, skey, repeat) VALUES(?,?,?,?)", (grp, sha, skey, repeat)).lastrowid
            self.db.execute("INSERT OR IGNORE INTO prob VALUES(?,?,?,0,0)", (grp, sha, name))
            self._slots[k] = n
            self._siblings[(grp, sha)] = self.db.execute("SELECT repeat, no FROM slot WHERE grp=? AND sha=? ORDER BY repeat", (grp, sha)).fetchall()
        return n

    def round_name(self, n: int) -> str:
        if n not in self._names:
            self._names.update(self.q("SELECT no, name FROM round"))
        return self._names[n]

    def cell(self, grp: int, sha: str, cid: int):
        """The solve that stands for a problem and a configuration in a group: (round's name, repeat, then
        the solve's columns from cat on), or None."""
        best = None
        for repeat, slot in self.siblings(grp, sha):
            r = self.q1("SELECT round, cat, rewritten, cpu, solve, wall FROM solve WHERE slot=? AND cid=?", (slot, cid))
            if r is not None and (best is None or self.round_name(r[0]) > best[0]):
                best = (self.round_name(r[0]), repeat, *r[1:])
        return best

    def siblings(self, grp: int, sha: str) -> list:
        s = self._siblings.get((grp, sha))
        if s is None:
            s = self._siblings[(grp, sha)] = self.q("SELECT repeat, no FROM slot WHERE grp=? AND sha=? ORDER BY repeat", (grp, sha))
        return s

    def _take(self, rows, header: list, src: int) -> int:
        """Rows into the tables; how many changed something."""
        at = {k: i for i, k in enumerate(header)}
        if not {"problem_sha", "config_id"} <= set(at):
            return 0
        cols = [at.get(k, len(header)) for k in ("problem_sha", "config_id", "repeat", "round", "uno_build", "time_limit", "threads", "cpu_model", "problem", "category",
                                                 "rewritten", "finished", "timed_out", "optimization_status", "cpu_time", "proc_cpu_time", "solve_time", "wall_time")]
        width, places, rounds, new = len(header), {}, {}, []
        for v in rows:
            if len(v) != width:
                continue
            v.append("")                                # (a column the file does not have)
            sha, cid, rep, name, build, tl, threads, cpu, problem, cat, rew, fin, out, status, t_cpu, t_proc, t_solve, t_wall = [v[i] for i in cols]
            try:
                k = (build, tl, threads, cpu, sha, rep)
                hit = places.get(k)
                if hit is None:
                    if not sha:
                        continue
                    limit, repeat = float(tl or 0), int(float(rep or 0))
                    grp = self._no("grp", group_key({"time_limit": tl, "uno_build": build, "threads": threads, "cpu_model": cpu}), self._groups)
                    hit = places[k] = (grp, self._slot(grp, sha, f"{build}|{limit:g}|{threads}", repeat, problem or sha[:8]), limit)
                grp, slot, limit = hit
                cid = int(cid, 16)
            except ValueError:
                continue
            rnd = rounds.get(name)
            if rnd is None:
                rnd = rounds[name] = self._no("round", name, self._rounds)
            # what classify.charged_time charges, for each of TIME_SOURCES
            wall = _num(t_wall)
            if out in ("1", "True") or "time limit" in status.lower():
                cpu = solve = limit
            else:
                cpu, solve, other = _num(t_cpu), _num(t_solve), min(limit if wall is None else wall, limit)
                cpu = _num(t_proc) if cpu is None else cpu
                cpu, solve = other if cpu is None else cpu, other if solve is None else solve
            new.append((slot, cid, rnd, _CAT.get(cat, 4), 1 if rew else 0, cpu, solve, limit if wall is None else wall, _when(fin), src, grp, sha))
        if not new:
            return 0
        cur = self.db.cursor()
        tally: dict = {}                                # (group, configuration) -> changes
        prob: dict = collections.defaultdict(lambda: [0, 0])                     # (group, problem) -> changes
        total = collections.Counter()

        def count(grp, sha, cid, cell, sign):
            t = tally.get((grp, cid))
            if t is None:
                t = tally[(grp, cid)] = [0] * 7 + [0.0] * 3
            cat, rewritten, cpu, solve, wall = cell
            t[0] += sign
            t[1 + cat] += sign
            t[6] += sign * rewritten
            t[7] += sign * cpu
            t[8] += sign * solve
            t[9] += sign * wall
            p = prob[(grp, sha)]
            p[0] += sign
            p[1] += sign * (cat == 0)
        insert = "INSERT OR IGNORE INTO solve VALUES(?,?,?,?,?,?,?,?,?,?)"
        cur.execute("SAVEPOINT batch")
        before = self.db.total_changes
        plain = all(len(self._siblings[(x[10], x[11])]) == 1 for x in new)
        if plain:
            cur.executemany(insert, (x[:10] for x in new))
        if plain and self.db.total_changes - before == len(new):                 # as nearly always: all of them finished for the first time
            for x in new:
                total[x[3]] += 1
                count(x[10], x[11], x[1], x[3:8], 1)
            changed = len(new)
        else:
            cur.execute("ROLLBACK TO batch")
            changed = self._one_by_one(cur, insert, new, count, total)
        cur.execute("RELEASE batch")
        cols = "n, c0, c1, c2, c3, c4, rewritten, cpu, solve, wall"
        cur.executemany(f"INSERT INTO tally(grp, cid, {cols}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET "
                        + ", ".join(f"{c}={c}+excluded.{c}" for c in cols.split(", ")), [(g, k, *t) for (g, k), t in tally.items()])
        cur.executemany("UPDATE prob SET n=n+?, solved=solved+? WHERE grp=? AND sha=?", [(a, b, g, s) for (g, s), (a, b) in prob.items()])
        cur.executemany("INSERT INTO total VALUES(?,?) ON CONFLICT DO UPDATE SET n=n+excluded.n", list(total.items()))
        return changed

    def _one_by_one(self, cur, insert: str, new: list, count, total) -> int:
        """Rows some of which are of solves that had finished before, or of problems with several repeats."""
        changed = 0
        for slot, cid, rnd, *cell, fin, src, grp, sha in new:
            many = len(self._siblings[(grp, sha)]) > 1
            before = self.cell(grp, sha, cid) if many else None
            cur.execute(insert, (slot, cid, rnd, *cell, fin, src))
            old = None
            if cur.rowcount != 1:                       # it has finished before: only a newer round replaces that
                old = cur.execute("SELECT round, cat, rewritten, cpu, solve, wall FROM solve WHERE slot=? AND cid=?", (slot, cid)).fetchone()
                if self.round_name(rnd) <= self.round_name(old[0]):
                    continue
                cur.execute("UPDATE solve SET round=?, cat=?, rewritten=?, cpu=?, solve=?, wall=?, fin=?, src=? WHERE slot=? AND cid=?",
                            (rnd, *cell, fin, src, slot, cid))
            changed += 1
            total[cell[0]] += 1
            if old is not None:
                total[old[1]] -= 1
            if not many:
                if old is not None:
                    count(grp, sha, cid, old[1:], -1)
                count(grp, sha, cid, cell, 1)
            else:
                after = self.cell(grp, sha, cid)
                if before != after:
                    if before is not None:
                        count(grp, sha, cid, before[2:], -1)
                    count(grp, sha, cid, after[2:], 1)
        return changed

    # ---- what it knows ----
    def outcomes(self) -> dict:
        """How many solves ended how (each by its newest round)."""
        return {CATS[k]: n for k, n in self.q("SELECT cat, n FROM total ORDER BY cat") if n}

    def mean_wall(self):
        """(mean seconds a solve took, of how many), or None."""
        n, s = self.q1("SELECT sum(n), sum(wall) FROM tally")
        return (s / n, n) if n else None

    def newest(self, n: int, offset: int = 0, cat: str | None = None) -> list:
        """Finished solves, the newest first: (sha, settings key, repeat, configuration id, outcome, when)."""
        cats = range(len(CATS)) if cat is None else [CATS.index(cat)]
        part = "SELECT slot, cid, cat, fin FROM (SELECT slot, cid, cat, fin FROM solve WHERE cat={} ORDER BY fin DESC, slot DESC, cid DESC LIMIT {})"
        sql = " UNION ALL ".join(part.format(k, n + offset) for k in cats)
        return [(sha, skey, rep, f"{cid:012x}", CATS[k], fin) for sha, skey, rep, cid, k, fin in self.q(
            f"SELECT s.sha, s.skey, s.repeat, x.cid, x.cat, x.fin FROM ({sql}) x JOIN slot s ON s.no=x.slot ORDER BY x.fin DESC, x.slot DESC, x.cid DESC LIMIT ? OFFSET ?", (n, offset))]

    def runner_of(self, sha: str, skey: str, repeat: int, cid: str) -> str | None:
        """The runner (its results file) whose row stands for a solve."""
        r = self.q1("SELECT f.name FROM solve x JOIN slot s ON s.no=x.slot JOIN src f ON f.no=x.src WHERE s.sha=? AND s.skey=? AND s.repeat=? AND x.cid=?",
                    (sha, skey, repeat, int(cid, 16)))
        return None if r is None else r[0][:-len(".csv")]

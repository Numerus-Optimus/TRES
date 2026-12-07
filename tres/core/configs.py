"""A pool's configurations, numbered: every set of configurations in the engine is bits by these numbers
(tres/core/bits.py). Numbers are this process's own, given as requests are read: nothing on disk may hold one.
Reads like the dict id -> {"label", "options", "preset_match"} that it is for the rest of TRES.

A request with up to LARGE configurations has them in its JSON. A larger one has them in an SQLite file beside
it, requests.d/<id>.db, written once (ConfigWriter) and then only read, by any number of processes on any number
of nodes (ConfigFile). In memory such a file costs 12 bytes a configuration: their ids, sorted.

  config(seq INTEGER PRIMARY KEY, label, options, preset)      in the order they were written
  ids(cid BLOB, seq BLOB)      one row: the ids, sorted (64-bit little-endian), and where each is (32-bit)

Stdlib only.
"""
from __future__ import annotations

import collections
import json
import os
import sqlite3
import sys
import urllib.parse
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Mapping

from . import bits

LARGE = 5_000                 # a request with more configurations than this has them in a file


def _blob(a: array) -> bytes:
    if sys.byteorder != "little":
        a = array(a.typecode, a)
        a.byteswap()
    return a.tobytes()


def _array(code: str, blob: bytes) -> array:
    a = array(code)
    a.frombytes(blob)
    if sys.byteorder != "little":
        a.byteswap()
    return a


class ConfigWriter:
    """Writes a file of configurations at `path` (a temporary name: the caller puts it in place)."""

    BATCH = 10_000

    def __init__(self, path):
        self.path = str(path)
        self._db = sqlite3.connect(self.path, isolation_level=None)
        self._db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA locking_mode=EXCLUSIVE;"
                               "CREATE TABLE config(seq INTEGER PRIMARY KEY, label TEXT, options TEXT NOT NULL, preset TEXT);"
                               "CREATE TABLE ids(cid BLOB, seq BLOB); BEGIN;")
        self._cids = array("Q")
        self._rows: list = []

    def add(self, cid: str, options: dict, label: str | None, preset: str) -> None:
        self._rows.append((len(self._cids), label, json.dumps(options, sort_keys=True, default=str), preset))
        self._cids.append(int(cid, 16))
        if len(self._rows) >= self.BATCH:
            self._flush()

    def _flush(self) -> None:
        self._db.executemany("INSERT INTO config VALUES(?,?,?,?)", self._rows)
        self._rows = []

    def close(self) -> int:
        """Finish the file; how many different configurations it has (a repeated one counts once)."""
        self._flush()
        cids, ids, seqs = self._cids, array("Q"), array("I")
        for i in sorted(range(len(cids)), key=cids.__getitem__):
            if ids and cids[i] == ids[-1]:
                a, b = (self._db.execute("SELECT options FROM config WHERE seq=?", (k,)).fetchone()[0] for k in (seqs[-1], i))
                if a != b:
                    raise ValueError(f"two configurations have the same id {cids[i]:012x}: {a} and {b}; put one of them into another request")
                self._db.execute("DELETE FROM config WHERE seq=?", (i,))
                continue
            ids.append(cids[i])
            seqs.append(i)
        self._db.execute("INSERT INTO ids VALUES(?,?)", (_blob(ids), _blob(seqs)))
        self._db.execute("COMMIT")
        self._db.close()
        return len(ids)

    def abandon(self) -> None:
        self._db.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


class ConfigFile:
    """A file of configurations, read. Configuration i is the one with the i-th smallest id."""

    KEEP = 4_096              # configurations remembered

    def __init__(self, path):
        self.path = str(path)
        self._db = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(self.path))}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        cid, seq = self._db.execute("SELECT cid, seq FROM ids").fetchone()
        self.ids, self._seq = _array("Q", cid), _array("I", seq)
        self._kept: collections.OrderedDict = collections.OrderedDict()

    def __len__(self) -> int:
        return len(self.ids)

    def find(self, cid: str):
        try:
            x = int(cid, 16)
        except ValueError:
            return None
        i = bisect_left(self.ids, x)
        return i if i < len(self.ids) and self.ids[i] == x and len(cid) == 12 else None

    def cid(self, i: int) -> str:
        return f"{self.ids[i]:012x}"

    @staticmethod
    def _record(label, options, preset) -> dict:
        from .pool import config_label
        options = json.loads(options)
        return {"label": config_label(options, label), "options": options, "preset_match": preset}

    def record(self, i: int) -> dict:
        r = self._kept.get(i)
        if r is None:
            r = self._kept[i] = self._record(*self._db.execute("SELECT label, options, preset FROM config WHERE seq=?", (self._seq[i],)).fetchone())
            if len(self._kept) > self.KEEP:
                self._kept.popitem(last=False)
        return r

    def labelled(self, text: str) -> list:
        """Those whose label contains a text (in lower case)."""
        hit = {q for q, in self._db.execute("SELECT seq FROM config WHERE instr(lower(label), ?)", (text,))}
        return [i for i, s in enumerate(self._seq) if s in hit] if hit else []

    def records(self):
        """(i, record) of them all, in the order they were written (which is quick)."""
        at = array("I", bytes(4 * (max(self._seq, default=-1) + 1)))
        for i, s in enumerate(self._seq):
            at[s] = i
        for seq, *rest in self._db.execute("SELECT seq, label, options, preset FROM config ORDER BY seq"):
            yield at[seq], self._record(*rest)

    def close(self) -> None:
        self._db.close()


def _common(a: array, b: array):
    """(i, j) with a[i] == b[j], both sorted."""
    i = j = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            yield i, j
            i, j = i + 1, j + 1
        elif a[i] < b[j]:
            i = bisect_left(a, b[j], i + 1)
        else:
            j = bisect_left(b, a[i], j + 1)


class Configs(Mapping):
    def __init__(self):
        self._no: dict = {}                  # id -> its number, for those of small requests
        self._small: dict = {}               # number -> id, the same
        self._rec: dict = {}                 # id -> {"label", "options", "preset_match"}, the same
        self._files: list = []               # (first number, ConfigFile, {its i: the number it had already}, its Mask)
        self._starts: list = []              # the first numbers
        self.size = 0                        # numbers given (a file's number for a configuration known already stands for none)
        self._n = 0                          # configurations
        self._by_id: list = []               # (id, number) of the small requests', in order
        self._tested: dict = {}              # a selector's part -> (small ones tested, files tested, those that match)

    # ---- as a dict ----
    def __getitem__(self, cid: str) -> dict:
        r = self._rec.get(cid)
        if r is None:
            n = self.number(cid)
            if n is None:
                raise KeyError(cid)
            r = self.at(n)
        return r

    def __contains__(self, cid) -> bool:
        return self.number(cid) is not None

    def __iter__(self):
        yield from self._no
        for _, f, known, _ in self._files:
            for i in range(len(f)):
                if i not in known:
                    yield f.cid(i)

    def __len__(self) -> int:
        return self._n

    # ---- numbers ----
    def add(self, configs: dict) -> bits.Mask:
        """A small request's configurations: known ones keep their number and what was first said of them."""
        for cid in sorted(c for c in configs if self.number(c) is None):
            self._no[cid], self._small[self.size] = self.size, cid
            self._rec[cid] = configs[cid]
            self.size, self._n = self.size + 1, self._n + 1
        return self.known(configs)

    def _had(self, f: ConfigFile):
        """Which of a file's configurations the pool has: ({i: number}, None), or (None, the Mask of a file
        with the very same ones)."""
        for _, g, _, mask in self._files:
            if g.ids == f.ids:
                return None, mask
        known = {i: n for i, n in ((f.find(c), n) for c, n in self._no.items()) if i is not None}
        for start, g, had, _ in self._files:
            for i, j in _common(f.ids, g.ids):
                known.setdefault(i, had.get(j, start + j))
        return known, None

    def add_file(self, f: ConfigFile) -> bits.Mask:
        """A large request's."""
        known, same = self._had(f)
        if same is not None:
            return same
        start, n = self.size, len(f)
        value = ((1 << n) - 1) << start
        if known:
            value = (value & ~(bits.pack(known) << start)) | bits.pack(known.values())
        mask = bits.Mask(value)
        self._files.append((start, f, known, mask))
        self._starts.append(start)
        self.size, self._n = start + n, self._n + n - len(known)
        return mask

    def known(self, cids) -> bits.Mask:
        """Those of these configurations the pool has."""
        return bits.Mask.of(n for n in map(self.number, cids) if n is not None)

    def known_file(self, f: ConfigFile) -> bits.Mask:
        known, same = self._had(f)
        return same if same is not None else bits.Mask.of(known.values())

    def number(self, cid: str):
        n = self._no.get(cid)
        if n is None:
            for start, f, known, _ in self._files:
                i = f.find(cid)
                if i is not None:
                    return known.get(i, start + i)
        return n

    def _in_file(self, n: int):
        start, f, _, _ = self._files[bisect_right(self._starts, n) - 1]
        return f, n - start

    def cid(self, n: int) -> str:
        c = self._small.get(n)
        if c is None:
            f, i = self._in_file(n)
            c = f.cid(i)
        return c

    def at(self, n: int) -> dict:
        c = self._small.get(n)
        if c is not None:
            return self._rec[c]
        f, i = self._in_file(n)
        return f.record(i)

    def between(self, lo: str, hi: str) -> int:
        """The configurations whose id lies between two (both included), as bits."""
        if len(self._by_id) != len(self._small):
            self._by_id = sorted((c, n) for n, c in self._small.items())
        out = bits.pack(n for _, n in self._by_id[bisect_left(self._by_id, (lo, -1)):bisect_right(self._by_id, (hi, self.size))])
        a, b = int(lo, 16), int(hi, 16)
        for start, f, _, _ in self._files:
            i, j = bisect_left(f.ids, a), bisect_right(f.ids, b)
            if j > i:
                out |= ((1 << j - i) - 1) << start + i
        return out

    def labelled(self, text: str) -> int:
        """The configurations whose label contains a text (in lower case), as bits."""
        key = ("label", text)
        done, files, mask = self._tested.get(key, (0, 0, 0))
        if done < len(self._small) or files < len(self._files):
            new = [n for k, (n, c) in enumerate(self._small.items()) if k >= done and text in self._rec[c]["label"].lower()]
            for start, f, known, _ in self._files[files:]:
                new += [start + i for i in f.labelled(text) if i not in known]
            mask |= bits.pack(new)
            for old in [k for k in self._tested if k[0] == "label"][:-20]:
                del self._tested[old]
            self._tested[key] = (len(self._small), len(self._files), mask)
        return mask

    def matching(self, key, test) -> int:
        """The configurations for which test(id, record) holds, as bits; remembered under `key`, so only
        those added since are tested."""
        done, files, mask = self._tested.get(key, (0, 0, 0))
        if done < len(self._small) or files < len(self._files):
            new = [n for k, (n, c) in enumerate(self._small.items()) if k >= done and test(c, self._rec[c])]
            for start, f, known, _ in self._files[files:]:
                new += [start + i for i, r in f.records() if i not in known and test(f.cid(i), r)]
            mask |= bits.pack(new)
            self._tested[key] = (len(self._small), len(self._files), mask)
        return mask

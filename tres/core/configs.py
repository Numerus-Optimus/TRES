"""A pool's configurations, numbered: every set of configurations in the engine is bits by these numbers
(tres/core/bits.py). Numbers are this process's own, given as requests are read (a request's new configurations
by their ids' order): nothing on disk may hold one. Reads like the dict id -> {"label", "options", "preset_match"}
that it is for the rest of TRES. Stdlib only."""
from __future__ import annotations

from collections.abc import Mapping

from . import bits


class Configs(Mapping):
    def __init__(self):
        self._no: dict = {}                  # id -> its number
        self._ids: list = []                 # number -> id
        self._rec: dict = {}                 # id -> {"label", "options", "preset_match"}
        self._tested: dict = {}              # a selector's part -> (configurations tested, those that match)

    # ---- as a dict ----
    def __getitem__(self, cid: str) -> dict:
        return self._rec[cid]

    def __iter__(self):
        return iter(self._ids)

    def __len__(self) -> int:
        return len(self._ids)

    # ---- numbers ----
    def add(self, configs: dict) -> bits.Mask:
        """A request's configurations: known ones keep their number and what was first said of them."""
        for cid in sorted(c for c in configs if c not in self._no):
            self._no[cid] = len(self._ids)
            self._ids.append(cid)
            self._rec[cid] = configs[cid]
        return bits.Mask.of(self._no[c] for c in configs)

    def known(self, cids) -> bits.Mask:
        """Those of these configurations the pool has."""
        return bits.Mask.of(self._no[c] for c in cids if c in self._no)

    def number(self, cid: str):
        return self._no.get(cid)

    def cid(self, n: int) -> str:
        return self._ids[n]

    def at(self, n: int) -> dict:
        return self._rec[self._ids[n]]

    def matching(self, key, test) -> int:
        """The configurations for which test(id, record) holds, as bits; remembered under `key`, so only
        those added since are tested."""
        done, mask = self._tested.get(key, (0, 0))
        if done < len(self._ids):
            mask |= bits.pack(n for n in range(done, len(self._ids)) if test(self._ids[n], self._rec[self._ids[n]]))
            self._tested[key] = (len(self._ids), mask)
        return mask

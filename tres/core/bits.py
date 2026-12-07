"""Sets of small numbers as bits: number n is bit n of a Python int. A pool's configurations are numbered, and
for each problem a bit says whether a configuration was asked for, or is done (tres/core/work.py): 100 million
solves are 12.5 MB of bits, and "waiting, and not in Stage" over all of them is a few ANDs. Stdlib only."""
from __future__ import annotations

import re

_NONZERO = re.compile(rb"[^\x00]")
_IN_BYTE = [tuple(j for j in range(8) if x >> j & 1) for x in range(256)]

if hasattr(int, "bit_count"):
    count = int.bit_count
else:                                        # Python 3.9
    def count(x: int) -> int:
        return bin(x).count("1")


def pack(numbers) -> int:
    """The set of these numbers."""
    ns = list(numbers)
    if not ns:
        return 0
    b = bytearray((max(ns) >> 3) + 1)
    for n in ns:
        b[n >> 3] |= 1 << (n & 7)
    return int.from_bytes(b, "little")


def ones(x: int):
    """The numbers in x, smallest first (a generator: taking a few of many is cheap)."""
    b = x.to_bytes((x.bit_length() + 7) >> 3, "little")
    for m in _NONZERO.finditer(b):
        i = m.start()
        for j in _IN_BYTE[b[i]]:
            yield (i << 3) + j


def nth(x: int, k: int) -> int:
    """The number in x with k smaller ones in it (k < count(x))."""
    base, width = 0, x.bit_length()
    while width > 64:
        half = width >> 1
        low = x & ((1 << half) - 1)
        c = count(low)
        if k < c:
            x, width = low, half
        else:
            k, x, base, width = k - c, x >> half, base + half, width - half
    for n in ones(x):
        if k == 0:
            return base + n
        k -= 1
    raise IndexError("not that many")


def rank(x: int, n: int) -> int:
    """How many numbers in x are smaller than n."""
    return count(x & ((1 << n) - 1))


def between(b: bytes, lo: int, hi: int) -> bool:
    """Whether a set (its bytes, the low ones first) has a number from lo to hi - 1."""
    return bool(int.from_bytes(b[lo >> 3:(hi + 7) >> 3], "little") >> (lo & 7) & ((1 << hi - lo) - 1)) if hi > lo else False


class Mask:
    """A set of numbers that does not change, shared by everything that needs it (every problem of a
    request has the same one). A few numbers far apart are kept as a set, not as bits."""

    __slots__ = ("_value", "_bytes", "_few", "count")

    def __init__(self, value: int):
        self._value, self._bytes, self._few = value, None, None
        self.count = count(value)

    @classmethod
    def of(cls, numbers) -> "Mask":
        ns = frozenset(numbers)
        if not ns or max(ns) < 64 * len(ns) + 4096:
            return cls(pack(ns))
        m = cls(0)
        m._value, m._few, m.count = None, ns, len(ns)
        return m

    @property
    def value(self) -> int:
        return pack(self._few) if self._value is None else self._value

    @property
    def few(self) -> bool:
        return self._few is not None

    @property
    def width(self) -> int:
        return (max(self._few) + 1) if self._few is not None else self._value.bit_length()

    def __contains__(self, n: int) -> bool:
        if self._few is not None:
            return n in self._few
        b = self._bytes
        if b is None:
            b = self._bytes = self._value.to_bytes((self._value.bit_length() + 7) >> 3, "little")
        i = n >> 3
        return i < len(b) and bool(b[i] >> (n & 7) & 1)

    def __iter__(self):
        return iter(sorted(self._few)) if self._few is not None else ones(self._value)


NONE = Mask(0)

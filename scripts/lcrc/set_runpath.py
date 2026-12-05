#!/usr/bin/env python3
"""Rewrite an ELF file's RUNPATH (or RPATH) in place, keeping only the entries that start with
$ORIGIN, so a self-contained install finds its own libraries first.

  set_runpath.py FILE...

Why: a compiler built with Spack (as on LCRC Improv) adds -rpath to its own lib64 through its
specs, ahead of the build's $ORIGIN entries, so the install would use the compiler tree's
runtime libraries instead of the copies next to it. The new string is never longer than the old
one, so it is written over the old one in .dynstr and padded with NUL bytes; nothing else in the
file moves. Stdlib only; refuses anything it does not understand.
"""
import subprocess
import sys


def runpath(path: str) -> str | None:
    out = subprocess.run(["readelf", "-d", path], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        if "(RUNPATH)" in line or "(RPATH)" in line:
            return line.split("[", 1)[1].rsplit("]", 1)[0]
    return None


def main(paths) -> int:
    for path in paths:
        old = runpath(path)
        if old is None:
            print(f"{path}: no RUNPATH, left as is")
            continue
        keep = [p for p in old.split(":") if p.startswith("$ORIGIN")]
        new = ":".join(keep)
        if new == old:
            print(f"{path}: RUNPATH already {old}")
            continue
        if not keep:
            print(f"{path}: RUNPATH {old} has no $ORIGIN entry; refusing", file=sys.stderr)
            return 2
        data = bytearray(open(path, "rb").read())
        needle = old.encode() + b"\0"
        if data.count(needle) != 1:
            print(f"{path}: RUNPATH string found {data.count(needle)} times; refusing", file=sys.stderr)
            return 2
        i = data.index(needle)
        data[i:i + len(needle)] = new.encode() + b"\0" * (len(needle) - len(new))
        with open(path, "wb") as fh:
            fh.write(data)
        print(f"{path}: RUNPATH {old} -> {runpath(path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

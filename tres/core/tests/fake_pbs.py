"""A stand-in for PBS Pro (qsub, qstat, qdel), for the job checks and local rehearsals: jobs run here
as processes, in the formats Improv's PBS printed (plans/frontend.md, Phase 0: 2026-12-05).

    fake_pbs.py install DIR          make DIR/state and DIR/bin/{qsub,qstat,qdel}; prints the env to set
    fake_pbs.py qsub|qstat|qdel ...  what the bin scripts run
    fake_pbs.py tick DIR             one scheduling pass (the checks also call tick() in a thread)

State (FAKE_PBS_DIR): jobs/<n>.json per job, a lock file. A job:
  - qsub: Q, or H when it waits (-W depend=afterany:ID on a job not finished; -h); prints the bare
    id "<n>.fake";
  - a scheduling pass (every fake command runs one) releases H jobs whose dependencies ended,
    starts Q jobs (at most FAKE_PBS_MAX_RUN running) as `bash SCRIPT` in their own process group
    with PBS_JOBID, the -v variables, a no-op `module`, and TRES_QSUB/QSTAT/QDEL pointing here;
    a job past its walltime (scaled: FAKE_PBS_SCALE seconds per walltime second, default 1/60)
    gets SIGTERM, then SIGKILL after the kill delay (21 s on Improv, scaled, or
    FAKE_PBS_KILL_DELAY seconds);
  - qdel: a queued or held job ends at once (never started); a running one gets SIGTERM (then
    SIGKILL after the delay);
  - qstat -f ID: the fields TRES reads; a finished job without -x: "Job has finished, use -x or
    -H ..." on stderr, exit 35; unknown: "Unknown Job Id", exit 153. qstat -f alone: every job.
Exit statuses as PBS reports them (256 + signal for a signal). Stdlib only.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

KILL_DELAY = 21.0                     # seconds between SIGTERM and SIGKILL (Improv, Phase 0)
HERE = Path(__file__).resolve()


def _dir() -> Path:
    d = os.environ.get("FAKE_PBS_DIR")
    if not d:
        sys.exit("FAKE_PBS_DIR is not set")
    return Path(d)


def _scale() -> float:
    return float(os.environ.get("FAKE_PBS_SCALE", str(1 / 60)))


class _Locked:
    def __init__(self, d: Path):
        self.f = open(d / "lock", "a+")

    def __enter__(self):
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _jobs(d: Path) -> dict:
    out = {}
    for f in (d / "jobs").glob("*.json"):
        try:
            out[f.stem] = json.loads(f.read_text())
        except (OSError, ValueError):
            pass
    return out


def _save(d: Path, j: dict) -> None:
    f = d / "jobs" / f"{j['n']}.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(j))
    os.replace(tmp, f)


def _hms_s(t: str | None) -> int | None:
    m = re.fullmatch(r"(\d+):(\d\d):(\d\d)", str(t or ""))
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None


def _hms(s: float) -> str:
    s = int(max(0, s))
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def _alive(pgid: int) -> bool:
    """Whether any process of the job's process group is still there (as PBS keeps a job exiting,
    E, until all of them are gone: the job script's shell may die before the runner it started)."""
    try:
        os.waitpid(pgid, os.WNOHANG)                   # reap the leader if it is our child
    except OSError:
        pass
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            fields = (d / "stat").read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue
        if fields[0] != "Z" and int(fields[2]) == pgid:      # state, ppid, pgrp
            return True
    return False


# --------------------------------------------------------------------------- #
# scheduling
# --------------------------------------------------------------------------- #
def tick(d: Path | None = None) -> None:
    d = Path(d or _dir())
    with _Locked(d):
        jobs = _jobs(d)
        now = time.time()
        scale = _scale()
        for j in jobs.values():                              # running: ended? past walltime? killed?
            if j["state"] in ("R", "E"):
                if not _alive(j["pid"]):
                    ef = d / f"{j['n']}.exit"
                    try:
                        code = int(ef.read_text().strip())
                    except (OSError, ValueError):
                        code = 256 + (j.get("signal") or 9)
                    j.update(state="F", end=now, exit=code)
                    _save(d, j)
                    continue
                wall = j["walltime_s"] * scale
                if j.get("term_at") is None and now - j["start"] > wall:
                    _signal(j, signal.SIGTERM)
                    j.update(term_at=now, state="E", signal=15)
                    _save(d, j)
                elif j.get("term_at") is not None and now - j["term_at"] > float(os.environ.get("FAKE_PBS_KILL_DELAY", KILL_DELAY * scale)):
                    _signal(j, signal.SIGKILL)
                    j["signal"] = 9
                    _save(d, j)
        done = {k for k, j in jobs.items() if j["state"] == "F"}
        for j in jobs.values():                              # held on a dependency that has ended
            if j["state"] == "H" and not j.get("user_hold"):
                if all(_n(x) in done or _n(x) not in jobs for x in j.get("depend", [])):
                    j["state"] = "Q"
                    _save(d, j)
        running = sum(1 for j in jobs.values() if j["state"] in ("R", "E"))
        for j in sorted(jobs.values(), key=lambda x: x["n"]):
            if j["state"] == "Q" and running < int(os.environ.get("FAKE_PBS_MAX_RUN", "4")):
                _start(d, j)
                running += 1


def _n(job_id: str) -> str:
    return str(job_id).split(".", 1)[0]


def _signal(j: dict, sig) -> None:
    try:
        os.killpg(j["pid"], sig)
    except OSError:
        pass


def _start(d: Path, j: dict) -> None:
    env = dict(j["env"])
    env.update(j.get("vars", {}))
    env.update({"PBS_JOBID": j["id"], "PBS_O_WORKDIR": j["cwd"], "BASH_ENV": str(d / "module.sh"),
                "TRES_QSUB": str(d / "bin" / "qsub"), "TRES_QSTAT": str(d / "bin" / "qstat"),
                "TRES_QDEL": str(d / "bin" / "qdel"), "FAKE_PBS_DIR": str(d),
                "PATH": f"{d / 'bin'}{os.pathsep}{env.get('PATH', '')}"})
    out = j.get("out") or str(d / f"{j['n']}.out")
    if out.endswith("/") or Path(out).is_dir():           # a folder: <name>.o<number>, as PBS names it
        out = str(Path(out) / f"{j['name']}.o{j['n']}")
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    old = os.umask(j.get("umask", 0o022))
    try:
        fh = open(out, "ab")
    finally:
        os.umask(old)
    with fh:
        p = subprocess.Popen(["bash", "-c", 'bash "$0"; echo $? > "$1"', j["script"], str(d / f"{j['n']}.exit")],
                             cwd=j["cwd"], env=env, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    j.update(state="R", pid=p.pid, start=time.time(), host="fakenode")
    _save(d, j)


# --------------------------------------------------------------------------- #
# the commands
# --------------------------------------------------------------------------- #
def qsub(argv) -> int:
    d = _dir()
    tick(d)
    j = {"account": "", "queue": "workq", "select": "1:ncpus=1", "walltime_s": None, "name": None, "out": None,
         "depend": [], "vars": {}, "user_hold": False, "rerun": "n", "umask": 0o022, "mail": "a"}
    i, script = 0, None
    while i < len(argv):
        a = argv[i]
        if a in ("-A", "-q", "-N", "-o", "-e", "-j", "-r", "-m", "-W", "-l", "-v"):
            v = argv[i + 1]
            i += 2
            if a == "-A":
                j["account"] = v
            elif a == "-q":
                j["queue"] = v
            elif a == "-N":
                j["name"] = v
            elif a == "-o":
                j["out"] = v
            elif a == "-r":
                j["rerun"] = v
            elif a == "-m":
                j["mail"] = v
            elif a == "-W":
                m = re.fullmatch(r"depend=afterany:(.+)", v)
                u = re.fullmatch(r"umask=(0?[0-7]{3})", v)
                if m:
                    j["depend"] = [x.split("@")[0] for x in m.group(1).split(":")]
                elif u:
                    j["umask"] = int(u.group(1), 8)
                else:
                    print(f"qsub: illegal -W value {v}", file=sys.stderr)
                    return 2
            elif a == "-l":
                for part in v.split(","):
                    k, _, val = part.partition("=")
                    if k == "walltime":
                        j["walltime_s"] = _hms_s(val)
                    elif k == "select":
                        j["select"] = val
            elif a == "-v":
                for kv in v.split(","):
                    k, _, val = kv.partition("=")
                    j["vars"][k] = val
            continue
        if a == "-h":
            j["user_hold"] = True
            i += 1
            continue
        if a.startswith("-"):
            print(f"qsub: unknown option {a}", file=sys.stderr)
            return 2
        script = a
        break
    if not script or not Path(script).is_file():
        print(f"qsub: script file cannot be loaded - No such file or directory", file=sys.stderr)
        return 2
    text = Path(script).read_text(errors="replace")
    if j["walltime_s"] is None:
        m = re.search(r"^#PBS -l walltime=(\S+)", text, re.M)
        j["walltime_s"] = _hms_s(m.group(1)) if m else 60
    if not j["account"]:
        m = re.search(r"^#PBS -A (\S+)", text, re.M)
        j["account"] = m.group(1) if m else ""
    j["name"] = j["name"] or Path(script).name
    with _Locked(d):
        n = max([int(k) for k in _jobs(d)] + [1000]) + 1
        jobs = _jobs(d)
        waits = [x for x in j["depend"] if _n(x) in jobs and jobs[_n(x)]["state"] != "F"]
        j.update(n=n, id=f"{n}.fake", script=str(Path(script).resolve()), cwd=os.getcwd(),
                 env={k: v for k, v in os.environ.items() if not k.startswith("PBS_")},
                 state="H" if (waits or j["user_hold"]) else "Q", ctime=time.time(), start=None, pid=None)
        _save(d, j)
    print(j["id"])
    tick(d)
    return 0


def _fmt(j: dict, scale: float) -> str:
    lines = [f"Job Id: {j['id']}", f"    Job_Name = {j['name']}", f"    Job_Owner = {os.environ.get('USER', 'user')}@fakehost",
             f"    job_state = {j['state']}", f"    queue = {j['queue']}", "    server = fake", f"    Account_Name = {j['account']}"]
    if j.get("depend"):
        lines.append("    depend = afterany:" + ":".join(f"{x}@fake" for x in j["depend"]))
    lines.append(f"    Hold_Types = {'u' if j.get('user_hold') else 's' if j['state'] == 'H' else 'n'}")
    lines.append(f"    Rerunable = {'True' if j.get('rerun') == 'y' else 'False'}")
    lines.append(f"    Mail_Points = {j.get('mail', 'a')}")
    lines.append(f"    Resource_List.select = {j['select']}")
    lines.append(f"    Resource_List.walltime = {_hms(j['walltime_s'])}")
    if j.get("start"):
        used = ((j.get("end") or time.time()) - j["start"]) / scale
        lines.append(f"    resources_used.walltime = {_hms(used)}")
        lines.append(f"    exec_host = {j.get('host', 'fakenode')}/0*128")
        lines.append(f"    stime = {time.ctime(j['start'])}")
    if j["state"] == "F":
        lines.append(f"    Exit_status = {j.get('exit', -3)}")
        lines.append(f"    mtime = {time.ctime(j.get('end') or time.time())}")
    return "\n".join(lines) + "\n"


def qstat(argv) -> int:
    d = _dir()
    tick(d)
    hist = "-x" in argv
    ids = [a for a in argv if not a.startswith("-")]
    jobs = _jobs(d)
    if not ids:
        for j in sorted(jobs.values(), key=lambda x: x["n"]):
            if j["state"] != "F" or hist:
                sys.stdout.write(_fmt(j, _scale()) + "\n")
        return 0
    rc = 0
    for x in ids:
        j = jobs.get(_n(x))
        if j is None:
            print(f"qstat: Unknown Job Id {x}", file=sys.stderr)
            rc = 153
        elif j["state"] == "F" and not hist:
            print(f"qstat: {j['id']} Job has finished, use -x or -H to obtain historical job information", file=sys.stderr)
            rc = 35
        else:
            sys.stdout.write(_fmt(j, _scale()))
    return rc


def qdel(argv) -> int:
    d = _dir()
    rc = 0
    with _Locked(d):
        jobs = _jobs(d)
        for x in [a for a in argv if not a.startswith("-")]:
            j = jobs.get(_n(x))
            if j is None:
                print(f"qdel: Unknown Job Id {x}", file=sys.stderr)
                rc = 153
                continue
            if j["state"] in ("Q", "H"):
                j.update(state="F", end=time.time(), exit=-3, deleted=True)
            elif j["state"] == "R":
                _signal(j, signal.SIGTERM)
                j.update(state="E", term_at=time.time(), signal=15, deleted=True)
            _save(d, j)
    tick(d)
    return rc


def install(d) -> dict:
    """Make the state folder and the command scripts; return the environment to use them."""
    d = Path(d)
    (d / "jobs").mkdir(parents=True, exist_ok=True)
    (d / "bin").mkdir(exist_ok=True)
    (d / "module.sh").write_text("module() { :; }\nexport -f module\n")
    for c in ("qsub", "qstat", "qdel"):
        f = d / "bin" / c
        f.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE}" {c} "$@"\n')
        f.chmod(0o755)
    py = d / "bin" / "python3"                         # the job scripts' python3: this one
    if not py.exists():
        py.symlink_to(sys.executable)
    return {"FAKE_PBS_DIR": str(d), "TRES_QSUB": str(d / "bin" / "qsub"), "TRES_QSTAT": str(d / "bin" / "qstat"),
            "TRES_QDEL": str(d / "bin" / "qdel")}


def jobs_of(d) -> dict:
    return _jobs(Path(d))


def main(argv) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "install":
        env = install(rest[0])
        print("\n".join(f"export {k}={v}" for k, v in env.items()))
        return 0
    if cmd == "tick":
        os.environ["FAKE_PBS_DIR"] = rest[0]
        tick(Path(rest[0]))
        return 0
    return {"qsub": qsub, "qstat": qstat, "qdel": qdel}[cmd](rest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

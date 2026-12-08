"""Where the graph agent's model API is, shared by the helper (serve.py) and the probe.

The base URL of an OpenAI-compatible API ({base}/models, {base}/chat/completions) comes from
``TRES_LLM_BASE_URL``, else from the local, untracked file ``tres/ui/settings.local.json``:

    {"llm_base_url": "https://your-lab-host/…/v1", "llm_base_urls": ["…", "…"]}

``cluster_*`` keys say where ``python -m tres.core.push`` sends files (see CLUSTER_DEFAULTS) and
``pool_dir`` which pool Mission Control shows. ``uno_src`` (optional) is the UNO clone the agent reads; without it (and without
``TRES_UNO_SRC``) a clone named ``Uno`` next to this checkout is used. ``llm_base_url`` is the one in use; ``llm_base_urls`` the ones offered when you set the API up in
the page, which also saves the address you pick there. (``settings.local.example.json`` shows the
format; .gitignore keeps the local file out of the repository, so a lab's address is never
published.) The key, your ID for the API, comes from ``TRES_LLM_KEY`` or is typed into the page,
which hands it to the helper's memory: it is never written to any file.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

LOCAL_FILE = Path(__file__).with_name("settings.local.json")
REPO_ROOT = Path(__file__).resolve().parents[2]
CHAT_MODEL_EXCLUDE = ("embedding",)      # model ids with these words cannot chat: kept out of the menu
MAX_SAVED = 10


def local_settings() -> dict:
    """The local settings file, or {} if there is none (a broken file is reported, then ignored)."""
    try:
        data = json.loads(LOCAL_FILE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"warning: ignoring {LOCAL_FILE.name}: {e}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def llm_base_url() -> str:
    """TRES_LLM_BASE_URL, else llm_base_url from the local file, else "" (not configured)."""
    base = os.environ.get("TRES_LLM_BASE_URL") or local_settings().get("llm_base_url") or ""
    return str(base).strip().rstrip("/")


def uno_src() -> str | None:
    """The UNO clone the agent reads: TRES_UNO_SRC, else uno_src in the local file (a relative path
    is taken from this checkout), else a git clone named Uno next to this checkout, else None."""
    v = os.environ.get("TRES_UNO_SRC") or local_settings().get("uno_src")
    if v:
        p = Path(str(v)).expanduser()
        return str(p if p.is_absolute() else (REPO_ROOT / p).resolve())
    sibling = REPO_ROOT.parent / "Uno"
    return str(sibling) if (sibling / ".git").exists() else None


CLUSTER_DEFAULTS = {
    "cluster_host": "improv",                 # an ssh host alias with a shared ControlMaster
    "cluster_checkout": "TRES",               # the TRES checkout there, relative to its home
    "cluster_pool": "",                       # the pool there (absolute, e.g. project space)
    "cluster_src": "src/uno-build-inputs",    # UNO build inputs there, relative to its home
    "cluster_python": "module load miniforge3/25.3.0 && python3",
    "meson_tarball": "",                      # meson-1.10.1.tar.gz on this machine (push uno-src)
    "pool_dir": "",                           # the pool Mission Control shows (serve --pool)
    # also read: "pools_dirs" (folders of pools; new pools go in the first), "uno_bin" (the UNO a
    # new pool links), "pbs" (job settings on a PBS cluster), "machines" (a hub's other machines),
    # "machine_label" (this machine's name on the page: else "workstation", or on a cluster cluster_host's)
}


def cluster_settings() -> dict:
    """Where `python -m tres.core.push` sends files: CLUSTER_DEFAULTS overridden by the local
    file's keys of the same names. The values name your cluster account's paths, so they live
    only in the local, untracked file."""
    local = local_settings()
    return {k: local.get(k, v) for k, v in CLUSTER_DEFAULTS.items()}


def pools_dirs() -> list[str]:
    """Folders of pools this machine shows and creates new pools in (the first): pools_dirs in the
    local file (e.g. a project's pools/ on a cluster); the checkout's pools/ is always shown too."""
    v = local_settings().get("pools_dirs") or []
    return [str(Path(x).expanduser()) for x in v if isinstance(x, str) and x]


def selections_dir() -> Path:
    """Where Build's saved selections live: $TRES_SELECTIONS_DIR, else ~/.tres/selections (the
    user's, on the machine serving the page; never tracked)."""
    v = os.environ.get("TRES_SELECTIONS_DIR")
    return Path(v).expanduser() if v else Path.home() / ".tres" / "selections"


def uno_bin() -> str | None:
    """The UNO a new pool links: uno_bin in the local file, else tres.core.utils' choice."""
    v = local_settings().get("uno_bin")
    return str(Path(v).expanduser()) if v else None


def pool_dir() -> str | None:
    """The pool Mission Control shows: TRES_POOL, else pool_dir in the local file, else None."""
    v = os.environ.get("TRES_POOL") or local_settings().get("pool_dir")
    return str(Path(str(v)).expanduser()) if v else None


def llm_key() -> str:
    return os.environ.get("TRES_LLM_KEY", "").strip()


def _status(url: str, timeout: float) -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return 0


def resolve_base(base: str, timeout: float = 5) -> str:
    """The base URL whose /models answers: a base given without its /v1 gets it added when only
    {base}/v1/models exists. Unchanged if neither answers (off the VPN, say) or if empty."""
    base = (base or "").rstrip("/")
    if not base or base.endswith("/v1") or _status(f"{base}/models", timeout) != 404:
        return base
    return f"{base}/v1" if _status(f"{base}/v1/models", timeout) in (200, 401, 403) else base


def check_base_url(url: str) -> str:
    """A cleaned base URL, or ValueError saying what is wrong with it."""
    url = (url or "").strip().rstrip("/")
    u = urllib.parse.urlsplit(url)
    if len(url) > 500 or any(ch.isspace() for ch in url):
        raise ValueError("the address is too long or has spaces")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("give an http(s) address, e.g. https://host/path/v1")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError("give the address alone: no user name, password, ?query or #fragment (the key is asked next)")
    return url


def saved_base_urls() -> list[str]:
    """The addresses to offer: the one in use first, then the saved ones, without repeats."""
    data = local_settings()
    urls = [os.environ.get("TRES_LLM_BASE_URL"), data.get("llm_base_url"), *(data.get("llm_base_urls") or [])]
    out = []
    for u in urls:
        if isinstance(u, str) and u.strip() and u.strip().rstrip("/") not in out:
            out.append(u.strip().rstrip("/"))
    return out[:MAX_SAVED]


def save_base_url(url: str) -> None:
    """Make url the address in use in the local file and keep it first among the saved ones."""
    data = local_settings()
    rest = [u for u in (data.get("llm_base_urls") or []) if isinstance(u, str) and u.rstrip("/") != url]
    old = data.get("llm_base_url")
    if isinstance(old, str) and old.rstrip("/") not in (url, *rest):
        rest.insert(0, old.rstrip("/"))
    data["llm_base_url"] = url
    data["llm_base_urls"] = [url, *rest][:MAX_SAVED]
    try:
        mode = stat.S_IMODE(LOCAL_FILE.stat().st_mode)      # who may read and write it stays as the user set it
    except FileNotFoundError:
        mode = 0o600
    tmp = LOCAL_FILE.with_suffix(".json.tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        os.fchmod(fh.fileno(), mode)                        # (whatever the umask, or the folder's default ACL, says)
        fh.write(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, LOCAL_FILE)


def reachable(base: str, timeout: float = 8) -> int:
    """HTTP status of GET {base}/models without a key (0: no answer)."""
    return _status(f"{base}/models", timeout)


def is_chat_model(model_id: str) -> bool:
    return not any(w in model_id.lower() for w in CHAT_MODEL_EXCLUDE)

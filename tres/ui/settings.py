"""Where the graph agent's model API is, shared by the helper (serve.py) and the probe.

The base URL of an OpenAI-compatible API ({base}/models, {base}/chat/completions) comes from
``TRES_LLM_BASE_URL``, else from the local, untracked file ``tres/ui/settings.local.json``:

    {"llm_base_url": "https://your-lab-host/…/v1"}

(``settings.local.example.json`` shows the format; .gitignore keeps the local file out of the
repository, so a lab's address is never published.) The key, your ID for the API, comes only
from ``TRES_LLM_KEY``: never put it in a file in this repository.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

LOCAL_FILE = Path(__file__).with_name("settings.local.json")
CHAT_MODEL_EXCLUDE = ("embedding",)      # model ids with these words cannot chat: kept out of the menu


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


def is_chat_model(model_id: str) -> bool:
    return not any(w in model_id.lower() for w in CHAT_MODEL_EXCLUDE)

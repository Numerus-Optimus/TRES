"""The web, for the chat's agent: search it, and read a page (POST /api/web/search, /api/web/read).

Both go through one service, Tavily (https://docs.tavily.com), so the helper itself never opens the
pages: it sends Tavily the question, or the page's address, and gets text back. It works without an
account, within a fair-use limit ("keyless"); TRES_WEB_KEY=<a Tavily key> raises it (1,000 searches a
month are free). `serve --no-web` turns the web off.

Only titles, addresses and text of results are passed on. Never Tavily's own messages: at its limit it
answers with instructions for agents, and the agent is to hear from us, not from there. What pages say
is other people's text all the same: the agent's loop lets it change nothing in a turn that read the
web (agents/core/js/loop.js), and it can only open addresses the user or the web gave it
(agents/core/js/web_tools.js).

TRES_WEB_API replaces the service's address (the checks' stand-in). Stdlib only.
"""
from __future__ import annotations

import collections
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

SERVICE = "https://api.tavily.com"
AGENT = "web-helper/1.0"           # a generic name: nothing about who asks, or from which project
TIMEOUT = 40.0
ANSWER_MAX = 8 * 1024 * 1024
QUERY_MAX = 400                    # characters (Tavily's own limit)
URL_MAX = 2000
RESULTS, RESULTS_MAX = 5, 10
SNIPPET_MAX = 1500                 # characters of each result
PAGE_PART = 12000                  # characters of a page per read
LIMIT_CODES = (429, 432, 433)      # too many requests; the plan's limit; the pay-as-you-go limit


class WebError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


class Web:
    def __init__(self, base: str | None = None, key: str | None = None, on: bool = True):
        self.base = (base or os.environ.get("TRES_WEB_API") or SERVICE).rstrip("/")
        self.key = (os.environ.get("TRES_WEB_KEY", "") if key is None else key).strip()
        self.on = on
        self._pages: collections.OrderedDict = collections.OrderedDict()       # address -> text, the last few
        self._lock = threading.Lock()

    def info(self) -> dict:
        return {"ok": self.on, "service": "Tavily", "key": bool(self.key)}

    def _ask(self, what: str, body: dict) -> dict:
        if not self.on:
            raise WebError(503, "the web is off here (the helper was started with --no-web)")
        head = {"Content-Type": "application/json", "User-Agent": AGENT}
        head.update({"Authorization": f"Bearer {self.key}"} if self.key else {"X-Tavily-Access-Mode": "keyless"})
        req = urllib.request.Request(f"{self.base}/{what}", data=json.dumps(body).encode(), method="POST", headers=head)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                out = json.loads(r.read(ANSWER_MAX + 1).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in LIMIT_CODES:
                raise WebError(429, "the web search service's limit is reached for now: try again later"
                                    + ("" if self.key else ", or the user can start the helper with a Tavily key (TRES_WEB_KEY; a free one allows 1,000 searches a month)"))
            if e.code in (401, 403):
                raise WebError(502, "the web search service refused the request"
                                    + (": is the key in TRES_WEB_KEY right?" if self.key else " without a key (TRES_WEB_KEY)"))
            raise WebError(502, f"the web search service failed (HTTP {e.code})")
        except (urllib.error.URLError, OSError) as e:
            raise WebError(502, f"cannot reach the web from this machine ({getattr(e, 'reason', e)})")
        except ValueError:
            raise WebError(502, "the web search service's answer could not be read")
        if not isinstance(out, dict):
            raise WebError(502, "the web search service's answer could not be read")
        return out

    def search(self, body: dict) -> dict:
        """{query, max_results?} -> {results: [{title, url, text}]}. The question is not repeated in the
        answer: the agent may open what the answer names, and must not name an address itself."""
        q, n = body.get("query"), body.get("max_results", RESULTS)
        if not isinstance(q, str) or not q.strip():
            raise WebError(400, "query: what to search for")
        if len(q) > QUERY_MAX:
            raise WebError(400, f"query: at most {QUERY_MAX} characters")
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= RESULTS_MAX:
            raise WebError(400, f"max_results: 1 to {RESULTS_MAX}")
        out = []
        for x in self._ask("search", {"query": q.strip(), "max_results": n}).get("results") or []:
            if isinstance(x, dict) and _address(x.get("url")):
                text = str(x.get("content") or "")
                out.append({"title": str(x.get("title") or "")[:300], "url": x["url"],
                            "text": text[:SNIPPET_MAX] + ("…" if len(text) > SNIPPET_MAX else "")})
        return {"results": out[:n]}

    def read(self, body: dict) -> dict:
        """{url, from?} -> {url, text, from, to, length}: a page as Markdown, PAGE_PART characters at a time."""
        url, start = body.get("url"), body.get("from", 0)
        if not _address(url):
            raise WebError(400, "url: a full http(s) address")
        if not isinstance(start, int) or isinstance(start, bool) or start < 0:
            raise WebError(400, "from: the character to start at, 0 or more")
        with self._lock:
            text = self._pages.get(url)
        if text is None:
            got = self._ask("extract", {"urls": [url], "format": "markdown"}).get("results") or []
            text = str((got[0].get("raw_content") if got and isinstance(got[0], dict) else None) or "")
            if not text.strip():
                raise WebError(404, "that page could not be read (it may not exist, need a login or refuse automatic readers)")
            with self._lock:
                self._pages[url] = text
                while len(self._pages) > 8:
                    self._pages.popitem(last=False)
        part = text[start:start + PAGE_PART]
        return {"url": url, "text": part, "from": start, "to": start + len(part), "length": len(text)}


def _address(url) -> bool:
    if not isinstance(url, str) or not 0 < len(url) <= URL_MAX or any(c.isspace() for c in url):
        return False
    try:
        u = urllib.parse.urlsplit(url)
        return u.scheme in ("http", "https") and bool(u.hostname)
    except ValueError:
        return False

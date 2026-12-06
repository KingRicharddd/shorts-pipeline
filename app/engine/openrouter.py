"""One paid call to a model through OpenRouter. Shared by every thinking stage.

The key is read from the OPENROUTER_API_KEY Windows setting. It is never logged, stored or returned.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from . import trace
from .errors import Failure

ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
TIMEOUT = 240.0
IMAGES = "https://openrouter.ai/api/v1/images"   # pictures have their own door
IMAGE_TIMEOUT = 600.0


class ModelError(Failure):
    """A model call could not be made or gave nothing usable. The message is plain words, shown to the user as is.
    `retry` (see errors.Failure) is False for what only the user can cure: no key, a refused key, no credit, a model
    that is not there."""


def key() -> str:
    """The key from the environment, or from the Windows user settings if it was set after this program started."""
    k = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not k and os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
                k = str(winreg.QueryValueEx(h, "OPENROUTER_API_KEY")[0]).strip()
        except OSError:
            k = ""
    if not k:
        raise ModelError("No OpenRouter key found. Set OPENROUTER_API_KEY in Windows, then press Retry.", retry=False)
    return k


def _post(body: dict[str, Any], k: str, url: str = ENDPOINT, timeout: float = TIMEOUT) -> Any:
    """The request itself: the decoded reply, or ModelError in plain words. Tests replace this."""
    # Only what the call needs. OpenRouter's optional app-name headers (X-Title, HTTP-Referer) are left out on purpose:
    # they would send this project's name to an outside service.
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={
        "Authorization": "Bearer " + k, "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = str((json.loads(e.read()).get("error") or {}).get("message") or "")[:200]
        except (ValueError, AttributeError):
            pass
        if e.code == 401:
            raise ModelError("OpenRouter rejected the key. Check OPENROUTER_API_KEY, then press Retry.", retry=False) from None
        if e.code == 402:
            raise ModelError("The OpenRouter account is out of credit. Top it up, then press Retry.", retry=False) from None
        if e.code == 429:
            raise ModelError("OpenRouter is rate-limiting requests.") from None
        # 403 = the key may not use this model or the request was refused; 404 = no such model. Asking again changes
        # neither. Anything else (a bad gateway, a provider hiccup passed on as 400 or 5xx) is worth another go.
        raise ModelError(f"OpenRouter answered with an error ({e.code}). {detail}".strip(), retry=e.code not in (403, 404)) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ModelError("Could not reach OpenRouter.") from None
    except ValueError:
        raise ModelError("OpenRouter sent a reply that could not be read.") from None


def _sent(body: dict[str, Any]) -> str:
    """The user's part of a request as text, for the problem report: pictures are named, not copied."""
    out = []
    for m in body.get("messages") or []:
        if m.get("role") != "user":
            continue
        content = m.get("content")
        for part in content if isinstance(content, list) else [{"type": "text", "text": content}]:
            if part.get("type") == "text":
                out.append(str(part.get("text") or ""))
            elif part.get("type") == "video_url":
                out.append(f"[video: {(part.get('video_url') or {}).get('url')}]")
            else:
                out.append(f"[{part.get('type')}]")
    return "\n".join(out)


def _citations(message: Any) -> list[dict[str, str]]:
    """The web pages a search-backed reply was given (OpenRouter's `annotations`, type `url_citation`), as
    [{"url", "title", "content", "published"}]: what the search really returned, as opposed to what the model says
    it read. `published` is the page's publish date as the search gave it, "" when it gave none."""
    out = []
    for a in (message.get("annotations") if isinstance(message, dict) else None) or []:
        c = a.get("url_citation") if isinstance(a, dict) and a.get("type") == "url_citation" else None
        if isinstance(c, dict) and isinstance(c.get("url"), str) and c["url"].startswith(("http://", "https://")):
            when = next((c[k] for k in ("published_date", "publishedDate", "published_at", "published", "date") if isinstance(c.get(k), str) and c[k]), "")
            out.append({"url": c["url"], "title": str(c.get("title") or ""), "content": str(c.get("content") or ""), "published": when})
    return out


def chat(body: dict[str, Any]) -> dict[str, Any]:
    """Send one chat request. Returns {"text", "cost", "tokens_in", "tokens_out", "citations"}. Raises ModelError in
    plain words. `citations` is empty unless the request asked for a web search (research.py).
    The call is noted for the problem report (trace.py): model, what was sent, the raw reply or the error."""
    seen: dict[str, Any] = {"model": body.get("model"), "sent": trace.head(_sent(body))}
    try:
        k = key()
        data = _post(dict(body, usage={"include": True}), k)
        if isinstance(data.get("error"), dict):
            raise ModelError(f"The model returned an error. {str(data['error'].get('message') or '')[:200]}".strip())
        try:
            text = data["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ModelError("OpenRouter sent a reply with no answer in it.") from None
    except ModelError as e:
        trace.note("model", **seen, error=str(e))
        raise
    usage = data.get("usage") or {}
    cost = float(usage.get("cost") or 0.0)
    trace.note("model", **seen, reply=trace.head(text), cost=cost)
    return {"text": text, "cost": cost, "citations": _citations(data["choices"][0]["message"]),
            "tokens_in": int(usage.get("prompt_tokens") or 0), "tokens_out": int(usage.get("completion_tokens") or 0)}


def image(body: dict[str, Any]) -> Any:
    """One paid picture: the decoded reply of OpenRouter's picture door, or ModelError in plain words. Tests replace this."""
    return _post(body, key(), IMAGES, IMAGE_TIMEOUT)

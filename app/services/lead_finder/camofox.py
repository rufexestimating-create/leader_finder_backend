"""Camofox anti-detect browser (self-hosted, port 9377): opens pages in a fingerprint-spoofed Firefox,
bypasses Cloudflare and similar bot-checks, and returns the rendered HTML via JS evaluation.
Used as the primary fallback when a plain request is blocked (before FlareSolverr).
Off when CAMOFOX_URL is empty or the service isn't running.
"""
import logging
import time
import uuid

import httpx

from app.core.config import settings

log = logging.getLogger("uvicorn.error")

_down_until = 0.0
_SESSION = "lf-scraper"


def get(url: str, timeout: int = 30) -> tuple[str, str] | None:
    """(final url, html), or None when Camofox is off, down or the page still can't be opened"""
    global _down_until
    if not settings.CAMOFOX_URL or time.monotonic() < _down_until:
        return None
    tab_id = None
    user_id = f"lf-{uuid.uuid4().hex[:8]}"
    base = settings.CAMOFOX_URL.rstrip("/")
    try:
        # 1. Open tab
        r = httpx.post(f"{base}/tabs",
                       json={"userId": user_id, "sessionKey": _SESSION, "url": url},
                       timeout=timeout + 10)
        r.raise_for_status()
        data = r.json()
        tab_id = data.get("tabId")
        nav_ok = data.get("navigationOk", False)
        status = data.get("httpStatus", 0)
        final_url = data.get("url") or url
        if not tab_id or not nav_ok or status >= 400:
            return None

        # 2. Wait a moment for JS to render
        time.sleep(2)

        # 3. Evaluate to get full HTML
        er = httpx.post(f"{base}/tabs/{tab_id}/evaluate",
                        json={"userId": user_id, "expression": "document.documentElement.outerHTML"},
                        timeout=20)
        er.raise_for_status()
        html = er.json().get("result") or ""
        if len(html) < 500:
            return None
        return final_url, html

    except (httpx.ConnectError, httpx.ConnectTimeout):
        _down_until = time.monotonic() + 300
        return None
    except (httpx.HTTPError, ValueError, KeyError) as e:
        log.info("camofox failed for %s: %s", url, type(e).__name__)
        return None
    finally:
        # 4. Clean up tab
        if tab_id:
            try:
                httpx.delete(f"{base}/tabs/{tab_id}",
                             params={"userId": user_id}, timeout=5)
            except Exception:
                pass

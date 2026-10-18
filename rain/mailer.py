"""Send letters by email through the Resend API.

The API key lives in secrets.env as RESEND_API_KEY. With Resend's shared
onboarding@resend.dev sender, mail can only go to the address that owns the Resend
account; a verified domain lifts that.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import config

RESEND_URL = "https://api.resend.com/emails"


def api_key() -> str | None:
    return config.read_secrets().get("RESEND_API_KEY") or None


def send(*, to: str, sender: str, subject: str, html: str, text: str,
         timeout: int = 30) -> tuple[bool, str]:
    """Returns (ok, message id or error)."""
    key = api_key()
    if not key:
        return False, "RESEND_API_KEY is not set in secrets.env"
    payload = json.dumps({
        "from": sender, "to": [to], "subject": subject, "html": html, "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(
        RESEND_URL, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            # Resend sits behind Cloudflare, which turns away urllib's default agent.
            "User-Agent": f"rain/0.1 (+{config.SITE})",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
        return True, str(body.get("id") or "sent")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        return False, f"HTTP {exc.code}: {detail}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"

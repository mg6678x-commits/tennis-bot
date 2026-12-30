"""Phone push for real bets (ntfy), shared by the pre-match and table tennis bots (Dec 30 2026, user asked:
they weren't getting notified). Needs the NTFY_TOPIC secret in the workflow's env; without it, does nothing."""
import os
from datetime import datetime, timedelta, timezone

import requests

TOPIC = os.environ.get("NTFY_TOPIC", "")


def american(px):
    try:
        px = float(px)
    except (TypeError, ValueError):
        return "?"
    if not 0 < px < 1:
        return "?"
    return f"-{round(100 * px / (1 - px))}" if px > 0.5 else f"+{round(100 * (1 - px) / px)}"


def bet(title, body, url=None):
    """Push one placed bet. Never raises."""
    if not TOPIC:
        return False
    stamp = (datetime.now(timezone.utc) - timedelta(hours=5)).strftime("%I:%M %p").lstrip("0")
    headers = {"Title": title.encode("utf-8"), "Tags": "moneybag"}
    if url:
        headers["Click"] = url
    try:
        r = requests.post(f"https://ntfy.sh/{TOPIC}", data=f"Placed {stamp} ET.\n{body}".encode("utf-8"),
                          headers=headers, timeout=8)
        return r.status_code < 300
    except Exception:  # noqa
        return False

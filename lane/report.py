"""Reports go out through a Sprites connector, never with a secret on the Sprite.

LANE_REPORT_URL is the connector's gateway URL, for example a Custom API
connector that wraps a chat webhook. The gateway recognises the calling Sprite
by Fly.io's request signature and attaches the stored credential itself, so
this module sends no Authorization header at all.
"""

import json
import sys
import time
import urllib.request

ICONS = {"claim": "🦃", "heartbeat": "💓", "red": "🔴", "green": "🟢",
         "pr": "📬", "skip": "🍂", "error": "🔥", "idle": "😴"}


def line(kind: str, text: str, repo: str = "") -> str:
    where = f" `{repo}`" if repo else ""
    return f"{ICONS.get(kind, '•')} **headless-lane**{where}: {text}"


def escape(text: str) -> str:
    """Plain text for chat: no markup, links-by-brackets or mentions from issue titles."""
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("@", "@\u200b")


def send(report_url: str, kind: str, text: str, repo: str = "", opener=None) -> bool:
    msg = line(kind, escape(text), repo)
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)
    if not report_url.startswith("https://"):
        return False  # reports off, or not a gateway URL
    # Slack-compatible payload: chat webhooks (Slack, and Discord's /slack
    # endpoint) accept it, so the connector target can change without code.
    body = json.dumps({"text": msg[:1900].replace("**", "*"),
                       "username": "headless-lane"}).encode()
    req = urllib.request.Request(report_url, data=body, method="POST")  # noqa: S310 - https only
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "headless-lane")
    try:
        with (opener or urllib.request.urlopen)(req, timeout=15) as resp:  # noqa: S310 - https only
            return 200 <= resp.status < 300
    except Exception as err:  # a report must never stop the work
        print("report failed:", err, file=sys.stderr, flush=True)
        return False

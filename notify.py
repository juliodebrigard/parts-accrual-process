"""#parts-accrual Slack channel (Julio + Franyeska).

Posts as the "Tune Rite Server" bot when its token is saved (so replies can be read and answered
in the same thread), otherwise through the channel's incoming webhook.
"""
import requests

from config import SLACK_BOT_TOKEN_FILE, SLACK_CHANNEL, SLACK_WEBHOOK_FILE

API = "https://slack.com/api"


def _bot():
    return SLACK_BOT_TOKEN_FILE.read_text().strip() if SLACK_BOT_TOKEN_FILE.exists() else None


def _call(method, http="post", **params):
    tok = _bot()
    if not tok:
        raise RuntimeError("no Slack bot token saved")
    fn = requests.post if http == "post" else requests.get
    kw = {"json": params} if http == "post" else {"params": params}
    r = fn(f"{API}/{method}", headers={"Authorization": f"Bearer {tok}"}, timeout=30, **kw)
    r.raise_for_status()
    out = r.json()
    if not out.get("ok"):
        raise RuntimeError(f"Slack {method}: {out.get('error')}")
    return out


def slack(text, thread_ts=None):
    """Post a message (in a thread if thread_ts). Returns its ts when posted as the bot, else None."""
    if _bot():
        args = {"channel": SLACK_CHANNEL, "text": text, "unfurl_links": False}
        if thread_ts:
            args["thread_ts"] = thread_ts
        return _call("chat.postMessage", **args)["ts"]
    r = requests.post(SLACK_WEBHOOK_FILE.read_text().strip(), json={"text": text}, timeout=30)
    r.raise_for_status()
    return None


def history(oldest):
    """Channel messages newer than `oldest` (ts), oldest first."""
    msgs, cursor = [], None
    while True:
        args = {"channel": SLACK_CHANNEL, "oldest": oldest, "limit": 200}
        if cursor:
            args["cursor"] = cursor
        out = _call("conversations.history", http="get", **args)
        msgs += out.get("messages", [])
        cursor = (out.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return sorted(msgs, key=lambda m: float(m["ts"]))


def replies(thread_ts):
    """Replies in a thread (without the parent), oldest first."""
    out = _call("conversations.replies", http="get", channel=SLACK_CHANNEL, ts=thread_ts, limit=200)
    return [m for m in out.get("messages", []) if m["ts"] != thread_ts]

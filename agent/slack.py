"""Minimal Slack Web API client with a hard allowlist.

Read calls use the *user* token (search.messages needs one). The only write
call is a DM from the app's *bot* to the configured owner (me_user_id). There
is deliberately no way to post into a channel or thread from this module.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://slack.com/api/"
READ_METHODS = {"conversations.history", "conversations.replies", "search.messages", "chat.getPermalink"}


class SlackError(Exception):
    pass


class Slack:
    def __init__(self, user_token: str, bot_token: str, me_user_id: str, opener=urllib.request.urlopen):
        """user_token is required (reads). bot_token is only needed by dm_me(), so phases that never DM
        (prepare) run without it."""
        if not user_token:
            raise SlackError("SLACK_USER_TOKEN is required")
        if not (me_user_id or "").startswith(("U", "W")):
            raise SlackError(f"me_user_id must be a user id (U…/W…), got {me_user_id!r}")  # never a channel
        self._user = user_token
        self._bot = bot_token
        self.me = me_user_id
        self._open = opener

    # -- transport ---------------------------------------------------------
    def _call(self, method: str, token: str, params: dict, post: bool = False) -> dict:
        """Every failure (HTTP, network, timeout, bad JSON) surfaces as SlackError; transient ones are retried."""
        for attempt in range(4):
            if post:
                req = urllib.request.Request(
                    API + method, data=json.dumps(params).encode(),
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
            else:
                req = urllib.request.Request(
                    API + method + "?" + urllib.parse.urlencode(params),
                    headers={"Authorization": f"Bearer {token}"})
            try:
                with self._open(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as e:
                if (e.code == 429 or e.code >= 500) and attempt < 3:
                    time.sleep(min(int(e.headers.get("Retry-After", "5") or 5), 30))
                    continue
                raise SlackError(f"{method}: HTTP {e.code}") from e
            except (urllib.error.URLError, OSError, ValueError) as e:  # DNS, reset, timeout, non-JSON
                if attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise SlackError(f"{method}: {type(e).__name__}: {e}") from e
            if not isinstance(data, dict):
                raise SlackError(f"{method}: unexpected response")
            if not data.get("ok"):
                if data.get("error") == "ratelimited" and attempt < 3:
                    time.sleep(5)
                    continue
                raise SlackError(f"{method}: {data.get('error')}")
            return data
        raise SlackError(f"{method}: retries exhausted")

    def _read(self, method: str, **params) -> dict:
        assert method in READ_METHODS, method
        return self._call(method, self._user, params)

    # -- reads -------------------------------------------------------------
    def recent_threads(self, channel: str, oldest: float) -> list[dict]:
        """Parent messages in `channel` with replies newer than `oldest` (plus new top-level posts)."""
        out, cursor = [], None
        # Thread parents can be old while replies are new: look back further for parents.
        parent_oldest = oldest - 14 * 86400
        while True:
            params = {"channel": channel, "oldest": f"{parent_oldest:.6f}", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self._read("conversations.history", **params)
            for m in data.get("messages", []):
                latest = float(m.get("latest_reply") or m["ts"])
                if latest > oldest:
                    out.append(m)
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out

    def thread(self, channel: str, ts: str) -> list[dict]:
        msgs, cursor = [], None
        while True:
            params = {"channel": channel, "ts": ts, "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self._read("conversations.replies", **params)
            msgs.extend(data.get("messages", []))
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return msgs

    def search_mentions(self, after_ts: float) -> list[tuple[str, str]]:
        """(channel_id, thread_ts) pairs for messages mentioning me since after_ts (any channel I can see)."""
        day = time.strftime("%Y-%m-%d", time.gmtime(after_ts - 86400))
        data = self._read("search.messages", query=f"<@{self.me}> after:{day}", count=100, sort="timestamp")
        out = []
        for m in (data.get("messages") or {}).get("matches", []):
            if float(m["ts"]) <= after_ts:
                continue
            ch = (m.get("channel") or {}).get("id")
            link = m.get("permalink") or ""
            q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
            thread_ts = (q.get("thread_ts") or [m["ts"]])[0]
            if ch:
                out.append((ch, thread_ts))
        return out

    def permalink(self, channel: str, ts: str) -> str:
        try:
            return self._read("chat.getPermalink", channel=channel, message_ts=ts)["permalink"]
        except SlackError:
            return f"slack://channel?id={channel}&message={ts}"

    # -- the only write ----------------------------------------------------
    def dm_me(self, text: str, blocks: list | None = None) -> None:
        """DM the owner from the bot (plain text; blocks are for the webhook channel). Channel is fixed to me_user_id; nothing else is postable."""
        if not self._bot:
            raise SlackError("SLACK_BOT_TOKEN is not available in this phase")
        for chunk in _chunks(text, 3800):
            self._call("chat.postMessage", self._bot,
                       {"channel": self.me, "text": chunk, "unfurl_links": False, "unfurl_media": False},
                       post=True)


def _chunks(text: str, size: int):
    while text:
        if len(text) <= size:
            yield text
            return
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        yield text[:cut]
        text = text[cut:].lstrip("\n")


class NoSlack:
    """Stand-in when no Slack tokens are configured (manual, PR-only mode): nothing is scanned,
    and DMs go to the Actions log instead. The review report in reports/ is the output."""
    me = ""

    def recent_threads(self, channel: str, oldest: float) -> list[dict]:
        return []

    def thread(self, channel: str, ts: str) -> list[dict]:
        return []

    def search_mentions(self, after_ts: float) -> list[tuple[str, str]]:
        return []

    def permalink(self, channel: str, ts: str) -> str:
        return ""

    def dm_me(self, text: str, blocks: list | None = None) -> None:
        print(f"[no Slack configured; DM not sent]\n{text}")


WEBHOOK_RE = re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9]+(?:/[A-Za-z0-9]+)+")


def neutralize_mentions(text: str) -> str:
    """Channel posts must never ping: <!channel>, <!here>, <@U…> from model or error text become inert."""
    return (text or "").replace("<!", "&lt;!").replace("<@", "&lt;@")


def post_webhook(url: str, text: str, opener=urllib.request.urlopen, blocks: list | None = None) -> None:
    """Post to the one channel an Incoming Webhook is bound to (Slack fixes the channel, not us)."""
    # Errors never carry the URL or its path (the path is the secret, and only the full URL is masked in logs).
    if not WEBHOOK_RE.fullmatch(url or ""):
        raise SlackError("SLACK_WEBHOOK_URL is not a https://hooks.slack.com/services/… URL (check for spaces or line breaks)")
    payload = {"text": neutralize_mentions(text), "unfurl_links": False, "unfurl_media": False}
    if blocks:
        payload["blocks"] = blocks
    for attempt in range(4):
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with opener(req, timeout=30) as r:
                if r.read().decode(errors="replace").strip() == "ok":
                    return
                raise SlackError("webhook: unexpected response")
        except SlackError:
            raise
        except urllib.error.HTTPError as e:
            try:
                why = re.sub(r"[^a-z_]", "", e.read(80).decode(errors="replace"))[:40]  # Slack's error code
            except Exception:
                why = ""
            if e.code == 429 and attempt < 3:
                time.sleep(5)
                continue
            if e.code == 400 and "blocks" in payload:
                payload.pop("blocks")  # Slack rejected the layout: still deliver the text version
                continue
            raise SlackError(f"webhook: HTTP {e.code} {why}".rstrip()) from None
        except Exception as e:
            raise SlackError(f"webhook: {type(e).__name__}") from None
    raise SlackError("webhook: retries exhausted")


class Notifier:
    """Wraps a Slack/NoSlack client: dm_me() also posts to the webhook channel. Raises only if every
    configured destination failed, so callers keep their retry-on-failure behaviour."""

    def __init__(self, inner, webhook_url: str, opener=urllib.request.urlopen):
        self._inner = inner
        self._webhook = webhook_url
        self._open = opener

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def dm_me(self, text: str, blocks: list | None = None) -> None:
        sent, err = False, None
        try:
            post_webhook(self._webhook, text, self._open, blocks)
            sent = True
        except SlackError as e:
            err = e
        if isinstance(self._inner, Slack):
            try:
                self._inner.dm_me(text)
                sent = True
            except SlackError as e:
                err = err or e
        if not sent:
            raise err

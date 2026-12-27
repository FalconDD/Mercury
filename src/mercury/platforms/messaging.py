"""Text transports adapted from Hermes Telegram, Matrix, Mattermost and Slack plugins."""

import asyncio
import contextlib
import json
from urllib.parse import quote, urlencode
from uuid import uuid4

from ..platform import Platform
from ..source import SessionSource
from ..transport.base import BaseAdapter, SendResult, chunk_message
from ..transport.events import MessageEvent
from . import register


async def api(session, platform, settings, method, data=None):
    token = settings["token"]
    headers = {}
    if platform == "telegram":
        url = f"https://api.telegram.org/bot{token}/{method}"
    else:
        base = {
            "matrix": settings.get("server", "") + "/_matrix/client/v3",
            "discord": "https://discord.com/api/v10",
            "slack": "https://slack.com/api",
            "mattermost": settings.get("server", "") + "/api/v4",
        }[platform]
        url = f"{base}/{method}"
        if method == "apps.connections.open":
            token = settings["app_token"]
        headers["Authorization"] = ("Bot " if platform == "discord" else "Bearer ") + token
    verb = "GET" if data is None else "POST"
    if platform == "matrix" and data is not None:
        verb = "PUT"
    async with session.request(
        verb, url, headers=headers, json=data, timeout=35, allow_redirects=False
    ) as response:
        if not 200 <= response.status < 300:
            from ..bridges import Refused

            reason = {
                401: "Token rejected. Check the account and token.",
                403: "Access denied. Check scopes and channel permissions.",
                404: "Account or conversation not found. Check IDs and bot membership.",
                429: "Rate limit reached. Wait before retrying.",
            }
            raise Refused(reason.get(response.status, "The platform refused this request."))
        result = await response.json()
        if isinstance(result, dict) and result.get("ok") is False:
            from ..bridges import Refused

            raise Refused("Check app installation, token type and required API scopes.")
        return result["result"] if platform == "telegram" else result


async def check_room(session, settings, room):
    state = await api(session, "matrix", settings, "rooms/" + quote(room, safe="") + "/state")
    if any(event.get("type") == "m.room.encryption" for event in state):
        from ..bridges import Refused

        raise Refused("Encrypted Matrix rooms are unsupported. Select an unencrypted room.")


async def identify(session, p, settings):
    if p == "matrix":
        me = await api(session, p, settings, "account/whoami")
        rooms = await api(session, p, settings, "joined_rooms")
        for room in settings["channels"]:
            if room not in rooms["joined_rooms"]:
                from ..bridges import Refused

                raise Refused("Join each selected Matrix room with the bridge account first.")
            await check_room(session, settings, room)
        return {"id": me["user_id"]}
    if p == "telegram":
        me = await api(session, p, settings, "getMe")
        if (await api(session, p, settings, "getWebhookInfo")).get("url"):
            from ..bridges import Refused

            raise Refused("This bot uses a webhook. Use a dedicated polling bot.")
        return me
    if p == "slack":
        me = await api(session, p, settings, "auth.test", {})
        return {"id": me["user_id"], "username": me["user"]}
    return await api(session, p, settings, "users/@me" if p == "discord" else "users/me")


async def probe(p, settings):
    from ..bridges import Refused

    try:
        import aiohttp

        async with asyncio.timeout(20), aiohttp.ClientSession() as session:
            me = await identify(session, p, settings)
            if p == "discord":
                for server in settings["servers"]:
                    await api(session, p, settings, "guilds/" + server)
                for channel in set(
                    settings["channels"] + [settings["home_channel"], settings["home_thread"]]
                ) - {""}:
                    info = await api(session, p, settings, "channels/" + channel)
                    if settings["servers"] and info.get("guild_id") not in settings["servers"]:
                        raise Refused("A channel is outside the selected servers.")
            elif p == "slack":
                await api(session, p, settings, "apps.connections.open", {})
            elif p == "mattermost":
                for channel in settings["channels"]:
                    await api(session, p, settings, "channels/" + channel)
            elif p == "telegram":
                for channel in settings["channels"]:
                    await api(session, p, settings, "getChat", {"chat_id": channel})
            if p in ("matrix", "mattermost"):
                # A self-hosted endpoint must never be able to echo the token.
                return "on configured server"
            return str(me["id"])
    except Refused:
        raise
    except Exception:
        raise Refused(
            "Test failed. Check credentials, network, bot membership and conversation IDs."
        ) from None


class Messaging(BaseAdapter):
    def __init__(self, platform, **settings):
        super().__init__(platform)
        self.settings = settings
        self.session = self.reader = None
        self.offset = None
        self.problem = ""

    async def call(self, method, data=None):
        return await api(self.session, self.platform, self.settings, method, data)

    async def connect(self, *, is_reconnect=False):
        import aiohttp

        self.session = aiohttp.ClientSession()
        try:
            async with asyncio.timeout(20):
                self.me = str((await identify(self.session, self.platform, self.settings))["id"])
                if self.platform == "matrix":
                    # Establish a live cursor without replaying pre-activation history.
                    self.offset = (await self.call("sync?timeout=0"))["next_batch"]
                ws = await self.open_socket()
        except Exception:
            await self.disconnect()
            raise
        self._connected = True
        self.reader = asyncio.create_task(self.listen(ws))
        return True

    async def open_socket(self):
        if self.platform in ("telegram", "matrix"):
            return None
        if self.platform == "slack":
            url = (await self.call("apps.connections.open", {}))["url"]
            if not url.startswith("wss://"):
                raise ValueError()
            return await self.session.ws_connect(url, heartbeat=25)
        url = "wss://" + self.settings["server"][8:] + "/api/v4/websocket"
        ws = await self.session.ws_connect(url, heartbeat=25)
        # Never send a token to the destination of a WebSocket redirect.
        if str(ws._response.url.origin()).replace("https:", "wss:") != url.split("/api/")[0]:
            await ws.close()
            raise ValueError()
        await ws.send_json(
            {"seq": 1, "action": "authentication_challenge", "data": {"token": self.settings["token"]}}
        )
        while True:
            event = await ws.receive_json(timeout=10)
            if event.get("seq_reply") == 1:
                if event.get("status") == "OK":
                    return ws
                await ws.close()
                raise ValueError()

    async def disconnect(self):
        self._connected = False
        if self.reader:
            self.reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.reader
        if self.session:
            await self.session.close()

    async def listen(self, ws):
        delay = 2
        while True:
            try:
                if self.platform == "matrix":
                    batch = await self.call("sync?" + urlencode(dict(timeout=20000, since=self.offset)))
                    for room, joined in batch.get("rooms", {}).get("join", {}).items():
                        if room not in self.settings["channels"]:
                            continue
                        events = joined.get("timeline", {}).get("events", [])
                        if events:
                            await check_room(self.session, self.settings, room)
                        for event in events:
                            await self.receive(dict(event, room_id=room))
                    self.offset = batch["next_batch"]
                elif self.platform == "telegram":
                    updates = await self.call(
                        "getUpdates",
                        {"offset": self.offset or 0, "timeout": 20, "allowed_updates": ["message"]},
                    )
                    for update in updates:
                        await self.receive(update.get("message", {}))
                        self.offset = update["update_id"] + 1
                else:
                    if ws is None:
                        ws = await asyncio.wait_for(self.open_socket(), 25)
                    frame = await ws.receive_json()
                    if self.platform == "slack":
                        if frame.get("type") == "disconnect":
                            raise ConnectionError()
                        if "envelope_id" in frame:
                            await ws.send_json({"envelope_id": frame["envelope_id"]})
                        await self.receive(frame.get("payload", {}).get("event", {}))
                    elif frame.get("event") == "posted":
                        await self.receive(json.loads(frame["data"]["post"]))
                self._connected, self.problem, delay = True, "", 2
            except Exception:
                self._connected = False
                self.problem = (
                    "Connection interrupted. Retrying. Check network, tokens and competing clients."
                )
                if ws is not None:
                    await ws.close()
                    ws = None
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    def permits_source(self, source):
        """Recheck persisted origins against the current account policy."""
        return (str(source.chat_id) in self.settings["channels"] and
                str(getattr(source, "user_id", "")) in self.settings["allowed_users"])

    async def receive(self, event):
        if self.platform == "matrix":
            content = event.get("content", {})
            if event.get("type") != "m.room.message" or content.get("msgtype") != "m.text":
                return
            if content.get("m.relates_to", {}).get("rel_type") == "m.replace":
                return
            user, channel = event.get("sender"), event.get("room_id")
            text, mid, thread = content.get("body"), event.get("event_id"), None
        elif self.platform == "telegram":
            author = event.get("from", {})
            if author.get("is_bot") or event.get("sender_chat"):
                return
            user, channel = str(author.get("id")), str(event.get("chat", {}).get("id"))
            text, mid = event.get("text"), event.get("message_id")
            thread = event.get("message_thread_id") if event.get("is_topic_message") else None
        elif self.platform == "slack":
            if event.get("type") != "message" or any(event.get(k) for k in ("bot_id", "app_id", "subtype")):
                return
            user, channel = event.get("user"), event.get("channel")
            text, mid, thread = event.get("text"), event.get("ts"), event.get("thread_ts")
        else:
            if event.get("type") or event.get("props", {}).get("from_webhook"):
                return
            user, channel = event.get("user_id"), event.get("channel_id")
            text, mid, thread = event.get("message"), event.get("id"), event.get("root_id")
        if (
            not text
            or not mid
            or user == self.me
            or user not in self.settings["allowed_users"]
            or channel not in self.settings["channels"]
        ):
            return
        source = SessionSource(
            self.platform,
            channel,
            user_id=user,
            message_id=str(mid),
            thread_id=str(thread) if thread else None,
            chat_type="thread" if thread else "channel",
        )
        await self.handle_message(MessageEvent(text, source=source, message_id=str(mid), user_id=user))

    async def _send_impl(self, chat_id, content, *, reply_to=None, metadata=None):
        if chat_id not in self.settings["channels"] or not content:
            return SendResult(False, error="Empty message or unauthorized conversation.")
        thread = (metadata or {}).get("thread_id")
        try:
            for chunk in chunk_message(content, 3900):
                if self.platform == "matrix":
                    await check_room(self.session, self.settings, chat_id)
                    path = "rooms/" + quote(chat_id, safe="") + "/send/m.room.message/" + uuid4().hex
                    mid = (await self.call(path, {"msgtype": "m.text", "body": chunk}))["event_id"]
                elif self.platform == "telegram":
                    data = {"chat_id": int(chat_id), "text": chunk}
                    if thread:
                        data["message_thread_id"] = int(thread)
                    if reply_to and str(reply_to).isascii() and str(reply_to).isdigit():
                        data["reply_parameters"] = {
                            "message_id": int(reply_to),
                            "allow_sending_without_reply": True,
                        }
                    mid = (await self.call("sendMessage", data))["message_id"]
                elif self.platform == "slack":
                    data = {"channel": chat_id, "text": chunk, "mrkdwn": False}
                    if thread:
                        data["thread_ts"] = thread
                    mid = (await self.call("chat.postMessage", data))["ts"]
                else:
                    data = {"channel_id": chat_id, "message": chunk, "props": {"disable_mentions": True}}
                    if thread:
                        data["root_id"] = thread
                    mid = (await self.call("posts", data))["id"]
            return SendResult(True, message_id=str(mid))
        except Exception:
            return SendResult(False, error="Message rejected or service unavailable.")


for platform in (Platform.TELEGRAM, Platform.SLACK, Platform.MATRIX, Platform.MATTERMOST):
    register(platform, Messaging)

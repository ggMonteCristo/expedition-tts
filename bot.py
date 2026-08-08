"""
ExpeditionTTS relay bot for Last Free Nation IRL streaming.

What it does
------------
Listens to your Twitch chat over EventSub (WebSocket). When a MOD or VIP
(or you, the broadcaster) *replies* to a viewer's message and types `!q`,
the bot reads the replied-to message + the original author's name, and posts:

    <Asker> asks: <their question>

...through the ExpeditionTTS account. Your phone runs TT5 set to voice ONLY
ExpeditionTTS, so your earpiece hears the clean, attributed question and
nothing else. Mods can also type `!q <question text>` inline if they'd rather
not use the reply feature.

Design goals (for an unattended, weeks-long trip):
  * Auto-refreshing tokens so it never dies at the 4-hour token expiry.
  * Auto-reconnect on any WebSocket drop, with re-subscribe.
  * Cooldown + de-dupe so an exciting moment can't flood the queue.
  * A tiny built-in web page for one-time login (no code, no local tools)
    that doubles as a health check for the host.

You should never need to edit this file. If something breaks, copy the log
line from the Railway dashboard and send it over; a fix is a file swap, not
a code session on your end.
"""

import asyncio
import json
import logging
import os
import secrets
import time
from collections import deque
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

# --------------------------------------------------------------------------
# Configuration (all via environment variables set in the Railway dashboard)
# --------------------------------------------------------------------------
CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
REFRESH_TOKEN = os.environ.get("TWITCH_BOT_REFRESH_TOKEN", "").strip()
CHANNEL = os.environ.get("TWITCH_CHANNEL", "").strip().lower()
REDIRECT_URI = os.environ.get("TWITCH_REDIRECT_URI", "").strip()
PORT = int(os.environ.get("PORT", "8080"))

# Who is allowed to trigger !q. Badge set_ids from the chat event.
ALLOWED_ROLES = {
    r.strip().lower()
    for r in os.environ.get("ALLOWED_ROLES", "broadcaster,moderator,vip").split(",")
    if r.strip()
}
COOLDOWN_SECONDS = float(os.environ.get("COOLDOWN_SECONDS", "3"))
COMMAND = os.environ.get("COMMAND", "!q").strip().lower()
# Max characters of a relayed question (Twitch hard-caps messages near 500).
MAX_LEN = 480

# Scopes the ExpeditionTTS account must grant:
#   user:read:chat   -> read the channel's chat via EventSub
#   user:write:chat  -> post the relayed line
#   user:bot         -> be recognised as a bot / allow the above
SCOPES = ["user:read:chat", "user:write:chat", "user:bot"]

OAUTH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
OAUTH_AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"
OAUTH_VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
HELIX = "https://api.twitch.tv/helix"
EVENTSUB_WS = "wss://eventsub.wss.twitch.tv/ws"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("expedition-tts")

VERSION = "v3-diag"  # bump this each deploy so the startup log confirms it's live


# --------------------------------------------------------------------------
# Token management: swap the long-lived refresh token for short-lived access
# tokens, and refresh before they expire (or on demand after a 401).
# --------------------------------------------------------------------------
class TokenManager:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.access_token = None
        self.expires_at = 0.0
        self._lock = asyncio.Lock()

    async def refresh(self):
        async with self._lock:
            data = {
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": REFRESH_TOKEN,
            }
            async with self.session.post(OAUTH_TOKEN_URL, data=data) as resp:
                body = await resp.json()
                if resp.status != 200:
                    raise RuntimeError(f"Token refresh failed ({resp.status}): {body}")
                self.access_token = body["access_token"]
                # Refresh a minute early to be safe.
                self.expires_at = time.time() + int(body.get("expires_in", 3600)) - 60
                log.info("Access token refreshed; valid ~%ss", body.get("expires_in"))
                return self.access_token

    async def get(self):
        if not self.access_token or time.time() >= self.expires_at:
            await self.refresh()
        return self.access_token

    def headers(self):
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Client-Id": CLIENT_ID,
        }


# --------------------------------------------------------------------------
# Small Helix helpers
# --------------------------------------------------------------------------
async def validate_token(session, access_token):
    headers = {"Authorization": f"OAuth {access_token}"}
    async with session.get(OAUTH_VALIDATE_URL, headers=headers) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Token validation failed: {resp.status}")
        return await resp.json()


async def get_user_id(session, tokens, login):
    await tokens.get()
    params = {"login": login}
    async with session.get(f"{HELIX}/users", headers=tokens.headers(), params=params) as resp:
        body = await resp.json()
        if resp.status != 200 or not body.get("data"):
            raise RuntimeError(f"Could not look up user '{login}': {resp.status} {body}")
        return body["data"][0]["id"]


# --------------------------------------------------------------------------
# The relay bot
# --------------------------------------------------------------------------
class RelayBot:
    def __init__(self, session, tokens):
        self.session = session
        self.tokens = tokens
        self.bot_user_id = None
        self.bot_login = None
        self.broadcaster_id = None
        self._last_sent_at = 0.0
        self._recent = deque(maxlen=30)  # for de-dupe

    async def bootstrap(self):
        token = await self.tokens.get()
        info = await validate_token(self.session, token)
        self.bot_user_id = info["user_id"]
        self.bot_login = info["login"]
        missing = [s for s in SCOPES if s not in info.get("scopes", [])]
        if missing:
            log.warning("Token is missing scopes: %s (re-run the login page)", missing)
        self.broadcaster_id = await get_user_id(self.session, self.tokens, CHANNEL)
        log.info(
            "Bot account: %s (id %s). Relaying in channel: %s (id %s).",
            self.bot_login, self.bot_user_id, CHANNEL, self.broadcaster_id,
        )

    # ---- sending -------------------------------------------------------
    async def send(self, message):
        message = message.strip()
        if len(message) > MAX_LEN:
            message = message[: MAX_LEN - 1].rstrip() + "\u2026"  # ellipsis
        payload = {
            "broadcaster_id": self.broadcaster_id,
            "sender_id": self.bot_user_id,
            "message": message,
        }
        for attempt in (1, 2):
            await self.tokens.get()
            async with self.session.post(
                f"{HELIX}/chat/messages", headers=self.tokens.headers(), json=payload
            ) as resp:
                if resp.status == 401 and attempt == 1:
                    log.info("Send got 401; refreshing token and retrying.")
                    await self.tokens.refresh()
                    continue
                body = await resp.json()
                if resp.status == 200:
                    sent = body.get("data", [{}])[0]
                    if sent.get("is_sent"):
                        log.info("Relayed: %s", message)
                    else:
                        # Twitch accepted the call but dropped the message
                        # (e.g. identical to a very recent one, or filtered).
                        reason = sent.get("drop_reason") or {}
                        log.warning("Message not sent: %s", reason.get("message", reason))
                else:
                    log.error("Send failed (%s): %s", resp.status, body)
                return

    # ---- command logic -------------------------------------------------
    def _allowed(self, event):
        roles = {b.get("set_id", "").lower() for b in event.get("badges", [])}
        return bool(roles & ALLOWED_ROLES)

    def _passes_gate(self, line):
        now = time.time()
        if now - self._last_sent_at < COOLDOWN_SECONDS:
            log.info("Cooldown active; dropping: %s", line)
            return False
        key = line.lower().strip()
        if key in self._recent:
            log.info("Duplicate; dropping: %s", line)
            return False
        self._last_sent_at = now
        self._recent.append(key)
        return True

    async def handle_message(self, event):
        raw = (event.get("message", {}).get("text") or "").strip()
        if not raw:
            return
        reply = event.get("reply")

        # DIAGNOSTIC (temporary): fire for ANY reply or ANY message containing
        # the command, BEFORE matching, so we can see exactly what Twitch sends
        # for a reply — including cases the command match would otherwise drop.
        if reply or (COMMAND in raw.lower()):
            log.info(
                "DIAG chatter=%s is_reply=%s raw=%r reply_keys=%s",
                event.get("chatter_user_login"),
                bool(reply), raw,
                sorted(reply.keys()) if isinstance(reply, dict) else None,
            )

        # When a user REPLIES to a message, Twitch prepends the parent author's
        # @mention to the text (e.g. "@Adanion !q"). Strip any leading @mention
        # tokens so the command is matched whether typed inline or as a reply.
        tokens = raw.split()
        while tokens and tokens[0].startswith("@"):
            tokens.pop(0)
        if not tokens or tokens[0].lower() != COMMAND:
            return

        # Ignore our own posts defensively.
        if event.get("chatter_user_id") == self.bot_user_id:
            return
        if not self._allowed(event):
            log.info("Ignoring %s from non-mod/vip: %s", COMMAND, event.get("chatter_user_login"))
            return

        if reply and reply.get("parent_message_body"):
            asker = reply.get("parent_user_name") or reply.get("parent_user_login") or "someone"
            question = reply.get("parent_message_body").strip()
            line = f"{asker} asks: {question}"
        else:
            inline = " ".join(tokens[1:]).strip()
            if not inline:
                log.info("%s with no reply and no text; ignoring.", COMMAND)
                return
            line = f"Question: {inline}"

        if self._passes_gate(line):
            await self.send(line)

    # ---- EventSub WebSocket loop --------------------------------------
    async def _subscribe(self, session_id):
        await self.tokens.get()
        payload = {
            "type": "channel.chat.message",
            "version": "1",
            "condition": {
                "broadcaster_user_id": self.broadcaster_id,
                "user_id": self.bot_user_id,
            },
            "transport": {"method": "websocket", "session_id": session_id},
        }
        async with self.session.post(
            f"{HELIX}/eventsub/subscriptions", headers=self.tokens.headers(), json=payload
        ) as resp:
            body = await resp.json()
            if resp.status not in (200, 202):
                raise RuntimeError(f"Subscribe failed ({resp.status}): {body}")
            log.info("Subscribed to chat messages.")

    async def run_forever(self):
        backoff = 1
        url = EVENTSUB_WS
        while True:
            try:
                async with self.session.ws_connect(url, heartbeat=None) as ws:
                    log.info("EventSub WebSocket connected.")
                    backoff = 1
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
                            continue
                        data = json.loads(msg.data)
                        mtype = data.get("metadata", {}).get("message_type")
                        payload = data.get("payload", {})

                        if mtype == "session_welcome":
                            session_id = payload["session"]["id"]
                            await self._subscribe(session_id)
                        elif mtype == "session_keepalive":
                            pass  # connection is healthy; nothing to do
                        elif mtype == "notification":
                            event = payload.get("event", {})
                            try:
                                await self.handle_message(event)
                            except Exception:
                                log.exception("Error handling a chat message (continuing).")
                        elif mtype == "session_reconnect":
                            url = payload["session"]["reconnect_url"]
                            log.info("Twitch asked us to reconnect; switching URL.")
                            break  # reconnect to the new URL
                        elif mtype == "revocation":
                            log.error("Subscription revoked: %s", payload)
                            break
                # loop back around and reconnect
                log.info("WebSocket closed; reconnecting.")
            except Exception:
                log.exception("WebSocket error; reconnecting in %ss.", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
                url = EVENTSUB_WS  # fall back to the main URL on hard errors


# --------------------------------------------------------------------------
# Tiny web server: one-time login page + health check
# --------------------------------------------------------------------------
def build_web_app(state):
    app = web.Application()
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request):
        if state.get("running"):
            who = state.get("bot_login", "the bot account")
            return web.Response(
                text=(
                    f"ExpeditionTTS is running as {who}.\n"
                    f"Relaying !q from {', '.join(sorted(ALLOWED_ROLES))} "
                    f"in channel {CHANNEL}.\n"
                ),
                content_type="text/plain",
            )
        # Setup mode
        if not (CLIENT_ID and REDIRECT_URI):
            return web.Response(
                text=(
                    "Setup needed. Set TWITCH_CLIENT_ID and TWITCH_REDIRECT_URI "
                    "in the host dashboard first, then reload this page.\n"
                ),
                content_type="text/plain",
            )
        html = (
            "<html><body style='font-family:sans-serif;max-width:640px;margin:40px auto'>"
            "<h2>ExpeditionTTS setup</h2>"
            "<p>Click below, log in <b>as the ExpeditionTTS account</b> "
            "(not your main account), and approve. You'll get a refresh token "
            "to paste into the host dashboard.</p>"
            "<p><a href='/auth/login' style='font-size:18px'>Log in with Twitch</a></p>"
            "</body></html>"
        )
        return web.Response(text=html, content_type="text/html")

    @routes.get("/auth/login")
    async def login(request):
        state_token = secrets.token_urlsafe(16)
        state["oauth_state"] = state_token
        params = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state_token,
            "force_verify": "true",
        }
        raise web.HTTPFound(f"{OAUTH_AUTHORIZE_URL}?{urlencode(params)}")

    @routes.get("/auth/callback")
    async def callback(request):
        if request.query.get("state") != state.get("oauth_state"):
            return web.Response(text="State mismatch; start again at /", status=400)
        code = request.query.get("code")
        if not code:
            return web.Response(text=f"No code returned: {dict(request.query)}", status=400)
        data = {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        }
        async with state["session"].post(OAUTH_TOKEN_URL, data=data) as resp:
            body = await resp.json()
            if resp.status != 200:
                return web.Response(text=f"Token exchange failed: {body}", status=400)
        rt = body.get("refresh_token", "")
        html = (
            "<html><body style='font-family:sans-serif;max-width:640px;margin:40px auto'>"
            "<h2>Almost done</h2>"
            "<p>Copy this refresh token and paste it into the host dashboard as "
            "<code>TWITCH_BOT_REFRESH_TOKEN</code>, then redeploy:</p>"
            f"<textarea style='width:100%;height:90px'>{rt}</textarea>"
            "<p>After redeploy, this page will show &quot;running&quot;.</p>"
            "</body></html>"
        )
        return web.Response(text=html, content_type="text/html")

    app.add_routes(routes)
    return app


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------
async def main():
    state = {"running": False}
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        state["session"] = session

        app = build_web_app(state)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        log.info("Web server listening on port %s. Code version: %s", PORT, VERSION)

        if not (CLIENT_ID and CLIENT_SECRET and REFRESH_TOKEN and CHANNEL):
            log.warning(
                "Not fully configured yet. Open the app URL to finish login. "
                "Waiting… (need CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, CHANNEL)."
            )
            while True:
                await asyncio.sleep(3600)

        tokens = TokenManager(session)
        await tokens.refresh()
        bot = RelayBot(session, tokens)
        await bot.bootstrap()
        state["running"] = True
        state["bot_login"] = bot.bot_login
        await bot.run_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

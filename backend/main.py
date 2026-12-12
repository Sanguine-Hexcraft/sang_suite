import asyncio
import json
import os
import time
from collections import deque

from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import simpleobsws
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from announcer import Announcer
from chat import ChatBot
from commands import ChatCommands
from ledger import LedgerIngester
from mnm import DeathWatcher
from obs_backup import backup as backup_obs_config
from songs import SongQueue
from spotify import SpotifyWatcher
from subathon import Subathon
from twitch import ChatLine, TwitchAlerts
from zones import ZoneWatcher


# --- config -----------------------------------------------------------------
def _load_env(path: str = ".env") -> None:
    """Read simple KEY=VALUE lines from a .env file into os.environ.

    Dependency-free so we don't pull in python-dotenv. Existing environment
    variables win (setdefault), so you can still override a value per-shell.
    """
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()

OBS_WS_URL = os.getenv("OBS_WS_URL", "ws://localhost:4455")
OBS_WS_PASSWORD = os.getenv("OBS_WS_PASSWORD")  # None = connect without auth


# --- widget settings (Phase 8) ----------------------------------------------
# Distinct from .env above: that's secrets and machine wiring, this is the
# stuff you tweak while streaming. Every field has a default, so the app runs
# with no config.json at all and only writes one once you save from /control.
CONFIG_PATH = Path(__file__).parent / "config.json"


class AlertKindConfig(BaseModel):
    label: str
    # Hex only — the overlay splits this into an "r g b" triple to feed
    # rgb(var(--accent) / alpha), and a plain hex is what an <input
    # type="color"> on the control panel produces.
    accent: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    # Names a jingle in the overlay's SOUNDS table (frontend/src/audio/
    # sounds.ts), which owns the list; deliberately not an enum here so adding a
    # tune there doesn't need a matching backend change. An unknown name falls
    # back to the default jingle rather than erroring. Defaulted so a
    # config.json written before this field still validates.
    sound: str = "levelup"


DEFAULT_KINDS = {
    "follow": AlertKindConfig(label="NEW FOLLOWER", accent="#b06bff", sound="follow"),
    "sub": AlertKindConfig(label="NEW SUBSCRIBER", accent="#ffd166", sound="sub"),
    # Renewals, distinct from "sub" so a 14-month resub doesn't read
    # "NEW SUBSCRIBER". Shares the sub fanfare.
    "resub": AlertKindConfig(label="RESUBSCRIBED", accent="#ffb347", sound="sub"),
    "cheer": AlertKindConfig(label="BITS INCOMING", accent="#4dd6ff", sound="cheer"),
    # Channel point redeems (Phase 10). Teal, so it reads as its own category
    # next to the four Twitch-money events.
    "redeem": AlertKindConfig(label="REDEEMED", accent="#3ddc97", sound="levelup"),
    "raid": AlertKindConfig(label="INCOMING RAID", accent="#ff7a00", sound="raid"),
    # From the M&M Ledger (ledger.py), not Twitch. Pink, the one Dracula hue no
    # Twitch kind is near; and the jingle finally lives up to its name.
    "level_up": AlertKindConfig(label="LEVEL UP", accent="#ff79c6", sound="levelup"),
    # Manual alerts from /control arrive with no `kind` and land here.
    "generic": AlertKindConfig(label="ALERT", accent="#ff2d55", sound="levelup"),
}


class AlertConfig(BaseModel):
    # Bounded so a typo in config.json can't wedge an alert on screen forever.
    duration_ms: int = Field(default=8000, ge=500, le=60_000)
    # Peak gain of the level-up jingle, 0 = muted. The default is tuned for the
    # triangle wave the overlay synthesises; a squarer waveform reads louder at
    # the same gain, so retune this if you change the oscillator.
    volume: float = Field(default=0.45, ge=0.0, le=1.0)
    kinds: dict[str, AlertKindConfig] = DEFAULT_KINDS


class RewardConfig(BaseModel):
    """What a channel point reward should do when redeemed.

    Keyed by reward *id*, never title: titles get renamed on a whim and the id
    is stable across renames. Unconfigured rewards log a copy-pasteable line at
    redeem time rather than alerting, which is how you discover the ids.
    """

    # Shown on the overlay. None = use the reward's own title from Twitch, so
    # the common case needs no text duplicated into config.
    label: str | None = None
    # "alert" and "media" are understood; "chat" can now be built on the
    # Phase 12 bot (chat.py) but isn't routed yet. A plain
    # list so one reward can do several things at once.
    actions: list[str] = ["alert"]
    # Path under backend/media/, e.g. "videos/bait.webm". Served at /media/...
    # Required when actions includes "media"; ignored otherwise.
    media: str | None = None
    # Whether this clip cuts in or waits its turn. A five-second airhorn should
    # probably interrupt; a thirty-second bit should queue. The column people
    # forget when they list their redeems.
    interrupt: bool = False


class SongConfig(BaseModel):
    """Song request rules (Phase 13). Read by songs.py through a callable."""

    # Off by default: copyrighted music on stream can mute the VOD or earn a
    # DMCA strike, so requests are something you opt into, per stream.
    enabled: bool = False
    # Six minutes covers nearly every real song and refuses the hour-long mix.
    max_duration_s: int = Field(default=360, ge=30, le=3600)
    max_queue: int = Field(default=20, ge=1, le=200)
    # Songs one viewer may have *waiting* at once (the playing one doesn't count).
    per_user_limit: int = Field(default=1, ge=1, le=20)
    # Who may request. Stored now; enforced in 13c, once chat badges exist.
    who: Literal["everyone", "subs", "vip_mod"] = "everyone"
    # Player volume, 0-100, set from the dashboard's slider. The OBS fader
    # still sits on top of it; this is for balancing songs against the game
    # without leaving the dashboard.
    volume: int = Field(default=50, ge=0, le=100)
    # `!sr <title and/or artist>`. A search costs 100 of the free 10,000 daily
    # quota units where a link costs 1, so it's capped: the budget leaves
    # room for thousands of link lookups even when it's used up, and the
    # per-viewer cooldown stops one person spending it all.
    search_enabled: bool = True
    search_daily_budget: int = Field(default=60, ge=0, le=95)
    search_cooldown_s: int = Field(default=120, ge=0, le=3600)
    # Video ids and channel ids in one list -- they can't collide (channel ids
    # are 24 characters starting UC, video ids 11).
    blocklist: list[str] = []


class ChatConfig(BaseModel):
    """Chat reading (Phase 13c)."""

    # Logins never acted on, lowercase. Our own bot is excluded by user id
    # and doesn't need to be here. Loot boxes (Phase 15) reuse this list, so
    # bots don't claim loot either.
    bot_denylist: list[str] = [
        "nightbot",
        "streamelements",
        "streamlabs",
        "moobot",
        "fossabot",
        "wizebot",
        "sery_bot",
        "soundalerts",
    ]


class AnnounceConfig(BaseModel):
    """The bot's timed chat announcements (announcer.py)."""

    # The subathon pitch: tier times and time left, built from the live
    # timer. Only ever posts while a subathon is running or paused, so it can
    # stay on between subathons.
    subathon: bool = True
    # A limited-time offer. Off by default and switched off from the dashboard
    # when the offer expires; the text is editable there too.
    offer: bool = False
    offer_text: str = Field(
        default=(
            "Gift a sub to get the Corruption Harvester pet! And just watching "
            "the stream can drop the Caged Hatchling back attachment."
        ),
        max_length=500,  # Twitch's cap on one chat message
    )
    # Each message posts once per interval; the two are offset by half of it.
    interval_min: int = Field(default=30, ge=10, le=240)


class Config(BaseModel):
    alerts: AlertConfig = AlertConfig()
    announce: AnnounceConfig = AnnounceConfig()
    chat: ChatConfig = ChatConfig()
    # A new top-level key, so an existing config.json without it still loads
    # and gets these defaults -- unlike adding to `kinds`, which the file
    # replaces wholesale.
    songs: SongConfig = SongConfig()
    # Empty by default: a fresh install alerts on nothing until you add ids.
    rewards: dict[str, RewardConfig] = {}


def load_config() -> Config:
    """Read config.json, falling back to defaults if it's missing or broken.

    A malformed file shouldn't stop the server booting mid-stream — same
    graceful-degradation stance as OBS and Twitch being unreachable.
    """
    if CONFIG_PATH.exists():
        try:
            return Config.model_validate_json(CONFIG_PATH.read_text())
        except (ValueError, OSError) as exc:
            print(f"[config] {CONFIG_PATH.name} unusable, using defaults: {exc}")
    return Config()


def save_config(cfg: Config) -> None:
    CONFIG_PATH.write_text(cfg.model_dump_json(indent=2) + "\n")


config = load_config()


# --- OBS control ------------------------------------------------------------
class OBSController:
    """Holds one persistent connection to OBS's own websocket server.

    Note this is the *opposite* direction from the /ws relay below: here the
    backend is a client dialing OUT to OBS (default ws://localhost:4455),
    whereas /ws is a server the browser dials IN to.

    Connects lazily and reconnects if the socket has dropped, so the backend
    can start fine even when OBS isn't running yet — the error only surfaces
    when you actually press a control button.
    """

    def __init__(self, url: str, password: str | None):
        self._url = url
        self._password = password
        self._client: simpleobsws.WebSocketClient | None = None

    async def _ready_client(self) -> simpleobsws.WebSocketClient:
        if self._client is not None and self._client.is_identified():
            return self._client
        client = simpleobsws.WebSocketClient(url=self._url, password=self._password)
        await client.connect()
        await client.wait_until_identified()
        self._client = client
        return client

    async def call(self, request: simpleobsws.Request) -> simpleobsws.RequestResponse:
        """Send one request to OBS, translating failures into clean HTTP errors."""
        try:
            client = await self._ready_client()
            resp = await client.call(request)
        except (ConnectionError, OSError):
            # Couldn't reach OBS — drop the dead client so the next call retries.
            self._client = None
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Can't reach OBS at {self._url}. Is OBS running with the "
                    "WebSocket server enabled (Tools → WebSocket Server Settings)?"
                ),
            )
        if not resp.ok():
            raise HTTPException(
                status_code=502,
                detail=f"OBS rejected {request.requestType}: {resp.requestStatus}",
            )
        return resp

    async def disconnect(self) -> None:
        if self._client is not None:
            await self._client.disconnect()
            self._client = None


obs = OBSController(OBS_WS_URL, OBS_WS_PASSWORD)

# The port stream.sh serves on, which is also what the OBS browser sources
# point at (http://localhost:8000/overlay/alert).
OVERLAY_PORT = 8000


async def refresh_overlay_sources() -> None:
    """Reload every OBS browser source pointing at this backend.

    If OBS was already open when this process started, its overlay sources hit
    a dead port and are stuck on the browser's error page — no JS ran, so the
    reconnect loop in the frontend store can't rescue them. This presses the
    same "Refresh cache of current page" button you'd otherwise press by hand.
    Browser sources aimed anywhere else are left alone.
    """
    inputs = await obs.call(
        simpleobsws.Request("GetInputList", {"inputKind": "browser_source"})
    )
    for source in inputs.responseData["inputs"]:
        name = source["inputName"]
        settings = await obs.call(
            simpleobsws.Request("GetInputSettings", {"inputName": name})
        )
        url = settings.responseData["inputSettings"].get("url", "")
        if f"localhost:{OVERLAY_PORT}" not in url:
            continue
        await obs.call(
            simpleobsws.Request(
                "PressInputPropertiesButton",
                {"inputName": name, "propertyName": "refreshnocache"},
            )
        )


async def _refresh_once_serving() -> None:
    """Wait until we're actually accepting connections, then refresh OBS.

    Uvicorn runs lifespan startup *before* it binds the listening socket, so
    refreshing straight from lifespan would only reload OBS into another
    connection refused. Poll our own port first — up to ~10s, after which
    something else is wrong and a refresh wouldn't have helped anyway.
    """
    for _ in range(50):
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", OVERLAY_PORT)
            writer.close()
            break
        except OSError:
            await asyncio.sleep(0.2)
    try:
        await refresh_overlay_sources()
    except (ConnectionError, OSError, HTTPException) as exc:
        print(f"[obs] Couldn't refresh overlay sources: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Snapshot OBS's scenes/profiles into their git repo before anything else
    # touches OBS. git blocks, so it runs on a worker thread; and a failed
    # backup is only logged, never allowed to stop the backend booting.
    try:
        print(f"[obs-backup] {await asyncio.to_thread(backup_obs_config)}")
    except Exception as exc:
        print(f"[obs-backup] Failed: {exc}")
    # Try to connect at startup, but don't crash the app if OBS is offline —
    # the connection is lazy, so a button press later will retry.
    try:
        await obs._ready_client()
        # Kick any stale overlay sources once we're serving. Parked on app.state
        # so the task keeps a strong reference; a bare create_task can be
        # garbage-collected mid-flight.
        app.state.refresh_task = asyncio.create_task(_refresh_once_serving())
    except (ConnectionError, OSError):
        pass
    # Twitch is optional in the same way: missing credentials or an auth
    # failure means no automatic alerts, not a dead backend. Deliberately
    # broad — nothing Twitch does should be able to stop the server booting.
    try:
        await twitch_alerts.start()
    except Exception as exc:
        print(f"[twitch] Startup failed, alerts disabled: {exc}")
    # After twitch_alerts, never alongside it: a first run authorizes both in
    # the browser, and each auth briefly listens on the same redirect port.
    try:
        await chat_bot.start()
    except Exception as exc:
        print(f"[chat] Startup failed, bot disabled: {exc}")
    # The death counter only reads local files, so it can't fail the way Twitch
    # can -- but it's a nice-to-have too, and gets the same guard.
    try:
        death_watcher.start()
    except Exception as exc:
        print(f"[deaths] Startup failed, counter disabled: {exc}")
    try:
        ledger_ingester.start()
    except Exception as exc:
        print(f"[ledger] Startup failed, ingester disabled: {exc}")
    try:
        zone_watcher.start()
    except Exception as exc:
        print(f"[zones] Startup failed, zone banner disabled: {exc}")
    try:
        spotify_watcher.start()
    except Exception as exc:
        print(f"[spotify] Startup failed, now-playing disabled: {exc}")
    # After chat_bot.start(): it only ever posts through the bot.
    announcer.start()
    yield
    await announcer.stop()
    await spotify_watcher.stop()
    await death_watcher.stop()
    await ledger_ingester.stop()
    await zone_watcher.stop()
    # Cancel the refresh if we're shutting down before it finished, so it can't
    # run against an OBS connection we're about to close.
    task = getattr(app.state, "refresh_task", None)
    if task is not None:
        task.cancel()
    await twitch_alerts.stop()
    await chat_bot.stop()
    await obs.disconnect()


app = FastAPI(lifespan=lifespan)


# --- local-only guards ------------------------------------------------------
# Nothing here has a login: the API can post as the bot, flip OBS scenes and
# put any clip on stream. stream.sh binds to 127.0.0.1 so the network can't
# reach it, but a web page open in your own browser still can, two ways:
#   * Cross-site requests. A page on evil.example can POST to localhost:8000
#     (a body-less POST needs no CORS preflight) and can open a websocket to
#     /ws (websockets ignore CORS entirely). Browsers always send Origin on
#     both, so a non-local Origin is refused.
#   * DNS rebinding. Re-pointing its own domain at 127.0.0.1 makes the
#     request same-origin -- but the Host header still names that domain,
#     which TrustedHostMiddleware refuses.
# Requests with no Origin at all (curl, OBS's own refresh) aren't from a page,
# so they pass.
LOCAL_HOSTS = ["localhost", "127.0.0.1"]
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _local_origin(origin: str | None) -> bool:
    # Any port: in dev the dashboard is Vite on :5173.
    return origin is None or urlsplit(origin).hostname in LOCAL_HOSTS


@app.middleware("http")
async def refuse_cross_site(request: Request, call_next):
    if request.method not in SAFE_METHODS and not _local_origin(request.headers.get("origin")):
        return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
    return await call_next(request)


# Added last so it runs first (Starlette wraps middleware outside-in). It
# covers websockets too, which the http middleware above never sees.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)


# --- browser <-> backend relay (Phase 4) ------------------------------------
# How many past events a reconnecting overlay can ask for. A raid is the
# worst case and tops out well under this; beyond it the client is better off
# missing the backlog than dumping a minute of stale alerts on screen.
HISTORY_LIMIT = 50

# How many survive a restart, for the dashboard's activity feed. Smaller than
# HISTORY_LIMIT on purpose: replay exists to cover a two-second blip, whereas
# this is a human-readable record of what happened, and twenty rows is as far
# back as anyone scrolls.
ACTIVITY_LIMIT = 20

# Gitignored: a log of what happened, not settings, and it is rewritten
# constantly. Missing or corrupt means an empty feed, never a failed boot.
ACTIVITY_PATH = Path(__file__).parent / "activity.json"


class ConnectionManager:
    def __init__(self):
        self.connections: list[WebSocket] = []
        # Every broadcast gets a monotonic id so a client that reconnects can
        # say what it last saw and be sent only the gap. Starts at 0, so the
        # first real event is id 1 and "I have seen nothing" is a falsy 0.
        self._seq = 0
        self._history: deque[dict] = deque(maxlen=HISTORY_LIMIT)
        self._load_activity()

    # --- persistence --------------------------------------------------------
    def _load_activity(self) -> None:
        """Seed the history and the sequence from disk at startup.

        Restoring `_seq` matters as much as the rows do. Without it the counter
        restarts at 1 after a reboot, and an overlay that never reloaded is
        still holding a much higher last_id -- so every new event looks older
        than what it has already seen and it would silently receive no replay
        until the count climbed back past its watermark.
        """
        if not ACTIVITY_PATH.exists():
            return
        try:
            saved = json.loads(ACTIVITY_PATH.read_text())
            events = saved["events"]
            self._history.extend(events)
            self._seq = max([saved.get("seq", 0), *(e.get("id", 0) for e in events)])
        except (ValueError, OSError, KeyError, TypeError) as exc:
            print(f"[activity] {ACTIVITY_PATH.name} unusable, starting empty: {exc}")

    def _save_activity(self) -> None:
        recent = list(self._history)[-ACTIVITY_LIMIT:]
        try:
            ACTIVITY_PATH.write_text(
                json.dumps({"seq": self._seq, "events": recent}, indent=2) + "\n"
            )
        except OSError as exc:
            # A feed that can't be written is not worth dropping an alert over.
            print(f"[activity] Couldn't write {ACTIVITY_PATH.name}: {exc}")

    @property
    def recent(self) -> list[dict]:
        """The last ACTIVITY_LIMIT events, oldest first."""
        return list(self._history)[-ACTIVITY_LIMIT:]

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.connections.append(ws)

    async def replay(self, ws: WebSocket, last_id: int) -> int:
        """Send one client everything it missed after `last_id`.

        Returns how many were replayed. A client that has never seen an event
        passes 0 and gets nothing: a browser source opening fresh mid-stream
        should start clean, not inherit an hour of backlog.
        """
        if last_id <= 0:
            return 0
        missed = [m for m in self._history if m["id"] > last_id]
        for message in missed:
            try:
                # Flagged so a client can tell catch-up from live: a replayed
                # death's count is stale by definition, for one.
                await ws.send_text(json.dumps({**message, "replay": True}))
            except (WebSocketDisconnect, RuntimeError):
                # Died mid-replay; broadcast() will evict it on the next event.
                return 0
        return len(missed)

    def disconnect(self, ws: WebSocket):
        # Tolerant of a socket that has already been dropped: broadcast() now
        # evicts dead connections itself, so the /ws handler's disconnect can
        # easily arrive second. A bare list.remove() raises ValueError there.
        if ws in self.connections:
            self.connections.remove(ws)

    async def broadcast(self, message: dict):
        """Send to every overlay, surviving connections that have died.

        A socket that went away without a clean close (OBS refreshing its
        browser source, a closed dashboard tab, a slept laptop) still sits in
        the list, because nothing notices until someone writes to it. Guarding
        each send individually keeps one corpse from swallowing the alert for
        every connection after it in the list -- which used to leave the
        overlay silent until the backend was restarted.
        """
        # Two kinds of message stay out of the replay buffer. Config pushes are
        # idempotent state, not events -- the overlay fetches /api/config on
        # mount anyway. Panic is a moment-in-time command: replaying a stale
        # one would blank a freshly reconnected overlay for no reason.
        # `deaths` (a reset or manual correction) is a state push like config;
        # each carries the absolute count, so the overlay also fetches it fresh.
        # A `test` death is a preview of the flare: replaying one after a
        # reconnect would put a fake +1 and a bell on air, and saving it would
        # leave "Test death" rows in the feed for good.
        # `songs` (the request queue) is state too: the song overlay asks
        # GET /api/songs on connect rather than replaying stale queue snapshots.
        # `spotify` (what the desktop app is playing) likewise: a replayed
        # track change would show a song that finished minutes ago.
        # `subathon` (the timer) is state as well; GET /api/subathon on connect.
        if message.get("type") not in (
            "config", "panic", "deaths", "songs", "spotify", "subathon"
        ) and not message.get("test"):
            self._seq += 1
            # `at` is stamped here rather than in the browser so a restored row
            # shows when the event happened, not when the page loaded it.
            message = {**message, "id": self._seq, "at": int(time.time() * 1000)}
            self._history.append(message)
            self._save_activity()
        payload = json.dumps(message)
        dead: list[WebSocket] = []
        for ws in self.connections:
            try:
                await ws.send_text(payload)
            except (WebSocketDisconnect, RuntimeError):
                dead.append(ws)
        # Evicted after the loop, never during it: mutating a list while
        # iterating it skips elements.
        for ws in dead:
            self.disconnect(ws)


manager = ConnectionManager()

# Twitch events feed straight into the same relay the control panel uses, so
# an automatic follow alert and a manually-triggered one are indistinguishable
# to the overlay. Defined here (not above lifespan) because it needs `manager`;
# lifespan only looks it up when the server actually starts.
def _reward_lookup(reward_id: str) -> RewardConfig | None:
    """Current routing for a reward id, or None if it isn't configured.

    A function rather than the dict itself because PUT /api/config rebinds
    `config` wholesale -- a captured dict would go stale the first time you
    save from the dashboard.
    """
    return config.rewards.get(reward_id)


subathon = Subathon(manager.broadcast)


async def _twitch_broadcast(message: dict) -> None:
    """Twitch's alerts, plus a tap for the subathon timer.

    Every sub and resub already becomes an alert here, carrying its tier as
    `amount`, so this is the one place to notice them -- twitch.py stays
    ignorant of subathons, the way songs.py is of Spotify. Only real Twitch
    events pass through this function: the dashboard's test alerts come in
    over /ws and never reach it, so testing an alert can't add time.

    Gift subs need nothing extra: Twitch sends one channel.subscribe per
    recipient, so a 5-gift bomb arrives here as five subs.
    """
    await manager.broadcast(message)
    kind = message.get("kind")
    if message.get("type") == "alert" and kind in ("sub", "resub"):
        await subathon.on_sub(message.get("user") or "someone", message.get("amount") or 1, kind)


# The chat callbacks are lambdas because chat_commands is defined further down:
# they look it up when a message arrives, by which time it exists.
twitch_alerts = TwitchAlerts(
    _twitch_broadcast,
    _reward_lookup,
    on_chat=lambda line: chat_commands.handle(line),
    on_chat_delete=lambda message_id: chat_commands.handle_delete(message_id),
)
death_watcher = DeathWatcher(manager.broadcast)
ledger_ingester = LedgerIngester(manager.broadcast)
zone_watcher = ZoneWatcher(manager.broadcast)
chat_bot = ChatBot()
# A lambda over the module-level `config`, not config.songs itself, so a save
# from the dashboard takes effect on the very next request.
async def _songs_broadcast(message: dict) -> None:
    """The song queue's broadcast, plus a tap on the Spotify watcher's shoulder.

    Every queue change comes through here, so this is where Spotify finds out
    a request just started (pause now) or the last one just ended (resume),
    without songs.py having to know Spotify exists.
    """
    await manager.broadcast(message)
    spotify_watcher.nudge()


song_queue = SongQueue(_songs_broadcast, lambda: config.songs)
# Lambdas for the usual reason: they read the queue when called, not now.
# "Audible" is a request that's on *and* not paused; "idle" is nothing on and
# not paused -- a paused queue (panic) is neither, so Spotify is left alone.
spotify_watcher = SpotifyWatcher(
    manager.broadcast,
    audible_request=lambda: (
        song_queue.now.request_id if song_queue.now and not song_queue.paused else None
    ),
    queue_idle=lambda: song_queue.now is None and not song_queue.paused,
)
# Lambdas again, so a dashboard save is seen on the very next slot.
announcer = Announcer(
    chat_bot.send,
    lambda: config.announce,
    subathon.announcement,
    chat_bot.is_live,
)
chat_commands = ChatCommands(
    song_queue,
    chat_bot.send,
    manager.broadcast,
    lambda: config,
    lambda: chat_bot.bot_user_id,
)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/activity")
async def get_activity():
    """The last events, oldest first, surviving refreshes and restarts.

    The dashboard feed is otherwise pure in-memory state, so both a page
    refresh and a backend restart used to blank it.
    """
    return {"events": manager.recent}


@app.post("/api/panic")
async def panic():
    """Clear every queue and hide everything, on both overlays.

    When a clip is blaring at the wrong moment you do not want to be
    alt-tabbing to a terminal. Deliberately not in the replay history: a
    reconnecting overlay replaying a stale panic would blank itself for no
    reason.
    """
    await manager.broadcast({"type": "panic"})
    # Music is state on the backend, not just something on screen: pausing
    # the queue (rather than only telling the overlay to stop) is what keeps a
    # reloaded song overlay from starting the song again. Resume is a
    # deliberate act -- POST /api/songs/resume, or the dashboard in 13d.
    await song_queue.set_paused(True)
    return {"ok": True}


# --- bot chat (Phase 12) ----------------------------------------------------
class ChatRequest(BaseModel):
    # Twitch's own cap on a chat message.
    text: str = Field(min_length=1, max_length=500)


@app.post("/api/chat")
async def send_chat(req: ChatRequest):
    """Post a message to chat as the bot.

    The status says *why* a message didn't go: 503 the bot isn't connected,
    429 our own rate limiter refused it, 502 Twitch refused it.
    """
    if not chat_bot.ready:
        raise HTTPException(status_code=503, detail="bot not connected")
    sent, reason = await chat_bot.send(req.text)
    if not sent:
        status = 429 if reason == "rate limited" else 502
        raise HTTPException(status_code=status, detail=reason)
    return {"ok": True}


# --- song requests (Phase 13a) ----------------------------------------------
class SongRequestBody(BaseModel):
    # The raw text after `!sr`, exactly as chat will hand it over: a link, a
    # bare id or garbage. songs.py decides which.
    text: str = Field(min_length=1, max_length=500)
    user: str = Field(default="dashboard", min_length=1, max_length=25)


@app.get("/api/songs")
async def get_songs():
    """What's playing and what's waiting. The song overlay calls this on
    connect instead of trusting replayed broadcasts."""
    return song_queue.state()


@app.post("/api/songs/request")
async def request_song(body: SongRequestBody):
    """The test entry point: runs the same code `!sr` will in 13c.

    The user id is derived from the name so you can test the per-user limit
    as several pretend viewers. Real chat ids are numeric, so these can never
    collide with one.
    """
    req, reason = await song_queue.request(
        body.text, body.user, f"dashboard:{body.user.lower()}"
    )
    if req is None:
        raise HTTPException(status_code=422, detail=reason)
    return {"request": req, "position": song_queue.position(req.request_id)}


class SongEndedBody(BaseModel):
    request_id: str = Field(min_length=1, max_length=64)
    # "ended", "stall" or "error:<YouTube code>". Logged, never trusted for
    # anything else.
    reason: str = Field(default="ended", max_length=40)


@app.post("/api/songs/ended")
async def song_ended(body: SongEndedBody):
    """The song overlay reporting that its song finished or failed.

    The overlay never decides what plays next; it reports, and the backend
    advances the queue and broadcasts the new state, which the overlay then
    follows. `advanced: false` means it was stale (another overlay got there
    first) and nothing changed.
    """
    advanced = await song_queue.ended(body.request_id, body.reason)
    return {"advanced": advanced}


class SongSettingsBody(BaseModel):
    # Both optional: the dashboard sends one at a time.
    enabled: bool | None = None
    volume: int | None = Field(default=None, ge=0, le=100)
    search_enabled: bool | None = None


@app.post("/api/songs/settings")
async def song_settings(body: SongSettingsBody):
    """Open/close requests or set the volume, without a whole-config PUT.

    Its own endpoint because the settings tab saves a draft of the *entire*
    config, cloned when the page loaded; routing these through it would let
    a later colour tweak quietly undo an open/close made since. Like
    PUT /api/config it saves and broadcasts, so the overlay hears the volume.
    """
    global config
    changes = body.model_dump(exclude_none=True)
    if not changes:
        return config.songs
    was_open = config.songs.enabled
    # Copied, not mutated in place, the same way PUT /api/config replaces the
    # model: nothing holding the old one sees it change underneath it.
    config = config.model_copy(update={"songs": config.songs.model_copy(update=changes)})
    save_config(config)
    await manager.broadcast({"type": "config", "config": config.model_dump()})
    # Announced in chat, because viewers can't see your dashboard: otherwise
    # the first anyone hears of a change is their `!sr` being refused.
    if config.songs.enabled != was_open and chat_bot.ready:
        text = (
            "song requests are open! !sr <youtube link>"
            if config.songs.enabled
            else "song requests are closed"
        )
        sent, reason = await chat_bot.send(text)
        if not sent:
            print(f"[songs] couldn't announce the change in chat: {reason}")
    return config.songs


@app.post("/api/songs/pause")
async def pause_songs():
    await song_queue.set_paused(True)
    return song_queue.state()


@app.post("/api/songs/resume")
async def resume_songs():
    await song_queue.set_paused(False)
    return song_queue.state()


@app.post("/api/songs/skip")
async def skip_song():
    now = await song_queue.skip()
    return {"now": now}


@app.delete("/api/songs/{request_id}")
async def remove_song(request_id: str):
    if not await song_queue.remove(request_id):
        raise HTTPException(status_code=404, detail="no such request")
    return {"ok": True}


# --- chat commands (Phase 13c) ----------------------------------------------
class ChatTestBody(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    user: str = Field(default="tester", min_length=1, max_length=25)
    # Pretend badges, e.g. ["moderator"] to test !skip.
    badges: list[str] = []


@app.get("/api/spotify")
async def get_spotify():
    """What Spotify is playing right now, for an overlay that just loaded."""
    return spotify_watcher.snapshot()


@app.post("/api/chat/test")
async def chat_test(body: ChatTestBody):
    """Run a chat message through the real command dispatcher.

    The bot's replies come back in the response instead of being posted, so
    you can test every command without a second account and without spamming
    your own chat. Side effects are real, though: `!sr` queues a song and
    `!lurk` puts the gif on stream.
    """
    replies: list[str] = []

    async def collect(text: str) -> None:
        replies.append(text)

    line = ChatLine(
        # Unique, so a test !sr can be "deleted by a mod" via the endpoint
        # below, using the id this returns.
        message_id=f"test-{time.time_ns()}",
        user_id=f"dashboard:{body.user.lower()}",
        login=body.user.lower(),
        name=body.user,
        text=body.text,
        badges=frozenset(body.badges),
    )
    await chat_commands.handle(line, reply=collect)
    return {"message_id": line.message_id, "replies": replies}


@app.post("/api/chat/test/delete/{message_id}")
async def chat_test_delete(message_id: str):
    """Pretend a mod deleted a chat message."""
    await chat_commands.handle_delete(message_id)
    return song_queue.state()


# --- subathon timer -----------------------------------------------------------
# Each control answers with the new state, and broadcasts it too, so the
# dashboard that pressed the button and the overlay both follow along.
DAY_S = 24 * 3600


class SubathonStartBody(BaseModel):
    # The game it's for, shown on the overlay. Viewer-facing, so capped.
    title: str = Field(default="", max_length=60)
    minutes: int = Field(ge=1, le=7 * 24 * 60)


class SubathonAdjustBody(BaseModel):
    # Either direction: + for time you promised, - to undo a mistake.
    seconds: int = Field(ge=-DAY_S, le=DAY_S)


class SubathonCreditBody(BaseModel):
    # For subs the backend never saw (it was down, or Twitch dropped one).
    # Runs the same path a real sub does, so it obeys the cap and flares.
    tier: int = Field(default=1, ge=1, le=3)
    user: str = Field(default="dashboard", min_length=1, max_length=25)
    count: int = Field(default=1, ge=1, le=100)


class SubathonRulesBody(BaseModel):
    # All optional: the dashboard sends only what changed.
    title: str | None = Field(default=None, max_length=60)
    tier1_s: int | None = Field(default=None, ge=0, le=DAY_S)
    tier2_s: int | None = Field(default=None, ge=0, le=DAY_S)
    tier3_s: int | None = Field(default=None, ge=0, le=DAY_S)
    cap_s: int | None = Field(default=None, ge=0, le=30 * DAY_S)


@app.get("/api/subathon")
async def get_subathon():
    return subathon.snapshot()


@app.post("/api/subathon/start")
async def start_subathon(body: SubathonStartBody):
    await subathon.start(body.title.strip(), body.minutes * 60)
    return subathon.snapshot()


@app.post("/api/subathon/pause")
async def pause_subathon():
    if not await subathon.pause():
        raise HTTPException(status_code=409, detail="not running")
    return subathon.snapshot()


@app.post("/api/subathon/resume")
async def resume_subathon():
    if not await subathon.resume():
        raise HTTPException(status_code=409, detail="not paused")
    return subathon.snapshot()


@app.post("/api/subathon/stop")
async def stop_subathon():
    await subathon.stop()
    return subathon.snapshot()


@app.post("/api/subathon/clear")
async def clear_subathon():
    await subathon.clear()
    return subathon.snapshot()


@app.post("/api/subathon/adjust")
async def adjust_subathon(body: SubathonAdjustBody):
    if await subathon.add(body.seconds, "dashboard", "manual") is None:
        raise HTTPException(status_code=409, detail="no subathon running")
    return subathon.snapshot()


@app.post("/api/subathon/credit")
async def credit_subathon(body: SubathonCreditBody):
    for _ in range(body.count):
        if await subathon.on_sub(body.user, body.tier) is None:
            raise HTTPException(status_code=409, detail="no subathon running")
    return subathon.snapshot()


@app.post("/api/subathon/rules")
async def subathon_rules(body: SubathonRulesBody):
    changes = body.model_dump(exclude_none=True)
    title = changes.pop("title", None)
    await subathon.set_rules(title.strip() if title is not None else None, **changes)
    return subathon.snapshot()


# --- timed chat announcements -------------------------------------------------
class AnnounceSettingsBody(BaseModel):
    # All optional: the dashboard sends one change at a time.
    subathon: bool | None = None
    offer: bool | None = None
    offer_text: str | None = Field(default=None, max_length=500)
    interval_min: int | None = Field(default=None, ge=10, le=240)


@app.post("/api/announce/settings")
async def announce_settings(body: AnnounceSettingsBody):
    """Switch announcements on/off or edit the offer text.

    Its own endpoint, not a whole-config PUT, for the same reason as
    /api/songs/settings: the settings tab's draft is cloned at page load and
    would undo a switch flipped since.
    """
    global config
    changes = body.model_dump(exclude_none=True)
    if changes:
        config = config.model_copy(
            update={"announce": config.announce.model_copy(update=changes)}
        )
        save_config(config)
        await manager.broadcast({"type": "config", "config": config.model_dump()})
    return config.announce


class AnnounceNowBody(BaseModel):
    which: Literal["subathon", "offer"]


@app.post("/api/announce/now")
async def announce_now(body: AnnounceNowBody):
    """Post one announcement right away, whatever its switch says and
    whether or not the channel is live -- you pressed the button."""
    if not chat_bot.ready:
        raise HTTPException(status_code=503, detail="bot not connected")
    sent, detail = await announcer.post(body.which, force=True)
    if not sent:
        raise HTTPException(status_code=409 if detail == "nothing to post" else 502, detail=detail)
    return {"text": detail}


# --- widget settings endpoints (Phase 8) ------------------------------------
@app.get("/api/config")
async def get_config() -> Config:
    return config


@app.put("/api/config")
async def put_config(new: Config) -> Config:
    """Replace the whole config, persist it, and push it to open overlays.

    The broadcast reuses the Phase 4 relay, so a colour change lands in OBS
    immediately — no need to refresh the browser source mid-stream.
    """
    global config
    config = new
    save_config(config)
    await manager.broadcast({"type": "config", "config": config.model_dump()})
    return config


# --- OBS control endpoints (Phase 6) ----------------------------------------
class SceneRequest(BaseModel):
    scene: str


class SourceRequest(BaseModel):
    scene: str
    source: str
    visible: bool


@app.get("/api/obs/scenes")
async def list_scenes():
    """Every scene in OBS, plus which one is live.

    Feeds the dashboard's scene dropdown so you pick from what actually exists
    instead of typing a name and finding out it was wrong only when OBS
    rejects it.
    """
    resp = await obs.call(simpleobsws.Request("GetSceneList"))
    data = resp.responseData
    # OBS returns scenes in its own reverse display order; flip so the list
    # reads the same way it does in the OBS scene panel.
    scenes = [s["sceneName"] for s in reversed(data["scenes"])]
    return {"scenes": scenes, "current": data.get("currentProgramSceneName")}


@app.get("/api/obs/sources")
async def list_sources(scene: str):
    """Every source in one scene, with its current visibility.

    Scoped to a scene because that's how OBS models it: the same source can
    appear in several scenes with a different sceneItemId and a different
    enabled state in each.
    """
    resp = await obs.call(
        simpleobsws.Request("GetSceneItemList", {"sceneName": scene})
    )
    sources = [
        {"name": item["sourceName"], "visible": item["sceneItemEnabled"]}
        # Reversed for the same reason as the scene list above.
        for item in reversed(resp.responseData["sceneItems"])
    ]
    return {"scene": scene, "sources": sources}


@app.post("/api/obs/scene")
async def set_scene(req: SceneRequest):
    """Switch OBS to a different scene."""
    await obs.call(
        simpleobsws.Request("SetCurrentProgramScene", {"sceneName": req.scene})
    )
    return {"ok": True, "scene": req.scene}


@app.post("/api/obs/source")
async def set_source_visibility(req: SourceRequest):
    """Show or hide a source within a scene.

    OBS's SetSceneItemEnabled wants a numeric sceneItemId, not a name, so we
    look the id up first with GetSceneItemId — that way the frontend only has
    to know the human-readable source name.
    """
    id_resp = await obs.call(
        simpleobsws.Request(
            "GetSceneItemId", {"sceneName": req.scene, "sourceName": req.source}
        )
    )
    item_id = id_resp.responseData["sceneItemId"]
    await obs.call(
        simpleobsws.Request(
            "SetSceneItemEnabled",
            {
                "sceneName": req.scene,
                "sceneItemId": item_id,
                "sceneItemEnabled": req.visible,
            },
        )
    )
    return {"ok": True, "source": req.source, "visible": req.visible}


# --- M&M death counter (Phase 14) ------------------------------------------
class NudgeRequest(BaseModel):
    delta: int = Field(ge=-10, le=10)


@app.get("/api/deaths")
async def get_deaths():
    return death_watcher.snapshot()


@app.post("/api/deaths/reset")
async def reset_deaths():
    """New stream: count deaths from now on."""
    snapshot = death_watcher.reset()
    await manager.broadcast({"type": "deaths", **snapshot})
    return snapshot


@app.post("/api/deaths/adjust")
async def adjust_deaths(req: NudgeRequest):
    """Manual correction -- e.g. -1 when the Ledger counted a death that wasn't."""
    snapshot = death_watcher.nudge(req.delta)
    await manager.broadcast({"type": "deaths", **snapshot})
    return snapshot


# --- M&M Ledger ---------------------------------------------------------------
@app.get("/api/ledger/summary")
async def ledger_summary(since: datetime | None = None, owner: str | None = None):
    """Stats from `since` on -- by default, since the death counter's stream began."""
    return ledger_ingester.summary(since or death_watcher.session_start, owner)


@app.get("/api/ledger/recent")
async def ledger_recent(limit: int = Query(50, ge=1, le=500), kind: str | None = None):
    return ledger_ingester.recent(limit, kind)


@app.get("/api/zone")
async def get_zone():
    """Where you are now, as of the last zone-in Player.log recorded."""
    return zone_watcher.snapshot()


# What a client may send for relaying. Everything the server originates
# (config, panic, deaths, ledger, level-ups...) is deliberately absent, so a
# client can't forge it; the dashboard only ever sends test events of these.
RELAYABLE = {"alert", "death", "zone", "media"}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # Refused before accept(): the handshake fails, so no message is ever
    # delivered to or from that page. 1008 = policy violation.
    if not _local_origin(ws.headers.get("origin")):
        await ws.close(code=1008)
        return
    await manager.connect(ws)
    try:
        while True:
            data = json.loads(await ws.receive_text())
            # A reconnecting client announces the last id it saw so it can be
            # sent the gap. Handled here and NOT relayed -- the loop below
            # echoes everything to everyone, and a stray hello would reach the
            # overlays as a mystery event.
            if data.get("type") == "hello":
                replayed = await manager.replay(ws, int(data.get("last_id") or 0))
                if replayed:
                    print(f"[ws] replayed {replayed} missed event(s) to a client")
                continue
            kind = data.get("type")
            if kind not in RELAYABLE:
                print(f"[ws] dropped client message of type {kind!r}")
                continue
            # The media overlay plays whatever src it's handed, so only our
            # own /media mount is allowed -- never an arbitrary URL.
            if kind == "media" and not str(data.get("src", "")).startswith("/media/"):
                print(f"[ws] dropped media message with off-site src {data.get('src')!r}")
                continue
            await manager.broadcast(data)
    except WebSocketDisconnect:
        manager.disconnect(ws)


# --- clip / gif assets for the media overlay (Phase 11) ---------------------
# Gitignored and served straight off disk rather than living in
# frontend/public/, so adding a clip is a file copy instead of a rebuild.
# Registered ABOVE the SPA mount: a mount at "/" shadows everything declared
# after it, so this has to come first or /media/... would return index.html.
MEDIA = Path(__file__).parent / "media"

@app.get("/api/media")
async def list_media():
    """Every clip and gif on disk, as paths relative to media/ -- the same form
    a reward's `media` field takes. Feeds the dashboard's clip tester, which
    lists files rather than routed rewards so a new clip can be checked in OBS
    before any reward points at it."""
    if not MEDIA.is_dir():
        return {"files": []}
    files = sorted(
        p.relative_to(MEDIA).as_posix()
        for p in MEDIA.rglob("*")
        if p.is_file() and not p.name.startswith(".")
    )
    return {"files": files}


if MEDIA.is_dir():
    app.mount("/media", StaticFiles(directory=MEDIA), name="media")
else:
    print(f"[media] No clip directory at {MEDIA} — media redeems will 404.")


# --- serve the built frontend (Phase 8) -------------------------------------
# Mounted LAST, at "/", so every route above still wins. In development this
# directory doesn't exist and the block is skipped — you keep using Vite on
# :5173, which proxies /api and /ws back here.
DIST = Path(__file__).parent.parent / "frontend" / "dist"


class SPAStaticFiles(StaticFiles):
    """StaticFiles that falls back to index.html instead of 404ing.

    /control and /overlay/alert are client-side routes with no matching file
    on disk, so a plain mount 404s on a hard refresh. Handing unknown paths to
    index.html lets vue-router take over once the page boots.

    It also tells browsers to revalidate everything except the hashed bundles.
    StaticFiles sends no Cache-Control, so Chromium (OBS's browser included)
    guesses a freshness window from the file's age -- and a stale index.html
    keeps pointing at bundles the last build deleted, until someone presses
    "Refresh cache" by hand.
    """

    async def get_response(self, path: str, scope):
        response = await self._get_or_fallback(path, scope)
        # Vite puts a content hash in every filename under assets/, so a new
        # build is a new URL and those can be cached for good. Anything else
        # keeps its name across builds. "no-cache" doesn't mean "don't store":
        # it means "ask first", which an unchanged file answers with a 304.
        if not path.startswith("assets/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    async def _get_or_fallback(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # StaticFiles signals a miss by raising, not by returning a 404
            # response — so this has to be a try/except, not a status check.
            if exc.status_code != 404:
                raise
            # Let unmatched API paths 404 properly. Without this a typo'd
            # endpoint returns index.html, and the caller's res.json() fails
            # on "<!DOCTYPE html>" instead of reporting a missing route.
            if path.startswith("api/"):
                raise
            return await super().get_response("index.html", scope)


if DIST.is_dir():
    app.mount("/", SPAStaticFiles(directory=DIST, html=True), name="spa")
else:
    print(f"[static] No build at {DIST} — run 'npm run build' to serve the UI.")

"""Spotify "now playing" (Phase 14b): what the desktop app is playing, via MPRIS.

No Spotify API, no OAuth, no key. Every Linux media player announces itself on
the session D-Bus under a standard called MPRIS -- it's what the desktop's
media widget and the keyboard's play/pause key talk to. Spotify owns the name
`org.mpris.MediaPlayer2.spotify` while it's running, and one `GetAll` call on
it returns the track, the artwork URL, play/pause and the position.

Three ideas shape this module:

- **Spotify not running is the normal case, not an error.** The bus answers
  "no such name", and that just means nothing is playing -- the same way the
  backend boots fine without OBS.
- **Only changes are broadcast.** The loop looks every second, but a `spotify`
  message goes out only for a new track, a play/pause or a seek. The progress
  bar isn't fed once a second: each message carries the position, and the
  overlay advances it on its own clock from there.
- **Song requests win.** When a viewer's YouTube request starts, whatever is
  playing is paused, and resumed once the request queue runs dry -- but only
  if *we* were the ones who paused it. That covers Spotify *and* every other
  MPRIS player, which is how a YouTube playlist in a browser tab gets paused
  too: the browser is on the bus under its own name. See `_handoff`.
"""

import asyncio
import time
from typing import Awaitable, Callable

from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus

Broadcast = Callable[[dict], Awaitable[None]]

POLL_SECONDS = 1.0

BUS_NAME = "org.mpris.MediaPlayer2.spotify"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

# Every MPRIS player owns a bus name starting with this. Spotify's is fixed,
# but a browser's isn't (`...brave.instance2`: the number changes per launch),
# so the others can't be constants -- they're looked up when needed.
MPRIS_PREFIX = "org.mpris.MediaPlayer2."
# The bus's own "phone book" service, which is who you ask for that list.
DBUS_NAME = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"

# A frozen player never answers, and one unanswered call would stall the whole
# loop. Any player that takes longer than this is treated as not there.
CALL_TIMEOUT = 1.0

# Album art is the one URL in the payload that the overlay will actually
# fetch. Spotify's CDN is the only place it may point: the twin of /ws only
# relaying `/media/` clips. (A local file's art is a file:// path, which a
# browser source couldn't load anyway.)
ART_PREFIX = "https://i.scdn.co/"

# How far the position may drift from where the last broadcast said it would
# be before we call it a seek. Poll timing jitters by a few hundred ms.
SEEK_TOLERANCE_MS = 2_000

# What `SpotifyWatcher` needs to know about the request queue: the request_id
# of the song that is audibly playing (None if there isn't one), and whether
# the queue is empty and free to hand the speakers back.
AudibleRequest = Callable[[], str | None]
QueueIdle = Callable[[], bool]


def _plain(value):
    """Strip dbus-fast's Variant wrappers: a{sv} arrives as {str: Variant}."""
    return getattr(value, "value", value)


def parse_player(props: dict) -> dict:
    """Turn MPRIS Player properties into the state the overlay gets.

    Everything here is read defensively with .get(): MPRIS makes most
    metadata optional, and Spotify briefly serves an empty dict between
    tracks.
    """
    meta = {k: _plain(v) for k, v in (_plain(props.get("Metadata")) or {}).items()}
    track_id = str(meta.get("mpris:trackid") or "")
    title = str(meta.get("xesam:title") or "")
    art = str(meta.get("mpris:artUrl") or "")
    track = None
    # An ad has a track id like /com/spotify/ad/...; nobody wants
    # "Advertisement" on the overlay, so it counts as no track at all.
    if title and "/ad/" not in track_id:
        track = {
            "id": track_id,
            "title": title,
            "artists": [str(a) for a in meta.get("xesam:artist") or [] if a],
            "album": str(meta.get("xesam:album") or ""),
            "art": art if art.startswith(ART_PREFIX) else None,
            # MPRIS speaks microseconds; everything else here speaks ms.
            "duration_ms": int(meta.get("mpris:length") or 0) // 1000,
        }
    return {
        "running": True,
        "playing": _plain(props.get("PlaybackStatus")) == "Playing",
        "track": track,
        "position_ms": int(_plain(props.get("Position")) or 0) // 1000,
    }


STOPPED = {"running": False, "playing": False, "track": None, "position_ms": 0}


class SpotifyWatcher:
    """Polls Spotify over MPRIS, broadcasts changes, yields to song requests."""

    def __init__(self, broadcast: Broadcast, audible_request: AudibleRequest, queue_idle: QueueIdle):
        self._broadcast = broadcast
        self._audible_request = audible_request
        self._queue_idle = queue_idle
        self._task: asyncio.Task | None = None
        self._bus: MessageBus | None = None
        self._bus_warned = False
        # Set by nudge() to cut the sleep short, so a request starting pauses
        # Spotify now rather than up to a second from now.
        self._wake = asyncio.Event()
        # The last state read, and the monotonic time it was read at -- which
        # is what lets snapshot() and the seek check work out where the
        # position should be by now.
        self._state: dict = dict(STOPPED)
        self._read_at = time.monotonic()
        # The last state *broadcast*, and when: what the overlays believe.
        self._sent: dict | None = None
        self._sent_at = 0.0
        # Handoff bookkeeping -- see _handoff. `_held` is every player we
        # paused: bus name -> the title it was on when we paused it.
        self._last_request: str | None = None
        self._held: dict[str, str] = {}

    # --- talking to the bus -----------------------------------------------------
    async def _call(
        self,
        interface: str,
        member: str,
        signature: str = "",
        body: list | None = None,
        destination: str = BUS_NAME,
        path: str = OBJECT_PATH,
    ):
        """One method call, on Spotify unless told otherwise. Returns the
        reply body, or None if that player isn't there (or isn't answering).
        Raises only if the bus itself is unusable."""
        if self._bus is None or not self._bus.connected:
            # The session bus, found through DBUS_SESSION_BUS_ADDRESS. Kept
            # open between polls; reopened if the connection ever drops.
            self._bus = await MessageBus().connect()
            self._bus_warned = False
        try:
            reply = await asyncio.wait_for(
                self._bus.call(
                    Message(
                        destination=destination,
                        path=path,
                        interface=interface,
                        member=member,
                        signature=signature,
                        body=body or [],
                    )
                ),
                CALL_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return None
        if reply is None or reply.message_type == MessageType.ERROR:
            # Nearly always ServiceUnknown: Spotify is closed.
            return None
        return reply.body

    async def _read(self) -> dict:
        body = await self._call(PROPS_IFACE, "GetAll", "s", [PLAYER_IFACE])
        return parse_player(body[0]) if body else dict(STOPPED)

    async def _players(self) -> list[str]:
        """Bus names of every MPRIS player running right now, Spotify included."""
        body = await self._call(DBUS_NAME, "ListNames", destination=DBUS_NAME, path=DBUS_PATH)
        return [name for name in (body[0] if body else []) if name.startswith(MPRIS_PREFIX)]

    async def _peek(self, name: str) -> tuple[bool, str] | None:
        """(is it playing, what title is it on) for one player; None if gone."""
        body = await self._call(PROPS_IFACE, "GetAll", "s", [PLAYER_IFACE], destination=name)
        if not body:
            return None
        meta = _plain(body[0].get("Metadata")) or {}
        playing = _plain(body[0].get("PlaybackStatus")) == "Playing"
        return playing, str(_plain(meta.get("xesam:title")) or "")

    # --- what the overlays see --------------------------------------------------
    @staticmethod
    def _advance(state: dict, since: float) -> int:
        """Where `state`'s position has got to, `since` being when it was read."""
        if not state["playing"]:
            return state["position_ms"]
        return state["position_ms"] + int((time.monotonic() - since) * 1000)

    def snapshot(self) -> dict:
        """Current state for GET /api/spotify, position brought up to now.

        The contract with the overlay, for this and for broadcasts alike:
        `position_ms` is true *at the moment the message was sent*. The
        overlay notes when it arrived and counts forward from there, so no
        wall-clock time ever crosses the wire.
        """
        return {**self._state, "position_ms": self._advance(self._state, self._read_at)}

    def _differs(self, state: dict) -> bool:
        """Is `state` news to the overlays, or just the same song a bit later?"""
        sent = self._sent
        if sent is None:
            return True
        if (state["running"], state["playing"], state["track"]) != (
            sent["running"],
            sent["playing"],
            sent["track"],
        ):
            return True
        # Same track, same play state: the only news left is a seek, i.e. the
        # position isn't where the last message implied it would be by now.
        expected = self._advance(sent, self._sent_at)
        return abs(state["position_ms"] - expected) > SEEK_TOLERANCE_MS

    # --- yielding to song requests ------------------------------------------------
    async def _handoff(self) -> None:
        """Pause whatever is playing for a song request; give it back afterwards.

        Edge-triggered, on purpose. Players are paused once, when a request
        *becomes* audible -- not held down for as long as one is playing. If
        you press play in Spotify yourself mid-request, that's your call and
        it stays playing; a loop that re-paused every second would be a fight
        you can't win from the keyboard.

        `_held` is the other half: a player is only resumed if this code
        paused it. Without that, the end of a request would start music
        playing on a stream where you'd deliberately left it off.

        Spotify is paused for every new request. Other players (browsers) are
        only paused when the queue goes from *silent* to audible, not between
        two back-to-back requests -- because a browser might be the thing
        playing the request (the song overlay open in a tab while testing),
        and by the second request it would be pausing itself. Going from
        silent, the overlay can't have started yet, so anything "Playing" is
        somebody else.
        """
        request = self._audible_request()
        if request and request != self._last_request:
            from_silence = self._last_request is None
            for name in await self._players():
                if name in self._held or (name != BUS_NAME and not from_silence):
                    continue
                peek = await self._peek(name)
                if peek and peek[0] and await self._call(PLAYER_IFACE, "Pause", destination=name) is not None:
                    self._held[name] = peek[1]
                    print(f"[spotify] Paused {name.removeprefix(MPRIS_PREFIX)} for a song request")
        self._last_request = request

        # Idle means empty *and* not paused: after a panic the queue is
        # paused, and music coming back on its own would be exactly what the
        # panic button was pressed to stop. Resume brings it back.
        if self._held and self._queue_idle():
            held, self._held = self._held, {}
            for name, title in held.items():
                # Ours to restart only if it's exactly as we left it: still
                # there, still paused, still on the same thing. Playing means
                # you restarted it yourself; a different title means the tab
                # was closed or changed and "Play" would start something else.
                if await self._peek(name) == (False, title):
                    await self._call(PLAYER_IFACE, "Play", destination=name)
                    print(f"[spotify] Request queue empty, resumed {name.removeprefix(MPRIS_PREFIX)}")

    # --- the loop ---------------------------------------------------------------
    def nudge(self) -> None:
        """Look now instead of at the next tick. Called when the queue changes."""
        self._wake.set()

    async def _tick(self) -> None:
        state = await self._read()
        await self._handoff()
        self._state, self._read_at = state, time.monotonic()
        if self._differs(state):
            self._sent, self._sent_at = state, self._read_at
            await self._broadcast({"type": "spotify", **state})

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self._tick()
            except Exception as exc:  # never let one bad pass kill the loop
                # Almost certainly no session bus (started from a bare TTY or
                # a service). Said once, not every second; retried quietly.
                if not self._bus_warned:
                    print(f"[spotify] Can't reach the session D-Bus, will keep trying: {exc}")
                    self._bus_warned = True
                self._bus = None
            try:
                await asyncio.wait_for(self._wake.wait(), POLL_SECONDS)
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._bus is not None:
            self._bus.disconnect()
            self._bus = None

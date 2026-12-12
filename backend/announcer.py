"""Timed chat announcements, posted by the bot.

Two messages share one clock and take turns: every half-interval (15 minutes
by default) the next one in line gets its slot. So each posts twice an hour,
and they are always a quarter-hour apart rather than landing on top of each
other. A message that's switched off simply skips its slot; the other one
doesn't move into it, or turning the offer off would double the subathon
message.

Nothing is posted unless the channel is live. The backend is sometimes left
running after a stream, and a bot advertising a subathon to an empty, offline
chat looks broken.

Like songs.py, the rules come in through a callable rather than as a value,
because PUT /api/config replaces the config object wholesale and a captured
one would go stale on the first dashboard save.
"""

import asyncio
from typing import TYPE_CHECKING, Awaitable, Callable, Literal

if TYPE_CHECKING:  # main.py imports this module
    from main import AnnounceConfig

Which = Literal["subathon", "offer"]
# The order the slots go round in.
ROTATION: tuple[Which, ...] = ("subathon", "offer")


class Announcer:
    def __init__(
        self,
        send: Callable[[str], Awaitable[tuple[bool, str | None]]],
        rules: Callable[[], "AnnounceConfig"],
        subathon_text: Callable[[], str | None],
        is_live: Callable[[], Awaitable[bool]],
    ):
        self._send = send
        self._rules = rules
        self._subathon_text = subathon_text
        self._is_live = is_live
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def text_for(self, which: Which, *, force: bool = False) -> str | None:
        """What `which` would say right now, or None if it's switched off or
        has nothing to say (no subathon running, empty offer text). `force`
        ignores the switch."""
        rules = self._rules()
        if which == "subathon":
            return self._subathon_text() if (force or rules.subathon) else None
        if not (force or rules.offer):
            return None
        return rules.offer_text.strip() or None

    async def post(self, which: Which, *, force: bool = False) -> tuple[bool, str]:
        """Post one announcement. `force` (the dashboard's Post now) skips
        the on/off switch and the live check, but still needs something to
        say. Returns (sent, the text or the reason it wasn't sent)."""
        text = self.text_for(which, force=force)
        if text is None:
            return False, "nothing to post"
        sent, reason = await self._send(text)
        return sent, text if sent else (reason or "not sent")

    async def _run(self) -> None:
        slot = 0
        while True:
            # Sleep first: posting the moment the backend boots would repeat
            # both messages on every restart mid-stream. Re-read each time
            # so a changed interval applies from the next slot.
            await asyncio.sleep(self._rules().interval_min * 60 / len(ROTATION))
            which = ROTATION[slot % len(ROTATION)]
            slot += 1
            try:
                if self.text_for(which) is None:
                    continue
                if not await self._is_live():
                    continue
                sent, detail = await self.post(which)
                print(f"[announce] {which}: {'posted' if sent else 'not posted, ' + detail}")
            except Exception as exc:
                # One failed post (a Twitch hiccup) must not end the loop.
                print(f"[announce] {which} failed: {exc!r}")

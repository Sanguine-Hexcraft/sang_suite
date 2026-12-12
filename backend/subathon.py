"""Subathon timer: a countdown that every sub pushes further out.

The backend owns the clock, the same way it owns the song queue: the overlay
and the dashboard only *display* it. That way one source of truth survives a
browser source refresh, a second open dashboard, and a backend restart.

How time is kept
----------------
Nothing here ticks. While running, the only stored fact is `ends_at`, the
wall-clock moment the timer hits zero; "time left" is just `ends_at - now`
whenever someone asks. A sub moves `ends_at` later. Pausing converts it into
a fixed `remaining`, and resuming converts it back. So a missed tick or a slow
event loop can never make the timer drift, and a restart picks up exactly
where it was -- including the time the backend was down, because the stream
didn't stop while it was.

Ending is lazy for the same reason: `_settle()` notices `ends_at` has passed
the next time anything looks at the timer. The overlay and dashboard count
down on their own and show 0:00:00 at the right moment either way.

Every change is broadcast as one `type: "subathon"` state message, which
main.py keeps out of the replay buffer (like `songs` and `spotify`): a client
that reconnects fetches GET /api/subathon instead.
"""

import json
import os
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Awaitable, Callable, Literal

# Gitignored: machine-local state, rewritten on every sub.
SUBATHON_PATH = Path(__file__).with_name("subathon.json")

# How many recent additions the dashboard and overlay get to see.
LOG_LIMIT = 20

Broadcast = Callable[[dict], Awaitable[None]]
Status = Literal["idle", "running", "paused", "ended"]


def _spoken(seconds: float) -> str:
    """75 min -> "1h 15m", 15 min -> "15 min": how a person would say it in
    chat, not a clock face."""
    mins = round(seconds / 60)
    h, m = divmod(mins, 60)
    if not h:
        return f"{m} min"
    return f"{h}h {m:02d}m" if m else f"{h}h"


@dataclass
class Rules:
    """What a sub is worth, and how long the whole thing may run.

    Saved with the subathon rather than in config.json: these are decided per
    subathon (a launch-day marathon might be generous, a casual one not), and
    keeping them out of Config means the settings tab's whole-config save
    can't accidentally roll them back.
    """

    # Seconds added per sub, by tier. Prime subs arrive as tier 1. A gifted
    # sub fires one channel.subscribe *per recipient*, so a 10-gift bomb adds
    # ten tier-1 amounts with no special handling.
    tier1_s: int = 900
    tier2_s: int = 1800
    tier3_s: int = 4500
    # The most the subathon can last in total (elapsed + remaining), so a
    # huge gift bomb can't commit you to a 40-hour stream. 0 = no cap.
    cap_s: int = 0

    def seconds_for(self, tier: int) -> int:
        return {2: self.tier2_s, 3: self.tier3_s}.get(tier, self.tier1_s)


class Subathon:
    def __init__(self, broadcast: Broadcast):
        self._broadcast = broadcast
        self.rules = Rules()
        self.title = ""
        self.status: Status = "idle"
        # The two clocks described in the module docstring. Wall-clock
        # (time.time), not monotonic, because they have to mean something
        # after a restart.
        self._ends_at = 0.0  # running: when it reaches zero
        self._remaining = 0.0  # paused: what's left
        # Time already run, banked at every pause, plus when the current run
        # began. Feeds the progress bar and the cap.
        self._elapsed = 0.0
        self._run_since = 0.0
        self.started_at: float | None = None
        self.subs = 0  # how many subs fed it (a 5-gift bomb counts 5)
        self.added_s = 0.0  # net time added since the start, subs and manual
        self.log: list[dict] = []  # newest first
        self._next_id = 1
        self._load()

    # --- persistence --------------------------------------------------------
    def _load(self) -> None:
        if not SUBATHON_PATH.exists():
            return
        try:
            saved = json.loads(SUBATHON_PATH.read_text())
            known = {f.name for f in fields(Rules)}
            self.rules = Rules(**{k: v for k, v in saved.get("rules", {}).items() if k in known})
            self.title = saved.get("title", "")
            self.status = saved.get("status", "idle")
            self._ends_at = saved.get("ends_at", 0.0)
            self._remaining = saved.get("remaining", 0.0)
            self._elapsed = saved.get("elapsed", 0.0)
            self._run_since = saved.get("run_since", 0.0)
            self.started_at = saved.get("started_at")
            self.subs = saved.get("subs", 0)
            self.added_s = saved.get("added_s", 0.0)
            self.log = saved.get("log", [])
            # Saved, not just derived from the log: start() empties the log,
            # and if ids then restarted at 1 an overlay that never reloaded
            # (still remembering id 40) would ignore every sub until 41 --
            # the same trap as the relay's _seq.
            self._next_id = max(
                [saved.get("next_id", 1), *(e.get("id", 0) + 1 for e in self.log)]
            )
        except (ValueError, OSError, TypeError, AttributeError) as exc:
            print(f"[subathon] {SUBATHON_PATH.name} unusable, starting idle: {exc}")
        # If it ran out while the backend was down, say so now.
        self._settle(time.time())

    def _save(self) -> None:
        data = {
            "rules": asdict(self.rules),
            "title": self.title,
            "status": self.status,
            "ends_at": self._ends_at,
            "remaining": self._remaining,
            "elapsed": self._elapsed,
            "run_since": self._run_since,
            "started_at": self.started_at,
            "subs": self.subs,
            "added_s": self.added_s,
            "log": self.log,
            "next_id": self._next_id,
        }
        try:
            # Write-then-rename, as songs.py does: a crash mid-write leaves
            # the old file intact instead of half a new one.
            tmp = SUBATHON_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, SUBATHON_PATH)
        except OSError as exc:
            print(f"[subathon] Couldn't write {SUBATHON_PATH.name}: {exc}")

    async def _changed(self) -> None:
        self._save()
        await self._broadcast({"type": "subathon", **self.snapshot()})

    # --- the clock ----------------------------------------------------------
    def _remaining_at(self, now: float) -> float:
        if self.status == "running":
            return max(0.0, self._ends_at - now)
        if self.status == "paused":
            return self._remaining
        return 0.0

    def _elapsed_at(self, now: float) -> float:
        if self.status == "running":
            # min(): past ends_at it has stopped running, whether or not
            # _settle has noticed yet.
            return self._elapsed + max(0.0, min(now, self._ends_at) - self._run_since)
        return self._elapsed

    def _settle(self, now: float) -> None:
        """Flip a running timer that has hit zero over to ended."""
        if self.status == "running" and now >= self._ends_at:
            self._elapsed += max(0.0, self._ends_at - self._run_since)
            self.status = "ended"
            self._remaining = 0.0
            self._save()

    def snapshot(self) -> dict:
        """The state every client renders from.

        Times go out in milliseconds as *durations*, true at the moment of
        sending, never as absolute clock times. The receiving page stamps when
        it arrived and counts from there, so the clocks never have to agree
        (the trick the Spotify overlay uses for its position).
        """
        now = time.time()
        self._settle(now)
        return {
            "title": self.title,
            "status": self.status,
            "remaining_ms": int(self._remaining_at(now) * 1000),
            "elapsed_ms": int(self._elapsed_at(now) * 1000),
            "started_at": int(self.started_at * 1000) if self.started_at else None,
            "subs": self.subs,
            "added_ms": int(self.added_s * 1000),
            "rules": asdict(self.rules),
            "log": self.log,
        }

    # --- controls -----------------------------------------------------------
    async def start(self, title: str, seconds: int) -> None:
        """Begin a fresh subathon. Wipes the previous one's counts and log."""
        now = time.time()
        self.title = title
        self.status = "running"
        self._ends_at = now + seconds
        self._remaining = 0.0
        self._elapsed = 0.0
        self._run_since = now
        self.started_at = now
        self.subs = 0
        self.added_s = 0.0
        self.log = []
        await self._changed()

    async def pause(self) -> bool:
        now = time.time()
        self._settle(now)
        if self.status != "running":
            return False
        self._remaining = self._ends_at - now
        self._elapsed = self._elapsed_at(now)
        self.status = "paused"
        await self._changed()
        return True

    async def resume(self) -> bool:
        if self.status != "paused":
            return False
        now = time.time()
        self._ends_at = now + self._remaining
        self._run_since = now
        self.status = "running"
        await self._changed()
        return True

    async def stop(self) -> None:
        """End it now, by hand. The final numbers stay on screen."""
        now = time.time()
        self._settle(now)
        if self.status in ("running", "paused"):
            self._elapsed = self._elapsed_at(now)
            self._remaining = 0.0
            self.status = "ended"
        await self._changed()

    async def clear(self) -> None:
        """Back to idle: the overlay hides itself."""
        self.status = "idle"
        await self._changed()

    async def set_rules(self, title: str | None = None, **changes: int) -> None:
        for key, value in changes.items():
            setattr(self.rules, key, value)
        if title is not None:
            self.title = title
        await self._changed()

    # --- adding time --------------------------------------------------------
    async def add(
        self,
        seconds: float,
        user: str,
        kind: Literal["sub", "resub", "manual"],
        tier: int | None = None,
    ) -> dict | None:
        """Move the end later (or earlier, for a negative manual fix).

        Returns the log entry, or None when there's nothing to add to: subs
        that arrive before you start or after it has ended do nothing. A paused
        timer still takes them -- you paused the clock, not the deal.
        """
        now = time.time()
        self._settle(now)
        if self.status not in ("running", "paused"):
            return None
        remaining = self._remaining_at(now)
        applied = seconds
        if seconds > 0 and self.rules.cap_s:
            # Room left under the cap. Clamped rather than refused, so the
            # sub still counts and still flares -- it just can't add past it.
            room = self.rules.cap_s - (self._elapsed_at(now) + remaining)
            applied = max(0.0, min(seconds, room))
        if seconds < 0:
            # A correction can take you to zero, never below.
            applied = max(seconds, -remaining)
        if self.status == "running":
            self._ends_at += applied
        else:
            self._remaining += applied
        self.added_s += applied
        if kind != "manual":
            self.subs += 1
        entry = {
            "id": self._next_id,
            "at": int(now * 1000),
            "kind": kind,
            "user": user,
            "tier": tier,
            "seconds": round(applied),
            # True when the cap swallowed some or all of it.
            "capped": applied < seconds,
        }
        self._next_id += 1
        self.log = [entry, *self.log][:LOG_LIMIT]
        await self._changed()
        return entry

    # --- the bot's announcement -----------------------------------------------
    def announcement(self) -> str | None:
        """The chat line the bot posts on a timer, or None when there's no
        subathon to talk about. Built from the live rules and clock, so it can
        never advertise a tier amount you've since changed."""
        now = time.time()
        self._settle(now)
        if self.status not in ("running", "paused"):
            return None
        r = self.rules
        what = f"a {self.title} subathon" if self.title else "a subathon"
        left = _spoken(self._remaining_at(now))
        clock = f"{left} left on the timer" + (" (paused)" if self.status == "paused" else "")
        return (
            f"⏳ It's {what}! Every sub adds time to the clock: "
            f"Tier 1/Prime +{_spoken(r.tier1_s)}, Tier 2 +{_spoken(r.tier2_s)}, "
            f"Tier 3 +{_spoken(r.tier3_s)}. Gifted subs count too. {clock}."
        )

    async def on_sub(self, user: str, tier: int, kind: Literal["sub", "resub"] = "sub") -> dict | None:
        """A sub from Twitch (or credited by hand from the dashboard)."""
        return await self.add(self.rules.seconds_for(tier), user, kind, tier)

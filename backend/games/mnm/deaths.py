"""Monsters & Memories death counter (Phase 14).

M&M has no EverQuest-style chat log, but it does keep a per-character event
journal it calls the Ledger -- JSON files under

    <settings root>/<server>/<Character>/Ledger/<Char>_Character_YYYY-MM-DD.json

Each file is `{"c01": [event, ...], ...}` and every event is a dict of opaque
`fNN` keys. The ones that matter here:

    f01  action code; "act_02" is a death (empty payload, recorded in the zone
         you died in -- the next event is often in your bind zone)
    f04  ISO timestamp with a local offset and 7 fractional digits
    f05  "zone_" + base64 of the zone's internal name, e.g. "blindmidden"
    f06  level at the time
    f07  character name

The game rewrites the whole file while you play rather than appending to it,
so a read can land mid-write; a file that fails to parse is handed back to
game.py, which retries it shortly.

Nothing here polls or finds the game: game.py watches the folder and calls
`refresh` with the files that changed. Like twitch.py this knows nothing about
FastAPI: main.py injects `broadcast`.
"""

import asyncio
import base64
import itertools
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable

Broadcast = Callable[[dict], Awaitable[None]]

DEATH_ACTION = "act_02"
# Relative to the settings root: <server>/<Character>/Ledger/<file>.
CHARACTER_GLOB = "*/*/Ledger/*_Character_*.json"
# A saved session older than this at boot is yesterday's stream, not this one.
# Restarting the backend mid-stream stays well inside it and keeps the count.
SESSION_MAX_AGE = timedelta(hours=6)

# Gitignored, in backend/ (not next to this file, which moved): when the current stream started, plus any
# manual correction. The count itself is never stored -- it is recomputed from
# the Ledger, which is what makes a restart unable to lose or double it.
STATE_PATH = Path(__file__).resolve().parents[2] / "deaths.json"

def _parse_time(stamp: str) -> datetime:
    # Python 3.11+ accepts the 7th fractional digit; older versions don't, and
    # trimming to microseconds costs nothing.
    head, dot, rest = stamp.partition(".")
    if dot:
        # Only the run of digits right after the dot: the offset that follows
        # ("-05:00") has digits too, and counting those swallowed it.
        digits = "".join(itertools.takewhile(str.isdigit, rest))
        rest = digits[:6] + rest[len(digits):]
        stamp = f"{head}.{rest}"
    at = datetime.fromisoformat(stamp)
    # Some files (the beta's, at least) write no offset at all. The game stamps
    # local time either way, and astimezone() reads a naive value as local --
    # which matters because naive and aware datetimes can't be compared.
    return at if at.tzinfo else at.astimezone()


def _zone_name(raw: str) -> str:
    if not raw.startswith("zone_"):
        return raw or "Unknown"
    try:
        name = base64.b64decode(raw[5:]).decode()
    except ValueError:
        return "Unknown"
    # Internal names are lowercase single words ("blindmidden"); multi-word ones
    # may use underscores. Good enough for an overlay caption.
    return name.replace("_", " ").title()


@dataclass(frozen=True)
class Death:
    at: datetime
    character: str
    server: str
    zone: str
    level: int | None

    def as_dict(self) -> dict:
        return {
            "at": self.at.isoformat(),
            "character": self.character,
            "server": self.server,
            "zone": self.zone,
            "level": self.level,
        }


def _deaths_in(path: Path) -> list[Death]:
    """Every death recorded in one Ledger file. Raises on a half-written file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    # .../<server>/<Character>/Ledger/<file>
    server = path.parent.parent.parent.name
    deaths = []
    for event in data.get("c01", []):
        if event.get("f01") != DEATH_ACTION:
            continue
        try:
            at = _parse_time(event["f04"])
        except (KeyError, ValueError):
            continue
        deaths.append(
            Death(
                at=at,
                character=event.get("f07") or path.parent.parent.name,
                server=server,
                zone=_zone_name(event.get("f05", "")),
                level=event.get("f06"),
            )
        )
    return deaths


class DeathWatcher:
    """Counts the Ledger's deaths and broadcasts each new one of this stream."""

    def __init__(self, broadcast: Broadcast):
        self._broadcast = broadcast
        self._settings_dir: Path | None = None
        # path -> (mtime it was parsed at, deaths in it). Every death is kept,
        # not just this stream's, so a reset is a re-filter, not a re-read.
        self._files: dict[Path, tuple[float, list[Death]]] = {}
        # Deaths already announced, so a file rewrite doesn't re-alert them.
        self._announced: set[Death] = set()
        # This stream's deaths, sorted. Rebuilt only when a file changes or the
        # session resets, not on every snapshot: _files grows with every day
        # played, and re-sorting all of it each time would grow with it.
        self._session: list[Death] | None = None
        # When the watcher first scanned. Anything older happened before we
        # were watching, so it counts but never alerts -- see _announce_new.
        self._watch_from: datetime | None = None
        self.session_start, self.adjust = self._load_state()

    # --- state ----------------------------------------------------------------
    def _load_state(self) -> tuple[datetime, int]:
        now = datetime.now(timezone.utc)
        try:
            saved = json.loads(STATE_PATH.read_text())
            start = datetime.fromisoformat(saved["session_start"])
            if now - start < SESSION_MAX_AGE:
                return start, int(saved.get("adjust", 0))
            print("[deaths] Last session is stale; starting a new stream count")
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(f"[deaths] {STATE_PATH.name} unusable, starting fresh: {exc}")
        self._save_state(now, 0)
        return now, 0

    def _save_state(self, start: datetime, adjust: int) -> None:
        try:
            STATE_PATH.write_text(
                json.dumps({"session_start": start.isoformat(), "adjust": adjust}, indent=2) + "\n"
            )
        except OSError as exc:
            print(f"[deaths] Couldn't write {STATE_PATH.name}: {exc}")

    # --- counting -------------------------------------------------------------
    def session_deaths(self) -> list[Death]:
        if self._session is None:
            deaths = {d for _, ds in self._files.values() for d in ds if d.at >= self.session_start}
            self._session = sorted(deaths, key=lambda d: d.at)
        return self._session

    def snapshot(self) -> dict:
        deaths = self.session_deaths()
        return {
            # adjust can't drag the total below zero, whatever was clicked.
            "count": max(0, len(deaths) + self.adjust),
            "session_start": self.session_start.isoformat(),
            "last": deaths[-1].as_dict() if deaths else None,
            "watching": str(self._settings_dir) if self._settings_dir else None,
        }

    def reset(self) -> dict:
        """Start a new stream: count from now, forget manual corrections."""
        self.session_start = datetime.now(timezone.utc)
        self.adjust = 0
        self._session = None
        self._save_state(self.session_start, self.adjust)
        return self.snapshot()

    def nudge(self, delta: int) -> dict:
        """Manual correction, e.g. -1 for a false positive."""
        raw = len(self.session_deaths())
        self.adjust = max(self.adjust + delta, -raw)
        self._save_state(self.session_start, self.adjust)
        return self.snapshot()

    # --- refreshing ------------------------------------------------------------
    def _scan(self, settings_dir: Path | None, paths: set[Path] | None) -> tuple[bool, set[Path]]:
        """Re-parse the Character files in `paths`, or every one if it's None.

        Returns whether anything changed (so a no-op costs no recount) and the
        files that wouldn't parse. Work is proportional to the files that
        changed, not to every day ever played.
        """
        if settings_dir != self._settings_dir:
            # A different game folder (or none): nothing cached still applies.
            self._settings_dir = settings_dir
            paths = None
        changed = False
        if paths is None:
            found = set(settings_dir.glob(CHARACTER_GLOB)) if settings_dir else set()
            # Drop files that are gone, including a whole old prefix after a
            # switch, so they stop counting.
            for path in self._files.keys() - found:
                del self._files[path]
                changed = True
            paths = found
        failed: set[Path] = set()
        for path in paths:
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                if self._files.pop(path, None) is not None:
                    changed = True
                continue
            except OSError:
                failed.add(path)
                continue
            cached = self._files.get(path)
            if cached and cached[0] == mtime:
                continue
            try:
                self._files[path] = (mtime, _deaths_in(path))
                changed = True
            except (ValueError, OSError):
                # Most likely caught the game mid-rewrite. Keep the old entry
                # (if any) and let the caller retry.
                failed.add(path)
        if changed:
            self._session = None
        return changed, failed

    async def refresh(self, settings_dir: Path | None, paths: set[Path] | None = None) -> set[Path]:
        """Take in changed Character files (None: all of them). Returns failures."""
        changed, failed = await asyncio.to_thread(self._scan, settings_dir, paths)
        if self._watch_from is None:
            # The first refresh only learns what's already there: a restart
            # mid-stream must not replay every death so far.
            self._watch_from = datetime.now(timezone.utc)
            self._announced.update(self.session_deaths())
        elif changed:
            await self._announce_new()
        return failed

    async def _announce_new(self) -> None:
        deaths = self.session_deaths()
        # The time check covers a file that was mid-write on the first pass:
        # its deaths missed the seeding above, but they predate the watcher, so
        # they still count without ringing the bell all over again.
        fresh = [d for d in deaths if d not in self._announced and d.at > self._watch_from]
        self._announced.update(deaths)
        if not fresh:
            return
        # Count each one in turn, so two deaths in one refresh tick up 1, 2.
        before = len(deaths) - len(fresh)
        for i, death in enumerate(fresh, start=1):
            info = death.as_dict()
            # The relay stamps its own `at` (when it relayed, in epoch ms) over
            # whatever a message carries, so the Ledger time travels as died_at.
            info["died_at"] = info.pop("at")
            await self._broadcast(
                {
                    "type": "death",
                    "count": max(0, before + i + self.adjust),
                    **info,
                    "text": f"{death.character} died in {death.zone}",
                }
            )

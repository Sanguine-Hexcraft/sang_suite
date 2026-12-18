"""Monsters & Memories: one object that owns every M&M feature.

main.py knows only `start`, `stop` and `status`. Inside, three readers share
one inotify instance:

    deaths.py  Character Ledger files   -> death counter
    ledger.py  every Ledger file        -> SQLite + level-up alerts
    zones.py   Player.log               -> zone banner

Nothing polls. The kernel reports writes to the game's folder; with the game
closed nothing is written, so nothing runs -- no game detection needed, the
game writing *is* the detection. Events are batched for DEBOUNCE_SECONDS
(Player.log is written many times a second while you play) and each batch
goes only to the readers whose files changed, so work is proportional to what
changed, not to how many files exist.

What's watched is recomputed (`_resync`) only when a folder appears or goes:
a new character, a first Archive/, a game update leaving a new Wine prefix.
That's also the only time the settings folder is re-discovered.
"""

import asyncio
import os
from pathlib import Path

from inotify import CONTENT, IN_DELETE_SELF, IN_ISDIR, IN_MOVE_SELF, STRUCTURE, Inotify

from .deaths import Broadcast, DeathWatcher
from .ledger import LedgerIngester
from .zones import ZoneWatcher

# Batch window after the first event of a burst. Short enough that a zone
# banner or death alert isn't noticeably late, long enough that a Ledger
# rewrite (truncate, write, close) is one batch, not three.
DEBOUNCE_SECONDS = 0.25
# A file that wouldn't parse (caught mid-rewrite) is retried this soon, at most
# MAX_RETRIES times. After that the next write to it brings it back: retrying
# forever would just be polling again.
RETRY_SECONDS = 1.0
MAX_RETRIES = 5

# The umu launcher keeps one Wine prefix per install dir, and an update that
# renames the dir leaves the old prefix behind (mnm_fnf -> mnm in Aug 2026).
# `steamuser` only: users/<you> is a symlink to it, and globbing both would
# count every death twice.
INSTALLS_DIR = Path.home() / ".local/share/mnm"
_PREFIX_SUFFIX = Path("pfx/drive_c/users/steamuser/AppData/LocalLow/Niche Worlds Cult/Monsters and Memories")


def _candidates() -> list[Path]:
    """Every settings folder that could be the live one (MNM_SETTINGS_DIR wins)."""
    override = os.getenv("MNM_SETTINGS_DIR")
    if override:
        return [Path(override).expanduser()]
    try:
        installs = [p for p in INSTALLS_DIR.iterdir() if p.is_dir()]
    except OSError:
        return []
    return [install / _PREFIX_SUFFIX for install in installs]


def find_settings_dir() -> Path | None:
    """The M&M settings folder the game is actually using, or None.

    The most recently written candidate, the same rule mnm-tools uses, so a
    dead prefix left over from an update never shadows the live one.
    """
    existing = [p for p in _candidates() if p.is_dir()]
    return max(existing, key=_last_written, default=None)


def _last_written(settings_dir: Path) -> float:
    times = [f.stat().st_mtime for f in (settings_dir / "Player.log", settings_dir / "settings.json") if f.exists()]
    return max(times, default=settings_dir.stat().st_mtime)


def _nearest_existing(path: Path) -> Path:
    while not path.is_dir() and path != path.parent:
        path = path.parent
    return path


def _desired_watches(settings_dir: Path | None) -> dict[Path, int]:
    """Every directory to watch, and for what. Runs on a worker thread."""
    watches: dict[Path, int] = {}
    # Discovery: notice a settings folder being created (first launch, a new
    # install after an update) or a dead prefix coming back to life (each
    # launch rotates Player.log, which is a STRUCTURE event in its folder).
    # Only folder-level events, and only these few folders.
    if not os.getenv("MNM_SETTINGS_DIR"):
        watches[_nearest_existing(INSTALLS_DIR)] = STRUCTURE
    for candidate in _candidates():
        watches[_nearest_existing(candidate)] = STRUCTURE
    if settings_dir is None:
        return watches
    # The live folder. Contents only where we read files: the root (Player.log)
    # and every Ledger folder. Server and character folders get STRUCTURE so a
    # new character's Ledger/ is noticed; journal/ and the rest aren't watched.
    for dirpath, dirnames, _ in os.walk(settings_dir):
        here = Path(dirpath)
        depth = len(here.relative_to(settings_dir).parts)
        if depth == 0:
            watches[here] = CONTENT
        elif depth <= 2:
            watches[here] = STRUCTURE
            if depth == 2:
                dirnames[:] = [d for d in dirnames if d == "Ledger"]
        else:
            watches[here] = CONTENT  # Ledger/ and Ledger/Archive/
    return watches


class MonstersAndMemories:
    def __init__(self, broadcast: Broadcast):
        self._broadcast = broadcast
        self.deaths = DeathWatcher(broadcast)
        self.ledger = LedgerIngester(broadcast)
        self.zones = ZoneWatcher(broadcast)
        self.settings_dir: Path | None = None
        self._inotify: Inotify | None = None
        self._masks: dict[Path, int] = {}
        # What the next batch has to do: re-discover and re-watch, and/or the
        # files that changed.
        self._resync_needed = True
        self._pending: set[Path] = set()
        self._attempts: dict[Path, int] = {}
        self._task: asyncio.Task | None = None

    # --- lifecycle ---------------------------------------------------------------
    async def start(self) -> None:
        self._inotify = Inotify(self._on_event)
        # The first batch is a resync plus a full read: every reader's silent
        # catch-up on what's already on disk.
        self._kick(0)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._inotify is not None:
            self._inotify.close()
            self._inotify = None
        self.ledger.close()

    def status(self) -> dict:
        """Is the backend reading the game? For the dashboard's M&M tab."""
        recent = self.ledger.recent(1)
        return {
            "type": "mnm",
            "watching": str(self.settings_dir) if self.settings_dir else None,
            "zone": self.zones.snapshot(),
            "last_ledger": recent[0] if recent else None,
        }

    # --- events ------------------------------------------------------------------
    def _on_event(self, directory: Path | None, name: str, mask: int) -> None:
        """Called by Inotify on the event loop, once per kernel event. Keep cheap."""
        root = self.settings_dir
        if (
            directory is None  # queue overflow: events were lost
            or root is None
            or not directory.is_relative_to(root)  # a discovery watch fired
            or mask & (IN_ISDIR | IN_DELETE_SELF | IN_MOVE_SELF)  # a folder came or went
        ):
            self._resync_needed = True
        elif self._wanted(root, directory / name):
            self._pending.add(directory / name)
        else:
            return  # settings.json and the like: not ours, schedule nothing
        self._kick(DEBOUNCE_SECONDS)

    @staticmethod
    def _wanted(root: Path, path: Path) -> bool:
        parts = path.relative_to(root).parts
        if parts == ("Player.log",):
            return True
        return len(parts) >= 4 and parts[2] == "Ledger" and path.suffix == ".json"

    def _kick(self, delay: float) -> None:
        # One batch task at a time. Events arriving while it runs are left in
        # _pending/_resync_needed, and it loops round for them.
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._drain(delay))

    async def _drain(self, delay: float) -> None:
        while True:
            await asyncio.sleep(delay)
            resync, paths = self._resync_needed, self._pending
            self._resync_needed, self._pending = False, set()
            try:
                failed = await self._process(resync, None if resync else paths)
            except Exception as exc:  # one bad batch mustn't stop the watcher
                print(f"[mnm] Refresh failed: {exc}")
                failed = set()
            retry = self._track_failures(paths, failed)
            arrived = bool(self._pending) or self._resync_needed
            self._pending |= retry
            if not self._pending and not self._resync_needed:
                return
            delay = DEBOUNCE_SECONDS if arrived else RETRY_SECONDS

    def _track_failures(self, tried: set[Path], failed: set[Path]) -> set[Path]:
        """The failed files still worth retrying; forgets the ones that worked."""
        for path in tried - failed:
            self._attempts.pop(path, None)
        retry = set()
        for path in failed:
            attempts = self._attempts.get(path, 0) + 1
            if attempts < MAX_RETRIES:
                self._attempts[path] = attempts
                retry.add(path)
            else:
                self._attempts.pop(path, None)
                print(f"[mnm] Giving up on {path.name} until it's written again")
        return retry

    # --- batches -----------------------------------------------------------------
    async def _process(self, resync: bool, paths: set[Path] | None) -> set[Path]:
        """One batch. `paths` None means read everything. Returns parse failures."""
        if resync:
            await self._resync()
        root = self.settings_dir
        deaths_paths = ledger_paths = None
        log_written = True
        if paths is not None and root is not None:
            ledger_paths = {p for p in paths if p.parent != root}
            deaths_paths = {p for p in ledger_paths if "_Character_" in p.name and p.parent.name == "Ledger"}
            log_written = len(ledger_paths) < len(paths)
        failed: set[Path] = set()
        added: list[dict] = []
        if deaths_paths is None or deaths_paths:
            failed |= await self.deaths.refresh(root, deaths_paths)
        if ledger_paths is None or ledger_paths:
            added, ledger_failed = await self.ledger.refresh(root, ledger_paths)
            failed |= ledger_failed
        zoned = await self.zones.refresh(root) if log_written else False
        if added or zoned or resync:
            # State for the dashboard, pushed only on a change, so it needs no
            # polling either.
            await self._broadcast(self.status())
        return failed

    async def _resync(self) -> None:
        """Re-discover the settings folder and bring the watch list up to date."""
        settings_dir = await asyncio.to_thread(find_settings_dir)
        if settings_dir != self.settings_dir:
            print(f"[mnm] Watching {settings_dir}" if settings_dir else "[mnm] Game folder not found")
            self.settings_dir = settings_dir
        desired = await asyncio.to_thread(_desired_watches, settings_dir)
        inotify = self._inotify
        if inotify is None:
            return
        current = inotify.watched
        for path in current - desired.keys():
            inotify.remove(path)
        for path, mask in desired.items():
            if path not in current or self._masks.get(path) != mask:
                inotify.add(path, mask)
        self._masks = desired

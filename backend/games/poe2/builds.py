"""Path of Exile 2 build links, for `!build` in chat.

A list of named builds, one of them current. `!build` links the current one,
`!build <key>` any of them (so starting a new build doesn't strand viewers who
still want the old one), and `!builds` lists the keys.

Edited only from the dashboard. Saved to gitignored backend/poe2.json, its own
file rather than config.json, so a whole-config save can't roll it back (the
same reason subathon.json is separate).

No watchers and nothing running: this is data plus chat commands, so it costs
nothing until someone types one.
"""

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Awaitable, Callable

STATE_PATH = Path(__file__).resolve().parents[2] / "poe2.json"

# What chat types after !build: short, lowercase, no spaces.
KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
NAME_MAX = 60
URL_MAX = 300

Reply = Callable[[str], Awaitable[None]]


@dataclass
class Build:
    key: str
    name: str
    url: str


def check_url(url: str) -> str | None:
    """Why `url` can't be a build link, or None. The bot posts it verbatim."""
    if len(url) > URL_MAX:
        return f"link is over {URL_MAX} characters"
    if not url.startswith("https://") or any(c.isspace() for c in url):
        return "link must be one https:// URL with no spaces"
    return None


class Builds:
    def __init__(self, path: Path = STATE_PATH):
        self._path = path
        self.builds: list[Build] = []
        self.current: str | None = None
        self._load()

    # --- state ----------------------------------------------------------------
    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text())
            self.builds = [Build(b["key"], b["name"], b["url"]) for b in data.get("builds", [])]
            self.current = data.get("current")
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(f"[poe2] {self._path.name} unusable, starting empty: {exc}")
        if self.get(self.current or "") is None:
            self.current = self.builds[0].key if self.builds else None

    def _save(self) -> None:
        data = {"current": self.current, "builds": [asdict(b) for b in self.builds]}
        try:
            # Write-then-rename, as subathon.py does.
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, self._path)
        except OSError as exc:
            print(f"[poe2] Couldn't write {self._path.name}: {exc}")

    def state(self) -> dict:
        return {"current": self.current, "builds": [asdict(b) for b in self.builds]}

    def get(self, key: str) -> Build | None:
        return next((b for b in self.builds if b.key == key), None)

    # --- editing (dashboard) ------------------------------------------------------
    def put(self, key: str, name: str, url: str, make_current: bool = False) -> str | None:
        """Add or update a build. Returns why it was refused, or None."""
        key, name, url = key.strip().lower(), name.strip(), url.strip()
        if not KEY.match(key):
            return "key must be 1-30 lowercase letters, digits or dashes"
        if not name or len(name) > NAME_MAX:
            return f"name must be 1-{NAME_MAX} characters"
        if reason := check_url(url):
            return reason
        if existing := self.get(key):
            existing.name, existing.url = name, url
        else:
            self.builds.append(Build(key, name, url))
        if make_current or self.current is None:
            self.current = key
        self._save()
        return None

    def remove(self, key: str) -> bool:
        build = self.get(key)
        if build is None:
            return False
        self.builds.remove(build)
        if self.current == key:
            self.current = self.builds[0].key if self.builds else None
        self._save()
        return True

    def set_current(self, key: str) -> bool:
        if self.get(key) is None:
            return False
        self.current = key
        self._save()
        return True

    # --- chat -------------------------------------------------------------------
    def commands(self) -> dict[str, Callable[..., Awaitable[None]]]:
        """Chat commands for ChatCommands.register: (line, args, reply)."""
        return {"!build": self._build, "!builds": self._list}

    async def _build(self, line, args: str, reply: Reply) -> None:
        wanted = args.strip().lower().split(maxsplit=1)[0] if args.strip() else self.current
        build = self.get(wanted) if wanted else None
        if build is None:
            if not self.builds:
                await reply("no build posted yet")
            else:
                # Echo at most a key's length of whatever they typed.
                await reply(f"no build called \"{wanted[:30]}\". try: {self._keys()}")
            return
        label = "current build" if build.key == self.current else "build"
        await reply(f"{label}: {build.name} -- {build.url}")

    async def _list(self, line, args: str, reply: Reply) -> None:
        if not self.builds:
            await reply("no build posted yet")
            return
        await reply(f"builds: {self._keys()} -- !build <name> for a link")

    def _keys(self) -> str:
        # Current first, marked, so the default is obvious.
        keys = [f"{b.key} (current)" if b.key == self.current else b.key for b in self.builds]
        keys.sort(key=lambda k: not k.endswith("(current)"))
        return ", ".join(keys)

"""Game-specific features, one package per game.

Each game exposes an object with `start()`, `stop()` and `status()`, and a
`make_router()` for its API routes, so main.py wires a game in with a few lines
and knows nothing about its files. A game's watchers must cost nothing while
the game isn't running: react to events (see inotify.py), never poll.
"""

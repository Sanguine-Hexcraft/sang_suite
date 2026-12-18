import { defineStore } from 'pinia'
import { ref } from 'vue'

export interface OverlayEvent {
  type: string
  text?: string
  // Phase 9: a monotonic id stamped by the server on every broadcast. Used to
  // ask for the gap after a reconnect; config pushes deliberately carry none.
  id?: number
  // Set by the server on messages sent as catch-up after a reconnect, as
  // opposed to live ones.
  replay?: boolean
  // Added in Phase 7. The overlay only needs type/text to render, but Twitch
  // alerts also carry these so views can style per-event later without a change
  // to the backend. kind = follow | sub | cheer | raid; amount = bits / raid
  // viewers / sub tier, or null when the event has no number.
  kind?: string
  user?: string
  amount?: number | null
}

// A clip or gif to play on /overlay/media (Phase 11). Its own message type on
// the shared relay, so the alert overlay ignores it and one redeem can
// legitimately fire both an alert and a clip.
export interface MediaEvent extends OverlayEvent {
  type: 'media'
  src: string // "/media/videos/bait.webm"
  title: string
  user: string
  interrupt: boolean // cut in, or wait its turn
}

// A Monsters & Memories death (Phase 14), read off the game's Ledger by
// backend/games/mnm/deaths.py. `count` is absolute -- this stream's total including this
// death. `died_at` is the Ledger's ISO time; it can't be `at`, which the relay
// overwrites with its own epoch-ms stamp. `test` marks one fired from /control
// to preview the effect.
export interface DeathEvent extends OverlayEvent {
  type: 'death'
  count: number
  character: string
  zone: string
  level?: number | null
  died_at?: string
  test?: boolean
}

// A Monsters & Memories zone-in, from backend/games/mnm/zones.py watching Player.log.
// `zone` is the game's internal name ("nightharbore"); `name` and `lore` come
// from backend/games/mnm/zones.json, lore empty until you write one.
export interface ZoneEvent extends OverlayEvent {
  type: 'zone'
  zone: string
  name: string
  lore: string
  test?: boolean
}

export interface DeathInfo {
  at: string
  character: string
  server: string
  zone: string
  level: number | null
}

// The counter's state as GET /api/deaths returns it, and as `type: 'deaths'`
// pushes carry it after a reset or manual correction.
export interface DeathState {
  count: number
  session_start: string // ISO, when "New stream" was last pressed
  last: DeathInfo | null
  watching: string | null // the M&M settings folder, or null if not found
}

// Is the backend reading Monsters & Memories? GET /api/mnm returns it, and the
// backend pushes it as `type: 'mnm'` whenever it changes (a zone-in, new Ledger
// rows, the game folder found or lost), so nothing has to poll for it.
export interface MnmZone {
  zone: string | null
  name: string | null
  lore: string
  watching: string | null // Player.log's path, or null if M&M wasn't found
}
export interface MnmLedgerRow {
  at: string
  actor: string
  kind: string
  item?: string | null
  mob?: string | null
}
export interface MnmState {
  watching: string | null // the settings folder, or null if M&M wasn't found
  zone: MnmZone
  last_ledger: MnmLedgerRow | null
}

// One song request (Phase 13), mirroring SongRequest in backend/songs.py.
// Only the video id comes over the wire, never a URL: the player builds the
// embed itself, so chat text can't point it anywhere else.
export interface SongRequest {
  request_id: string
  video_id: string
  title: string
  channel: string
  channel_id: string
  duration_s: number
  user: string
  user_id: string
  requested_at: number
}

// A song that has left "now playing", for the dashboard's history list.
// played = finished on its own; skipped = the dashboard, !skip or a mod;
// failed = YouTube refused it or it stalled (`detail` says which); removed =
// !wrongsong, the card's remove button or a mod deleting the !sr.
export interface PlayedSong extends SongRequest {
  started_at: number | null
  ended_at: number
  outcome: 'played' | 'skipped' | 'failed' | 'removed'
  detail: string | null
}

// The queue as GET /api/songs returns it and `type: 'songs'` pushes carry it.
// The backend owns it; the overlay only follows `now` and `paused`.
export interface SongState {
  now: SongRequest | null
  queue: SongRequest[]
  paused: boolean
  history: PlayedSong[] // newest first, capped at 50 by the backend
  // Searches spent on `day`, the Pacific date Google's quota runs on.
  searches: { day: string; used: number }
}

// What the Spotify desktop app is playing (Phase 14b), read over MPRIS by
// backend/spotify.py. Arrives from GET /api/spotify and `type: 'spotify'`
// pushes, which are only sent when something changes.
export interface SpotifyTrack {
  id: string
  title: string
  artists: string[]
  album: string
  art: string | null // always under https://i.scdn.co/, or null
  duration_ms: number
}

export interface SpotifyState {
  running: boolean // is Spotify open at all
  playing: boolean
  track: SpotifyTrack | null
  // True at the moment the backend sent it. `received` (below) is when that
  // was, on this page's clock, so the overlay can count forward from there.
  position_ms: number
  // Stamped here on arrival, never sent by the backend: performance.now().
  received: number
}

// One thing that moved the subathon timer: a sub from Twitch, one credited
// from the dashboard, or a manual +/- (`kind: 'manual'`, signed seconds).
export interface SubathonEntry {
  id: number
  at: number // epoch ms
  kind: 'sub' | 'resub' | 'manual'
  user: string
  tier: number | null
  seconds: number // what was actually added, after the cap
  capped: boolean // the cap swallowed some or all of it
}

// The subathon timer, from GET /api/subathon and `type: 'subathon'` pushes.
// Times are durations true at the moment of sending, like Spotify's position;
// `received` is stamped here so pages count down from their own clock.
export interface SubathonState {
  title: string
  status: 'idle' | 'running' | 'paused' | 'ended'
  remaining_ms: number
  elapsed_ms: number
  started_at: number | null
  subs: number
  added_ms: number
  rules: { tier1_s: number; tier2_s: number; tier3_s: number; cap_s: number }
  log: SubathonEntry[] // newest first
  received: number // performance.now() on arrival, never sent
}

// Widget settings, mirroring the Pydantic models in backend/main.py. Fetched
// over HTTP on load, then kept fresh by `type: 'config'` relay messages.
export interface AlertKindConfig {
  label: string
  accent: string // "#rrggbb"
  sound: string // a key of SOUNDS in @/audio/sounds
}

export interface AppConfig {
  alerts: {
    duration_ms: number
    volume: number // 0–1, peak gain of the alert jingle
    kinds: Record<string, AlertKindConfig>
  }
  // The bot's timed chat announcements, AnnounceConfig in main.py.
  announce: {
    subathon: boolean // the subathon pitch, only while one is running
    offer: boolean // the limited-time offer
    offer_text: string
    interval_min: number // each message posts once per interval
  }
  // Song request rules (Phase 13), SongConfig in main.py.
  songs: {
    enabled: boolean
    max_duration_s: number
    max_queue: number
    per_user_limit: number
    who: 'everyone' | 'subs' | 'vip_mod'
    blocklist: string[]
    volume: number // 0-100, the player's own volume
    search_enabled: boolean // `!sr <song name>`, not just links
    search_daily_budget: number // searches per Pacific day (100 quota units each)
    search_cooldown_s: number // per viewer
  }
}

// An event plus the bookkeeping the activity feed needs: `at` for the
// timestamp column, `id` because two identical alerts would otherwise be
// indistinguishable to v-for's :key.
export interface LoggedEvent extends OverlayEvent {
  at: number
  id: number
}

// Long enough to scroll back through a raid, short enough that a stream-length
// session doesn't grow the array forever.
const MAX_LOG = 50

// Module scope, NOT localStorage, and deliberately not inside the store.
// The case worth rescuing is the reconnect loop -- onclose -> setTimeout ->
// connect() inside a page that never unloaded, which is what a backend restart
// or a network blip looks like. This survives that, so the replay fires.
// A full page reload wipes it, last_id is 0, and nothing replays: an OBS
// browser source starting fresh mid-stream should not dump backlog on canvas.
let lastSeenId = 0

export const useOverlayStore = defineStore('overlay', () => {
  const connected = ref(false)
  const lastEvent = ref<OverlayEvent | null>(null)
  const recentEvents = ref<LoggedEvent[]>([])
  const config = ref<AppConfig | null>(null)
  const deaths = ref<DeathState | null>(null)
  const mnm = ref<MnmState | null>(null)
  const songs = ref<SongState | null>(null)
  const spotify = ref<SpotifyState | null>(null)
  const subathon = ref<SubathonState | null>(null)
  let socket: WebSocket | null = null
  let eventSeq = 0

  async function loadConfig() {
    const res = await fetch('/api/config')
    config.value = await res.json()
  }

  // The feed is otherwise in-memory only, so a refresh or a backend restart
  // blanked it. The server persists the last events to disk; this seeds from
  // them. Arrives oldest-first and the feed renders newest-first, hence the
  // reverse.
  async function loadActivity() {
    try {
      const res = await fetch('/api/activity')
      if (!res.ok) return
      const { events } = await res.json()
      recentEvents.value = events
        .map((e: OverlayEvent & { at?: number }) => toLogged(e))
        .reverse()
      // Don't replay what we've already been shown on screen.
      const newest = events[events.length - 1]?.id
      if (typeof newest === 'number' && newest > lastSeenId) lastSeenId = newest
    } catch {
      // A missing feed is not worth failing the dashboard over.
    }
  }

  // `at` is stamped by the server so a restored row shows when the event
  // happened rather than when the page loaded it; fall back for anything that
  // predates that field. `id` is the server's sequence number, unique across
  // restarts, which makes it a safe v-for key.
  function toLogged(message: OverlayEvent & { at?: number }): LoggedEvent {
    return { ...message, at: message.at ?? Date.now(), id: message.id ?? ++eventSeq }
  }

  // Seeded over HTTP and re-fetched on every reconnect: a reset pushed while a
  // socket was down isn't replayed (it's state, not an event), so this is
  // what catches the overlay up after a backend restart.
  async function loadDeaths() {
    try {
      const res = await fetch('/api/deaths')
      if (res.ok) deaths.value = await res.json()
    } catch {
      // No backend yet; the reconnect will try again.
    }
  }

  // State like deaths: fetched on load and on every reconnect, then kept
  // current by `mnm` pushes.
  async function loadMnm() {
    try {
      const res = await fetch('/api/mnm')
      if (res.ok) {
        const { type: _type, ...state } = await res.json()
        mnm.value = state
      }
    } catch {
      // No backend yet; the reconnect will try again.
    }
  }

  // Like deaths: state, never replayed, so it's fetched on load and again on
  // every reconnect to catch up on anything that changed while we were away.
  async function loadSongs() {
    try {
      const res = await fetch('/api/songs')
      if (res.ok) songs.value = await res.json()
    } catch {
      // No backend yet; the reconnect will try again.
    }
  }

  // State again, so the same fetch-on-connect as songs. `received` is stamped
  // when the reply lands: the position in it is "as of now".
  async function loadSpotify() {
    try {
      const res = await fetch('/api/spotify')
      if (res.ok) spotify.value = { ...(await res.json()), received: performance.now() }
    } catch {
      // No backend yet; the reconnect will try again.
    }
  }

  // State, same as Spotify: fetched on load and on every reconnect, stamped
  // with when it landed so the countdown runs from here.
  async function loadSubathon() {
    try {
      const res = await fetch('/api/subathon')
      if (res.ok) setSubathon(await res.json())
    } catch {
      // No backend yet; the reconnect will try again.
    }
  }

  // Also used by the dashboard with the reply to its own button presses.
  function setSubathon(state: Omit<SubathonState, 'received'>) {
    subathon.value = { ...state, received: performance.now() }
  }

  function connect() {
    // Already open or opening? Don't stack a second socket.
    if (socket && socket.readyState !== WebSocket.CLOSED) return

    socket = new WebSocket(`ws://${location.host}/ws`)
    socket.onopen = () => {
      connected.value = true
      // Ask for anything broadcast while we were away. 0 on a fresh page load
      // means "send nothing".
      socket?.send(JSON.stringify({ type: 'hello', last_id: lastSeenId }))
    }
    socket.onclose = () => {
      connected.value = false
      setTimeout(connect, 2000) // auto-reconnect
    }
    // An error doesn't always fire onclose on its own, so close explicitly
    // to funnel it into the same reconnect loop above.
    socket.onerror = () => socket?.close()
    socket.onmessage = (e) => {
      const message = JSON.parse(e.data)
      // Config pushes ride the same relay as alerts; keep them out of
      // lastEvent so a settings save doesn't look like an overlay event.
      if (message.type === 'config') {
        config.value = message.config
        return
      }
      // Same idea for the death counter's state pushes: a reset or a -1 isn't
      // something that happened on stream, so it skips lastEvent and the feed.
      if (message.type === 'deaths') {
        const { type: _type, ...state } = message
        deaths.value = state
        return
      }
      // M&M's watcher status: state, pushed on change, never in the feed.
      if (message.type === 'mnm') {
        const { type: _type, ...state } = message
        mnm.value = state
        return
      }
      // The song queue's state pushes: the same treatment, for the same reason.
      // Without this every request and skip would land in the activity feed.
      if (message.type === 'songs') {
        const { type: _type, ...state } = message
        songs.value = state
        return
      }
      // And Spotify's now-playing: state, not an event. A track change every
      // three minutes would otherwise bury the activity feed.
      if (message.type === 'spotify') {
        const { type: _type, ...state } = message
        spotify.value = { ...state, received: performance.now() }
        return
      }
      // The subathon timer: state again, and a sub would otherwise land in the
      // feed twice (once as the alert, once as the timer moving).
      if (message.type === 'subathon') {
        const { type: _type, ...state } = message
        setSubathon(state)
        return
      }
      // Track before dispatch so a replayed batch advances the watermark even
      // if a later handler throws.
      if (typeof message.id === 'number' && message.id > lastSeenId) {
        lastSeenId = message.id
      }
      // A real death moves the counter too, so the dashboard card and the
      // overlay can both render straight from `deaths`. Test deaths don't --
      // they're a preview, and the overlay fakes its own +1 for them. Nor do
      // replayed ones: their count is from before whatever reset or -1 also
      // happened while we were away, and loadDeaths() on reconnect already
      // fetched the current total.
      if (message.type === 'death' && !message.test && !message.replay && deaths.value) {
        const { character, server = '', zone, level = null, died_at: at = '' } = message
        deaths.value = {
          ...deaths.value,
          count: message.count,
          last: { character, server, zone, level, at },
        }
      }
      lastEvent.value = message
      // Panic is a command, not something that happened — it shouldn't leave
      // a row in a record of the stream's events.
      if (message.type === 'panic') return
      // Newest first, so the feed reads top-down without reversing in the
      // template. The relay echoes to every client including the sender, so
      // this logs manual and Twitch alerts alike.
      recentEvents.value.unshift(toLogged(message))
      if (recentEvents.value.length > MAX_LOG) recentEvents.value.pop()
    }
  }

  function send(event: OverlayEvent) {
    socket?.send(JSON.stringify(event))
  }

  return {
    connected,
    lastEvent,
    recentEvents,
    config,
    deaths,
    mnm,
    songs,
    spotify,
    subathon,
    connect,
    loadConfig,
    loadDeaths,
    loadMnm,
    loadSongs,
    loadSpotify,
    loadSubathon,
    setSubathon,
    loadActivity,
    send,
  }
})

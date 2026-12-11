<script setup lang="ts">
// Subathon timer, its own OBS browser source (/overlay/subathon).
//
// Display only: backend/subathon.py owns the clock and every sub's effect on
// it. Each `subathon` message says how much time was left *at that moment*;
// between messages this page counts down by itself from when that arrived,
// which is the Spotify overlay's trick, so the backend and OBS never need
// their clocks to agree.
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useOverlayStore, type SubathonEntry } from '@/stores/overlay'

const store = useOverlayStore()
const state = computed(() => store.subathon)
const visible = computed(() => !!state.value && state.value.status !== 'idle')
const running = computed(() => state.value?.status === 'running')

// Under this, the clock starts to gutter like a dying candle.
const WANING_MS = 10 * 60 * 1000

// --- the clock --------------------------------------------------------------
// Re-asked four times a second rather than once: a one-second tick that lands
// just after the true second boundary shows each second late, and the digits
// look like they stutter. Cheap, since it's only arithmetic.
const nowMs = ref(performance.now())
let ticker: ReturnType<typeof setInterval> | undefined

const remaining = computed(() => {
  const s = state.value
  if (!s) return 0
  const ran = running.value ? nowMs.value - s.received : 0
  return Math.max(0, s.remaining_ms - ran)
})

const elapsed = computed(() => {
  const s = state.value
  if (!s) return 0
  // Time moves from one pile to the other, so it stops when remaining does.
  const ran = running.value ? Math.min(nowMs.value - s.received, s.remaining_ms) : 0
  return s.elapsed_ms + Math.max(0, ran)
})

const ended = computed(() => state.value?.status === 'ended' || (running.value && remaining.value <= 0))
const waning = computed(() => running.value && remaining.value > 0 && remaining.value < WANING_MS)

function hms(ms: number) {
  // ceil, not floor, for a countdown: with 0.4 s left it should still read
  // 0:00:01, and hit 0:00:00 exactly when time is really up.
  const total = Math.ceil(ms / 1000)
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const sec = total % 60
  return `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`
}

// One span per character, each a fixed width. Cinzel's numerals aren't
// equal widths, so without this the whole clock would shuffle sideways
// every time a 1 ticked over to something wider.
const clockChars = computed(() => hms(remaining.value).split(''))

function shortDuration(ms: number) {
  const mins = Math.round(ms / 60000)
  const h = Math.floor(mins / 60)
  const m = mins % 60
  return h ? `${h}h ${String(m).padStart(2, '0')}m` : `${m}m`
}

function plus(seconds: number) {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return `+${m}:${String(s).padStart(2, '0')}`
}

// --- the vessel (progress bar): one CSS animation, no timer -----------------
// Full = all the time this rite has, run + left; it drains as time passes and
// surges back when a sub feeds it. While running the fraction falls in a
// straight line to empty over exactly `remaining_ms`, so the browser can run
// it as a single animation from "now" to zero, the way the Spotify bar fills.
// That keeps it right in OBS, where a source that's off-scene stops drawing
// frames but carries on keeping time. `:key` on the element restarts it on
// every new message.
const fraction = computed(() => {
  const s = state.value
  if (!s) return 0
  const total = s.remaining_ms + s.elapsed_ms
  return total > 0 ? s.remaining_ms / total : 0
})

const vesselStyle = computed(() => {
  const s = state.value
  if (!s) return {}
  if (!running.value) return { transform: `scaleX(${fraction.value})` }
  return {
    '--from': String(fraction.value),
    animationDuration: `${Math.max(s.remaining_ms, 1)}ms`,
  }
})

const capped = computed(() => {
  const s = state.value
  return !!s?.rules.cap_s && s.remaining_ms + s.elapsed_ms >= s.rules.cap_s * 1000 - 1000
})

// --- the flare: a sub just fed the rite -------------------------------------
// The log rides on every state message, newest first; anything with an id
// we haven't seen is new. The first message after the page loads only sets
// the watermark -- a browser source refreshing mid-stream shouldn't re-flare
// the last sub.
//
// A gift bomb is many subs a moment apart, so subs landing while a flare is
// still up join it ("+50:00, 10 souls") instead of each one restarting it.
let lastId: number | null = null
const burst = ref<{ seconds: number; count: number; who: string } | null>(null)
const burstKey = ref(0)

watch(
  () => state.value?.log,
  (log) => {
    if (!log) return
    const newest = log[0]?.id ?? 0
    if (lastId === null) {
      lastId = newest
      return
    }
    const fresh = log.filter((e: SubathonEntry) => e.id > (lastId ?? 0) && e.seconds > 0)
    // A new subathon restarts the log; keep the watermark moving forward only.
    lastId = Math.max(lastId, newest)
    if (!fresh.length) return
    const seconds = fresh.reduce((sum, e) => sum + e.seconds, 0)
    const subs = fresh.filter((e) => e.kind !== 'manual')
    const who = subs[0]?.user ?? ''
    if (burst.value) {
      burst.value = {
        seconds: burst.value.seconds + seconds,
        count: burst.value.count + subs.length,
        who: who || burst.value.who,
      }
    } else {
      burst.value = { seconds, count: subs.length, who }
    }
    // A new key replays the flare from the top, extending its hold.
    burstKey.value++
  },
)

const burstLine = computed(() => {
  const b = burst.value
  if (!b) return ''
  if (!b.count) return 'the rite is extended'
  if (b.count === 1) return `${b.who} binds their soul`
  return `${b.count} souls are bound`
})

// --- lifecycle --------------------------------------------------------------
// A fresh message is a fresh `received`; level "now" with it straight away.
watch(state, () => (nowMs.value = performance.now()))

// State is never replayed, so catch up on every (re)connect instead.
watch(
  () => store.connected,
  (up) => {
    if (up) void store.loadSubathon()
  },
)

onMounted(() => {
  store.connect()
  void store.loadSubathon()
  ticker = setInterval(() => (nowMs.value = performance.now()), 250)
})

onUnmounted(() => clearInterval(ticker))

// Elder Futhark, as on the death plaque: the script carved along the vessel.
const RUNES = 'ᚠᚢᚦᚨᚱᚲᚷᚹ᛫ᚺᚾᛁᛃᛇᛈᛉᛊ᛫ᛏᛒᛖᛗᛚᛜᛞᛟ᛫'.repeat(3)
</script>

<template>
  <Transition name="rise">
    <div
      v-if="visible && state"
      class="altar"
      :class="{ waning, ended, paused: state.status === 'paused', flaring: !!burst }"
    >
      <div class="corner tl" aria-hidden="true">✦</div>
      <div class="corner tr" aria-hidden="true">✦</div>
      <div class="corner bl" aria-hidden="true">✦</div>
      <div class="corner br" aria-hidden="true">✦</div>

      <div class="heading">
        <span class="rune-rule" aria-hidden="true">ᛟ ᛞ ᛜ</span>
        <span class="label">Subathon</span>
        <span class="rune-rule" aria-hidden="true">ᛜ ᛞ ᛟ</span>
      </div>
      <div v-if="state.title" class="title">{{ state.title }}</div>

      <div v-if="ended" class="complete">The Rite is Complete</div>
      <div v-else class="clock" aria-label="time remaining">
        <span v-for="(ch, i) in clockChars" :key="i" :class="ch === ':' ? 'colon' : 'digit'">{{ ch }}</span>
      </div>

      <div class="vessel">
        <div class="carving" aria-hidden="true">{{ RUNES }}</div>
        <div class="fill-clip">
          <div
            :key="state.received"
            class="fill"
            :class="{ draining: running }"
            :style="vesselStyle"
          />
        </div>
      </div>

      <div class="footer">
        <span>✦ {{ state.subs }} {{ state.subs === 1 ? 'soul' : 'souls' }} bound</span>
        <span v-if="state.status === 'paused'" class="omen">the ritual is stilled</span>
        <span v-else-if="ended" class="omen">ran {{ shortDuration(elapsed) }}</span>
        <span v-else-if="capped" class="omen">the vessel is full</span>
        <span v-else>+{{ shortDuration(state.added_ms) }} offered</span>
      </div>

      <!-- Keyed so each new sub replays the rise from the start; the flare's
           own animationend clears it, never a timer (see DeathOverlay for why
           timers and OBS's off-scene sources don't mix). -->
      <div
        v-if="burst"
        :key="burstKey"
        class="offering"
        @animationend.self="burst = null"
      >
        <div class="offering-time">{{ plus(burst.seconds) }}</div>
        <div class="offering-who">{{ burstLine }}</div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
@font-face {
  font-family: 'Cinzel Decorative';
  src: local('Cinzel Decorative Bold'), url('/fonts/CinzelDecorative-Bold.woff2') format('woff2');
  font-weight: 700;
  font-display: block;
}
@font-face {
  font-family: 'UnifrakturCook';
  src: local('UnifrakturCook'), url('/fonts/UnifrakturCook-Bold.woff2') format('woff2');
  font-weight: 700;
  font-display: block;
}
@font-face {
  font-family: 'IM Fell English';
  src: local('IM FELL English Italic'), url('/fonts/IMFellEnglish-Italic.woff2') format('woff2');
  font-style: italic;
  font-display: block;
}
@font-face {
  font-family: 'Noto Sans Runic';
  src: local('Noto Sans Runic'), url('/fonts/NotoSansRunic-Regular.woff2') format('woff2');
  font-display: block;
}

/* Overlays must be see-through; scoped styles can't reach body. */
:global(body) {
  background: transparent;
  margin: 0;
  overflow: hidden;
}

/* Size the OBS browser source to about 640 x 300. Inset from the edge so the
   outer glow isn't clipped. */
.altar {
  /* The death plaque's palette, so the two read as one set. */
  --obsidian: 11 7 16;
  --deep: 42 15 61;
  --violet: 155 92 255;
  --bone: 217 207 232;
  --ember: 196 60 106;

  position: fixed;
  top: 24px;
  left: 24px;
  width: 560px;
  box-sizing: border-box;
  padding: 16px 30px 14px;
  text-align: center;
  color: rgb(var(--bone));
  border: 1px solid rgb(var(--violet) / 0.4);
  border-radius: 3px;
  background:
    radial-gradient(ellipse at 50% 38%, rgb(var(--deep) / 0.94), rgb(var(--obsidian) / 0.92) 70%);
  box-shadow:
    inset 0 0 34px rgb(0 0 0 / 0.85),
    0 0 22px rgb(var(--violet) / 0.18);
}

/* The inner rule of an old plate, as on the death plaque. */
.altar::before {
  content: '';
  position: absolute;
  inset: 6px;
  border: 1px solid rgb(var(--violet) / 0.12);
  border-radius: 2px;
  pointer-events: none;
}

.corner {
  position: absolute;
  font-size: 11px;
  line-height: 1;
  color: rgb(var(--violet) / 0.7);
  text-shadow: 0 0 6px rgb(var(--violet) / 0.8);
}
.tl { top: 1px; left: 2px; }
.tr { top: 1px; right: 2px; }
.bl { bottom: 1px; left: 2px; }
.br { bottom: 1px; right: 2px; }

/* --- heading ---------------------------------------------------------- */
.heading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 14px;
}

.label {
  font-family: 'Cinzel Decorative', serif;
  font-weight: 700;
  font-size: 13px;
  letter-spacing: 0.42em;
  /* letter-spacing also pads after the last letter; this re-centres it. */
  margin-right: -0.42em;
  text-transform: uppercase;
  color: rgb(var(--bone) / 0.78);
}

.rune-rule {
  font-family: 'Noto Sans Runic', serif;
  font-size: 12px;
  color: rgb(var(--violet) / 0.55);
}

.title {
  margin-top: 2px;
  font-family: 'IM Fell English', serif;
  font-style: italic;
  font-size: 20px;
  color: rgb(var(--bone) / 0.85);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* --- the clock -------------------------------------------------------- */
.clock {
  margin: 4px 0 8px;
  font-family: 'Cinzel Decorative', serif;
  font-weight: 700;
  font-size: 62px;
  line-height: 1.05;
  color: rgb(var(--bone));
  animation: candle 5s ease-in-out infinite;
}

.digit {
  display: inline-block;
  width: 0.74em;
}

.colon {
  display: inline-block;
  width: 0.3em;
  color: rgb(var(--violet) / 0.8);
  /* Sits a touch high in Cinzel; nudge it onto the digits' centre line. */
  transform: translateY(-0.06em);
}

.waning .clock {
  animation: gutter 1.6s ease-in-out infinite;
}

.paused .clock {
  animation: none;
  opacity: 0.55;
  text-shadow: none;
}

.complete {
  margin: 14px 0 16px;
  font-family: 'UnifrakturCook', serif;
  font-weight: 700;
  font-size: 44px;
  line-height: 1.1;
  color: rgb(var(--bone));
  text-shadow: 0 0 8px rgb(var(--ember) / 0.9), 0 0 22px rgb(var(--violet) / 0.5);
}

/* --- the vessel ------------------------------------------------------- */
.vessel {
  position: relative;
  height: 16px;
  border: 1px solid rgb(var(--violet) / 0.35);
  border-radius: 8px;
  background: rgb(var(--obsidian) / 0.9);
  box-shadow: inset 0 0 8px rgb(0 0 0 / 0.9);
  overflow: hidden;
}

/* Runes cut into the empty vessel, showing through as it drains. */
.carving {
  position: absolute;
  inset: 0;
  font-family: 'Noto Sans Runic', serif;
  font-size: 11px;
  line-height: 16px;
  letter-spacing: 0.35em;
  white-space: nowrap;
  color: rgb(var(--violet) / 0.18);
}

.fill-clip {
  position: absolute;
  inset: 2px;
  border-radius: 6px;
  overflow: hidden;
}

.fill {
  height: 100%;
  border-radius: 6px;
  /* Scaled, not resized: transform animates without relayout. */
  transform-origin: left;
  background:
    linear-gradient(180deg, rgb(255 255 255 / 0.22), transparent 55%),
    linear-gradient(90deg, rgb(var(--deep)), rgb(var(--violet)) 70%, rgb(var(--ember)));
  box-shadow: 0 0 10px rgb(var(--violet) / 0.7);
}

/* `both` holds the start frame through any delay and the empty vessel at
   the end, rather than snapping back to full. */
.fill.draining {
  animation: drain linear both;
}

.waning .fill {
  background:
    linear-gradient(180deg, rgb(255 255 255 / 0.2), transparent 55%),
    linear-gradient(90deg, rgb(var(--ember) / 0.7), rgb(var(--ember)));
}

/* --- footer ----------------------------------------------------------- */
.footer {
  display: flex;
  justify-content: space-between;
  margin-top: 8px;
  font-family: 'IM Fell English', serif;
  font-style: italic;
  font-size: 15px;
  color: rgb(var(--bone) / 0.65);
}

.omen {
  color: rgb(var(--violet));
  text-shadow: 0 0 6px rgb(var(--violet) / 0.6);
}

/* --- the offering (a sub landed) -------------------------------------- */
.flaring {
  animation: altar-flash 3.2s ease-out;
}

.offering {
  position: absolute;
  left: 0;
  right: 0;
  top: 100%;
  margin-top: 10px;
  pointer-events: none;
  animation: offering 3.2s ease-out both;
}

.offering-time {
  font-family: 'Cinzel Decorative', serif;
  font-weight: 700;
  font-size: 34px;
  color: rgb(var(--bone));
  text-shadow: 0 0 8px rgb(var(--ember)), 0 0 20px rgb(var(--violet) / 0.8);
}

.offering-who {
  font-family: 'IM Fell English', serif;
  font-style: italic;
  font-size: 18px;
  color: rgb(var(--bone) / 0.9);
  text-shadow: 0 0 6px rgb(0 0 0), 0 0 10px rgb(var(--violet) / 0.6);
}

/* --- keyframes -------------------------------------------------------- */
@keyframes drain {
  from {
    transform: scaleX(var(--from, 1));
  }
  to {
    transform: scaleX(0);
  }
}

@keyframes candle {
  0%,
  100% {
    text-shadow: 0 0 8px rgb(var(--violet) / 0.85), 0 0 22px rgb(var(--violet) / 0.35);
  }
  40% {
    text-shadow: 0 0 5px rgb(var(--violet) / 0.65), 0 0 16px rgb(var(--violet) / 0.25);
  }
  70% {
    text-shadow: 0 0 10px rgb(var(--violet) / 0.95), 0 0 26px rgb(var(--violet) / 0.45);
  }
}

@keyframes gutter {
  0%,
  100% {
    color: rgb(var(--bone));
    text-shadow: 0 0 8px rgb(var(--ember) / 0.9), 0 0 22px rgb(var(--ember) / 0.4);
  }
  50% {
    color: rgb(var(--ember));
    text-shadow: 0 0 3px rgb(var(--ember) / 0.5), 0 0 10px rgb(var(--ember) / 0.2);
  }
}

@keyframes altar-flash {
  0% {
    border-color: rgb(var(--ember) / 0.95);
    box-shadow:
      inset 0 0 34px rgb(0 0 0 / 0.85),
      0 0 46px rgb(var(--ember) / 0.75);
  }
  100% {
    border-color: rgb(var(--violet) / 0.4);
    box-shadow:
      inset 0 0 34px rgb(0 0 0 / 0.85),
      0 0 22px rgb(var(--violet) / 0.18);
  }
}

@keyframes offering {
  0% {
    opacity: 0;
    transform: translateY(18px) scale(0.85);
    filter: blur(4px);
  }
  12% {
    opacity: 1;
    transform: translateY(0) scale(1.05);
    filter: blur(0);
  }
  20% {
    transform: translateY(0) scale(1);
  }
  75% {
    opacity: 1;
    transform: translateY(-4px);
    filter: blur(0);
  }
  100% {
    opacity: 0;
    transform: translateY(-26px);
    filter: blur(3px);
  }
}

.rise-enter-active,
.rise-leave-active {
  transition:
    opacity 600ms ease,
    filter 600ms ease;
}

.rise-enter-from,
.rise-leave-to {
  opacity: 0;
  filter: blur(6px);
}
</style>

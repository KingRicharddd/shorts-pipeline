// The editor's sums, shared by the timeline and the preview so both move the way the render will.
// All times are seconds in the finished video. Ported from ClipBait's editMath, minus cuts and speed (not in this editor).
import type { CaptionWord, EditMusic, EditPlan, EditSound, EditZoom, SfxItem, Shot, EditCaption, EditTransition } from '../api'

/** The finished frame: a 1080x1620 game picture above a 300 px blurred band (engine/assemble.py). */
export const VW = 1080
export const VH = 1920
export const BAND = 300
export const PIC_H = VH - BAND
export const FPS = 60
export const MAX_SOUNDS = 20
export const MAX_ZOOMS = 30
/** engine/edit.py MAX_TRANSITIONS, TRANSITION_MIN, TRANSITION_MAX */
export const MAX_TRANSITIONS = 80
export const TRANSITION_MIN = 0.1
export const TRANSITION_MAX = 0.6
export const ZOOM_MIN_LEN = 0.2
export const ZOOM_MIN = 1.05
export const ZOOM_MAX = 2

export const clamp = (v: number, a: number, b: number): number => Math.max(a, Math.min(b, v))
/** The nearest frame, kept to four decimals so saved times stay short (33.8167, not 33.81666666666667). */
export const frameRound = (t: number): number => Math.round((Math.round(t * FPS) / FPS) * 1e4) / 1e4
export const newId = (pre: string): string => `${pre}${Date.now().toString(36)}${Math.floor(Math.random() * 1e4).toString(36)}`

/** "1:04.25" */
export function fmtTc(t: number): string {
  const s = Math.max(0, t)
  const m = Math.floor(s / 60)
  return `${m}:${(s - m * 60).toFixed(2).padStart(5, '0')}`
}

export const emptyMusic = (): EditMusic => ({ track: null, gain_db: 0, start: 0, fade_in: 0.5, fade_out: 1.5 })
export const emptyPlan = (): EditPlan => ({ sounds: [], zooms: [], transitions: [], music: emptyMusic(), whoosh_on_cuts: false, captions: [] })

/** The plan as the engine sent it, with anything missing filled in, so one odd field cannot break the screen. */
export function cleanPlan(p: Partial<EditPlan> | undefined): EditPlan {
  return {
    sounds: Array.isArray(p?.sounds) ? p.sounds : [],
    zooms: Array.isArray(p?.zooms) ? p.zooms : [],
    transitions: Array.isArray(p?.transitions) ? p.transitions : [],
    music: { ...emptyMusic(), ...(p?.music ?? {}) },
    whoosh_on_cuts: !!p?.whoosh_on_cuts,
    captions: Array.isArray(p?.captions) ? p.captions : []
  }
}

// ---- caption words put right by hand (engine/edit.py captioned)

/** Letters a caption word typed by hand may have (CAPTION_TEXT_MAX). */
export const CAPTION_TEXT_MAX = 30
export const MAX_CAPTION_FIXES = 300
/** The fix that applies to a word, if any: same clip, same place, and the word still reads as it did when fixed. */
export function fixOf(w: CaptionWord, fixes: EditCaption[]): EditCaption | undefined {
  if (w.c === undefined || w.w === undefined || fixes.length === 0) return undefined
  const f = fixes.find((x) => x.c === w.c && x.w === w.w)
  return f && f.was === w.text ? f : undefined
}
/** The caption words as they are drawn: fixes laid over them, hidden words left out. */
export function shownWords(words: CaptionWord[], fixes: EditCaption[]): CaptionWord[] {
  if (fixes.length === 0) return words
  const out: CaptionWord[] = []
  for (const w of words) {
    const f = fixOf(w, fixes)
    if (!f) out.push(w)
    else if (!f.hide) out.push({ ...w, text: f.text ?? w.text, stress: f.stress ?? w.stress })
  }
  return out
}

// ---- shots cut by hand, transitions, the safe zones

/** The shortest a shot may be made by hand, in seconds (scheduler.MIN_SHOT). */
export const MIN_SHOT = 0.3
/** How far a push has moved (0 to 1) when `p` of its time has passed: slow, fastest on the shot change, slow (assemble.ease). */
export function pushEase(p: number): number {
  const x = clamp(p, 0, 1)
  return x < 0.5 ? 4 * x * x * x : 1 - Math.pow(2 - 2 * x, 3) / 2
}
/** The transition the playhead is inside, with how far through it is (0 to 1). A transition takes at most half of
 *  the shot on each side, as in the render (assemble.transition_spans). */
export function transitionAt(trans: EditTransition[], spans: { start: number; end: number }[], t: number): { tr: EditTransition; p: number; cut: number } | null {
  for (const tr of trans) {
    const b = spans[tr.cut]
    const a = spans[tr.cut - 1]
    if (!a || !b) continue
    const half = Math.min(tr.seconds / 2, (a.end - a.start) / 2, (b.end - b.start) / 2)
    if (half < 1 / FPS) continue
    if (t >= b.start - half && t < b.start + half) return { tr, p: (t - (b.start - half)) / (2 * half), cut: b.start }
  }
  return null
}
/** Where YouTube lays its own things over a Short, in frame pixels. Rough: the app's layout shifts a little between
 *  phones. Top: the search and menu row. Right: like, comment, share. Bottom: the channel, title and sound. */
export const SAFE_TOP = 200
export const SAFE_RIGHT = 192
export const SAFE_BOTTOM = 1410

// ---- zooms

const smooth = (u: number): number => {
  const x = clamp(u, 0, 1)
  return x * x * (3 - 2 * x)
}

/** The engine's two zoom timings (engine/edit.py PUNCH_IN and EASE). */
export const PUNCH_IN = 0.05
export const EASE = 0.25
const frameOf = (t: number): number => Math.round(t * FPS)

/** Whether a zoom is on at time t. Like the render (assemble.zoom_exprs), a zoom starts and ends on a frame and a
 *  frame is in or out by its number, so a zoom that ends on a shot change never shows on the next shot. */
export const zoomOn = (z: EditZoom, t: number): boolean => frameOf(t) >= frameOf(z.t0) && frameOf(t) < frameOf(z.t1)

/** How far in the picture is at time t (engine/edit.py zoom_at). Punch: a straight line to the full amount in 0.05 s,
 *  held, then cut back. Hold: eased in over the first quarter second, held, eased out over the last (half its length
 *  each way when shorter than half a second). Push: a straight line to the full amount at its end, then cut back. */
export function zoomAt(z: EditZoom, t: number): number {
  if (!zoomOn(z, t)) return 1
  const t0 = frameOf(z.t0) / FPS
  const t1 = frameOf(z.t1) / FPS
  const more = z.amount - 1
  const d = t1 - t0
  if (z.move === 'punch') return 1 + more * clamp((t - t0) / Math.min(PUNCH_IN, d), 0, 1)
  if (z.move === 'push') return 1 + more * clamp((t - t0) / d, 0, 1)
  const ramp = Math.min(EASE, d / 2)
  if (t < t0 + ramp) return 1 + more * smooth((t - t0) / ramp)
  if (t > t1 - ramp) return 1 + more * smooth((t1 - t) / ramp)
  return z.amount
}

export const activeZoom = (p: EditPlan, t: number): EditZoom | null => p.zooms.find((z) => zoomOn(z, t)) ?? null

/** The part of the game picture a zoom shows at `k` times, as fractions of the picture: the window is centred on the
 *  aim point and pushed back inside the picture where the aim is near an edge. THE one place the aim is interpreted. */
export function zoomWindow(x: number, y: number, k: number): { left: number; top: number; size: number } {
  const size = 1 / Math.max(k, 1)
  return { left: clamp(x - size / 2, 0, 1 - size), top: clamp(y - size / 2, 0, 1 - size), size }
}

/** Where a new zoom starting at t0 may end (1.5 s, or up to the next zoom or the end). null = no room. */
export function zoomRoom(p: EditPlan, t0: number, dur: number): number | null {
  if (activeZoom(p, t0)) return null
  const t1 = Math.min(t0 + 1.5, dur, ...p.zooms.filter((z) => z.t0 > t0).map((z) => z.t0))
  return t1 - t0 >= ZOOM_MIN_LEN ? t1 : null
}

// ---- sounds

/** The engine's limits on `max_s`, the stretch of a sound that is kept (engine/edit.py MAX_S_MIN, MAX_S_MAX). */
export const MAX_S_MIN = 0.05
export const MAX_S_MAX = 60

/** Where a sound's file starts on the timeline and where it stops: its cue point sits on `t`. A sound the engine
 *  has not measured yet has no known cue point or length: it is drawn from `t` at a stand-in length until it has. */
export function soundSpan(s: EditSound, m: SfxItem | undefined): [number, number] {
  const known = !!m && m.measured !== false
  const cue = known ? (s.align === 'peak' ? m.peak : m.onset) : 0
  const len = Math.min(known ? m.seconds : 0.5, s.max_s ?? Infinity)
  return [s.t - cue, s.t - cue + len]
}

/** `max_s` for a tail cut to `len` seconds of a sound `full` seconds long: null (the whole sound) at its full length,
 *  and always inside the engine's limits. */
export function tailCut(len: number, full: number): number | null {
  const most = Math.min(full, MAX_S_MAX)
  return len >= most - 0.005 ? null : Math.round(clamp(len, MAX_S_MIN, most) * 100) / 100
}

/** Which of the two rows each sound sits on, so overlapping sounds stay readable. */
export function soundRows(sounds: EditSound[], lib: Map<string, SfxItem>): Map<string, number> {
  const rows = new Map<string, number>()
  const rowEnd = [-1e9, -1e9]
  for (const s of [...sounds].sort((a, b) => a.t - b.t)) {
    const [a, b] = soundSpan(s, lib.get(s.sound))
    const r = a >= rowEnd[0] ? 0 : a >= rowEnd[1] ? 1 : 0
    rowEnd[r] = b
    rows.set(s.id, r)
  }
  return rows
}

// ---- transitions

/** The shot change nearest to t (1 = into the second shot), or null when the Short is a single shot. */
export function nearestCut(spans: { start: number; end: number }[], t: number): number | null {
  let best: number | null = null
  for (let i = 1; i < spans.length; i++) if (best === null || Math.abs(spans[i].start - t) < Math.abs(spans[best].start - t)) best = i
  return best
}

/** Where the render puts a transition's sound: its loudest point this long after the shot change, and at most this
 *  much of it (engine/assemble.py CUT_WHOOSH_AFTER, TRANSITION_SOUND_MAX). */
export const TRANSITION_SOUND_AFTER = 0.037
export const TRANSITION_SOUND_MAX = 1.5

/** The transitions' sounds as placed sounds, so the preview plays them where the render will. */
export function transitionSounds(p: EditPlan, spans: { start: number; end: number }[]): EditSound[] {
  return p.transitions.flatMap((tr) =>
    tr.sound && spans[tr.cut] ? [{ id: `tr:${tr.id}`, sound: tr.sound, t: spans[tr.cut].start + TRANSITION_SOUND_AFTER, align: 'peak' as const, gain_db: tr.gain_db, max_s: TRANSITION_SOUND_MAX }] : []
  )
}

// ---- snapping

export interface SnapPoint {
  t: number
  label: string
}

/** When each shot starts and ends in the video as rendered: the engine's real cut times (`cuts`, each on a frame),
 *  not the planned ones, which sit up to half a frame off. Falls back to the plan when the two do not line up. */
export function shotSpans(shots: Shot[], cuts: number[], dur: number): { start: number; end: number }[] {
  const real = cuts.length === shots.length
  // A shot change moved by hand since the render is where the plan has it, not where the video cut.
  const at = (i: number): number => (real && Math.abs(cuts[i] - shots[i].start) < 0.02 ? cuts[i] : shots[i].start)
  return shots.map((_s, i) => ({ start: at(i), end: i + 1 < shots.length ? at(i + 1) : Math.max(dur, at(i)) }))
}

/** Everything a dragged edge may snap to: word starts and ends, shot changes, and the other edit points. */
export function snapTargets(words: CaptionWord[], spans: { start: number; end: number }[], extra: number[]): SnapPoint[] {
  const out: SnapPoint[] = []
  for (const w of words) {
    out.push({ t: w.start, label: w.text })
    out.push({ t: w.end, label: `${w.text} ends` })
  }
  spans.forEach((s, i) => out.push({ t: s.start, label: `shot ${i + 1}` }))
  if (spans.length) out.push({ t: spans[spans.length - 1].end, label: 'the end' })
  for (const t of extra) out.push({ t, label: '' })
  return out
}

/** The nearest target within `px` pixels, or the time itself. */
export function snap(t: number, targets: SnapPoint[], pps: number, px = 8): { t: number; label: string | null } {
  let best: SnapPoint | null = null
  for (const c of targets) if (Math.abs(c.t - t) * pps <= px && (!best || Math.abs(c.t - t) < Math.abs(best.t - t))) best = c
  return best ? { t: best.t, label: best.label } : { t, label: null }
}

/** Every edit point, in order: what the up and down arrows step through. */
export function editPoints(p: EditPlan, spans: { start: number; end: number }[]): number[] {
  const pts = [...p.zooms.flatMap((z) => [z.t0, z.t1]), ...p.sounds.map((s) => s.t), ...spans.map((s) => s.start)]
  return [...new Set(pts.map((t) => Math.round(t * 1000) / 1000))].sort((a, b) => a - b)
}

// ---- captions: the render's own numbers and rule (engine/assemble.py), so the preview's word is the video's word.
// The render draws them with libass from an ASS file; what follows is that file's style and tags, worked out by hand.
// engine/tests/test_editor.py checks these constants against assemble.py, so the two cannot drift apart unnoticed.

/** ASS font size (CAPTION_FONT). libass sizes a face by its Windows ascent + descent (1109 + 270 of 1000 units for
 *  Montserrat Black), so the CSS font size is this times CAPTION_EM. */
export const CAPTION_FONT = 128
export const CAPTION_EM = 1000 / (1109 + 270)
/** libass centres the line's box (Windows ascent above the baseline, descent below) on the caption's point; CSS
 *  centres the face's own ascent and descent (968 and 251). The baseline therefore sits this much lower, in ems. */
export const CAPTION_DROP = ((1109 - 270) / 2 - (968 - 251) / 2) / 1000
/** Letters that fit across the frame at full size (CAPTION_CHARS); a longer word is drawn smaller, never under 40. */
export const CAPTION_CHARS = 11
export const CAPTION_FONT_MIN = 40
/** Centre of the caption: this far below the middle of the game picture, the frame above the band (CAPTION_BELOW, CAPTION_Y). */
export const CAPTION_BELOW = 400
export const CAPTION_Y = Math.floor(PIC_H / 2) + CAPTION_BELOW
/** A stress word is warm yellow AND this much larger, in percent (STRESS_SCALE): the size is the cue that does not rest on colour. */
export const STRESS_SCALE = 112
/** The pop-in (POP_FROM, POP_OVER, POP_UP_MS, POP_MS, POP_FADE_MS): from 70% of its size up to 108% in 80 ms, settled
 *  at 100% by 120 ms, fading in from clear over the first 50 ms. */
export const POP_FROM = 70
export const POP_OVER = 108
export const POP_UP_MS = 80
export const POP_MS = 120
export const POP_FADE_MS = 50
/** The outline and shadow of the Cap style, in frame pixels. libass does not scale them with the pop; CSS would. */
export const CAPTION_OUTLINE = 8
export const CAPTION_SHADOW = 2

/** A time as the subtitle file holds it: whole hundredths of a second, in milliseconds. The engine rounds with
 *  Python's round(), which takes an exact half to the even neighbour (52.785 s is 52.78, where Math.round says
 *  52.79); word times have three decimals, so one word in ten or so sits on such a half. */
export function stampMs(t: number): number {
  const x = t * 100
  const down = Math.floor(x)
  const rest = x - down
  const cs = rest > 0.5 ? down + 1 : rest < 0.5 ? down : down % 2 === 0 ? down : down + 1
  return Math.max(0, cs) * 10
}
/** A frame's time as the subtitle filter reads it: whole milliseconds. */
const frameMs = (t: number): number => Math.floor(t * 1000 + 1e-6)

/** Which word is on screen at t (its place in the list), or -1. The engine has already decided when each word
 *  leaves the screen (`end`: the next word's start, or a quarter second after it was said when a silence of more
 *  than 0.6 s follows), so a word simply shows from its `start` to its `end`, as the render's subtitle file has it. */
export function captionAt(words: CaptionWord[], t: number): number {
  const now = frameMs(t)
  // Words are in time order: find the last one that has started.
  let lo = 0
  let hi = words.length - 1
  let at = -1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (stampMs(words[mid].start) <= now) {
      at = mid
      lo = mid + 1
    } else hi = mid - 1
  }
  return at >= 0 && now < stampMs(words[at].end) ? at : -1
}

/** Font size of a word in ASS units, before the pop: full size up to 11 letters, then shrunk to fit (ass_file). */
export const captionFont = (text: string): number => (text.length <= CAPTION_CHARS ? CAPTION_FONT : Math.max(CAPTION_FONT_MIN, Math.floor((CAPTION_FONT * CAPTION_CHARS) / text.length)))

/** The pose of a word at t, exactly as pop_tags writes it for libass: `scale` is the size as a share of the word's
 *  own font size (a stress word settles at 1.12) and `opacity` the fade. A word on screen for less than 120 ms pops
 *  faster, by the same rule as the engine. Worked out from the video's time, so a paused or scrubbed frame shows the
 *  right pose. libass moves in a straight line between the tags' values, and the engine writes whole percents. */
export function captionPop(w: CaptionWord, t: number): { scale: number; opacity: number } {
  const age = frameMs(t) - stampMs(w.start)
  const shown = Math.max(1, Math.round((w.end - w.start) * 1000))
  const up = Math.min(POP_UP_MS, Math.floor((shown * 2) / 3))
  const settle = Math.min(POP_MS, shown)
  const fade = Math.min(POP_FADE_MS, Math.floor(shown / 2))
  const base = w.stress ? STRESS_SCALE : 100
  const pct = (p: number): number => Math.floor((base * p) / 100)
  /** How far a \t(from, to) has got: 0 before it, 1 after it, a straight line between. */
  const k = (from: number, to: number): number => (to <= from ? (age >= to ? 1 : 0) : clamp((age - from) / (to - from), 0, 1))
  let scale = pct(POP_FROM) + (pct(POP_OVER) - pct(POP_FROM)) * k(0, up)
  scale += (pct(100) - scale) * k(up, settle)
  return { scale: scale / 100, opacity: fade > 0 ? clamp(age / fade, 0, 1) : 1 }
}

// ---- music

/** How loud the music is at t in the preview, 0 to 1 of its own level: the fades at each end of the video. */
export function musicFade(m: EditMusic, t: number, dur: number): number {
  let g = 1
  if (m.fade_in > 0.01 && t < m.fade_in) g = t / m.fade_in
  if (m.fade_out > 0.01 && dur - t < m.fade_out) g = Math.min(g, (dur - t) / m.fade_out)
  return clamp(g, 0, 1)
}

export const dbToGain = (db: number): number => Math.pow(10, db / 20)

/** Shots next to each other that are about the same thing, as one labelled run for the timeline's subject strip. */
export function subjectRuns(shots: Shot[], spans: { start: number; end: number }[]): { start: number; end: number; subject: string; fallback: string | null; count: number }[] {
  const runs: { start: number; end: number; subject: string; fallback: string | null; count: number }[] = []
  shots.forEach((s, i) => {
    const subject = s.subject ?? ''
    const fallback = s.fallback ?? null
    const last = runs[runs.length - 1]
    if (last && last.subject === subject && last.fallback === fallback) {
      last.end = spans[i].end
      last.count++
    } else runs.push({ start: spans[i].start, end: spans[i].end, subject, fallback, count: 1 })
  })
  return runs
}

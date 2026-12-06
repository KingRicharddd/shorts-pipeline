// What the preview plays: the plate video (which carries the voice), the placed sounds through Web Audio at their
// cue points, and the music quietly underneath. Timing is exact; levels are close; the render is the truth.
import { useEffect, useMemo, useRef, type RefObject } from 'react'
import { musicUrl, sfxUrl, type EditPlan, type EditSound, type SfxItem } from '../api'
import { stopAudition } from './audition'
import { clamp, dbToGain, musicFade, soundSpan } from './editMath'
import type { Clock } from './history'

/** A paused video shown at a time that is exactly the edge between two of its frames may show the one before. The
 *  plate has 30 frames a second and the playhead moves in sixtieths, so every second step is such an edge: the
 *  video is put this far inside the frame instead (seen 2026-12-01: the picture was a frame old on half the steps). */
export const INSIDE = 0.002

/** Preview levels against the voice. The render sets the real ones (and ducks the music under the voice properly). */
const SOUND_LEVEL = 0.5
const MUSIC_BED = 0.14

export interface Player {
  video: RefObject<HTMLVideoElement | null>
  /** Play from the playhead (or `from`), optionally stopping at `until`. */
  play: (from?: number, until?: number) => void
  pause: () => void
  toggle: () => void
  seek: (t: number) => void
}

export function usePlayer(o: { clock: Clock; dur: number; plan: EditPlan; lib: Map<string, SfxItem>; onProblem: (msg: string) => void }): Player {
  const video = useRef<HTMLVideoElement | null>(null)
  const live = useRef(o)
  live.current = o
  const actx = useRef<AudioContext | null>(null)
  const bufs = useRef(new Map<string, AudioBuffer | null>())
  const voices = useRef<AudioBufferSourceNode[]>([])
  const music = useRef<{ id: string; el: HTMLAudioElement } | null>(null)
  const last = useRef(0)
  const until = useRef<number | null>(null)
  /** False once the editor has closed: a sound still being fetched then must not open an audio device that nothing would ever close. */
  const alive = useRef(true)

  // Fetch and decode each placed sound once, so it starts on its frame when the playhead reaches it.
  useEffect(() => {
    for (const s of o.plan.sounds) {
      if (bufs.current.has(s.sound)) continue
      bufs.current.set(s.sound, null)
      fetch(sfxUrl(s.sound))
        .then((r) => (r.ok ? r.arrayBuffer() : Promise.reject(new Error(String(r.status)))))
        .then((ab) => {
          if (!alive.current) throw new Error('the editor has closed')
          return (actx.current ??= new AudioContext()).decodeAudioData(ab)
        })
        .then((b) => {
          if (alive.current) bufs.current.set(s.sound, b)
        })
        .catch(() => bufs.current.delete(s.sound))
    }
  }, [o.plan.sounds])

  const api = useMemo(() => {
    const stopVoices = (): void => {
      for (const v of voices.current) {
        try {
          v.stop()
        } catch {
          /* already ended */
        }
      }
      voices.current = []
    }
    const startSound = (s: EditSound, offset: number): void => {
      const ctx = actx.current
      const b = bufs.current.get(s.sound)
      if (!ctx || !b) return
      const len = Math.min(b.duration, s.max_s ?? b.duration) // the whole sound unless its tail is cut, as in the render
      const from = Math.max(0, offset)
      if (from >= len) return
      const g = ctx.createGain()
      g.gain.value = SOUND_LEVEL * dbToGain(s.gain_db)
      const src = ctx.createBufferSource()
      src.buffer = b
      src.connect(g).connect(ctx.destination)
      src.start(0, from, len - from)
      voices.current.push(src)
    }
    const syncMusic = (now: number, force = false): void => {
      const { plan, dur, clock } = live.current
      const m = plan.music
      if (!m.track || !clock.playing) {
        music.current?.el.pause()
        return
      }
      if (music.current?.id !== m.track) {
        music.current?.el.pause()
        const el = new Audio(musicUrl(m.track))
        el.loop = true
        music.current = { id: m.track, el }
        force = true
      }
      const el = music.current.el
      el.volume = clamp(MUSIC_BED * dbToGain(m.gain_db) * musicFade(m, now, dur), 0, 1)
      const want = m.start + now
      const pos = Number.isFinite(el.duration) && el.duration > 0 ? want % el.duration : want
      if (force || Math.abs(el.currentTime - pos) > 0.3) el.currentTime = pos
      if (el.paused) void el.play().catch(() => undefined)
    }
    const pause = (): void => {
      video.current?.pause()
      music.current?.el.pause()
      stopVoices()
      until.current = null
      live.current.clock.set(live.current.clock.t, false)
    }
    const seek = (t: number): void => {
      const { clock, dur } = live.current
      const x = clamp(t, 0, dur)
      stopVoices()
      if (video.current) video.current.currentTime = Math.min(dur, x + INSIDE)
      last.current = x
      clock.set(x)
      if (clock.playing) syncMusic(x, true)
    }
    const play = (from?: number, stopAt?: number): void => {
      const { clock, dur, plan, lib, onProblem } = live.current
      const v = video.current
      if (!v) return
      if (v.readyState < 2) return onProblem('The preview is still loading. Play works as soon as the picture shows.')
      stopAudition() // a sound or track being heard by itself gives way to the Short
      const ctx = (actx.current ??= new AudioContext())
      void ctx.resume().catch(() => undefined)
      let s = from ?? clock.t
      if (s >= dur - 0.05) s = 0
      if (Math.abs(v.currentTime - s) > 0.01) v.currentTime = s
      last.current = s
      until.current = stopAt ?? null
      stopVoices()
      // Sounds already under way at this moment carry on from the right place.
      for (const snd of plan.sounds) {
        const [a, b] = soundSpan(snd, lib.get(snd.sound))
        if (a <= s && s < b) startSound(snd, s - a)
      }
      v.play().then(
        () => {
          clock.set(s, true)
          syncMusic(s, true)
        },
        (e: Error) => onProblem(`The preview could not play. ${e.message}`)
      )
    }
    const toggle = (): void => (live.current.clock.playing ? pause() : play())
    const tick = (): void => {
      const { clock, dur, plan, lib } = live.current
      const v = video.current
      if (!v || !clock.playing) return
      const now = v.currentTime
      for (const s of plan.sounds) {
        const [a] = soundSpan(s, lib.get(s.sound))
        if (a > last.current && a <= now) startSound(s, now - a)
      }
      last.current = now
      if (now >= dur - 0.02 || v.ended || (until.current !== null && now >= until.current)) {
        clock.set(Math.min(now, dur))
        return pause()
      }
      clock.set(now)
      syncMusic(now)
    }
    return { pause, seek, play, toggle, tick, stopVoices }
  }, [])

  useEffect(() => {
    alive.current = true
    let raf = requestAnimationFrame(function loop() {
      raf = requestAnimationFrame(loop)
      api.tick()
    })
    return () => {
      alive.current = false
      cancelAnimationFrame(raf)
      api.stopVoices()
      music.current?.el.pause()
      music.current = null
      void actx.current?.close().catch(() => undefined)
      actx.current = null
    }
  }, [api])

  return useMemo(() => ({ video, play: api.play, pause: api.pause, toggle: api.toggle, seek: api.seek }), [api])
}

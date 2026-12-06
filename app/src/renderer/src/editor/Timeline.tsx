import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type PointerEvent, type ReactElement } from 'react'
import { frameUrl, type CaptionWord, type EditCaption, type EditPlan, type EditTransition, type SfxItem, type Shot } from '../api'
import { clamp, fixOf, fmtTc, frameRound, MIN_SHOT, nearestCut, snap, snapTargets, soundRows, soundSpan, subjectRuns, tailCut, ZOOM_MIN_LEN, type SnapPoint } from './editMath'
import { useClock, type Clock } from './history'
import { Thumb } from './Thumb'
import { KINDS, TRANS_DRAG, type Combo } from './Transitions'

export type Sel = { kind: 'zoom'; id: string } | { kind: 'sound'; id: string } | { kind: 'transition'; id: string } | { kind: 'shot'; i: number } | { kind: 'word'; c: number; w: number } | null

const LEVELS = [1, 2, 4, 8, 16]
const levelName = (z: number): string => (z === 1 ? 'Fit' : `${z}x`)
/** The drag type a sound row carries from the library to the Sounds lane. */
export const SFX_DRAG = 'text/sfx'

/** One block per shot with a picture from its footage, under a strip naming what each run of shots is about. The
 *  blocks sit on the real cut times (`spans`). A shot moved since the render is marked in words: its picture here is
 *  the new footage, the preview still shows the old. */
const ShotsLane = memo(function ShotsLane(p: { jobId: number; shots: Shot[]; spans: { start: number; end: number }[]; moved: number[]; flagged: number[]; pps: number; sel: number | null; onSel: (i: number) => void; trans: EditTransition[]; selT: string | null; onSelT: (id: string) => void; onTrim: (shot: number, e: PointerEvent<HTMLElement>) => void }): ReactElement {
  const runs = useMemo(() => subjectRuns(p.shots, p.spans), [p.shots, p.spans])
  return (
    <div className="ed-lane shots">
      <div className="ed-runs">
        {runs.map((r) => (
          <span key={r.start} className={r.fallback ? 'standin' : ''} style={{ left: r.start * p.pps, width: (r.end - r.start) * p.pps }} title={`${r.subject || 'No subject'}${r.fallback ? ` (stand-in: ${r.fallback} footage)` : ''} · ${r.count} shot${r.count > 1 ? 's' : ''}`}>
            {r.subject || 'No subject'}
            {r.fallback ? ' · stand-in' : ''}
          </span>
        ))}
      </div>
      {p.shots.map((s, i) => {
        const w = (p.spans[i].end - p.spans[i].start) * p.pps
        const changed = p.moved.includes(i)
        // The check of the video found something in this shot: told by a mark and words, never by colour.
        const flag = p.flagged.includes(i)
        return (
          <button
            key={i}
            type="button"
            className={`ed-shot${p.sel === i ? ' on' : ''}${s.fallback ? ' standin' : ''}${changed ? ' moved' : ''}`}
            style={{ left: p.spans[i].start * p.pps, width: w }}
            aria-pressed={p.sel === i}
            aria-label={`Shot ${i + 1}, ${s.subject ?? ''}${s.fallback ? ', stand-in footage' : ''}${changed ? ', changed, re-render to see it' : ''}${flag ? ', the check says it needs a look' : ''}`}
            title={`Shot ${i + 1} · ${s.subject ?? ''}${s.fallback ? ` · stand-in: ${s.fallback} footage` : ''}${changed ? '\n✎ Changed. Re-render to see it in the video.' : ''}${flag ? ' ▲ The check of the video found a problem in this shot.' : ''}\n${s.scene ?? s.what}`}
            onPointerDown={(e) => {
              e.stopPropagation()
              p.onSel(i)
            }}
          >
            {typeof s.src === 'number' && s.at !== undefined && !s.missing && <Thumb src={frameUrl(p.jobId, s.src, s.at, s.focus_x)} lazy />}
            {flag && !changed && <span className="ed-shot-ch ed-shot-flag">{w >= 110 ? '▲ needs a look' : '▲'}</span>}
            {changed && <span className="ed-shot-ch">{w >= 150 ? '✎ changed, re-render to see it' : w >= 62 ? '✎ changed' : '✎'}</span>}
            {/* A block too narrow for its number (a 3-minute Short at Fit) shows the picture only: half a number would mislead. */}
            {(w >= 9 + String(i + 1).length * 6 || p.sel === i) && (
              <span className="ed-shot-n">
                {p.sel === i ? '▼ ' : ''}
                {i + 1}
                {s.fallback ? (w >= 64 ? ' stand-in' : ' ≈') : ''}
              </span>
            )}
          </button>
        )
      })}
      {/* Every shot change can be dragged along the timeline (not into or out of a played clip, which keeps its length). */}
      {p.shots.map((s, i) =>
        i > 0 && s.clip !== true && p.shots[i - 1].clip !== true ? (
          <i key={`cut${i}`} className="ed-cuth" style={{ left: p.spans[i].start * p.pps }} title={`Drag to move the change into shot ${i + 1}. It is kept at once; the video shows it after Save & re-render.`} onPointerDown={(e) => p.onTrim(i, e)} />
        ) : null
      )}
      {/* A transition sits on its shot change: a white tag with the move's own mark (an arrow for a push), so it is told by shape. */}
      {p.trans.map((tr) => {
        const at = p.spans[tr.cut]
        if (!at) return null
        const on = p.selT === tr.id
        const k = KINDS[tr.kind]
        return (
          <button
            key={tr.id}
            type="button"
            className={`ed-trans${on ? ' on' : ''}`}
            style={{ left: at.start * p.pps }}
            aria-pressed={on}
            aria-label={`${k.name} transition into shot ${tr.cut + 1}`}
            title={`${k.name}, ${tr.seconds.toFixed(2)} s, into shot ${tr.cut + 1}. Click to change it. Del removes it.`}
            onPointerDown={(e) => {
              e.stopPropagation()
              p.onSelT(tr.id)
            }}
          >
            {k.mark}
          </button>
        )
      })}
    </div>
  )
})

/** The caption words: click one to jump to it and to put it right (spelling, stress, hide) in the details panel.
 *  The one being spoken is brighter, bold and outlined; one changed by hand carries a pencil, a hidden one is struck out. */
const WordsLane = memo(function WordsLane(p: { clock: Clock; words: CaptionWord[]; fixes: EditCaption[]; selC: number | null; selW: number | null; pps: number; onSeek: (t: number) => void; onSel: (w: CaptionWord) => void }): ReactElement {
  const cur = useClock(p.clock, (c) => {
    // Words are in time order: find the one under the playhead.
    let lo = 0
    let hi = p.words.length - 1
    while (lo <= hi) {
      const mid = (lo + hi) >> 1
      if (p.words[mid].end <= c.t) lo = mid + 1
      else if (p.words[mid].start > c.t) hi = mid - 1
      else return mid
    }
    return -1
  })
  return (
    <div className="ed-lane words">
      {p.words.map((w, i) => {
        const width = Math.max((w.end - w.start) * p.pps - 1, 2)
        // Too narrow for its letters (a whole Short at Fit): a plain tick, so the lane shows the rhythm instead of a smear.
        const fix = fixOf(w, p.fixes)
        const text = fix?.text ?? w.text
        const picked = w.c !== undefined && w.c === p.selC && w.w === p.selW
        const thin = width < text.length * 6 + (fix ? 16 : 5) && i !== cur && !picked
        return (
          <span
            key={i}
            className={`ed-word${i === cur ? ' on' : ''}${thin ? ' thin' : ''}${fix ? ' fixed' : ''}${fix?.hide ? ' hid' : ''}${picked ? ' sel' : ''}`}
            style={{ left: w.start * p.pps, width }}
            title={`${text} · ${fmtTc(w.start)}${fix?.hide ? ' · hidden, not drawn' : fix ? ` · changed by hand (the voice says ${w.text})` : ''}${w.c === undefined ? '\nRender this Short again once to change caption words.' : '\nClick to change this word.'}`}
            onPointerDown={(e) => {
              e.stopPropagation()
              p.onSeek(w.start)
              p.onSel(w)
            }}
          >
            {thin ? '' : `${picked ? '▼ ' : ''}${fix?.hide ? '⦸ ' : fix ? '✎ ' : ''}${text}`}
          </span>
        )
      })}
    </div>
  )
})

/** The playhead: a line with a labelled flag, kept in view while playing. */
function Playhead({ clock, pps, scroller, onGrab }: { clock: Clock; pps: number; scroller: React.RefObject<HTMLDivElement | null>; onGrab: (e: PointerEvent<HTMLElement>) => void }): ReactElement {
  const x = useClock(clock, (c) => Math.round(c.t * pps * 2) / 2)
  const playing = useClock(clock, (c) => c.playing)
  useEffect(() => {
    const el = scroller.current
    if (!el || !playing) return
    if (x < el.scrollLeft || x > el.scrollLeft + el.clientWidth - 24) el.scrollLeft = Math.max(0, x - 40)
  }, [x, playing, scroller])
  return (
    <div className="ed-playhead" style={{ transform: `translateX(${x}px)` }} onPointerDown={onGrab}>
      <i />
    </div>
  )
}

function Readout({ clock, dur }: { clock: Clock; dur: number }): ReactElement {
  const tc = useClock(clock, (c) => fmtTc(c.t))
  return (
    <span className="ed-read">
      Playhead <b className="mono">{tc}</b> of <b className="mono">{fmtTc(dur)}</b>
    </span>
  )
}

export const Timeline = memo(function Timeline(p: {
  jobId: number
  clock: Clock
  plan: EditPlan
  shots: Shot[]
  /** When each shot starts and ends in the video (the real cut times), and which were moved since the render. */
  spans: { start: number; end: number }[]
  moved: number[]
  /** Shots the check of the video found a problem in (counted from 0). */
  flagged: number[]
  words: CaptionWord[]
  dur: number
  sel: Sel
  lib: Map<string, SfxItem>
  musicName: string | null
  onSel: (s: Sel) => void
  onSeek: (t: number) => void
  onLive: (pl: EditPlan) => void
  onDragStart: () => void
  onDragEnd: () => void
  onAddZoom: () => void
  onDelete: () => void
  onDropSound: (id: string, at: number) => void
  /** A combo from the Transitions tab was dropped: `cut` is the shot change nearest to where it landed. */
  onDropTransition: (c: Combo, cut: number) => void
  /** A shot change was dragged to `t`: `shot` is the shot that starts there. */
  onTrimShot: (shot: number, t: number) => void
  /** Make two shots of the one under the playhead. */
  onSplit: () => void
  onMusic: () => void
}): ReactElement {
  const { plan, sel, dur, lib, clock } = p
  const wrap = useRef<HTMLDivElement>(null)
  const [w0, setW0] = useState(900)
  const [zoom, setZoom] = useState(1)
  const [snapOn, setSnapOn] = useState(true)
  const [snapTag, setSnapTag] = useState<SnapPoint | null>(null)
  /** A shot change being dragged: the shot that starts at it, and where it is now. */
  const [trim, setTrim] = useState<{ shot: number; t: number } | null>(null)
  const trimNow = useRef<{ shot: number; t: number } | null>(null)
  const spans = useMemo(() => (trim && p.spans[trim.shot] ? p.spans.map((s, i) => (i === trim.shot - 1 ? { ...s, end: trim.t } : i === trim.shot ? { ...s, start: trim.t } : s)) : p.spans), [p.spans, trim])
  useEffect(() => {
    const el = wrap.current
    if (!el) return
    const ro = new ResizeObserver(() => setW0(Math.max(200, el.clientWidth - 2)))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  const width = w0 * zoom
  const pps = width / Math.max(dur, 0.1)

  // A new zoom level keeps the playhead where it was on screen instead of jumping away from it.
  const anchor = useRef<number | null>(null)
  const zoomTo = (next: number): void => {
    const el = wrap.current
    if (next === zoom) return
    if (el) anchor.current = clock.t * pps - el.scrollLeft
    setZoom(next)
  }
  useLayoutEffect(() => {
    const el = wrap.current
    if (!el || anchor.current === null) return
    const keep = clamp(anchor.current, 40, el.clientWidth - 40)
    el.scrollLeft = Math.max(0, clock.t * pps - keep)
    anchor.current = null
  }, [zoom]) // eslint-disable-line react-hooks/exhaustive-deps
  const zoomRef = useRef(zoomTo)
  zoomRef.current = zoomTo
  const zoomNow = useRef(zoom)
  zoomNow.current = zoom
  // Ctrl+wheel changes the zoom level; a plain wheel moves the timeline sideways. (React's own wheel handler cannot stop the page scrolling.)
  useEffect(() => {
    const el = wrap.current
    if (!el) return
    const onWheel = (e: WheelEvent): void => {
      if (e.ctrlKey) {
        e.preventDefault()
        zoomRef.current(LEVELS[clamp(LEVELS.indexOf(zoomNow.current) + (e.deltaY < 0 ? 1 : -1), 0, LEVELS.length - 1)])
      } else if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && el.scrollWidth > el.clientWidth) {
        e.preventDefault()
        el.scrollLeft += e.deltaY
      }
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  const targets = (excl?: string): SnapPoint[] =>
    snapTargets(p.words, p.spans, [clock.t, ...plan.zooms.filter((z) => z.id !== excl).flatMap((z) => [z.t0, z.t1]), ...plan.sounds.filter((s) => s.id !== excl).map((s) => s.t)])
  /** A dragged time, frame-rounded, pulled onto the nearest snap target within 8 px unless Alt is held or Snap is off. */
  const snapT = (v: number, e: { altKey: boolean }, excl?: string): number => {
    if (!snapOn || e.altKey) {
      setSnapTag(null)
      return frameRound(v)
    }
    const r = snap(v, targets(excl), pps)
    setSnapTag(r.label !== null ? { t: r.t, label: r.label } : null)
    return frameRound(r.t)
  }
  const tAt = (clientX: number): number => {
    const el = wrap.current!
    return clamp((clientX - el.getBoundingClientRect().left + el.scrollLeft) / pps, 0, dur)
  }
  const drag = useRef<{ kind: string; id?: string; x0: number; base: EditPlan } | null>(null)
  const begin = (kind: string, e: PointerEvent<HTMLElement>, id?: string): void => {
    e.preventDefault()
    e.stopPropagation()
    wrap.current?.setPointerCapture(e.pointerId)
    drag.current = { kind, id, x0: e.clientX, base: plan }
    if (kind === 'seek') p.onSeek(tAt(e.clientX))
    else if (kind !== 'trim') p.onDragStart()
  }
  const move = (e: PointerEvent): void => {
    const d = drag.current
    if (!d) return
    if (d.kind === 'seek') return p.onSeek(tAt(e.clientX))
    if (d.kind === 'trim') {
      const i = Number(d.id)
      if (!p.spans[i] || !p.spans[i - 1]) return
      const lo = p.spans[i - 1].start + MIN_SHOT
      const hi = p.spans[i].end - MIN_SHOT
      if (hi < lo) return
      trimNow.current = { shot: i, t: clamp(snapT(tAt(e.clientX), e), lo, hi) }
      return setTrim(trimNow.current)
    }
    const dt = (e.clientX - d.x0) / pps
    const b = d.base
    if (d.kind.startsWith('zoom')) {
      const z = b.zooms.find((q) => q.id === d.id)
      if (!z) return
      const len = z.t1 - z.t0
      let t0 = z.t0
      let t1 = z.t1
      if (d.kind === 'zoom-move') {
        t0 = clamp(snapT(z.t0 + dt, e, z.id), 0, Math.max(0, dur - len))
        t1 = frameRound(t0 + len)
      } else if (d.kind === 'zoom-l') t0 = clamp(snapT(z.t0 + dt, e, z.id), 0, z.t1 - ZOOM_MIN_LEN)
      else t1 = clamp(snapT(z.t1 + dt, e, z.id), z.t0 + ZOOM_MIN_LEN, dur)
      if (b.zooms.some((o) => o.id !== z.id && t0 < o.t1 - 1e-6 && t1 > o.t0 + 1e-6)) return // zooms never overlap
      p.onLive({ ...b, zooms: b.zooms.map((q) => (q.id === z.id ? { ...q, t0, t1 } : q)).sort((x, y) => x.t0 - y.t0) })
    } else if (d.kind === 'sound-move') {
      const s = b.sounds.find((q) => q.id === d.id)
      if (s) p.onLive({ ...b, sounds: b.sounds.map((q) => (q.id === s.id ? { ...q, t: clamp(snapT(s.t + dt, e, s.id), 0, dur) } : q)) })
    } else if (d.kind === 'sound-r') {
      const s = b.sounds.find((q) => q.id === d.id)
      if (!s) return
      const item = lib.get(s.sound)
      if (!item || !item.measured) return // its length is not known yet, so there is no tail to cut
      // Dragged back out to its full length, the sound is whole again.
      p.onLive({ ...b, sounds: b.sounds.map((q) => (q.id === s.id ? { ...q, max_s: tailCut(Math.min(item.seconds, s.max_s ?? item.seconds) + dt, item.seconds) } : q)) })
    }
  }
  const end = (): void => {
    const d = drag.current
    drag.current = null
    setSnapTag(null)
    if (d?.kind === 'trim') {
      const done = trimNow.current
      trimNow.current = null
      setTrim(null)
      if (done && p.spans[done.shot] && Math.abs(done.t - p.spans[done.shot].start) > 0.008) p.onTrimShot(done.shot, done.t)
      return
    }
    if (d && d.kind !== 'seek') p.onDragEnd()
  }

  const rows = useMemo(() => soundRows(plan.sounds, lib), [plan.sounds, lib])
  const ticks = useMemo(() => {
    const step = pps > 120 ? 0.5 : pps > 40 ? 1 : pps > 12 ? 5 : 10
    const label = step < 1 ? 1 : step === 1 ? 5 : step === 5 ? 10 : 30
    const out: { t: number; text: string; major: boolean }[] = []
    for (let i = 0; i * step <= dur + 1e-6; i++) {
      const t = i * step
      const major = Math.abs(t / label - Math.round(t / label)) < 1e-6
      out.push({ t, major, text: major ? fmtTc(t).replace(/\.00$/, '') : '' })
    }
    return out
  }, [pps, dur])
  const m = plan.music

  return (
    <div className="ed-tl">
      <div className="ed-tl-bar">
        <button className="btn" title="Add a zoom at the playhead (Z)" onClick={p.onAddZoom}>
          + Zoom <kbd>Z</kbd>
        </button>
        <button className="btn" title="Cut the shot under the playhead in two (S). Both halves show what it showed; give either one other footage afterwards." onClick={p.onSplit}>
          ✂ Split shot <kbd>S</kbd>
        </button>
        <button className="btn" disabled={!sel || sel.kind === 'shot' || sel.kind === 'word'} title="Delete the selected sound, zoom or transition (Del)" onClick={p.onDelete}>
          Delete <kbd>Del</kbd>
        </button>
        <label className="ed-check" title="Dragged blocks jump to word starts and ends, shot changes and other edit points. Hold Alt while dragging to switch it off.">
          {/* It lets go of the keyboard once switched, so Space plays and Z zooms straight after a click on it.
              (The editor's keys are not typed into a checkbox: Space plays even while this has the focus, Enter switches it.) */}
          <input
            type="checkbox"
            checked={snapOn}
            onChange={(e) => {
              setSnapOn(e.target.checked)
              e.currentTarget.blur()
            }}
            onKeyDown={(e) => {
              if (e.key !== 'Enter') return
              setSnapOn((on) => !on)
              e.currentTarget.blur()
            }}
          />
          Snap
        </label>
        <div className="ed-seg" role="radiogroup" aria-label="Timeline zoom" title="Ctrl + mouse wheel also changes this">
          {LEVELS.map((z) => (
            <button key={z} type="button" role="radio" aria-checked={zoom === z} onClick={() => zoomTo(z)}>
              {levelName(z)}
            </button>
          ))}
        </div>
        <span style={{ flex: 1 }} />
        <span className="ed-read">
          {p.shots.length} shots · {plan.sounds.length} sound{plan.sounds.length === 1 ? '' : 's'} · {plan.zooms.length} zoom{plan.zooms.length === 1 ? '' : 's'} · {plan.transitions.length} transition{plan.transitions.length === 1 ? '' : 's'}
        </span>
        <Readout clock={clock} dur={dur} />
      </div>
      <div className="ed-lanes">
        <div className="ed-names" aria-hidden="true">
          <div className="time">Time</div>
          <div className="shots">Shots</div>
          <div>Words</div>
          <div>Zooms</div>
          <div className="snd">Sounds</div>
          <div>Music</div>
        </div>
        <div
          className="ed-scroll"
          ref={wrap}
          onPointerMove={move}
          onPointerUp={end}
          onPointerCancel={end}
          onDragOver={(e) => {
            if (e.dataTransfer.types.includes(TRANS_DRAG)) {
              // A transition goes on a shot change, never between: the line shows which one it will land on.
              const cut = nearestCut(p.spans, tAt(e.clientX))
              if (cut === null) return
              e.preventDefault()
              e.dataTransfer.dropEffect = 'copy'
              if (snapTag?.t !== p.spans[cut].start) setSnapTag({ t: p.spans[cut].start, label: `transition into shot ${cut + 1}` })
              return
            }
            if (!e.dataTransfer.types.includes(SFX_DRAG)) return
            e.preventDefault()
            e.dataTransfer.dropEffect = 'copy'
            snapT(tAt(e.clientX), e)
          }}
          onDragLeave={() => setSnapTag(null)}
          onDrop={(e) => {
            const combo = e.dataTransfer.getData(TRANS_DRAG)
            if (combo) {
              e.preventDefault()
              setSnapTag(null)
              const cut = nearestCut(p.spans, tAt(e.clientX))
              try {
                if (cut !== null) p.onDropTransition(JSON.parse(combo) as Combo, cut)
              } catch {
                /* not one of ours */
              }
              return
            }
            const id = e.dataTransfer.getData(SFX_DRAG)
            if (!id) return
            e.preventDefault()
            p.onDropSound(id, snapT(tAt(e.clientX), e))
            setSnapTag(null)
          }}
        >
          <div className="ed-inner" style={{ width }}>
            <div className="ed-ruler" onPointerDown={(e) => begin('seek', e)}>
              {ticks.map((k) => (
                <span key={k.t} className={k.major ? 'maj' : ''} style={{ left: k.t * pps }}>
                  {k.text}
                </span>
              ))}
            </div>
            <ShotsLane jobId={p.jobId} shots={p.shots} spans={spans} moved={p.moved} flagged={p.flagged} pps={pps} sel={sel?.kind === 'shot' ? sel.i : null} onSel={(i) => p.onSel({ kind: 'shot', i })}
              trans={plan.transitions} selT={sel?.kind === 'transition' ? sel.id : null} onSelT={(id) => p.onSel({ kind: 'transition', id })} onTrim={(i, e) => begin('trim', e, String(i))} />
            <WordsLane clock={clock} words={p.words} fixes={plan.captions} selC={sel?.kind === 'word' ? sel.c : null} selW={sel?.kind === 'word' ? sel.w : null} pps={pps} onSeek={p.onSeek}
              onSel={(w) => p.onSel(w.c !== undefined && w.w !== undefined ? { kind: 'word', c: w.c, w: w.w } : null)} />
            <div className="ed-lane zooms" onPointerDown={(e) => e.target === e.currentTarget && p.onSel(null)}>
              {plan.zooms.length === 0 && <span className="ed-lane-hint">No zooms yet. Press Z to add one at the playhead.</span>}
              {plan.zooms.map((z) => {
                const on = sel?.kind === 'zoom' && sel.id === z.id
                const pick = (kind: string) => (e: PointerEvent<HTMLElement>) => {
                  p.onSel({ kind: 'zoom', id: z.id })
                  begin(kind, e, z.id)
                }
                return (
                  <div key={z.id} className={`ed-block zoom m-${z.move}${on ? ' on' : ''}`} style={{ left: z.t0 * pps, width: Math.max((z.t1 - z.t0) * pps, 8) }} onPointerDown={pick('zoom-move')} title={`Zoom ${z.amount.toFixed(2)}x, ${z.move}. Drag to move, drag an edge to change its length.`}>
                    <span>
                      {on ? '▼ ' : ''}
                      {z.amount.toFixed(2)}x {z.move[0].toUpperCase() + z.move.slice(1)}
                    </span>
                    <i className="ed-edge l" onPointerDown={pick('zoom-l')} />
                    <i className="ed-edge r" onPointerDown={pick('zoom-r')} />
                  </div>
                )
              })}
            </div>
            <div className="ed-lane snd" onPointerDown={(e) => e.target === e.currentTarget && p.onSel(null)}>
              {plan.sounds.length === 0 && <span className="ed-lane-hint">No sounds yet. Double-click a sound on the left, or drag one here.</span>}
              {plan.sounds.map((s) => {
                const item = lib.get(s.sound)
                const [a, b] = soundSpan(s, item)
                const on = sel?.kind === 'sound' && sel.id === s.id
                const pick = (kind: string) => (e: PointerEvent<HTMLElement>) => {
                  p.onSel({ kind: 'sound', id: s.id })
                  begin(kind, e, s.id)
                }
                return (
                  <div
                    key={s.id}
                    className={`ed-block sound${on ? ' on' : ''}${item ? '' : ' gone'}`}
                    style={{ left: a * pps, width: Math.max((b - a) * pps, 12), top: 3 + (rows.get(s.id) ?? 0) * 25 }}
                    onPointerDown={pick('sound-move')}
                    title={`${item?.name ?? 'A sound that is no longer in the library'}${item && !item.measured ? '. Measuring it: its length and exact place show in a moment' : ''}. Drag to move, drag its right edge to cut the tail.`}
                  >
                    <i className="ed-cue" style={{ left: (s.t - a) * pps }} />
                    <span>
                      {on ? '▼ ' : ''}
                      {item?.name ?? '▲ missing sound'}
                      {item && !item.measured ? ' · measuring…' : ''}
                    </span>
                    <i className="ed-edge r" onPointerDown={pick('sound-r')} />
                  </div>
                )
              })}
            </div>
            <div className="ed-lane mus">
              {m.track ? (
                <button type="button" className="ed-block music" style={{ left: 0, width }} onClick={p.onMusic} title="The music plays under the whole Short and ducks under the voice. Click to change it.">
                  {m.fade_in > 0.01 && <i className="ed-fade in" style={{ width: m.fade_in * pps }} />}
                  {m.fade_out > 0.01 && <i className="ed-fade out" style={{ width: m.fade_out * pps }} />}
                  <span>
                    ♪ {p.musicName ?? 'Music'} · from {fmtTc(m.start)} of the song
                  </span>
                </button>
              ) : (
                <span className="ed-lane-hint">No music. Pick a track in the Music card.</span>
              )}
            </div>
            <Playhead clock={clock} pps={pps} scroller={wrap} onGrab={(e) => begin('seek', e)} />
            {snapTag && (
              <div className="ed-snapline" style={{ left: snapTag.t * pps }}>
                <span>
                  ⇥ {fmtTc(snapTag.t)}
                  {snapTag.label ? ` · ${snapTag.label}` : ''}
                </span>
              </div>
            )}
          </div>
        </div>
      </div>
      <div className="ed-keys">
        <span><b>Space</b> play</span>
        <span><b>Z</b> zoom</span>
        <span><b>S</b> split shot</span>
        <span><b>Del</b> delete</span>
        <span><b>←/→</b> frame</span>
        <span><b>Shift+←/→</b> 1 s</span>
        <span><b>Alt+←/→</b> nudge selection</span>
        <span><b>↑/↓</b> edit points</span>
        <span><b>J K L</b> back, pause, play</span>
        <span><b>/</b> search sounds</span>
        <span><b>Ctrl+Z</b> undo</span>
        <span><b>Alt</b> while dragging: no snap</span>
      </div>
    </div>
  )
})

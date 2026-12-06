import { memo, useEffect, useLayoutEffect, useRef, useState, type PointerEvent, type ReactElement } from 'react'
import { frameUrl, type CaptionWord, type EditPlan, type EditZoom, type Shot } from '../api'
import { activeZoom, captionAt, captionFont, captionPop, CAPTION_DROP, CAPTION_EM, CAPTION_OUTLINE, CAPTION_SHADOW, CAPTION_Y, clamp, fmtTc, PIC_H, pushEase, SAFE_BOTTOM, SAFE_RIGHT, SAFE_TOP, transitionAt, VH, VW, ZOOM_MAX, ZOOM_MIN, zoomAt, zoomWindow } from './editMath'
import { useClock, type Clock } from './history'
import { INSIDE, type Player } from './player'
import { SourceFrame } from '../Source'

/** The caption, drawn as text over the picture the way the render burns it in (engine/assemble.py's subtitle file):
 *  one word at a time in Montserrat Black, centred in the game picture, popping in, a stress word larger and warm
 *  yellow. Every number comes from editMath, which mirrors the engine's. It sits outside the zoomed picture, so a
 *  zoom never moves it. */
const Captions = memo(function Captions({ clock, words }: { clock: Clock; words: CaptionWord[] }): ReactElement | null {
  const el = useRef<HTMLDivElement>(null)
  // Redrawn only when the word changes; the pop-in pose is set straight on the element, frame by frame.
  const i = useClock(clock, (c) => captionAt(words, c.t))
  const w = i >= 0 ? words[i] : null
  useLayoutEffect(() => {
    const pose = (): void => {
      if (!el.current || !w) return
      const p = captionPop(w, clock.t)
      el.current.style.transform = `translateY(-50%) scale(${p.scale.toFixed(4)})`
      el.current.style.opacity = p.opacity.toFixed(3)
      // The render's outline and shadow keep their width while the word grows; a CSS scale would grow them too.
      el.current.style.setProperty('--inv', (1 / p.scale).toFixed(4))
    }
    pose()
    return clock.subscribe(pose)
  }, [clock, w])
  if (!w) return null
  const vars = { ['--bord' as string]: `${CAPTION_OUTLINE * 2}px`, ['--shad' as string]: `${CAPTION_SHADOW}px`, ['--drop' as string]: `${CAPTION_DROP.toFixed(4)}em` }
  return (
    <div ref={el} className={`ed-cap${w.stress ? ' stress' : ''}`} style={{ top: CAPTION_Y, fontSize: captionFont(w.text) * CAPTION_EM, ...vars }}>
      <span>{w.text}</span>
    </div>
  )
})

/** Says so, in words, while the playhead is in a shot whose footage was changed after the video was rendered: the
 *  picture under it is still the old footage. */
function MovedNote({ clock, spans, moved }: { clock: Clock; spans: { start: number; end: number }[]; moved: number[] }): ReactElement | null {
  const i = useClock(clock, (c) => moved.find((k) => spans[k] && c.t >= spans[k].start - 1e-6 && c.t < spans[k].end - 1e-6) ?? -1)
  return i < 0 ? null : (
    <div className="ed-wait ed-moved" role="status">
      ✎ Shot {i + 1} changed. This is still its old footage: re-render to see the new one.
    </div>
  )
}

/** "1.25x" while a zoom is on screen, so a zoom is never told only by the picture moving. */
function ZoomChip({ clock, plan, hidden }: { clock: Clock; plan: EditPlan; hidden: boolean }): ReactElement | null {
  const k = useClock(clock, (c) => {
    const z = activeZoom(plan, c.t)
    return z ? Math.round(zoomAt(z, c.t) * 100) : 100
  })
  return k > 100 && !hidden ? <span className="ed-chip r mono">Zoom {(k / 100).toFixed(2)}x</span> : null
}

function Transport({ clock, player, dur, ready, canAround, onStep, onAround }: { clock: Clock; player: Player; dur: number; ready: boolean; canAround: boolean; onStep: (dir: -1 | 1) => void; onAround: () => void }): ReactElement {
  const playing = useClock(clock, (c) => c.playing)
  const tc = useClock(clock, (c) => fmtTc(c.t))
  return (
    <div className="ed-transport">
      <button className="btn" title="Previous edit point (Up arrow)" onClick={() => onStep(-1)}>
        ◀ Point
      </button>
      <button className="btn hot ed-playbtn" disabled={!ready} title="Play or pause (Space)" onClick={player.toggle}>
        {!ready ? 'Loading…' : playing ? '❚❚ Pause' : '▶ Play'}
      </button>
      <button className="btn" title="Next edit point (Down arrow)" onClick={() => onStep(1)}>
        Point ▶
      </button>
      <span className="mono ed-tc">
        {tc} / {fmtTc(dur)}
      </span>
      <button className="btn" disabled={!canAround || !ready} title="Plays from 1 s before the selection to 1 s after it" onClick={onAround}>
        Play around it
      </button>
    </div>
  )
}

/** The pictures a transition needs besides the playing video: the first frame of the shot coming in and the last of
 *  the shot going out (the render holds exactly those while the other shot plays). Loaded once and kept. */
const stills = new Map<string, HTMLImageElement>()
function still(url: string, onLoad: () => void): HTMLImageElement | null {
  if (!url) return null
  let im = stills.get(url)
  if (!im) {
    if (stills.size > 120) stills.clear()
    im = new Image()
    im.onload = onLoad
    im.src = url
    stills.set(url, im)
  }
  return im.complete && im.naturalWidth > 0 ? im : null
}
const SAFE_KEY = 'ed-safe-zones'
const SOURCE_KEY = 'ed-source-view'

export function Preview(p: {
  jobId: number
  shots: Shot[]
  clock: Clock
  player: Player
  plan: EditPlan
  words: CaptionWord[]
  dur: number
  /** The video to play, and whether it is the caption-free plate or the finished video standing in for it. */
  src: string
  hasPlate: boolean
  /** The source Short's address on YouTube, or null for a job that was not found from one. */
  source: string | null
  /** When each shot starts and ends, and which shots were moved since the video was rendered (their picture is old). */
  spans: { start: number; end: number }[]
  moved: number[]
  selZoom: EditZoom | null
  canAround: boolean
  onAim: (f: Partial<EditZoom>) => void
  onDragStart: () => void
  onDragEnd: () => void
  onStep: (dir: -1 | 1) => void
  onAround: () => void
}): ReactElement {
  const { clock, player, selZoom } = p
  const stage = useRef<HTMLDivElement>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const [k, setK] = useState(0.2)
  const [ready, setReady] = useState(false)
  const [failed, setFailed] = useState(false)
  const playing = useClock(clock, (c) => c.playing)
  const planRef = useRef(p.plan)
  planRef.current = p.plan
  /** While paused with a zoom selected the picture is shown whole, so its aim box can be dragged over it. */
  const aiming = useRef(false)
  aiming.current = !!selZoom && !playing
  const drawn = useRef('')
  const spansRef = useRef(p.spans)
  spansRef.current = p.spans
  const shotsRef = useRef(p.shots)
  shotsRef.current = p.shots
  /** Two spare canvases a transition is put together on: the frame that plays and the frame that is held. */
  const spare = useRef<[HTMLCanvasElement, HTMLCanvasElement] | null>(null)
  const [safe, setSafe] = useState(() => {
    try {
      return localStorage.getItem(SAFE_KEY) === '1'
    } catch {
      return false
    }
  })
  // The source Short beside the preview, for reference. It has YouTube's own controls and is not tied to the playhead.
  const [beside, setBeside] = useState(() => {
    try {
      return localStorage.getItem(SOURCE_KEY) === '1'
    } catch {
      return false
    }
  })
  const flipBeside = (): void => {
    setBeside((on) => {
      try {
        localStorage.setItem(SOURCE_KEY, on ? '0' : '1')
      } catch {
        /* the choice is simply not remembered */
      }
      return !on
    })
  }
  const two = beside && !!p.source
  const flipSafe = (): void => {
    setSafe((on) => {
      try {
        localStorage.setItem(SAFE_KEY, on ? '0' : '1')
      } catch {
        /* the choice is simply not remembered */
      }
      return !on
    })
  }

  useEffect(() => {
    setReady(false)
    setFailed(false)
  }, [p.src])
  // Fetch the caption face now, so the first word is drawn in it rather than a moment later.
  useEffect(() => {
    void document.fonts?.load("900 40px 'Montserrat Black'").catch(() => undefined)
  }, [])
  useEffect(() => {
    const el = stage.current
    if (!el) return
    const ro = new ResizeObserver(() => setK(el.clientHeight / VH))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  // Draw the video onto the canvas every frame: the game picture through the zoom, the band underneath as it is.
  useEffect(() => {
    let raf = requestAnimationFrame(function loop() {
      raf = requestAnimationFrame(loop)
      const v = player.video.current
      const c = canvas.current
      if (!v || !c || v.readyState < 2 || !v.videoWidth) return
      const now = v.currentTime
      const z = aiming.current ? null : activeZoom(planRef.current, now)
      const zk = z ? zoomAt(z, now) : 1
      const sig = `${now}|${zk}|${z?.x}|${z?.y}`
      if (sig === drawn.current) return // nothing moved since the last frame
      drawn.current = sig
      const ctx = c.getContext('2d')
      if (!ctx) return
      const W = c.width
      const H = c.height
      const picH = Math.round((H * PIC_H) / VH)
      const srcPicH = (v.videoHeight * PIC_H) / VH
      const win = zoomWindow(z?.x ?? 0.5, z?.y ?? 0.5, zk)
      const frame = (to: CanvasRenderingContext2D, pic: CanvasImageSource | null): void => {
        if (pic) to.drawImage(pic, 0, 0, W, picH)
        else to.drawImage(v, win.left * v.videoWidth, win.top * srcPicH, win.size * v.videoWidth, win.size * srcPicH, 0, 0, W, picH)
        to.drawImage(v, 0, srcPicH, v.videoWidth, v.videoHeight - srcPicH, 0, picH, W, H - picH)
      }
      // Inside a transition both shots are on screen: the one the video is playing, and a held frame of the other
      // (the incoming shot's first frame before the shot change, the outgoing shot's last frame after it).
      const hit = aiming.current ? null : transitionAt(planRef.current.transitions, spansRef.current, now)
      const other = hit ? shotsRef.current[now < hit.cut ? hit.tr.cut : hit.tr.cut - 1] : undefined
      const held =
        hit && other && typeof other.src === 'number' && other.at !== undefined && !other.missing
          ? still(frameUrl(p.jobId, other.src, now < hit.cut ? other.at : Math.max(other.at, other.at + (other.end - other.start) - 0.04), other.focus_x), () => (drawn.current = ''))
          : null
      if (!hit || !held) return frame(ctx, null)
      if (!spare.current) spare.current = [document.createElement('canvas'), document.createElement('canvas')]
      const [ca, cb] = spare.current
      for (const s of [ca, cb]) if (s.width !== W || s.height !== H) Object.assign(s, { width: W, height: H })
      const xa = ca.getContext('2d')
      const xb = cb.getContext('2d')
      if (!xa || !xb) return frame(ctx, null)
      frame(xa, null)
      frame(xb, held)
      const before = now < hit.cut
      const out = before ? ca : cb
      const inn = before ? cb : ca
      const kind = hit.tr.kind
      ctx.clearRect(0, 0, W, H)
      if (kind.startsWith('push')) {
        const e = pushEase(hit.p)
        const across = kind === 'push_left' || kind === 'push_right'
        const dir = kind === 'push_left' || kind === 'push_up' ? -1 : 1
        const far = across ? W : H
        const o = Math.round(dir * e * far)
        const i = o - dir * far
        ctx.drawImage(out, across ? o : 0, across ? 0 : o)
        ctx.drawImage(inn, across ? i : 0, across ? 0 : i)
      } else if (kind === 'zoom') {
        ctx.drawImage(inn, 0, 0)
        const g = 1 + hit.p * 1.5
        ctx.globalAlpha = 1 - hit.p
        ctx.drawImage(out, (W - W * g) / 2, (H - H * g) / 2, W * g, H * g)
        ctx.globalAlpha = 1
      } else {
        ctx.drawImage(out, 0, 0)
        ctx.globalAlpha = hit.p
        ctx.drawImage(inn, 0, 0)
        ctx.globalAlpha = 1
      }
    })
    return () => cancelAnimationFrame(raf)
  }, [player, p.jobId])
  // A new selection or plan changes what a paused frame should look like.
  useEffect(() => {
    drawn.current = ''
  }, [selZoom, playing, p.plan, p.spans, p.shots])

  // The aim box: drag it to move the aim point, drag a corner to change how far the zoom goes in.
  const drag = useRef<{ mode: string; x: number; y: number; z: EditZoom } | null>(null)
  const begin = (mode: string) => (e: PointerEvent<HTMLElement>) => {
    if (!selZoom) return
    e.preventDefault()
    e.stopPropagation()
    drag.current = { mode, x: e.clientX, y: e.clientY, z: selZoom }
    e.currentTarget.setPointerCapture(e.pointerId)
    p.onDragStart()
  }
  const onMove = (e: PointerEvent): void => {
    const d = drag.current
    if (!d) return
    const dx = (e.clientX - d.x) / k
    const dy = (e.clientY - d.y) / k
    const size = 1 / d.z.amount
    if (d.mode === 'move') {
      const w = zoomWindow(d.z.x, d.z.y, d.z.amount)
      p.onAim({
        x: Math.round(clamp(w.left + size / 2 + dx / VW, size / 2, 1 - size / 2) * 1000) / 1000,
        y: Math.round(clamp(w.top + size / 2 + dy / PIC_H, size / 2, 1 - size / 2) * 1000) / 1000
      })
    } else {
      const bw = clamp(VW * size + (d.mode.includes('r') ? dx : -dx) * 2, VW / ZOOM_MAX, VW / ZOOM_MIN)
      p.onAim({ amount: Math.round((VW / bw) * 100) / 100 })
    }
  }
  const onUp = (): void => {
    if (!drag.current) return
    drag.current = null
    p.onDragEnd()
  }
  const box = selZoom ? zoomWindow(selZoom.x, selZoom.y, selZoom.amount) : null

  return (
    <div className="ed-prevcol">
      <div className={two ? 'ed-stagebox two' : 'ed-stagebox'}>
      <div className="ed-stage" ref={stage} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={onUp}>
        {/* The video stays laid out (not display:none) so the browser keeps decoding it for the canvas. */}
        <video
          key={p.src}
          ref={player.video}
          src={p.src}
          preload="auto"
          playsInline
          className="ed-src"
          onLoadedData={() => {
            setReady(true)
            // A reloaded plate starts at 0: put it back on the playhead so the picture matches the timeline.
            const v = player.video.current
            if (v && Math.abs(v.currentTime - clock.t) > 0.01) v.currentTime = clock.t + INSIDE
          }}
          onSeeked={() => (drawn.current = '')}
          onError={() => setFailed(true)}
        />
        <canvas ref={canvas} width={540} height={960} style={ready ? undefined : { opacity: 0 }} />
        <div className="ed-ov" style={{ width: VW, height: VH, transform: `scale(${k})`, ['--k' as string]: k }}>
          {p.hasPlate && <Captions clock={clock} words={p.words} />}
          {safe && (
            <div className="ed-safe" aria-hidden="true">
              <div style={{ left: 0, top: 0, width: VW, height: SAFE_TOP }}>
                <span>YouTube: search and menu</span>
              </div>
              <div style={{ left: VW - SAFE_RIGHT, top: SAFE_TOP, width: SAFE_RIGHT, height: SAFE_BOTTOM - SAFE_TOP }}>
                <span>Like, comment, share</span>
              </div>
              <div style={{ left: 0, top: SAFE_BOTTOM, width: VW, height: VH - SAFE_BOTTOM }}>
                <span>YouTube: channel, title, sound</span>
              </div>
            </div>
          )}
          {selZoom && box && !playing && (
            <div className="ed-aimzone" style={{ height: PIC_H }}>
              <div className="ed-aim" style={{ left: box.left * VW, top: box.top * PIC_H, width: box.size * VW, height: box.size * PIC_H }} onPointerDown={begin('move')}>
                <span className="ed-aim-tag">{selZoom.amount.toFixed(2)}x · drag to aim</span>
                {['tl', 'tr', 'bl', 'br'].map((c) => (
                  <i key={c} className={`ed-aim-h ${c}`} onPointerDown={begin(c)} />
                ))}
              </div>
            </div>
          )}
        </div>
        <span className="ed-chip l">Preview · 9:16</span>
        <ZoomChip clock={clock} plan={p.plan} hidden={!!selZoom && !playing} />
        {!ready && !failed && <div className="ed-wait">Loading the preview…</div>}
        {failed && (
          <div className="ed-wait" role="alert">
            ▲ The preview video could not be loaded.
          </div>
        )}
        {ready && !failed && p.moved.length > 0 && <MovedNote clock={clock} spans={p.spans} moved={p.moved} />}
      </div>
      {two && (
        <div className="ed-stage ed-source">
          <SourceFrame jobId={p.jobId} />
        </div>
      )}
      </div>
      <div className="ed-prevside">
        <Transport clock={clock} player={player} dur={p.dur} ready={ready} canAround={p.canAround} onStep={p.onStep} onAround={p.onAround} />
        <button type="button" className="ed-switch" role="switch" aria-checked={safe} onClick={flipSafe} title="Marks, with hatched and labelled boxes, where YouTube lays its own buttons and text over a Short. Rough: it differs a little between phones.">
          <span className="ed-switch-box">{safe ? '✓' : ''}</span>
          Safe zones: <b>{safe ? 'On' : 'Off'}</b>
        </button>
        {p.source && (
          <button type="button" className="ed-switch" role="switch" aria-checked={two} onClick={flipBeside} title="Shows the source Short beside the preview, for reference. It is YouTube's own player with its own play button, and it does not follow the timeline.">
            <span className="ed-switch-box">{two ? '✓' : ''}</span>
            Source video: <b>{two ? 'On' : 'Off'}</b>
          </button>
        )}
        {two && (
          <a className="ed-srclink" href={p.source!} target="_blank" rel="noreferrer" title="For when YouTube will not play it inside the app">
            Open the source in your browser ↗
          </a>
        )}
        <div className="ed-hint">
          Timing is exact; picture and levels are close; the render is the truth.
          {p.moved.length > 0 && ` ${p.moved.length === 1 ? 'A shot you changed still shows' : `${p.moved.length} shots you changed still show`} the old footage here. Save & re-render makes the new picture.`}
          {!p.hasPlate && ' This job has no caption-free preview, so the finished video is shown: the captions you see are the old ones, and zooms move them too.'}
        </div>
      </div>
    </div>
  )
}

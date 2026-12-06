import { memo, useEffect, useMemo, useState, type ReactElement, type ReactNode } from 'react'
import { type EditCaption, api, frameUrl, musicUrl, sfxUrl, type QcIssue, type CaptionWord, type EditMusic, type EditPlan, type EditSound, type EditTransition, type EditZoom, type MusicTrack, type SfxItem, type Shot, type ShotOptions } from '../api'
import { audition, stopAudition } from './audition'
import { CAPTION_TEXT_MAX, fixOf, clamp, FPS, fmtTc, frameRound, MAX_S_MAX, MAX_S_MIN, tailCut, TRANSITION_MAX, TRANSITION_MIN, ZOOM_MAX, ZOOM_MIN, ZOOM_MIN_LEN } from './editMath'
import { Thumb } from './Thumb'
import type { Sel } from './Timeline'
import { KINDS, loadMine, saveMine } from './Transitions'

const signed = (n: number, digits = 1): string => `${n > 0 ? '+' : ''}${n.toFixed(digits)}`
const mmss = (x: number): string => `${Math.floor(x / 60)}:${String(Math.floor(x % 60)).padStart(2, '0')}`

/** A labelled slider. A whole drag (or a run of arrow-key presses) is one undo step. */
function Slider(p: { label: string; text: string; min: number; max: number; step: number; value: number; disabled?: boolean; onLive: (v: number) => void; onBegin: () => void; onEnd: () => void }): ReactElement {
  return (
    <label className="ed-field">
      <span>
        {p.label} <b className="mono">{p.text}</b>
      </span>
      <input
        type="range"
        min={p.min}
        max={p.max}
        step={p.step}
        value={p.value}
        disabled={p.disabled}
        onPointerDown={p.onBegin}
        onKeyDown={p.onBegin}
        onChange={(e) => p.onLive(Number(e.target.value))}
        onPointerUp={(e) => {
          p.onEnd()
          e.currentTarget.blur() // so Space and the arrows go back to the timeline
        }}
        onBlur={p.onEnd}
      />
    </label>
  )
}

/** A row of choices where exactly one is on. The chosen one is told by its filled look and a dot, not by hue. */
function Choice<T extends string>(p: { label: string; value: T; options: [T, string][]; onPick: (v: T) => void }): ReactElement {
  return (
    <div className="ed-seg wide" role="radiogroup" aria-label={p.label}>
      {p.options.map(([v, text]) => (
        <button key={v} type="button" role="radio" aria-checked={p.value === v} onClick={() => p.onPick(v)}>
          {text}
        </button>
      ))}
    </div>
  )
}

function Card(p: { title: string; side?: ReactNode; id?: string; children: ReactNode }): ReactElement {
  return (
    <section className="ed-panel" id={p.id}>
      <div className="ed-panel-h">
        <h3>{p.title}</h3>
        {p.side}
      </div>
      {p.children}
    </section>
  )
}

const MOVES: Record<EditZoom['move'], string> = {
  punch: 'Snaps in at once and stays, then cuts back. For a reaction.',
  hold: 'Eases in, stays, eases out. For "look at this".',
  push: 'Creeps in the whole time, then cuts back. For a build-up.'
}

function SoundCard(p: { s: EditSound; item: SfxItem | undefined; words: CaptionWord[]; dur: number; hotName: string | null; onChange: (f: Partial<EditSound>, live?: boolean) => void; onBegin: () => void; onEnd: () => void; onSwap: () => void; onSeek: (t: number) => void; onDelete: () => void }): ReactElement {
  const { s, item } = p
  const word = p.words.find((w) => Math.abs(w.start - s.t) < 0.02 || Math.abs(w.end - s.t) < 0.02)
  // A sound the engine has not measured yet has no known length or cue points. It measures one the moment it is
  // heard or placed, so this lasts a second or two.
  const known = !!item && item.measured
  const full = known ? item.seconds : 0
  const most = Math.min(full, MAX_S_MAX)
  const len = Math.min(most, s.max_s ?? most)
  return (
    <Card title="Sound" side={<span className="small ed-dim">{item?.category ?? ''}</span>}>
      <div className="ed-kv">
        <span>Name</span>
        <span>{item?.name ?? '▲ No longer in the sound library'}</span>
      </div>
      {item && !known && (
        <p className="ed-note warn" role="status">
          ● Measuring this sound… It lands at the time below either way. Its length and its exact place on the timeline show in a moment.
        </p>
      )}
      <div className="ed-kv">
        <span>Lands at</span>
        <span className="ed-nudge">
          <button className="btn" aria-label="One frame earlier" onClick={() => p.onChange({ t: frameRound(Math.max(0, s.t - 1 / FPS)) })}>
            −1 frame
          </button>
          <b className="mono">{fmtTc(s.t)}</b>
          <button className="btn" aria-label="One frame later" onClick={() => p.onChange({ t: frameRound(Math.min(p.dur, s.t + 1 / FPS)) })}>
            +1 frame
          </button>
        </span>
      </div>
      {word && (
        <div className="ed-kv">
          <span>On the word</span>
          <span className="mono">{word.text}</span>
        </div>
      )}
      <div className="ed-sub">What lands on that moment</div>
      <Choice label="Cue point" value={s.align} options={[['onset', 'The hit'], ['peak', 'The loudest point']]} onPick={(align) => p.onChange({ align })} />
      <Slider label="Volume" text={`${signed(s.gain_db)} dB`} min={-12} max={12} step={0.5} value={s.gain_db} onLive={(v) => p.onChange({ gain_db: v }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
      <Slider label="Longest it plays" text={!known ? 'measuring…' : s.max_s === null ? `whole sound (${full.toFixed(2)} s)` : `${len.toFixed(2)} s of ${full.toFixed(2)} s`} min={MAX_S_MIN} max={Math.max(most, MAX_S_MIN)} step={0.01} value={len} disabled={!known || most <= MAX_S_MIN}
        onLive={(v) => p.onChange({ max_s: tailCut(v, full) }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
      <p className="ed-note">0 dB is this kind of sound's usual level. Drag the sound's right edge on the timeline to cut its tail.</p>
      <div className="ed-btns">
        <button className="btn" disabled={!p.hotName} onClick={p.onSwap} title="Puts another sound on the same spot">
          {p.hotName ? `Swap for “${p.hotName}”` : 'Swap'}
        </button>
        <button className="btn" onClick={() => p.onSeek(s.t)}>
          Go to it
        </button>
        <button className="btn" onClick={p.onDelete}>
          ✕ Delete
        </button>
      </div>
      {!p.hotName && <p className="ed-note">To swap: click another sound in the list on the left, then press Swap.</p>}
    </Card>
  )
}

function ZoomCard(p: { z: EditZoom; room: [number, number]; onChange: (f: Partial<EditZoom>, live?: boolean) => void; onBegin: () => void; onEnd: () => void; onSeek: (t: number) => void; onDelete: () => void }): ReactElement {
  const { z } = p
  const len = z.t1 - z.t0
  const most = Math.max(ZOOM_MIN_LEN, p.room[1] - z.t0)
  return (
    <Card title="Zoom" side={<span className="mono small">starts {fmtTc(z.t0)}</span>}>
      <div className="ed-sub">How it moves</div>
      <Choice label="Move" value={z.move} options={[['punch', 'Punch'], ['hold', 'Hold'], ['push', 'Push']]} onPick={(move) => p.onChange({ move })} />
      <p className="ed-note">{MOVES[z.move]}</p>
      <Slider label="How far in" text={`${z.amount.toFixed(2)}x`} min={ZOOM_MIN} max={ZOOM_MAX} step={0.01} value={z.amount} onLive={(v) => p.onChange({ amount: v }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
      {z.amount > 1.5 && <p className="ed-note">Over 1.5x the picture starts to look soft.</p>}
      <Slider label="How long" text={`${len.toFixed(2)} s`} min={ZOOM_MIN_LEN} max={Math.round(most * 100) / 100} step={0.05} value={len} onLive={(v) => p.onChange({ t1: Math.round(clamp(z.t0 + v, z.t0 + ZOOM_MIN_LEN, p.room[1]) * FPS) / FPS }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
      <div className="ed-kv">
        <span>Aims at</span>
        <span className="mono">
          {Math.round(z.x * 100)}% across, {Math.round(z.y * 100)}% down
        </span>
      </div>
      <p className="ed-note">Pause, then drag the box on the preview to aim it; drag a corner to zoom further in or out. Only the game picture zooms: the band and the captions stay still.</p>
      <div className="ed-btns">
        <button className="btn" onClick={() => p.onChange({ x: 0.5, y: 0.5 })}>
          Aim at the middle
        </button>
        <button className="btn" onClick={() => p.onSeek(z.t0)}>
          Go to it
        </button>
        <button className="btn" onClick={p.onDelete}>
          ✕ Delete
        </button>
      </div>
    </Card>
  )
}

/** One shot: what it shows, other places in the same subject's footage it could show instead, and nudges. Shot
 *  changes go to the engine at once, so they are not undo steps; "Put it back" reverses the last one. */
/** Where a picture sits across its footage, in words: never a bare number. */
const across = (f: number): string => `${Math.round(f * 100)}% across (${f < 0.42 ? 'left of the middle' : f > 0.58 ? 'right of the middle' : 'about the middle'})`

function ShotCard(p: { jobId: number; i: number; shot: Shot; span: { start: number; end: number }; changed: boolean; count: number; busy: boolean; problem: string; issues: QcIssue[]; lastMove: { shot: number; src: number; at: number } | null; onMove: (shot: number, src: number, at: number, undo?: boolean, focus?: number | null) => void; onSlide: (shot: number, focus: number | null) => void; onOwn: (shot: number) => void }): ReactElement {
  const { shot, i } = p
  const [opts, setOpts] = useState<ShotOptions | null>(null)
  const [optErr, setOptErr] = useState('')
  /** Where the slider is while it is being dragged; null when it shows what the engine holds. */
  const [sliding, setSliding] = useState<number | null>(null)
  useEffect(() => setSliding(null), [p.jobId, i, shot.focus_x, shot.src, shot.at])
  useEffect(() => {
    let live = true
    setOpts(null)
    setOptErr('')
    api.shotOptions(p.jobId, i).then(
      (o) => live && setOpts(o),
      (e: Error) => live && setOptErr(e.message)
    )
    return () => {
      live = false
    }
  }, [p.jobId, i, shot.src])
  const src = typeof shot.src === 'number' ? shot.src : null
  const room = opts?.slide ?? null
  const canSlide = !!room && room[1] - room[0] > 0.01 && src !== null && shot.at !== undefined
  const held = typeof shot.focus_x === 'number' ? shot.focus_x : 0.5
  const shown = sliding ?? held
  const slideTo = (v: number | null): void => {
    setSliding(null)
    if (canSlide && (v === null ? typeof shot.focus_x === 'number' : Math.abs(v - held) > 0.004)) p.onSlide(i, v === null ? null : Math.round(clamp(v, room[0], room[1]) * 100) / 100)
  }
  /** A shot that plays a clip stays on the clip: it can be slid across, never moved to other footage or along it. */
  const isClip = shot.clip === true
  const movable = src !== null && shot.at !== undefined && !isClip
  const shows = src !== null && shot.at !== undefined
  const nudge = (d: number): void => {
    if (movable) p.onMove(i, src, Math.max(0, Math.round((shot.at! + d) * 100) / 100))
  }
  const label = (src: number): string => opts?.sources.find((s) => s.src === src)?.label ?? `Source ${src + 1}`
  return (
    <Card title={`Shot ${i + 1} of ${p.count}`} side={<span className="mono small">{p.span.start.toFixed(2)} to {p.span.end.toFixed(2)} s</span>}>
      {p.changed && (
        <p className="ed-note warn" role="status">
          ✎ Changed, re-render to see it. The picture below and on the timeline is the new footage; the preview keeps showing the old footage for this shot until you press Save &amp; re-render.
        </p>
      )}
      <div className="ed-kv">
        <span>About</span>
        <span>{shot.subject || 'No subject'}</span>
      </div>
      {p.issues.map((it, k) => (
        <p key={k} className="ed-note warn" role="status">
          {it.fixed ? `✓ The check fixed this: ${it.text} ${it.how ?? ''}` : `▲ The check of the video says: ${it.text}${it.tried ? ` ${it.tried}` : ''}`}
        </p>
      ))}
      {isClip && (
        <p className="ed-note" role="note">
          ♪ This shot plays a clip with its own picture and sound{shot.clip_from === 'source_short' ? ', taken from the source Short' : ''}. Its footage is the clip, so it cannot be moved to other footage or along it.{canSlide ? ' You can still slide the picture left or right.' : ''}
        </p>
      )}
      {shows && (
        <div className="ed-now">
          <Thumb src={frameUrl(p.jobId, src, shot.at!, canSlide ? Math.round(shown * 50) / 50 : shot.focus_x)} alt={`What shot ${i + 1} shows now`} />
        </div>
      )}
      <div className="ed-sub">Slide the picture</div>
      {!opts && !optErr ? (
        <p className="ed-note">Checking how far this picture can slide…</p>
      ) : canSlide ? (
        <>
          <label className="ed-field">
            <span>
              Shows the footage <b className="mono">{typeof shot.focus_x === 'number' || sliding !== null ? across(shown) : 'in the middle'}</b>
            </span>
            <input
              type="range"
              aria-label="Slide the picture left or right across the footage"
              min={room[0]}
              max={room[1]}
              step={0.01}
              value={shown}
              disabled={p.busy}
              onChange={(e) => setSliding(Number(e.target.value))}
              onPointerUp={(e) => {
                slideTo(Number(e.currentTarget.value))
                e.currentTarget.blur()
              }}
              onKeyUp={(e) => slideTo(Number(e.currentTarget.value))}
              onBlur={() => sliding !== null && slideTo(sliding)}
            />
          </label>
          <div className="ed-btns">
            <button className="btn" disabled={p.busy || shown <= room[0] + 0.004} onClick={() => slideTo(shown - 0.05)}>
              ◀ Show more of the left
            </button>
            <button className="btn" disabled={p.busy || typeof shot.focus_x !== 'number'} onClick={() => slideTo(null)}>
              Middle
            </button>
            <button className="btn" disabled={p.busy || shown >= room[1] - 0.004} onClick={() => slideTo(shown + 0.05)}>
              Show more of the right ▶
            </button>
          </div>
          <p className="ed-note">The Short shows an upright strip of this wide footage. Slide it so the face or the action is in the strip; the small picture above shows what you will get.</p>
        </>
      ) : (
        <p className="ed-note">{optErr ? 'How far this picture can slide could not be worked out.' : 'Nothing to slide: this footage is upright already, so the Short shows its whole width.'}</p>
      )}
      {shot.fallback && <p className="ed-note warn">≈ Stand-in: no footage of {shot.subject} could be used, so this shot shows {shot.fallback} footage.</p>}
      <div className="ed-kv">
        <span>Footage</span>
        <span>{shot.source}</span>
      </div>
      <div className="ed-kv">
        <span>Shows</span>
        <span>{shot.scene ?? shot.what}</span>
      </div>
      {shows && (
        <div className="ed-kv">
          <span>Starts at</span>
          <span className="mono">{mmss(shot.at!)} into the footage</span>
        </div>
      )}
      {!isClip && opts?.own && (
        <>
          <button className="btn ed-wide" disabled={p.busy || opts.own.left === 0} onClick={() => p.onOwn(i)}>
            {shot.source?.startsWith('Your footage') ? `↻ Another stretch of my own ${opts.own.game} footage` : `★ Use my own ${opts.own.game} footage here`} ({opts.own.left} unused)
          </button>
          <p className="ed-note">
            {p.busy ? 'Working…' : opts.own.left === 0 ? 'Every indexed stretch long enough for this shot is already in this Short.' : 'Takes a stretch of your recordings that no Short has used yet, cuts it out now (a few seconds) and keeps the clip for later.'}
          </p>
        </>
      )}
      {!isClip && (
        <>
          <div className="ed-sub">Slide the footage</div>
          <div className="ed-btns four">
            {([[-1, '◀◀ 1 s earlier'], [-0.25, '◀ 0.25 s earlier'], [0.25, '0.25 s later ▶'], [1, '1 s later ▶▶']] as [number, string][]).map(([d, text]) => (
              <button key={d} className="btn" disabled={p.busy || !movable} onClick={() => nudge(d)}>
                {text}
              </button>
            ))}
          </div>
        </>
      )}
      {p.problem && (
        <p className="ed-note warn" role="alert">
          ▲ Not moved. {p.problem}
        </p>
      )}
      {p.lastMove && (
        <button className="btn ed-wide" disabled={p.busy} onClick={() => p.onMove(p.lastMove!.shot, p.lastMove!.src, p.lastMove!.at, true)}>
          ↶ Put shot {p.lastMove.shot + 1} back
        </button>
      )}
      <p className="ed-note">Shot changes are kept at once and are not part of Undo. “Put it back” reverses the last one. The preview shows a changed shot's old footage until you press Save &amp; re-render (about half a minute).</p>
      <div className="ed-sub">Other places this shot could show{opts && !isClip ? ` (${opts.options.length})` : ''}</div>
      {isClip ? (
        <p className="ed-note">None: a clip shot always shows its clip.</p>
      ) : optErr ? (
        <p className="ed-note warn">▲ The choices could not be loaded. {optErr}</p>
      ) : !opts ? (
        <p className="ed-note">Looking for other places…</p>
      ) : opts.options.length === 0 ? (
        <p className="ed-note">No other stretch of this subject's footage is long enough for this shot.</p>
      ) : (
        <div className="ed-opts">
          {opts.options.map((o) => {
            const now = o.src === src && Math.abs(o.at - (shot.at ?? -1)) < 0.01
            return (
              <button key={`${o.src}-${o.at}`} type="button" className={`ed-opt${now ? ' on' : ''}`} disabled={p.busy || now} title={`${label(o.src)}\n${o.what}`} onClick={() => p.onMove(i, o.src, o.at)}>
                <Thumb src={frameUrl(p.jobId, o.src, o.at, o.focus_x)} lazy />
                <span className="mono">{now ? '✓ In use' : `${mmss(o.at)} · ${o.seconds.toFixed(1)} s`}</span>
                <small>{o.own ? `★ Yours: ${o.what}` : o.what}</small>
              </button>
            )
          })}
        </div>
      )}
    </Card>
  )
}

function MusicCard(p: { music: EditMusic; tracks: MusicTrack[]; hasFolder: boolean; onChange: (f: Partial<EditMusic>, live?: boolean) => void; onBegin: () => void; onEnd: () => void }): ReactElement {
  const { music: m } = p
  const [q, setQ] = useState('')
  const [hearing, setHearing] = useState<string | null>(null)
  useEffect(() => stopAudition, [])
  /** Hear a track by itself, or stop it if it is the one playing. A sound being heard in the library stops first, and so does this when the Short plays. */
  const hear = (id: string): void => {
    if (hearing === id) return stopAudition()
    audition(musicUrl(id), 0.5, () => setHearing((x) => (x === id ? null : x)))
    setHearing(id)
  }
  /** A new track starts where the old one did, pulled back inside it when it is shorter (the engine refuses a start past the track's end). */
  const pickTrack = (t: MusicTrack): void => p.onChange({ track: t.id, start: Math.min(m.start, Math.max(0, Math.floor(t.seconds - 1))) })
  const shown = useMemo(() => p.tracks.filter((t) => t.name.toLowerCase().includes(q.trim().toLowerCase())), [p.tracks, q])
  const cur = p.tracks.find((t) => t.id === m.track)
  return (
    <Card id="ed-music" title="Music" side={<span className="small ed-dim">{m.track ? (cur ? `♪ ${cur.name}` : '▲ track missing') : 'Off'}</span>}>
      {p.tracks.length === 0 ? (
        <p className="ed-note">{p.hasFolder ? 'No tracks were found in your music folder.' : 'No music yet. Set a Music folder in Settings, then come back.'}</p>
      ) : (
        <>
          {p.tracks.length > 6 && <input className="ed-input" type="search" placeholder="Search music" autoComplete="off" value={q} onChange={(e) => setQ(e.target.value)} />}
          <div className="ed-tracks" role="radiogroup" aria-label="Music track">
            <div role="radio" aria-checked={!m.track} tabIndex={0} className="ed-track" onClick={() => p.onChange({ track: null })} onKeyDown={(e) => e.key === 'Enter' && p.onChange({ track: null })}>
              <span className="ed-mark">{!m.track ? '✓' : ''}</span>
              <span className="ed-track-n">Off (no music)</span>
            </div>
            {shown.map((t) => (
              <div key={t.id} role="radio" aria-checked={m.track === t.id} tabIndex={0} className="ed-track" onClick={() => pickTrack(t)} onKeyDown={(e) => e.key === 'Enter' && pickTrack(t)}>
                <span className="ed-mark">{m.track === t.id ? '✓' : ''}</span>
                <span className="ed-track-n">{t.name}</span>
                <span className="mono small ed-dim">{mmss(t.seconds)}</span>
                <button
                  type="button"
                  className="btn"
                  aria-label={hearing === t.id ? `Stop ${t.name}` : `Hear ${t.name}`}
                  onClick={(e) => {
                    e.stopPropagation()
                    hear(t.id)
                  }}
                >
                  {hearing === t.id ? '■ Stop' : '▶ Hear'}
                </button>
              </div>
            ))}
          </div>
        </>
      )}
      {m.track && (
        <>
          <Slider label="Volume" text={`${signed(m.gain_db)} dB`} min={-12} max={12} step={0.5} value={m.gain_db} onLive={(v) => p.onChange({ gain_db: v }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
          <Slider label="Start the song at" text={mmss(m.start)} min={0} max={Math.max(1, Math.floor((cur?.seconds ?? 60) - 1))} step={0.5} value={m.start} onLive={(v) => p.onChange({ start: v }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
          <Slider label="Fade in" text={`${m.fade_in.toFixed(1)} s`} min={0} max={5} step={0.1} value={m.fade_in} onLive={(v) => p.onChange({ fade_in: v }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
          <Slider label="Fade out" text={`${m.fade_out.toFixed(1)} s`} min={0} max={5} step={0.1} value={m.fade_out} onLive={(v) => p.onChange({ fade_out: v }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
          <p className="ed-note">The music plays under the whole Short and drops under the voice. 0 dB is the usual quiet bed. The preview's level is close; the render sets it exactly.</p>
        </>
      )}
    </Card>
  )
}

/** A transition on a shot change: its move, its length, its sound. */
function TransitionCard(p: {
  tr: EditTransition
  /** When its shot change is, and how many shot changes the Short has. */
  at: number
  cuts: number
  item: SfxItem | undefined
  /** The sound selected in the Sounds tab, if any. */
  hot: SfxItem | null
  onChange: (f: Partial<EditTransition>, live?: boolean) => void
  onBegin: () => void
  onEnd: () => void
  onSeek: (t: number) => void
  onDelete: () => void
  onAll: () => void
  onSaved: () => void
}): ReactElement {
  const { tr } = p
  const push = tr.kind.startsWith('push')
  const family: 'push' | 'fade' | 'zoom' = push ? 'push' : (tr.kind as 'fade' | 'zoom')
  const [name, setName] = useState('')
  const [kept, setKept] = useState('')
  const keep = (): void => {
    const n = name.trim().slice(0, 40)
    if (!n) return
    saveMine([{ name: n, kind: tr.kind, seconds: tr.seconds, blur: tr.blur, sound: tr.sound, gain_db: tr.gain_db }, ...loadMine().filter((m) => m.name !== n)])
    setKept(n)
    setName('')
    p.onSaved()
  }
  const canUse = !!p.hot && p.hot.id !== tr.sound
  return (
    <Card title="Transition" side={<span className="small ed-dim">into shot {tr.cut + 1}</span>}>
      <div className="ed-kv">
        <span>Shot change at</span>
        <span className="mono">{fmtTc(p.at)}</span>
      </div>
      <div className="ed-sub">The move</div>
      <Choice label="Kind of transition" value={family} options={[['push', 'Push'], ['fade', 'Dissolve'], ['zoom', 'Zoom']]} onPick={(v) => v !== family && p.onChange({ kind: v === 'push' ? 'push_left' : v })} />
      {push && (
        <div style={{ marginTop: 6 }}>
          <Choice label="Push direction" value={tr.kind} options={[['push_left', '← Left'], ['push_right', '→ Right'], ['push_up', '↑ Up'], ['push_down', '↓ Down']]} onPick={(kind) => p.onChange({ kind })} />
        </div>
      )}
      <p className="ed-note">{KINDS[tr.kind].says}</p>
      <Slider label="Length" text={`${tr.seconds.toFixed(2)} s`} min={TRANSITION_MIN} max={TRANSITION_MAX} step={0.05} value={tr.seconds} onLive={(v) => p.onChange({ seconds: Math.round(v * 100) / 100 }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
      {push && (
        <button type="button" className="ed-switch" role="switch" aria-checked={tr.blur} onClick={() => p.onChange({ blur: !tr.blur })}>
          <span className="ed-switch-box">{tr.blur ? '✓' : ''}</span>
          Motion blur: <b>{tr.blur ? 'On' : 'Off'}</b>
        </button>
      )}
      <div className="ed-sub">Its sound</div>
      <div className="ed-kv">
        <span>Sound</span>
        <span>{tr.sound ? (p.item?.name ?? '▲ No longer in the sound library') : 'None (silent)'}</span>
      </div>
      <div className="ed-btns">
        <button className="btn" disabled={!tr.sound || !p.item} onClick={() => tr.sound && audition(sfxUrl(tr.sound), 1, () => undefined)}>
          ▶ Hear it
        </button>
        <button className="btn" disabled={!canUse} onClick={() => p.hot && p.onChange({ sound: p.hot.id })} title="Uses the sound that is selected in the Sounds tab">
          {canUse ? `Use “${p.hot!.name}”` : 'Use selected sound'}
        </button>
        <button className="btn" disabled={!tr.sound} onClick={() => p.onChange({ sound: null })}>
          No sound
        </button>
      </div>
      <Slider label="Volume" text={`${signed(tr.gain_db)} dB`} min={-12} max={12} step={0.5} value={tr.gain_db} disabled={!tr.sound} onLive={(v) => p.onChange({ gain_db: v }, true)} onBegin={p.onBegin} onEnd={p.onEnd} />
      <p className="ed-note">To change the sound: click one in the Sounds tab, then “Use” here. The preview shows the move and plays its sound; the motion blur is only in the render.</p>
      <div className="ed-sub">Keep it, spread it</div>
      <div className="ed-combo-save">
        <input className="ed-input" placeholder="Name for my combo" aria-label="Name for my combo" value={name} maxLength={40} onChange={(e) => setName(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && keep()} />
        <button className="btn" disabled={!name.trim()} onClick={keep}>
          Save combo
        </button>
      </div>
      {kept && (
        <p className="ed-note" role="status">
          ✓ “{kept}” is under My combos in the Transitions tab.
        </p>
      )}
      <div className="ed-btns">
        <button className="btn" disabled={p.cuts < 2} onClick={p.onAll} title="Puts this same transition on every shot change. Ctrl+Z takes it back.">
          Apply to all {p.cuts} shot changes
        </button>
        <button className="btn" onClick={() => p.onSeek(Math.max(0, p.at - 1))} title="Puts the playhead a second before it">
          Go to it
        </button>
        <button className="btn" onClick={p.onDelete}>
          ✕ Delete
        </button>
      </div>
    </Card>
  )
}

/** One caption word, put right by hand: its spelling, whether it is a stress word, or not drawn at all. Its timing
 *  stays the voice's. Part of the plan, so Undo works and it is in the video after Save & re-render. */
function WordCard(p: { word: CaptionWord; fix: EditCaption | undefined; onChange: (f: Partial<EditCaption> | null) => void; onSeek: (t: number) => void }): ReactElement {
  const { word, fix } = p
  const shown = fix?.text ?? word.text
  const [draft, setDraft] = useState(shown)
  useEffect(() => setDraft(shown), [shown, word.c, word.w])
  const stress = fix?.stress ?? word.stress
  const hide = fix?.hide ?? false
  const keep = (): void => {
    const text = draft.trim().toUpperCase()
    if (!text) return setDraft(shown)
    if (text !== shown) p.onChange({ text: text === word.text ? null : text })
  }
  return (
    <Card title="Caption word" side={<span className="mono small">{word.start.toFixed(2)} s</span>}>
      <div className="ed-kv">
        <span>The voice says</span>
        <span>{word.text}</span>
      </div>
      <label className="ed-sub" htmlFor="ed-capword">Drawn as</label>
      <input
        id="ed-capword"
        className="ed-input"
        value={draft}
        maxLength={CAPTION_TEXT_MAX}
        disabled={hide}
        spellCheck={false}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={keep}
        onKeyDown={(e) => {
          if (e.key === 'Enter') e.currentTarget.blur()
        }}
      />
      <button type="button" className="ed-switch" role="switch" aria-checked={stress} disabled={hide} onClick={() => p.onChange({ stress: !stress === word.stress ? null : !stress })}>
        <span className="ed-switch-box">{stress ? '✓' : ''}</span>
        Stress word (larger, warm yellow): <b>{stress ? 'On' : 'Off'}</b>
      </button>
      <button type="button" className="ed-switch" role="switch" aria-checked={hide} onClick={() => p.onChange({ hide: !hide })}>
        <span className="ed-switch-box">{hide ? '✓' : ''}</span>
        Hide this word: <b>{hide ? 'Hidden' : 'Shown'}</b>
      </button>
      <div className="ed-btns">
        <button className="btn" onClick={() => p.onSeek(word.start)}>
          Go to it
        </button>
        <button className="btn" disabled={!fix} onClick={() => p.onChange(null)} title="Draws the word again exactly as the voice track has it">
          Back to automatic
        </button>
      </div>
      <p className="ed-note">{fix ? '✎ Changed by hand. ' : ''}Only the caption changes, never the voice. The preview shows it now; the video has it after Save &amp; re-render. To change what is said, use the Voice tab.</p>
    </Card>
  )
}

export const Inspector = memo(function Inspector(p: {
  jobId: number
  plan: EditPlan
  sel: Sel
  shots: Shot[]
  spans: { start: number; end: number }[]
  moved: number[]
  /** What the check of the video found, for the shot cards. */
  issues: QcIssue[]
  words: CaptionWord[]
  dur: number
  lib: Map<string, SfxItem>
  tracks: MusicTrack[]
  hasMusicFolder: boolean
  hotName: string | null
  /** The sound selected in the Sounds tab, for a transition's "Use". */
  hot: SfxItem | null
  shotBusy: boolean
  shotProblem: string
  lastMove: { shot: number; src: number; at: number } | null
  onSound: (id: string, f: Partial<EditSound>, live?: boolean) => void
  onZoom: (id: string, f: Partial<EditZoom>, live?: boolean) => void
  onTransition: (id: string, f: Partial<EditTransition>, live?: boolean) => void
  onAllTransition: (id: string) => void
  onComboSaved: () => void
  onMusic: (f: Partial<EditMusic>, live?: boolean) => void
  onWhoosh: (on: boolean) => void
  onBegin: () => void
  onEnd: () => void
  onSwap: () => void
  onSeek: (t: number) => void
  onDelete: () => void
  onMoveShot: (shot: number, src: number, at: number, undo?: boolean) => void
  onSlideShot: (shot: number, focus: number | null) => void
  onOwnShot: (shot: number) => void
  onCaption: (word: CaptionWord, f: Partial<EditCaption> | null) => void
}): ReactElement {
  const { plan, sel } = p
  const sound = sel?.kind === 'sound' ? plan.sounds.find((s) => s.id === sel.id) : undefined
  const zoom = sel?.kind === 'zoom' ? plan.zooms.find((z) => z.id === sel.id) : undefined
  const shot = sel?.kind === 'shot' ? p.shots[sel.i] : undefined
  const trans = sel?.kind === 'transition' ? plan.transitions.find((t) => t.id === sel.id) : undefined
  const word = sel?.kind === 'word' ? p.words.find((x) => x.c === sel.c && x.w === sel.w) : undefined
  // A zoom may grow until the next zoom starts, or the end.
  const room: [number, number] = zoom ? [Math.max(0, ...plan.zooms.filter((z) => z.t1 <= zoom.t0).map((z) => z.t1)), Math.min(p.dur, ...plan.zooms.filter((z) => z.t0 >= zoom.t1).map((z) => z.t0))] : [0, p.dur]
  return (
    <aside className="ed-insp" aria-label="Details">
      {word ? (
        <WordCard key={`${word.c}-${word.w}`} word={word} fix={fixOf(word, plan.captions)} onChange={(f) => p.onCaption(word, f)} onSeek={p.onSeek} />
      ) : trans ? (
        <TransitionCard key={trans.id} tr={trans} at={p.spans[trans.cut]?.start ?? 0} cuts={Math.max(0, p.shots.length - 1)} item={trans.sound ? p.lib.get(trans.sound) : undefined} hot={p.hot} onChange={(f, live) => p.onTransition(trans.id, f, live)}
          onBegin={p.onBegin} onEnd={p.onEnd} onSeek={p.onSeek} onDelete={p.onDelete} onAll={() => p.onAllTransition(trans.id)} onSaved={p.onComboSaved} />
      ) : sound ? (
        <SoundCard s={sound} item={p.lib.get(sound.sound)} words={p.words} dur={p.dur} hotName={p.hotName} onChange={(f, live) => p.onSound(sound.id, f, live)} onBegin={p.onBegin} onEnd={p.onEnd} onSwap={p.onSwap} onSeek={p.onSeek} onDelete={p.onDelete} />
      ) : zoom ? (
        <ZoomCard z={zoom} room={room} onChange={(f, live) => p.onZoom(zoom.id, f, live)} onBegin={p.onBegin} onEnd={p.onEnd} onSeek={p.onSeek} onDelete={p.onDelete} />
      ) : shot && sel?.kind === 'shot' ? (
        <ShotCard jobId={p.jobId} i={sel.i} shot={shot} span={p.spans[sel.i] ?? shot} changed={p.moved.includes(sel.i)} count={p.shots.length} busy={p.shotBusy} problem={p.shotProblem} issues={p.issues.filter((it) => it.shot === sel.i)} lastMove={p.lastMove} onMove={p.onMoveShot} onSlide={p.onSlideShot} onOwn={p.onOwnShot} />
      ) : (
        <Card title="Nothing selected">
          <div className="ed-help">
            <p>Double-click a sound on the left to put it at the playhead, or drag it onto the Sounds lane.</p>
            <p><kbd>Z</kbd> adds a zoom at the playhead. Pause to aim it on the preview.</p>
            <p>Click a shot on the timeline to swap its footage or slide it earlier or later. Drag the line between two shots to move the change; <kbd>S</kbd> cuts the shot under the playhead in two.</p>
            <p>Click a caption word on the Words lane to fix its spelling, stress it, or hide it.</p>
            <p>Transitions tab: drag a push, dissolve or zoom onto a shot change. Voice tab: change what a clip says.</p>
            <p>Click a sound or a zoom to change it here. <kbd>Del</kbd> removes it.</p>
          </div>
        </Card>
      )}
      <MusicCard music={plan.music} tracks={p.tracks} hasFolder={p.hasMusicFolder} onChange={p.onMusic} onBegin={p.onBegin} onEnd={p.onEnd} />
      <Card title="Shot changes">
        <button type="button" className="ed-switch" role="switch" aria-checked={plan.whoosh_on_cuts} onClick={() => p.onWhoosh(!plan.whoosh_on_cuts)}>
          <span className="ed-switch-box">{plan.whoosh_on_cuts ? '✓' : ''}</span>
          Whoosh on every shot change: <b>{plan.whoosh_on_cuts ? 'On' : 'Off'}</b>
        </button>
        <p className="ed-note">
          When on, the render adds a quiet whoosh each time the picture changes to the next shot ({Math.max(0, p.shots.length - 1)} times in this Short). It is not heard in this preview. A shot change with a transition plays the transition's own sound instead.
        </p>
      </Card>
    </aside>
  )
})

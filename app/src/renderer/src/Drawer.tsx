import { useEffect, useId, useMemo, useRef, useState, type CSSProperties, type ReactElement, type ReactNode, type Ref } from 'react'
import { type Brief, api, audioUrl, coverUrl, frameUrl, masterUrl, qcOpen, videoUrl, QC_NOTES, type Chunk, type CoverColor, type CoverFont, type CoverStyle, type CoverView, type Job, type JobAction, type JobDetail, type OwnChoice, type QcIssue, type State } from './api'
import { StatusPill, editsNotInVideo, performance, rerenderFailure } from './App'
import { EditButton, openAt } from './editor/Editor'
import { RestartButton } from './RestartDialog'
import { SourceButton, SourceFrame } from './Source'
import { RetryLine, retryOf, triesUsed } from './retry'

const words = (s: string): string[] =>
  s
    .toLowerCase()
    .replace(/[^a-z0-9' ]/g, ' ')
    .split(/\s+/)
    .filter(Boolean)

/** Share of the rewrite's words that also appear in the source. A gauge for the 30% rewrite, never a gate. */
export function matchPercent(source: string, rewrite: string): number {
  const src = new Set(words(source))
  const rw = words(rewrite)
  return rw.length ? Math.round((100 * rw.filter((w) => src.has(w)).length) / rw.length) : 0
}

/** A played clip stands in the script as a block of its own, `[clip 1] Who: “words”`: it is never voiced. */
const CLIP_BLOCK = /^\[clip (\d+)\]/i
/** A played clip in the source view (the engine writes it this way). */
const CLIP_LINE = /^▶ Clip/

/** The script's spoken blocks: everything between blank lines that is not a played clip. */
export function spokenBlocks(script: string): string[] {
  return script
    .replace(/\r\n/g, '\n')
    .split(/\n\s*\n/)
    .map((b) => b.trim().replace(/\s+/g, ' '))
    .filter((b) => b && !CLIP_BLOCK.test(b))
}

/** The match gauge, the engine's way (`rewrite.gauge`): each rewritten beat against the source beat it rewrites,
 *  over the whole script. Paragraphs added from research and played clips are not part of it. While the text still
 *  has the blocks of the last model draft, `blocks` says which source beat each one rewrites; text changed by hand
 *  is matched block by block to the source beat it shares most words with. */
export function beatMatch(sourceBeats: string[], script: string, blocks?: { kind: string; from?: number[] }[]): number {
  const src = sourceBeats.filter((b) => b.trim() && !CLIP_LINE.test(b))
  const said = spokenBlocks(script)
  const mine = (blocks ?? []).filter((b) => b.kind !== 'clip')
  const pairs: [string, string][] =
    mine.length && mine.length === said.length
      ? mine.flatMap((b, i): [string, string][] => (b.kind === 'beat' ? [[(b.from ?? []).map((n) => src[n - 1] ?? '').join(' '), said[i]]] : []))
      : said.map((t): [string, string] => [src.reduce((best, s) => (matchPercent(s, t) > matchPercent(best, t) ? s : best), src[0] ?? ''), t])
  let hit = 0
  let total = 0
  for (const [source, t] of pairs) {
    const set = new Set(words(source))
    const rw = words(t)
    hit += rw.filter((w) => set.has(w)).length
    total += rw.length
  }
  return total ? Math.round((100 * hit) / total) : 0
}

const MODE_WORDS: Record<string, string> = {
  keep: 'The source already fits 70 to 90 s, so it was rewritten at its own length.',
  present: 'The source is one person’s reaction to a piece of news, or a skit, so this script presents what it is about instead: no opinion taken over, none of the creator’s own picture or sound. The match figure is low on purpose.',
  tighten: 'The source runs long, so it was tightened: same story, the least important beats cut or merged. Nothing was added.',
  expand: 'The source runs short, so real, sourced context was added to it. Its own beats were not stretched.'
}
const IDEA_WORDS = 'This Short is made from your idea, not from a source Short: every fact in it comes from the research listed below. The match figure does not apply.'

const secs = (n: number): string => n.toFixed(1)
const count = (n: number, one: string, many = `${one}s`): string => `${n} ${n === 1 ? one : many}`
const credits = (n: number): string => n.toLocaleString('en-US', { maximumFractionDigits: 1 })

// ---- Sections ---------------------------------------------------------------------------------------------------
// Everything in the panel except the video and the stuck/retry notice sits in a section that folds shut to one line
// (its name and a summary of what is inside).

type SecId = 'script' | 'voice' | 'shots' | 'check' | 'post' | 'popups' | 'costs' | 'history'

/** Sections opened by hand and not closed since. Kept by section name for the session, not per job: open "Shots"
 *  once and it is open on every job until it is closed again. */
const keptOpen = new Set<SecId>()

/** THE RULE for what starts open.
 *  A job with a video: nothing. The video and its buttons are the point; every section is one click away.
 *  A job without one: the single section that matters for where it is.
 *    stuck, or waiting to be tried again -> History (what each try did; the reason itself is in the notice on top)
 *    Scan, Breakdown, Script             -> Script
 *    Voice, Master                       -> Voice
 *    Shot plan, Footage, Assemble, later -> Shots and footage
 *  On top of that: whatever was opened by hand this session (see keptOpen), and Script when the panel was opened
 *  with a card's "Edit script". Closing the section that opened by itself holds for this panel only. */
function startsOpen(job: Job, stageKey: string, hasVideo: boolean): SecId | null {
  if (hasVideo) return null
  if (job.status === 'stuck' || retryOf(job)) return 'history'
  if (stageKey === 'voice' || stageKey === 'master') return 'voice'
  if (stageKey === 'scan' || stageKey === 'breakdown' || stageKey === 'script') return 'script'
  return 'shots'
}

/** One fold. A real button, so Enter and Space work; open or shut is told by the arrow and aria-expanded. */
/** A button that puts text on the clipboard and says so for a moment. */
function CopyButton(props: { text: string; label?: string }): ReactElement {
  const [done, setDone] = useState(false)
  return (
    <button
      className="btn"
      type="button"
      onClick={() => {
        navigator.clipboard.writeText(props.text).then(
          () => {
            setDone(true)
            window.setTimeout(() => setDone(false), 1500)
          },
          () => undefined
        )
      }}
    >
      {done ? '✓ Copied' : (props.label ?? 'Copy')}
    </button>
  )
}

const AUTO_STYLE: CoverStyle = { scale: 1, shift: 0, front: false, fonts: ['auto', 'auto'], colors: ['auto', 'auto'] }
const COVER_FONTS: [CoverFont, string][] = [
  ['auto', 'Automatic'],
  ['brush', 'Brush (the jagged one)'],
  ['clean', 'Clean block letters']
]
const COVER_COLORS: [CoverColor, string][] = [
  ['auto', 'Automatic'],
  ['white', 'White'],
  ['crimson', 'Crimson (red)'],
  ['yellow', 'Yellow'],
  ['black', 'Black, white edge']
]
const styleOf = (c: CoverView): CoverStyle => ({ ...AUTO_STYLE, ...(c.style ?? {}), fonts: [...(c.style?.fonts ?? []), 'auto', 'auto'].slice(0, 2) as CoverFont[], colors: [...(c.style?.colors ?? []), 'auto', 'auto'].slice(0, 2) as CoverColor[] })

/** Change a cover's text: its words, size, place, fonts and colours. It is redrawn on the picture already bought, so it costs nothing. */
function CoverWords(props: { cover: CoverView; locked: boolean; save: (lines: string[], punch: number, style: CoverStyle) => Promise<void> }): ReactElement {
  const now = JSON.stringify([props.cover.lines, props.cover.punch ?? 2, styleOf(props.cover)])
  const [top, setTop] = useState(props.cover.lines[0] ?? '')
  const [bottom, setBottom] = useState(props.cover.lines.slice(1).join(' '))
  const [punch, setPunch] = useState(props.cover.punch ?? 2)
  const [look, setLook] = useState<CoverStyle>(styleOf(props.cover))
  const [saving, setSaving] = useState(false)
  const group = useId()
  useEffect(() => {
    setTop(props.cover.lines[0] ?? '')
    setBottom(props.cover.lines.slice(1).join(' '))
    setPunch(props.cover.punch ?? 2)
    setLook(styleOf(props.cover))
  }, [now])
  if (!props.cover.editable) return <div className="small post-note">To change the text on this cover, make it again: its picture was made before the text could be changed.</div>
  const both = !!top.trim() && !!bottom.trim()
  const lines = [top.trim(), bottom.trim()].filter(Boolean)
  const accent = both ? punch : 1
  // A one-line cover made from the bottom box takes that box's font and colour.
  const pick = <T,>(v: T[]): T[] => (both || top.trim() ? v : [v[1], v[0]])
  const sent: CoverStyle = { ...look, fonts: pick(look.fonts), colors: pick(look.colors) }
  const same = JSON.stringify([lines, accent, sent]) === now
  const plain = JSON.stringify(look) === JSON.stringify(AUTO_STYLE)
  const go = (): void => {
    setSaving(true)
    void props.save(lines, accent, sent).finally(() => setSaving(false))
  }
  const setAt = <K extends 'fonts' | 'colors'>(key: K, i: number, v: CoverStyle[K][number]): void =>
    setLook((s) => ({ ...s, [key]: s[key].map((x, k) => (k === i ? v : x)) }))
  const row = (n: 1 | 2, value: string, set: (v: string) => void): ReactElement => (
    <div className="cw-line">
      <div className="cw-row">
        <input type="text" aria-label={n === 1 ? 'Top line' : 'Bottom line'} placeholder={n === 1 ? 'TOP LINE' : 'BOTTOM LINE (optional)'} maxLength={14} value={value} onChange={(e) => set(e.target.value.toUpperCase())} />
        <label className="small">
          <input type="radio" name={group} checked={punch === n} onChange={() => setPunch(n)} /> accent line
        </label>
      </div>
      <div className="cw-row">
        <label className="small">
          Font
          <select aria-label={`${n === 1 ? 'Top' : 'Bottom'} line font`} value={look.fonts[n - 1]} onChange={(e) => setAt('fonts', n - 1, e.target.value as CoverFont)}>
            {COVER_FONTS.map(([v, name]) => (
              <option key={v} value={v}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label className="small">
          Colour
          <select aria-label={`${n === 1 ? 'Top' : 'Bottom'} line colour`} value={look.colors[n - 1]} onChange={(e) => setAt('colors', n - 1, e.target.value as CoverColor)}>
            {COVER_COLORS.map(([v, name]) => (
              <option key={v} value={v}>
                {name}
              </option>
            ))}
          </select>
        </label>
      </div>
    </div>
  )
  return (
    <div className="cover-words">
      <div className="post-h">Change the text (free)</div>
      {row(1, top, setTop)}
      {row(2, bottom, setBottom)}
      <div className="small post-note">Up to 14 characters a line. Both lines are drawn the same width, so a shorter line is drawn bigger. Automatic colour is white, with the accent line in crimson with a white edge.</div>
      <label className="cw-slide small">
        <span>Size: {Math.round(look.scale * 100)}% of automatic</span>
        <input type="range" aria-label="Text size" min={50} max={140} step={5} value={Math.round(look.scale * 100)} onChange={(e) => setLook((s) => ({ ...s, scale: Number(e.target.value) / 100 }))} />
      </label>
      <label className="cw-slide small">
        <span>Position: {look.shift === 0 ? 'automatic' : `${Math.abs(look.shift)} px ${look.shift < 0 ? 'higher' : 'lower'}`}</span>
        <input type="range" aria-label="Text position, left is higher" min={-400} max={400} step={20} value={look.shift} onChange={(e) => setLook((s) => ({ ...s, shift: Number(e.target.value) }))} />
      </label>
      <label className="cw-check small">
        <input type="checkbox" checked={look.front} onChange={(e) => setLook((s) => ({ ...s, front: e.target.checked }))} /> Text in front of the subject (not behind it)
      </label>
      {(props.cover.others ?? []).length > 0 && (
        <div className="cw-others">
          <span className="small">Other words considered:</span>
          {(props.cover.others ?? []).map((o) => (
            <button
              className="btn again"
              type="button"
              key={o.join('/')}
              onClick={() => {
                setTop(o[0] ?? '')
                setBottom(o.slice(1).join(' '))
                setPunch(2)
              }}
            >
              {o.join(' / ')}
            </button>
          ))}
        </div>
      )}
      <div className="post-act cw-act">
        <button className="btn" type="button" disabled={props.locked || saving || same || lines.length === 0} onClick={go}>
          {saving ? 'Redrawing…' : 'Redraw the cover'}
        </button>
        <button className="btn again" type="button" disabled={saving || plain} onClick={() => setLook(AUTO_STYLE)}>
          Back to automatic size, place, fonts and colours
        </button>
      </div>
    </div>
  )
}

function Section(props: { id: SecId; title: string; summary: string; open: boolean; toggle: (id: SecId) => void; head?: Ref<HTMLButtonElement>; children: ReactNode }): ReactElement {
  const { id, open } = props
  return (
    <section className={`dr-sec ${open ? 'open' : ''}`} data-sec={id}>
      <h4>
        <button className="dr-sec-h" type="button" ref={props.head} aria-expanded={open} aria-controls={`dr-sec-${id}`} onClick={() => props.toggle(id)}>
          <span className="dr-caret" aria-hidden="true">
            {open ? '▾' : '▸'}
          </span>
          <span className="dr-sec-n">{props.title}</span>
          <span className="dr-sec-s">{props.summary}</span>
        </button>
      </h4>
      {open && (
        <div className="dr-sec-b" id={`dr-sec-${id}`}>
          {props.children}
        </div>
      )}
    </section>
  )
}

export function Drawer(props: {
  id: number
  state: State
  focusScript: boolean
  /** Another question is on top of the panel (approve with edits not rendered): take no keys or clicks meanwhile. */
  blocked: boolean
  act: (id: number, a: JobAction, own?: OwnChoice, brief?: Brief) => void
  /** Approve the job, asking first when its video lacks its edits. */
  approve: (id: number) => void
  /** Open this job's Short in the editor. */
  onEdit: (id: number) => void
  onError: (msg: string) => void
  onClose: () => void
}): ReactElement | null {
  const { id, state, onClose, onError, blocked } = props
  const job = state.jobs.find((j) => j.id === id)
  const [detail, setDetail] = useState<JobDetail | null>(null)
  const [coverAsk, setCoverAsk] = useState<string | null>(null) // what is typed in the cover's direction box; null = untouched, the kept one shows
  const [text, setText] = useState<string | null>(null)
  const [playing, setPlaying] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  /** This panel's own open/shut choices, on top of the rule and of what is kept open for the session. */
  const [mine, setMine] = useState<Partial<Record<SecId, boolean>>>(props.focusScript ? { script: true } : {})
  const [allHistory, setAllHistory] = useState(false)
  /** Height of the space under the header, which the player fills. */
  const [room, setRoom] = useState(0)
  const [withSource, setWithSource] = useState(() => {
    try {
      return localStorage.getItem('dr-source-view') !== '0'
    } catch {
      return true
    }
  })
  const area = useRef<HTMLTextAreaElement>(null)
  const scriptHead = useRef<HTMLButtonElement>(null)
  const panel = useRef<HTMLElement>(null)
  const split = useRef<HTMLDivElement>(null)
  const player = useRef<HTMLAudioElement | null>(null)
  const saveTimer = useRef<ReturnType<typeof setTimeout>>(undefined)
  const dirty = useRef(false)
  /** The text in the box right now (state lags a render behind; a click handler needs the truth). */
  const latest = useRef<string | null>(null)
  /** Saves go to the engine one at a time, in the order typed, so an older save can never land on top of a newer one. */
  const sending = useRef<{ text: string; done: Promise<void> } | null>(null)

  // Refetch when the job moves, and keep polling while a chunk is generating.
  const sig = job ? `${job.stage}|${job.status}` : 'gone'
  const generating = (detail?.chunks.some((c) => c.status === 'generating') ?? false) || (detail?.master?.building ?? false) || (detail?.publish?.making ?? false)
  useEffect(() => {
    let live = true
    const load = (): void => {
      api
        .job(id)
        .then((d) => {
          if (!live) return
          setDetail(d)
          if (!dirty.current) setText(d.script.text)
        })
        .catch((e: Error) => live && onError(e.message))
    }
    if (sig !== 'gone') load()
    const iv = generating ? setInterval(load, 600) : undefined
    return () => {
      live = false
      clearInterval(iv)
    }
  }, [id, sig, generating, onError])

  useEffect(() => {
    if (job === undefined) onClose()
  }, [job, onClose])
  useEffect(() => {
    if (blocked) return
    const onKey = (e: KeyboardEvent): void => {
      if (e.key === 'Escape') onClose()
    }
    addEventListener('keydown', onKey)
    return () => removeEventListener('keydown', onKey)
  }, [onClose, blocked])
  // Closing the drawer or switching job stops whatever is playing.
  useEffect(
    () => () => {
      player.current?.pause()
      player.current = null
    },
    [id]
  )
  // The keyboard moves into the panel when it opens (the board behind it is switched off meanwhile).
  useEffect(() => panel.current?.focus(), [])
  // "Edit script" on a card: the Script section is open (see `mine`) and the keyboard is in it, on the text when it
  // can be typed in, else on the section's own header.
  const loaded = detail !== null
  useEffect(() => {
    if (props.focusScript && loaded) (detail?.script.editable && area.current ? area.current : scriptHead.current)?.focus()
  }, [props.focusScript, loaded, detail?.script.editable])
  // Closing the panel does not wait out the half-second typing pause: whatever is unsaved goes to the engine at once.
  const flushOnClose = useRef<() => void>(() => undefined)
  useEffect(() => () => flushOnClose.current(), [])
  // The player is as tall as the room under the header (and under the notice, when there is one).
  const hasVideo = !!detail?.video
  useEffect(() => {
    const el = split.current
    if (!el) return
    const ro = new ResizeObserver(() => setRoom(el.clientHeight))
    ro.observe(el)
    setRoom(el.clientHeight)
    return () => ro.disconnect()
  }, [hasVideo])

  const match = useMemo(() => (detail ? beatMatch([detail.source.hook, ...detail.source.beats], text ?? '', detail.script.blocks) : 0), [detail, text])

  if (!job) return null
  const stage = state.stages[job.stage]
  /** Whether scripts stop for an OK: the engine sets the Script stage's `gate` to the setting. An older engine always stops. */
  const scriptGate = state.stages.find((s) => s.key === 'script')?.gate ?? true

  /** Send this text to the engine, after any save already on its way. Rejects if the engine refuses it. */
  const save = (v: string): Promise<void> => {
    const before = sending.current?.done.catch(() => undefined) ?? Promise.resolve()
    const done = before
      .then(() => api.saveScript(id, v))
      .then((d) => {
        // "Saved" only if this is still the text in the box: something typed while the save was on its way is not saved yet.
        if (latest.current === v) dirty.current = false
        setDetail(d)
      })
    sending.current = { text: v, done }
    // A save that failed is forgotten, so the next Approve tries again instead of repeating the old failure.
    done.catch(() => {
      if (sending.current?.done === done) sending.current = null
    })
    return done
  }
  const edit = (v: string): void => {
    setText(v)
    latest.current = v
    dirty.current = true
    clearTimeout(saveTimer.current)
    saveTimer.current = setTimeout(() => {
      saveTimer.current = undefined
      save(v).catch((e: Error) => onError(e.message))
    }, 500)
  }
  /** Stop the typing pause and make sure the engine holds exactly what is in the box. Rejects if that save fails. */
  const saveNow = (): Promise<void> => {
    clearTimeout(saveTimer.current)
    saveTimer.current = undefined
    const v = latest.current
    if (!dirty.current || v === null) return Promise.resolve()
    return sending.current?.text === v ? sending.current.done : save(v)
  }
  flushOnClose.current = () => {
    if (dirty.current) saveNow().catch((e: Error) => onError(e.message))
  }
  /** Approve and Rewrite act on the script the ENGINE holds, so the last thing typed is saved first. If that save fails, nothing
   *  is approved (approving spends voice credits on the text) and the reason is shown. */
  const afterSave = (action: 'approve' | 'rewrite'): void => {
    setBusy(true)
    saveNow()
      .then(
        () => {
          if (action === 'rewrite') dirty.current = false // the new draft may replace what is in the box
          props.act(id, action)
        },
        (e: Error) => onError(`Your latest changes could not be saved, so ${action === 'approve' ? 'the script was not approved' : 'no new rewrite was started'}. ${e.message}`)
      )
      .finally(() => setBusy(false))
  }
  const stopAudio = (): void => {
    player.current?.pause()
    player.current = null
  }
  const play = (c: Chunk): void => {
    const i = c.index
    stopAudio()
    if (playing === i) return setPlaying(null)
    setPlaying(i)
    if (!c.audio) {
      // A sample job has no audio; the button just shows the playing state.
      setTimeout(() => setPlaying((p) => (p === i ? null : p)), 2600)
      return
    }
    const a = new Audio(audioUrl(id, i, c.take))
    player.current = a
    const done = (): void => setPlaying((p) => (p === i ? null : p))
    a.onended = done
    a.onerror = () => {
      done()
      onError('That chunk could not be played.')
    }
    void a.play().catch(() => done())
  }
  const TRACK = -1 // the `playing` value that means the whole finished track
  const playTrack = (): void => {
    stopAudio()
    if (playing === TRACK || !detail?.master) return setPlaying(null)
    setPlaying(TRACK)
    const a = new Audio(masterUrl(id, Math.round(detail.master.seconds * 100)))
    player.current = a
    const done = (): void => setPlaying((p) => (p === TRACK ? null : p))
    a.onended = done
    a.onerror = () => {
      done()
      onError('The voice track could not be played.')
    }
    void a.play().catch(() => done())
  }
  /** Make (or make again) the titles, description, hashtags and covers; the panel then polls until they are there. */
  const makeKit = (): void => {
    api
      .action(id, 'kit', undefined, undefined, undefined, coverAsk ?? detail?.publish?.direction ?? '')
      .then(() => api.job(id))
      .then(setDetail)
      .catch((e: Error) => onError(e.message))
  }
  /** Show or hide one pop-up picture, or look for them all again; the video changes at the next render. */
  const setPopup = (body: { index: number; on: boolean } | { again: true }): void => {
    api
      .setPopup(id, body)
      .then(setDetail)
      .catch((e: Error) => onError(e.message))
  }
  const remaster = (): void => {
    stopAudio()
    setPlaying(null)
    api
      .action(id, 'remaster')
      .then(() => api.job(id))
      .then(setDetail)
      .catch((e: Error) => onError(e.message))
  }
  const regen = (i: number): void => {
    api
      .action(id, 'regen_chunk', i)
      .then(() => api.job(id))
      .then(setDetail)
      .catch((e: Error) => onError(e.message))
  }
  const remove = (): void => {
    // Nothing left to save to: drop any pending save rather than have it fail against a job that is gone.
    clearTimeout(saveTimer.current)
    saveTimer.current = undefined
    dirty.current = false
    props.act(id, 'remove')
  }

  const opensFirst = startsOpen(job, stage.key, hasVideo)
  const isOpen = (s: SecId): boolean => mine[s] ?? (keptOpen.has(s) || s === opensFirst)
  const toggle = (s: SecId): void => {
    const open = !isOpen(s)
    if (open) keptOpen.add(s)
    else keptOpen.delete(s)
    if (s === 'voice' && !open) {
      // Its Play buttons are folded away with it, so nothing is left playing with no way to stop it.
      stopAudio()
      setPlaying(null)
    }
    setMine((m) => ({ ...m, [s]: open }))
  }

  const retry = retryOf(job)
  const tries = job.status === 'stuck' ? (triesUsed(job) ?? (detail?.report ? 3 : null)) : null
  const atReview = stage.key === 'review' && job.status === 'waiting'
  const failed = rerenderFailure(job, stage)
  const reveal = window.shell?.reveal

  /** On top of everything, in plain words: why the job stopped (with Retry and the problem report), or that it is
   *  being tried again by itself. */
  const notice =
    job.status === 'stuck' ? (
      <div className="dr-notice stuck" role="status">
        <b>▲ {tries ? `Stopped after ${tries} tries` : 'This job stopped and needs you'}</b>
        {job.note && <p>{job.note}</p>}
        {detail?.report && (
          <p className="dr-report">
            <span>
              A problem report was saved: <span className="mono dr-path">{detail.report}</span>
            </span>
            {reveal && (
              <button className="btn" onClick={() => reveal(detail.report ?? '')}>
                Show in folder
              </button>
            )}
          </p>
        )}
        <div className="row">
          <button className="btn hot" onClick={() => props.act(id, 'retry')}>
            Retry
          </button>
          <span className="small dr-quiet">{tries ? `Retry starts a fresh count of ${tries} tries.` : 'Fix what it asks for, then press Retry.'}</span>
        </div>
      </div>
    ) : retry ? (
      <div className="dr-notice retry" role="status">
        <b>
          <RetryLine job={job} running={state.running} />
        </b>
        {job.note && <p>Why the last try failed: {job.note}</p>}
        <p className="small dr-quiet">Nothing to do: it is handling this by itself. If the last try fails too, it stops and a problem report is saved.</p>
      </div>
    ) : null

  // Pacing compares the narrator's beats only: played clips are in neither row, and a paragraph added from research
  // has no source beat to stand beside (its words show after the source's last beat).
  const srcBeats = detail ? [detail.source.hook, ...detail.source.beats].filter((b) => !CLIP_LINE.test(b)).map((b) => words(b).length) : []
  const myBeats = (() => {
    const said = spokenBlocks(text ?? '')
    const mine = (detail?.script.blocks ?? []).filter((b) => b.kind !== 'clip')
    if (!mine.length || mine.length !== said.length) return said.map((b) => words(b).length)
    const out = srcBeats.map(() => 0)
    mine.forEach((b, i) => {
      if (b.kind === 'beat' && b.from?.length && b.from[0] >= 1 && b.from[0] <= out.length) out[b.from[0] - 1] += words(said[i]).length
    })
    return out
  })()
  const tallest = Math.max(1, ...srcBeats, ...myBeats)

  /** The folds, in the order the job is made. */
  const sections = (d: JobDetail): ReactElement => {
    const nWords = words(text ?? '').length
    const ready = d.chunks.filter((c) => c.status === 'ready').length
    const voiced = job.stage >= 3 && d.chunks.length > 0
    const voiceSecs = d.master ? d.master.seconds : d.chunks.reduce((a, c) => a + (c.seconds ?? 0), 0)
    const subjects = new Set(d.shots.map((s) => s.subject).filter(Boolean)).size
    const noClip = d.shots.filter((s) => s.missing).length
    const standIns = d.shots.filter((s) => s.fallback).length
    const shown = allHistory ? d.history : d.history.slice(-12)
    return (
      <>
        <Section
          id="script"
          title="Script"
          head={scriptHead}
          open={isOpen('script')}
          toggle={toggle}
          summary={job.stage < 2 ? 'not written yet' : `${count(nWords, 'word')} · ${match}% match${d.script.editable ? ' · can be edited' : ''}`}
        >
          {job.stage < 2 ? (
            <div className="locked">The rewrite appears here once Breakdown finishes.</div>
          ) : (
            <>
              {/* Says what the script is waiting for, which depends on the "Stop for my OK" setting. */}
              {job.stage === 2 && job.status === 'waiting' && (
                <p className="dr-say">! Waiting for your OK. Read it, change anything you like, then press Approve script: that is when its voice is made.</p>
              )}
              {job.stage === 2 && job.status !== 'waiting' && job.status !== 'stuck' && !retry && !scriptGate && (
                <p className="dr-say quiet">This script goes on to Voice by itself as soon as it is written and passes its checks. To read each one first, turn on “Stop for my OK on each script” in Settings.</p>
              )}
              {d.script.mode && (
                <p className="dr-say quiet">
                  {job.idea ? IDEA_WORDS : MODE_WORDS[d.script.mode]}
                  {d.script.seconds ? ` It should run about ${Math.round(d.script.seconds)} s when voiced.` : ''}
                </p>
              )}
              {d.research?.note && <p className="dr-say">▼ {d.research.note}</p>}
              <div className="src">
                <span className="lbl">{job.idea ? 'Your idea' : 'Source transcript'}</span>
                <br />
                <mark>{d.source.hook}</mark> {d.source.beats.join(' ')}
              </div>
              <label className="lbl field" htmlFor="rewrite">
                Your rewrite · first line is the hook · blank line between beats · {d.script.editable ? 'editable until Voice starts' : 'locked'}
              </label>
              <textarea id="rewrite" ref={area} readOnly={!d.script.editable} value={text ?? ''} onChange={(e) => edit(e.target.value)} />
              <div className="row gauge">
                <span className="lbl">Match to source</span>
                <b className="mono">{match}%</b>
                <span style={{ flex: 1 }} />
                <span className="lbl" title="Each rewritten beat is compared with the source beat it rewrites. Paragraphs added from research and played clips are not counted.">
                  target 60 to 80% · beat by beat
                </span>
              </div>
              <div className="meter">
                <div className="fill" style={{ width: `${match}%` }} />
                <div className="band" />
              </div>
              <div className="row gauge">
                <span className="lbl">Pacing, words per beat</span>
                <span style={{ flex: 1 }} />
                <span className="lbl key">
                  <i className="swatch src" /> outline: source · <i className="swatch mine" /> solid: yours
                </span>
              </div>
              <div className="beats">
                {srcBeats.map((n, i) => (
                  <div key={i}>
                    <i className="src" style={{ height: Math.round((40 * n) / tallest) }} />
                    <i className="mine" style={{ height: Math.round((40 * (myBeats[i] ?? 0)) / tallest) }} />
                  </div>
                ))}
              </div>
              {!!d.research?.facts.length && (
                <div className="added">
                  <span className="lbl">
                    Added from research · {count(d.research.facts.length, 'fact')}
                    {d.research.added_seconds > 0 ? ` · about ${Math.round(d.research.added_seconds)} s` : ''} · ${d.research.cost.toFixed(3)}
                  </span>
                  <ol>
                    {d.research.facts.map((f, i) => (
                      <li key={i}>
                        {f.text}{' '}
                        <a href={f.source_url} target="_blank" rel="noreferrer" title={f.source_url}>
                          Source: {f.source_title || f.source_url} ↗
                        </a>{' '}
                        <span className="mono small">{f.source_date ? `· published ${f.source_date}` : '· date unknown'}</span>
                      </li>
                    ))}
                  </ol>
                </div>
              )}
              {!!d.clips?.length && (
                <div className="added">
                  <span className="lbl">Played clips · these keep their own picture and sound and are never voiced</span>
                  <ol>
                    {d.clips.map((c, i) => (
                      <li key={i}>
                        <b>
                          {c.from === 'original' ? '✓ Original found' : c.from === 'narrated' ? '✎ Find this clip: it could not be played, so the voice says it' : '✎ Find and replace this clip'}
                        </b>{' '}
                        · {c.from === 'narrated' ? 'in the source Short at' : c.in_video === false ? 'in the source Short at' : 'plays at'} {secs(c.start)} to {secs(c.end)} s · {c.who || 'speaker not named'}: “{c.said}”
                        {c.from === 'source_short' && ' · taken from the source Short itself, with no credit added.'}
                        {c.from === 'original' && c.found_url && (
                          <>
                            {' '}
                            <a href={c.found_url} target="_blank" rel="noreferrer" title={c.found_url}>
                              Where it was found ↗
                            </a>
                          </>
                        )}
                      </li>
                    ))}
                  </ol>
                </div>
              )}
              {job.stage === 2 && (
                <div className="row actions">
                  {job.status === 'waiting' && (
                    <button className="btn hot" disabled={busy} onClick={() => afterSave('approve')}>
                      Approve script
                    </button>
                  )}
                  <button className="btn" disabled={busy} onClick={() => afterSave('rewrite')}>
                    Rewrite again
                  </button>
                </div>
              )}
            </>
          )}
        </Section>

        <Section
          id="voice"
          title="Voice"
          open={isOpen('voice')}
          toggle={toggle}
          summary={
            !voiced
              ? 'not made yet'
              : [
                  count(d.chunks.length, 'chunk'),
                  ready < d.chunks.length ? `${ready} ready` : '',
                  voiceSecs > 0 ? `${Math.round(voiceSecs)} s` : '',
                  d.credits > 0 ? `${credits(d.credits)} credits` : '',
                  d.master?.stale ? '▲ track out of date' : ''
                ]
                  .filter(Boolean)
                  .join(' · ')
          }
        >
          <p className="dr-say quiet">{d.voice}</p>
          {!voiced ? (
            <div className="locked">
              Audio chunks appear here {scriptGate ? 'after you approve the script' : 'once the script is written'}. Each one can be played and regenerated on its own.
            </div>
          ) : (
            <>
              {d.chunks.map((c) => (
                <div className="chunk" key={c.index}>
                  <button className={`play ${playing === c.index ? 'on' : ''}`} aria-label={`Play chunk ${c.index + 1}`} disabled={c.status !== 'ready'} onClick={() => play(c)}>
                    {playing === c.index ? '❚❚' : '▶'}
                  </button>
                  <div>
                    <p>{c.text}</p>
                    {c.note && <p className="warn">▲ {c.note}</p>}
                    {c.status === 'ready' && c.trimmed !== null && (
                      <p className="trim">{c.trimmed > 0 ? `Opening blip cut: ${(c.trimmed / 1000).toFixed(2)} s removed` : 'No opening blip found, nothing cut'}</p>
                    )}
                    {c.status === 'ready' ? (
                      <div className="wave">
                        {Array.from({ length: 28 }, (_, k) => (
                          <i key={k} style={{ height: 4 + ((k * 7 + (c.index + c.take) * 13) % 12) }} />
                        ))}
                      </div>
                    ) : (
                      <div className="prog">
                        <span style={{ width: `${c.progress}%` }} />
                      </div>
                    )}
                  </div>
                  <div className="side">
                    <div className="mono">{c.status === 'ready' ? `take ${c.take}${c.seconds ? ` · ${c.seconds.toFixed(1)}s` : ''}` : c.status}</div>
                    <button className="btn" disabled={c.status === 'generating'} onClick={() => regen(c.index)}>
                      Regenerate
                    </button>
                  </div>
                </div>
              ))}
              {d.master && (
                <div className="row actions">
                  {d.master.audio && (
                    <button className={`play ${playing === TRACK ? 'on' : ''}`} aria-label="Play the full voice track" disabled={d.master.building} onClick={playTrack}>
                      {playing === TRACK ? '❚❚' : '▶'}
                    </button>
                  )}
                  <span className="pill done">{d.master.building ? 'Rebuilding…' : '✓ Mastered'}</span>
                  <span className="mono small">
                    {d.master.lufs.toFixed(1)} LUFS · peak {d.master.peak.toFixed(1)} dB · {secs(d.master.seconds)} s
                  </span>
                  {d.master.stale && !d.master.building && (
                    <>
                      <span className="warn-inline">▲ A chunk changed since this track was built</span>
                      <button className="btn hot" onClick={remaster}>
                        Rebuild track
                      </button>
                    </>
                  )}
                </div>
              )}
            </>
          )}
        </Section>

        <Section
          id="shots"
          title="Shots and footage"
          open={isOpen('shots')}
          toggle={toggle}
          summary={
            d.shots.length === 0
              ? 'not planned yet'
              : [count(d.shots.length, 'shot'), subjects ? count(subjects, 'subject') : '', standIns ? count(standIns, 'stand-in') : '', noClip ? `▲ ${noClip} with no clip` : ''].filter(Boolean).join(' · ')
          }
        >
          {d.shots.length === 0 ? (
            <div className="locked">The shot list appears here once the voice track is mastered.</div>
          ) : (
            <>
            {d.games && <div className="small note">{d.games}</div>}
            {d.shots.map((s, i) => (
              <div className="shot" key={i}>
                <span className="mono time">
                  {secs(s.start)} – {secs(s.end)} s
                </span>
                <div>
                  {s.what}
                  {s.missing && ' · no clip found'}
                  <br />
                  {s.subject && <span className="tag">About: {s.subject}</span>}
                  {s.role === 'comparison' && <span className="tag">{s.fallback || s.missing ? '▲ Comparison: wrong game shown' : 'Comparison'}</span>}
                  {s.role === 'list' && <span className="tag">On the list</span>}
                  {s.fallback && <span className="tag credit">Stand-in: {s.fallback} footage</span>}
                  <span className="tag">{s.source}</span>
                  {s.credit && <span className="tag credit">On-screen tag: {s.credit}</span>}
                </div>
              </div>
            ))}
            </>
          )}
        </Section>

        {d.publish && (
          <Section
            id="post"
            title="Title, description and cover"
            open={isOpen('post')}
            toggle={toggle}
            summary={d.publish.making ? 'being made…' : d.publish.made ? `${count(d.publish.titles.length, 'title')} · ${d.publish.covers.length ? 'cover' : 'no cover'}` : d.publish.error ? '▲ could not be made' : 'not made yet'}
          >
            {d.publish.error && <div className="small post-err">▲ {d.publish.error}</div>}
            {!d.publish.made && !d.publish.making && <div className="locked">Made by itself when the Short is approved. Or make them now: a few cents for the words, and {d.publish.service === 'OpenRouter' ? 'about 15 cents on OpenRouter' : 'about 4.5 Higgsfield credits'} for the generated cover picture.</div>}
            {d.publish.made > 0 && (
              <>
                <div className="post-h">Titles</div>
                {d.publish.titles.map((t) => (
                  <div className="post-row" key={t}>
                    <span>{t}</span>
                    <CopyButton text={t} />
                  </div>
                ))}
                <div className="post-h">Description and hashtags</div>
                <div className="post-row top">
                  <span>
                    {d.publish.description}
                    <br />
                    <span className="post-tags">{d.publish.hashtags.join(' ')}</span>
                  </span>
                  <CopyButton text={`${d.publish.description}\n\n${d.publish.hashtags.join(' ')}`} />
                </div>
                <div className="post-h">Cover</div>
                {d.publish.covers.length === 0 ? (
                  <div className="locked">No cover was made. The reason is at the top of this section.</div>
                ) : (
                  <div className="post-covers">
                    {d.publish.covers.map((c, k) => (
                      <figure key={k}>
                        <img src={coverUrl(id, k + 1, d.publish?.made ?? 0)} alt={`Cover ${k + 1}: ${c.lines.join(' ')}`} />
                        <figcaption className="small">
                          Generated from shot {c.shot} · {(d.publish?.cover_cost ?? 0) > 0 ? '$' + (d.publish?.cover_cost ?? 0).toFixed(2) : (d.publish?.credits ?? 0) + ' credits'}
                        </figcaption>
                        <CoverWords
                          cover={c}
                          locked={!!d.publish?.making}
                          save={(lines, punch, style) =>
                            api
                              .coverWords(id, k + 1, lines, punch, style)
                              .then(setDetail)
                              .catch((e: Error) => onError(e.message))
                          }
                        />
                      </figure>
                    ))}
                  </div>
                )}
                <div className="small post-note">
                  {d.publish.saved ? `Copies are beside the video in ${d.publish.saved}` : 'Copies are saved beside the video when the Short is approved.'}
                </div>
              </>
            )}
            <label className="post-ask">
              <span className="lbl">Direction for the cover (optional)</span>
              <textarea
                rows={2}
                maxLength={600}
                disabled={d.publish.making}
                value={coverAsk ?? d.publish.direction ?? ''}
                onChange={(e) => setCoverAsk(e.target.value)}
                placeholder="What to change or focus on: the subject, the pose, the background, the mood, the words."
              />
              <span className="small">Used the next time the cover is made, and kept until you change it. Leave it empty to let the app decide.</span>
            </label>
            <div className="post-act">
              <button className="btn" type="button" disabled={d.publish.making} onClick={makeKit}>
                {d.publish.making ? 'Making… (the picture takes a minute or two)' : d.publish.made ? 'Make again (about 4.5 credits)' : 'Make them now'}
              </button>
            </div>
          </Section>
        )}

        {d.video && !(needShots > 0) && (
          <Section id="check" title="Check of the video" open={isOpen('check')} toggle={toggle} summary={qcLine + (notes.length ? ` · ${count(notes.length, 'note')}` : '')}>
            {qcBody}
          </Section>
        )}

        {d.popups && (
          <Section
            id="popups"
            title="Pop-up pictures"
            open={isOpen('popups')}
            toggle={toggle}
            summary={d.popups.items.length ? `${count(d.popups.items.filter((p) => p.on).length, 'picture')} shown${d.popups.items.some((p) => !p.on) ? ` · ${d.popups.items.filter((p) => !p.on).length} hidden` : ''}` : 'none for this Short'}
          >
            {d.popups.items.length === 0 && <p className="small">No real person or article in this script had a picture that could be used.</p>}
            <ul className="pop-list">
              {d.popups.items.map((p, i) => (
                <li key={i} className={p.on ? '' : 'off'}>
                  <div>
                    <b>
                      {p.on ? '✓ Shown' : '✕ Hidden'} · {p.kind === 'person' ? 'Person' : 'Article'} · {secs(p.start)} to {secs(p.end)} s
                    </b>
                    <p>{p.name}</p>
                    {p.credit && <p className="small">Photo: {p.credit}. Added to the description when it is made.</p>}
                  </div>
                  {job.edit_state?.can_edit && (
                    <button className="btn" onClick={() => setPopup({ index: i, on: !p.on })}>
                      {p.on ? 'Hide' : 'Show'}
                    </button>
                  )}
                </li>
              ))}
            </ul>
            {d.popups.notes.map((n, i) => (
              <p className="small" key={i}>
                ● {n}
              </p>
            ))}
            {job.edit_state?.can_edit && (
              <p className="small">
                A change here shows in the video after "Render again".{' '}
                <button className="btn" onClick={() => setPopup({ again: true })}>
                  Look for pictures again
                </button>
              </p>
            )}
          </Section>
        )}

        <Section
          id="costs"
          title="Costs"
          open={isOpen('costs')}
          toggle={toggle}
          summary={d.cost > 0 || d.credits > 0 ? `$${d.cost.toFixed(d.cost < 1 ? 3 : 2)} · ${credits(d.credits)} credits` : 'nothing spent'}
        >
          <div className="dr-kv">
            <span>Paid model calls (breakdown, script, shot plan, footage)</span>
            <b className="mono">${d.cost.toFixed(4)}</b>
          </div>
          <div className="dr-kv">
            <span>Voice (credits of the voice service; none for a local clone)</span>
            <b className="mono">{credits(d.credits)}</b>
          </div>
          <div className="dr-kv">
            <span>Rendering, on this PC</span>
            <b className="mono">free</b>
          </div>
        </Section>

        <Section id="history" title="History" open={isOpen('history')} toggle={toggle} summary={d.history.length ? count(d.history.length, 'line') : 'nothing yet'}>
          {d.history.length === 0 ? (
            <div className="locked">Nothing has happened to this job yet.</div>
          ) : (
            <>
              <ul className="hist">
                {shown.map((h, i) => (
                  <li key={i}>
                    <span className="mono">{h.at}</span> {h.text}
                  </li>
                ))}
              </ul>
              {d.history.length > 12 && (
                <div className="row actions">
                  <button className="btn" aria-expanded={allHistory} onClick={() => setAllHistory((a) => !a)}>
                    {allHistory ? 'Show the last 12 only' : `Show all ${d.history.length} lines`}
                  </button>
                  {!allHistory && <span className="small dr-quiet">Showing the last 12.</span>}
                </div>
              )}
            </>
          )}
        </Section>
      </>
    )
  }

  // ---- the check of the finished video (engine/qc.py) ----------------------------------------------------------
  const qc = detail?.qc ?? null
  const needLook = qcOpen(qc)
  const needShots = new Set(needLook.map((it) => it.shot)).size
  const fixedShots = new Set((qc?.issues ?? []).filter((it) => it.fixed).map((it) => it.shot)).size
  const notes = (qc?.issues ?? []).filter((it) => !it.fixed && QC_NOTES.includes(it.kind))
  /** One line for the check, in plain words. */
  const qcLine = !qc
    ? 'Not checked'
    : qc.error
      ? '▲ Not checked'
      : needShots
        ? `▲ Checked · ${count(needShots, 'shot')} need${needShots === 1 ? 's' : ''} a look`
        : `✓ Checked · no problems${fixedShots ? ` · ${fixedShots} fixed by itself` : ''}`
  const openShot = (i: number): void => {
    openAt.shot = i
    props.onEdit(id)
  }
  const issueRow = (it: QcIssue, k: number): ReactElement => {
    const s = detail?.shots[it.shot]
    const note = QC_NOTES.includes(it.kind)
    return (
      <li key={k} className={`qc-item ${it.fixed ? 'done' : note ? 'note' : ''}`}>
        {s && typeof s.src === 'number' && s.at !== undefined ? <img alt={`Shot ${it.shot + 1}`} src={frameUrl(id, s.src, s.at + (s.end - s.start) / 2, s.focus_x)} /> : <span className="qc-nopic" />}
        <b>
          {it.fixed ? '✓ Fixed by itself' : note ? '● Note' : '▲ Needs a look'} · Shot {it.shot + 1}
          {s ? ` · at ${secs(s.start)} s` : ''}
        </b>
        <p>
          {it.text}
          {it.fixed && it.how ? ` ${it.how}` : ''}
          {!it.fixed && it.tried ? ` ${it.tried}` : ''}
        </p>
        {atReview && job.edit_state?.can_edit && !it.fixed && (
          <button className="btn" onClick={() => openShot(it.shot)}>
            Open shot {it.shot + 1} in the editor
          </button>
        )}
      </li>
    )
  }
  const qcBody = !qc ? (
    <div className="locked">The finished video is checked right after it is rendered. This one was made before the check existed: render it again to have it checked.</div>
  ) : qc.error ? (
    <p className="dr-say">▲ {qc.error} Nothing is wrong with the video because of this; it just was not looked at. Rendering it again checks it again.</p>
  ) : qc.issues.length === 0 ? (
    <p className="dr-say quiet">Every shot was looked at after the render: nothing dark, cut off, empty or covered by a title card was found.</p>
  ) : (
    <ul className="qc-list">{[...needLook, ...qc.issues.filter((it) => it.fixed), ...notes].map(issueRow)}</ul>
  )

  const removeButton = (
    <>
      {(job.status === 'done' || atReview) && (
        <RestartButton jobId={id} onPick={(action, own, brief) => props.act(id, action, own, brief)} />
      )}
      <button className="btn" onClick={remove}>
        Remove this job
      </button>
    </>
  )
  const approveButton = atReview && (
    <button className="btn hot" onClick={() => props.approve(id)}>
      Approve &amp; save file
    </button>
  )

  // The source Short beside the finished video, for reference. On unless switched off; the choice is remembered.
  const besideSource = hasVideo && !!job.url && withSource
  const flipSource = (): void => {
    setWithSource((on) => {
      try {
        localStorage.setItem('dr-source-view', on ? '0' : '1')
      } catch {
        /* the choice is simply not remembered */
      }
      return !on
    })
  }

  return (
    <>
      <div className="scrim" onClick={onClose} />
      <aside
        className={`drawer ${hasVideo ? 'dr-wide' : ''} ${besideSource ? 'dr-src' : ''}`}
        role="dialog"
        aria-modal="true"
        aria-label="Job detail"
        tabIndex={-1}
        ref={panel}
        inert={blocked}
        style={hasVideo && room ? ({ '--dr-room': `${room}px` } as CSSProperties) : undefined}
      >
        <header>
          <div style={{ flex: 1 }}>
            <span className="lbl">
              {stage.name} · {job.channel} · {performance(job)}
            </span>
            <h3>{job.title}</h3>
            <StatusPill status={job.status} retrying={!!retry} />
          </div>
          {job.url &&
            (hasVideo ? (
              <button className="btn" role="switch" aria-checked={besideSource} onClick={flipSource} title="Shows the source Short beside the finished video, for reference. It is YouTube's own player with its own play button.">
                {besideSource ? '✓ ' : '▶ '}Source: <b>{besideSource ? 'On' : 'Off'}</b>
              </button>
            ) : (
              <SourceButton jobId={id} url={job.url} title={job.title} />
            ))}
          <button className="btn" onClick={onClose}>
            Close
          </button>
        </header>

        {notice}

        {!detail ? (
          <div className="body">
            <div className="locked">Loading…</div>
          </div>
        ) : detail.video ? (
          // A job with a video: the player first, as tall as the panel, and beside it the buttons that matter now.
          // Watching and approving need no scrolling; everything else is folded shut under the buttons.
          <div className="dr-split" ref={split}>
            {/* Stamped with the render, not its length: a re-render of the same length is still a new video. */}
            {besideSource && (
              <div className="dr-player dr-source">
                <SourceFrame jobId={id} />
              </div>
            )}
            <video className="dr-player" controls preload="metadata" src={videoUrl(id, detail.video.stamp || Math.round(detail.video.seconds * 100))} />
            <div className="dr-side">
              <div className="dr-act">
                <div className="dr-act-h">
                  <span className="lbl">Finished Short</span>
                  <span className="mono small">
                    {secs(detail.video.seconds)} s · rendered on {detail.video.encoder}
                  </span>
                </div>
                {job.edit_state?.rendering && (
                  <div className="prog" role="progressbar" aria-label="Rendering again" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(job.progress)}>
                    <span style={{ width: `${job.progress}%` }} />
                  </div>
                )}
                {failed && (
                  <p className="warn" role="status">
                    ▲ {failed} The video here is still the earlier one.
                  </p>
                )}
                {editsNotInVideo(job, stage) && (
                  <p className="warn" role="status">
                    ✎ Edits not in the video yet. This Short was changed in the editor after this video was rendered. Open the editor and press Save &amp; re-render to put them in; approving it as it
                    is saves the video without them.
                  </p>
                )}
                {/* The check's findings sit here, beside the video, while a shot still needs a look. Clean, they are folded away below. */}
                {needShots > 0 && (
                  <div className="qc" role="status" data-qc="open">
                    <p className="qc-h">{qcLine}</p>
                    <p className="small dr-quiet">The video was looked at after it was rendered. You decide: fix a shot in the editor, or approve it as it is.</p>
                    {qcBody}
                  </div>
                )}
                {/* Edit is offered while the job waits at Review, and shown switched off while it is being rendered again. */}
                {(atReview || job.edit_state?.rendering) && (
                  <div className="row">
                    {approveButton}
                    <EditButton es={job.edit_state} atReview={atReview} onEdit={() => props.onEdit(id)} onRender={() => props.act(id, 'rerender')} />
                    {atReview && needShots > 0 && <span className="qc-need">▲ {count(needShots, 'shot')} need{needShots === 1 ? 's' : ''} a look</span>}
                  </div>
                )}
                {detail.video.saved ? (
                  <div className="small dr-saved">
                    <span>
                      ✓ Saved to <span className="mono dr-path">{detail.video.saved}</span>
                    </span>
                    {reveal && (
                      <button className="btn" onClick={() => reveal(detail.video?.saved ?? '')}>
                        Show in folder
                      </button>
                    )}
                  </div>
                ) : (
                  <div className="small dr-saved">
                    <span>
                      Not saved yet. Approving it puts the file in <span className="mono dr-path">{state.folders.finished}</span>
                    </span>
                  </div>
                )}
                <div className="row">{removeButton}</div>
              </div>
              {sections(detail)}
            </div>
          </div>
        ) : (
          <div className="body dr-list">
            {/* A Short waiting at Review with no video to show (a sample job) can still be approved from here. */}
            {approveButton && <div className="row">{approveButton}</div>}
            {sections(detail)}
            <div className="row dr-end">{removeButton}</div>
          </div>
        )}
      </aside>
    </>
  )
}

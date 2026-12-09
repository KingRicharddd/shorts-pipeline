import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactElement } from 'react'
import { ChannelDialog, gamesNote } from './ChannelDialog'
import { type Brief, api, subscribe, type Channel, type Job, type JobAction, type OwnChoice, type Stage, type State } from './api'
import { Drawer } from './Drawer'
import { EditButton, Editor } from './editor/Editor'
import { ErrorBoundary, ScreenProblem } from './ErrorBoundary'
import { RestartButton } from './RestartDialog'
import { Settings } from './Settings'
import { SourceButton } from './Source'
import { UpdateButton } from './Updates'
import { missingState } from './stateCheck'
import { RetryLine, noteRetries, retryOf, triesUsed } from './retry'

export function StatusPill({ status, retrying = false }: { status: Job['status']; retrying?: boolean }): ReactElement {
  // Every state has its own symbol and wording, so nothing depends on telling colours apart.
  const map: Record<Job['status'], [string, string]> = {
    candidate: ['', 'Candidate'],
    queued: ['queue', '❚❚ Queued'],
    working: ['run', '● Working'],
    waiting: ['wait', '! Needs you'],
    stuck: ['err', '▲ Stuck'],
    done: ['done', '✓ Finished']
  }
  // Waiting for the engine to try its stage again is its own state to the eye, though the engine calls it queued.
  const [cls, text] = retrying ? ['queue', '↻ Trying again'] : map[status]
  return <span className={`pill ${cls}`}>{text}</span>
}

/** "257K", "1.2M", "3.4K": a view count short enough for a card. */
export function shortCount(n: number): string {
  if (n >= 1e6) return `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M`
  if (n >= 1e3) return `${(n / 1e3).toFixed(n >= 1e4 ? 0 : 1)}K`
  return String(n)
}

/** How a job's source Short did: against its channel's usual, or in plain views when the channel has no usual figure. */
export function performance(j: Job): string {
  if (j.idea) return j.idea_from ? 'idea from a video' : 'original idea'
  if (j.multiple !== null) return `${j.multiple.toFixed(1)}x median`
  return j.views === null ? 'views only' : `${shortCount(j.views)} views`
}

/** A Short waiting at Review whose edits (a saved plan, a shot moved to other footage) are newer than its video. */
/** The source Short's length for a candidate card, and what will be done about it, in words. The app writes every
 *  Short to 70 to 90 s; how long this one would run in the cloned voice is only known after Breakdown, so this goes
 *  by the source's own length. */
/** A date and time the way the cards say it. '' for something that is not a date. */
export function when(t: number | string | null | undefined): string {
  if (t === null || t === undefined || t === '') return ''
  const d = new Date(t)
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString(undefined, { day: 'numeric', month: 'short', year: 'numeric', hour: 'numeric', minute: '2-digit' })
}

export function sourceLength(j: Job): string {
  const s = j.source_seconds
  if (typeof s !== 'number' || !(s > 0)) return ''
  const n = Math.round(s)
  if (n < 60) return `${n} s source · ↔ will be stretched with researched context`
  if (n > 100) return `${n} s source · ✂ will be tightened`
  return `${n} s source`
}

export const editsNotInVideo = (j: Job, stage: Stage | undefined): boolean => stage?.key === 'review' && j.status === 'waiting' && !!j.edit_state?.changed
/** Why the last re-render of a Short waiting at Review made no new video, in the engine's words ('' when it worked). */
export const rerenderFailure = (j: Job, stage: Stage | undefined): string => (stage?.key === 'review' && j.status === 'waiting' ? j.note : '')

/** Asked before a Short is approved while it has edits its video does not show: approving saves the video as it is,
 *  which would throw those edits away without a word. In the page, never the browser's own confirm box. */
function ApproveAsk({ job, onRender, onApprove, onCancel }: { job: Job; onRender: () => void; onApprove: () => void; onCancel: () => void }): ReactElement {
  useEffect(() => {
    const onKey = (e: KeyboardEvent): void => {
      if (e.key === 'Escape') onCancel()
    }
    addEventListener('keydown', onKey)
    return () => removeEventListener('keydown', onKey)
  }, [onCancel])
  return (
    <>
      {/* One layer up from the usual scrim: the question can be asked from the job panel, and must cover it. */}
      <div className="scrim" style={{ zIndex: 21 }} onClick={onCancel} />
      <div className="ed-dialog" role="dialog" aria-modal="true" aria-labelledby="approve-ask-h">
        <h3 id="approve-ask-h">This Short has edits that are not in the video yet</h3>
        <p>
          “{job.title}” was changed in the editor after its video was rendered (sounds, zooms, music or a shot's footage). Approving it now saves the video as it is, without those edits.
        </p>
        <div className="row">
          <button className="btn hot" autoFocus onClick={onRender}>
            Render with my edits first
          </button>
          <button className="btn" onClick={onApprove}>
            Save the video as it is
          </button>
          <button className="btn" onClick={onCancel}>
            Cancel
          </button>
        </div>
        <p className="after">Rendering takes about half a minute and costs nothing. The Short stays at Review: approve it when the new video is there.</p>
      </div>
    </>
  )
}

/** The strip that drags the window and holds its buttons. It reads nothing from the engine, so it draws whatever else goes wrong. */
export function TitleBar({ title, version, brand }: { title: string; version?: string; brand?: string }): ReactElement {
  return (
    <div className="titlebar">
      <div className="brand">
        <div className="mask" aria-hidden="true">
          {/* the app's mark, as in build/icon.png (scripts/make-icons.mjs) */}
          <svg viewBox="28 28 200 200" width="24" height="24">
            <rect x="50" y="52" width="74" height="128" rx="14" fill="#fff" opacity="0.38" />
            <rect x="81" y="63" width="80" height="134" rx="17" fill="var(--oni)" />
            <rect x="87" y="69" width="68" height="122" rx="11" fill="#fff" opacity="0.66" />
            <rect x="115" y="77" width="86" height="140" rx="18" fill="var(--oni)" />
            <rect x="121" y="83" width="74" height="128" rx="12" fill="#fff" />
            <path d="M144 122 L180 147 L144 172 Z" fill="var(--oni)" stroke="var(--oni)" strokeWidth="6" strokeLinejoin="round" />
          </svg>
        </div>
        <h1>
          {title}
          <small>{[brand, version ? `v${version}` : ''].filter(Boolean).join(' · ')}</small>
        </h1>
      </div>
      {window.shell && (
        <div className="winbtns">
          <button aria-label="Minimise" onClick={() => window.shell?.win.minimize()}>
            –
          </button>
          <button aria-label="Maximise" onClick={() => window.shell?.win.maximize()}>
            ▢
          </button>
          <button aria-label="Close to tray" className="x" onClick={() => window.shell?.win.close()}>
            ✕
          </button>
        </div>
      )}
    </div>
  )
}

/** The frame: title bar, then the board. Everything that reads the engine's state lives under the error boundary, never beside it. */
export function App(): ReactElement {
  const [state, setRaw] = useState<State | null>(null)
  // An action's reply and the live feed race each other: never let an older picture replace a newer one.
  const setState = useCallback((s: State) => setRaw((old) => (old && s.seq < old.seq ? old : s)), [])
  const [up, setUp] = useState(true)
  const glass = window.shell ? window.shell.glass : false

  useEffect(() => subscribe(setState, setUp), [setState])
  useEffect(() => {
    document.documentElement.classList.toggle('glass', glass)
  }, [glass])

  const missing = state ? missingState(state) : []
  return (
    <>
      <TitleBar title={state?.dev === false ? 'Shorts Pipeline' : 'Shorts Pipeline (dev build)'} version={typeof state?.version === 'string' ? state.version : undefined} brand={typeof state?.brand === 'string' ? state.brand : undefined} />
      <ErrorBoundary fallback={(e) => <ScreenProblem error={e} />}>
        {!state ? (
          <div className="boot">{up ? 'Starting the engine…' : 'The engine is not answering. Retrying…'}</div>
        ) : missing.length ? (
          <div className="problem" role="alert">
            <h2>▲ The app and its engine are out of step</h2>
            <p>Quit the app from the tray and start it again.</p>
            <p className="mono detail">The engine did not send: {missing.join(', ')}</p>
          </div>
        ) : (
          <Board state={state} setState={setState} up={up} />
        )}
      </ErrorBoundary>
    </>
  )
}

function Board({ state, setState, up }: { state: State; setState: (s: State) => void; up: boolean }): ReactElement {
  const [openId, setOpenId] = useState<number | null>(null)
  const [focusScript, setFocusScript] = useState(false)
  const [error, setError] = useState('')
  const [settingsOpen, setSettingsOpen] = useState(false)
  /** The job whose Short is open in the editor. The editor takes the whole window under the title bar. */
  const [editId, setEditId] = useState<number | null>(null)
  /** The job whose Approve is waiting for an answer: it has edits that are not in its video (see ApproveAsk). */
  const [approveAsk, setApproveAsk] = useState<number | null>(null)
  const asked = approveAsk === null ? undefined : state.jobs.find((j) => j.id === approveAsk)
  const askStands = !!asked && editsNotInVideo(asked, state.stages[asked.stage])
  useEffect(() => {
    if (approveAsk !== null && !askStands) setApproveAsk(null) // the job moved on, or was rendered, while the question stood
  }, [approveAsk, askStands])
  const boardRef = useRef<HTMLDivElement>(null)
  const opener = useRef<HTMLElement | null>(null)

  /** Run an engine call; the reply is the new snapshot. Failures show in the strip instead of vanishing. */
  const run = useCallback(
    (p: Promise<State>) => {
      p.then((s) => {
        setState(s)
        setError('')
      }).catch((e: Error) => setError(e.message))
    },
    [setState]
  )
  const act = useCallback(
    (id: number, action: JobAction, own?: OwnChoice, brief?: Brief) => {
      if (action === 'remove' || action === 'skip' || action === 'close' || action.startsWith('restart')) setOpenId((o) => (o === id ? null : o))
      run(api.action(id, action, undefined, own, brief))
    },
    [run]
  )
  const open = useCallback((id: number, toScript = false) => {
    // Remember what was clicked, so the keyboard goes back there when the panel closes.
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    setFocusScript(toScript)
    setOpenId(id)
  }, [])
  useEffect(() => {
    if (openId !== null) return
    const el = opener.current
    opener.current = null
    if (el?.isConnected) el.focus()
  }, [openId])
  const edit = useCallback((id: number) => {
    setOpenId(null)
    setEditId(id)
  }, [])
  /** Approve from a card or from the job panel. A Short whose video lacks its edits gets the question first. */
  const approve = (id: number): void => {
    const j = state.jobs.find((x) => x.id === id)
    if (j && editsNotInVideo(j, state.stages[j.stage])) setApproveAsk(id)
    else act(id, 'approve')
  }
  /** The editor failed to draw: back to the board with the reason. Shot changes and saved edits are with the engine and are safe. */
  const editorFailed = useCallback((e: Error) => {
    setEditId(null)
    setError(`The editor hit a problem and was closed. Anything you saved is safe. ${e.message}`)
  }, [])
  /** The job panel failed to draw: close just the panel and say so, the board carries on. */
  const drawerFailed = useCallback((e: Error) => {
    setOpenId(null)
    setError(`That job's panel hit a problem and was closed. ${e.message}`)
  }, [])

  // The wheel moves the board sideways, unless the column under the pointer can still scroll that way.
  useEffect(() => {
    const board = boardRef.current
    if (!board) return
    const onWheel = (e: WheelEvent): void => {
      if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) return
      const list = (e.target as HTMLElement).closest<HTMLElement>('.list')
      if (list && list.scrollHeight > list.clientHeight) {
        const upward = e.deltaY < 0
        if ((upward && list.scrollTop > 0) || (!upward && list.scrollTop + list.clientHeight < list.scrollHeight - 1)) return
      }
      e.preventDefault()
      board.scrollLeft += e.deltaY
    }
    board.addEventListener('wheel', onWheel, { passive: false })
    return () => board.removeEventListener('wheel', onWheel)
  }, [])

  // Which columns are open. Scan and Review start open, the rest start as a narrow strip of lights; every choice is
  // remembered on this PC.
  const [cols, setCols] = useState<Record<string, boolean>>(() => {
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(COLS_KEY) ?? '{}')
      return saved && typeof saved === 'object' ? (saved as Record<string, boolean>) : {}
    } catch {
      return {}
    }
  })
  const colOpen = (st: Stage): boolean => (typeof cols[st.key] === 'boolean' ? cols[st.key] : st.id === 0 || st.key === 'review' || st.key === APPROVED)
  // Approved Shorts get a column of their own after Review. The engine keeps them at Review with the status `done`;
  // the column is the board's. Its cards show only a title and a date until one is opened, and that is remembered.
  const review = state.stages.find((s) => s.key === 'review')
  const approved: Stage | null = review ? { ...review, id: state.stages.length, key: APPROVED, name: 'Approved', hint: 'Saved for you to upload. Newest first' } : null
  const columns = approved ? [...state.stages, approved] : state.stages
  const [unfolded, setUnfolded] = useState<number[]>(() => {
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(UNFOLDED_KEY) ?? '[]')
      return Array.isArray(saved) ? saved.filter((n): n is number => typeof n === 'number') : []
    } catch {
      return []
    }
  })
  const flipFold = (id: number): void => {
    const live = new Set(state.jobs.map((j) => j.id))
    const next = (unfolded.includes(id) ? unfolded.filter((n) => n !== id) : [...unfolded, id]).filter((n) => live.has(n))
    setUnfolded(next)
    try {
      localStorage.setItem(UNFOLDED_KEY, JSON.stringify(next))
    } catch {
      /* the choice is simply not remembered */
    }
  }
  const flipCol = (st: Stage): void => {
    const next = { ...cols, [st.key]: !colOpen(st) }
    setCols(next)
    try {
      localStorage.setItem(COLS_KEY, JSON.stringify(next))
    } catch {
      /* the choice is simply not remembered */
    }
  }

  const closed = state.closed ?? []
  const byStage = useMemo(() => {
    const m = new Map<number, Job[]>()
    for (const j of state.jobs) {
      const at = j.status === 'done' ? state.stages.length : j.stage // approved: the board's own last column
      m.set(at, [...(m.get(at) ?? []), j])
    }
    // Videos: the newest made at the top, the oldest at the bottom. A job without a video yet keeps its place by number.
    // Over-performers: the most recently posted source at the top; one with no date keeps its place below them.
    const first = m.get(0)
    if (first) m.set(0, [...first].sort((a, b) => (Date.parse(b.published ?? '') || 0) - (Date.parse(a.published ?? '') || 0) || b.id - a.id))
    for (const [stage, list] of m) if (stage !== 0 && list.some((j) => j.made)) m.set(stage, [...list].sort((a, b) => (b.made ?? 0) - (a.made ?? 0) || b.id - a.id))
    return m
  }, [state])

  // The Scan column's two tabs. An idea found in a longer video the user pasted is theirs: it waits under "Your own".
  const [scanTab, setScanTab] = useState<ScanTab>('found')
  const scanOwn = (byStage.get(0) ?? []).filter((j) => j.idea)
  const scanFound = (byStage.get(0) ?? []).filter((j) => !j.idea)

  // Before any card is drawn: which jobs are waiting to be tried again, and which ran out of tries.
  useMemo(() => noteRetries(state), [state])
  // A job waiting to be tried again is handling itself, so it never takes a place in the messages row. (The flow
  // strip is quiet about it too: it only marks jobs that are stuck or waiting for the user.)
  const retrying = new Set(state.jobs.filter((j) => retryOf(j)).map((j) => j.id))
  const alerts = state.alerts.filter((a) => a.job_id === null || !retrying.has(a.job_id)).slice(0, 2)
  return (
    <>
      {/* While the job panel is open the board behind it takes no clicks and no keys. While the editor is open the board
          is only hidden, not thrown away, so it comes back scrolled where it was. */}
      <div className="main" inert={openId !== null || askStands} hidden={editId !== null}>
        <div className="bar">
          <div className="stat">
            <span className="lbl">Parallel jobs</span>
            <div className="step">
              <button aria-label="Fewer parallel jobs" disabled={state.parallel <= 1} onClick={() => run(api.settings({ parallel: state.parallel - 1 }))}>
                −
              </button>
              <b className="mono">{state.parallel}</b>
              <button aria-label="More parallel jobs" disabled={state.parallel >= 4} onClick={() => run(api.settings({ parallel: state.parallel + 1 }))}>
                +
              </button>
            </div>
          </div>
          {state.voice?.local ? (
            /* The local voice costs nothing, so there is no balance and no daily cap to show or to move. */
            <div className="stat">
              <span className="lbl">Voice</span>
              <b>{state.voice.label.replace(/^.*· /, '')} · no credits</b>
            </div>
          ) : (
            <>
              <div className="stat">
                <span className="lbl">{state.voice?.unit ?? 'Higgsfield credits'}</span>
                <b className="mono">{state.credits === null ? 'not connected' : state.credits.toLocaleString('en-US', { maximumFractionDigits: 1 })}</b>
              </div>
              <div className="stat">
                <span className="lbl">Voice spend today · cap</span>
                <div className="step">
                  <button aria-label="Lower the daily voice cap" disabled={state.spend.cap <= 5} onClick={() => run(api.settings({ credit_cap: Math.max(5, state.spend.cap - 5) }))}>
                    −
                  </button>
                  <b className="mono">
                    {state.spend.today.toLocaleString('en-US', { maximumFractionDigits: 1 })} / {state.spend.cap}
                  </b>
                  <button aria-label="Raise the daily voice cap" disabled={state.spend.cap >= 200} onClick={() => run(api.settings({ credit_cap: Math.min(200, state.spend.cap + 5) }))}>
                    +
                  </button>
                </div>
              </div>
            </>
          )}
          <div className="stat">
            <span className="lbl">Finished today</span>
            <b className="mono">
              {state.today.finished} of {state.today.goal}
            </b>
          </div>
          <span style={{ flex: 1 }} />
          <UpdateButton />
          <button className="btn" aria-expanded={settingsOpen} onClick={() => setSettingsOpen((o) => !o)}>
            Settings
          </button>
          <button className="start" aria-pressed={state.running} onClick={() => run(api.run(!state.running))}>
            {state.running ? 'Running · Stop' : 'Start'}
          </button>
        </div>

        {settingsOpen && <Settings state={state} run={run} onClose={() => setSettingsOpen(false)} />}

        <div className="health">
          <span className="lbl">Flow</span>
          <div className="rail">
            {columns.map((st) => {
              const js = byStage.get(st.id) ?? []
              const bad = js.some((j) => j.status === 'stuck' || j.status === 'waiting')
              return (
                // "Needs attention" carries a "!" as well as its border, so it never rests on colour alone.
                <div key={st.id} className={`pip ${bad ? 'bad' : js.length && st.id > 0 && st.key !== APPROVED ? 'live' : ''}`} title={bad ? `${st.name}: a job needs attention` : undefined}>
                  <i>{st.name}</i>
                  <b>
                    {bad && <span aria-label="needs attention">! </span>}
                    {js.length}
                  </b>
                </div>
              )
            })}
          </div>
          {state.sample && <span className="sample">Every stage is live. Approving a Short saves the file for you to upload; sample jobs are pretend.</span>}
        </div>

        {/* Messages get a row of their own and wrap, so the words and the button are never pushed off the edge of a narrow window. */}
        {(!up || error || alerts.length > 0) && (
          <div className="alerts">
            {!up && (
              <div className="alert">
                <span className="sym">▲</span>
                <span className="msg">Lost contact with the engine. Retrying…</span>
              </div>
            )}
            {error && (
              <div className="alert" role="alert">
                <span className="sym">▲</span>
                <span className="msg">{error}</span>
                <button onClick={() => setError('')}>Dismiss</button>
              </div>
            )}
            {alerts.map((a, i) => (
              <div className="alert" key={i}>
                <span className="sym">{a.kind === 'waiting' ? '!' : '▲'}</span>
                <span className="msg">{a.text}</span>
                {a.job_id !== null && <button onClick={() => open(a.job_id!)}>Open</button>}
              </div>
            ))}
          </div>
        )}

        <div className="board" ref={boardRef}>
          {columns.map((st) => (
            <Column key={st.id} isOpen={colOpen(st)} flip={() => flipCol(st)} cardStage={st.key === APPROVED ? review : undefined} unfolded={st.key === APPROVED ? unfolded : undefined} flipFold={flipFold} stage={st} jobs={byStage.get(st.id) ?? []} list={st.id === 0 ? (scanTab === 'own' ? scanOwn : scanFound) : undefined} empty={st.id === 0 && scanTab === 'own' ? 'Nothing of your own to pick. A Short you add goes straight to Breakdown; ideas from a longer video wait here.' : undefined} running={state.running} act={act} open={open} edit={edit} approve={approve}>
              {st.id === 0 && <ScanTools channels={state.channels} research={state.research} run={run} tab={scanTab} setTab={setScanTab} found={scanFound.length} own={scanOwn.length} />}
              {/* Closed Shorts come back one at a time, the most recently closed first. Gone once the app is restarted. */}
              {st.key === APPROVED && closed.length > 0 && (
                <button type="button" className="btn undo-close" onClick={() => act(closed[0].id, 'reopen')} title={`Bring back: ${closed[0].title}`}>
                  ↶ Undo close{closed.length > 1 ? ` (${closed.length})` : ''}
                </button>
              )}
            </Column>
          ))}
        </div>
      </div>

      {/* Keyed by job: a fresh panel per job, so one job's unsaved text can never show under another. */}
      {openId !== null && (
        <ErrorBoundary key={openId} onError={drawerFailed} fallback={() => null}>
          <Drawer id={openId} state={state} focusScript={focusScript} blocked={askStands} act={act} approve={approve} onEdit={edit} onError={setError} onClose={() => setOpenId(null)} />
        </ErrorBoundary>
      )}

      {asked && askStands && (
        <ApproveAsk
          job={asked}
          onCancel={() => setApproveAsk(null)}
          onRender={() => {
            setApproveAsk(null)
            act(asked.id, 'rerender')
          }}
          onApprove={() => {
            setApproveAsk(null)
            act(asked.id, 'approve')
          }}
        />
      )}

      {editId !== null && (
        <ErrorBoundary key={`edit-${editId}`} onError={editorFailed} fallback={() => null}>
          <Editor id={editId} state={state} setState={setState} up={up} onClose={() => setEditId(null)} />
        </ErrorBoundary>
      )}
    </>
  )
}

/** What a column says under its name. The Script column's line depends on whether scripts stop for an OK, which the
 *  engine tells by that stage's `gate` (it follows the "Stop for my OK on each script" setting). */
const hintFor = (stage: Stage): string => (stage.key !== 'script' ? stage.hint : stage.gate ? '30% rewrite. Waits for your OK' : '30% rewrite. Goes straight on to Voice')

const COLS_KEY = 'board-cols'
const UNFOLDED_KEY = 'approved-open'
/** The key of the board's own Approved column (the engine has no such stage). */
const APPROVED = 'approved'

/** A job in a collapsed column: a small card with a light. Green is at work or in line, red has stopped. Never by
 *  colour alone: green is round (filled and blinking while it works, a ring while it waits its turn), red is a square
 *  with a mark in it ("!" waits for you, "×" is stuck), a finished Short is a tick. */
function Light({ job: j, open }: { job: Job; open: (id: number) => void }): ReactElement {
  const retry = !!retryOf(j)
  const [cls, mark, says] =
    j.status === 'working'
      ? ['go blink', '', 'Working']
      : j.status === 'waiting'
        ? ['stop blink', '!', 'Stopped: needs you']
        : j.status === 'stuck'
          ? ['stop blink', '×', 'Stopped: stuck']
          : j.status === 'done'
            ? ['done', '✓', 'Finished']
            : j.status === 'candidate'
              ? ['idle', '', 'Candidate']
              : ['go ring', '', retry ? 'In line: will try again by itself' : 'In line']
  return (
    <button type="button" className="lite" title={`${says} · ${j.title}`} aria-label={`${says}: ${j.title}. Open the job.`} onClick={() => open(j.id)}>
      <span className={`lamp ${cls}`}>{mark}</span>
    </button>
  )
}

function Column(props: {
  isOpen: boolean
  flip: () => void
  /** For the Approved column: the stage its cards are really at (Review), and which of them are opened up. */
  cardStage?: Stage
  unfolded?: number[]
  flipFold: (id: number) => void
  stage: Stage
  jobs: Job[]
  /** The cards to list when that is not every job of the stage (the Scan column's tabs), and what to say when there are none. */
  list?: Job[]
  empty?: string
  running: boolean
  act: (id: number, a: JobAction) => void
  open: (id: number, toScript?: boolean) => void
  edit: (id: number) => void
  approve: (id: number) => void
  children?: React.ReactNode
}): ReactElement {
  const { stage, jobs } = props
  if (!props.isOpen)
    return (
      <section className="col shut" aria-label={`${stage.name}, collapsed`}>
        <button type="button" className="col-tab" aria-expanded={false} onClick={props.flip} title={`Open the ${stage.name} column`}>
          <span className="n">{String(stage.id + 1).padStart(2, '0')}</span>
          <span aria-hidden="true">▸</span>
          <span className="cnt">{jobs.length}</span>
          <span className="v">{stage.name}</span>
        </button>
        <div className="lights">
          {jobs.map((j) => (
            <Light key={j.id} job={j} open={props.open} />
          ))}
        </div>
      </section>
    )
  return (
    <section className="col">
      <header>
        <span className="n">{String(stage.id + 1).padStart(2, '0')}</span>
        <h2>{stage.name}</h2>
        <span className="cnt">{jobs.length || ''}</span>
        <button type="button" className="col-shut" aria-expanded={true} onClick={props.flip} title={`Collapse the ${stage.name} column`} aria-label={`Collapse the ${stage.name} column`}>
          ◂
        </button>
      </header>
      <div className="hint">{hintFor(stage)}</div>
      <div className="list">
        {props.children}
        {(props.list ?? jobs).map((j) => (
          <Card key={j.id} job={j} stage={props.cardStage ?? stage} running={props.running} act={props.act} open={props.open} edit={props.edit} approve={props.approve}
            fold={props.unfolded ? { open: props.unfolded.includes(j.id), flip: () => props.flipFold(j.id) } : undefined} />
        ))}
        {(props.list ?? jobs).length === 0 && <div className="empty">{props.empty ? props.empty : stage.id === 0 ? 'No over-performers found yet' : props.cardStage ? 'Nothing approved yet' : 'Nothing here yet'}</div>}
      </div>
    </section>
  )
}

const CLOSE_HINT = 'Posted it? Close takes this Short off the board. The saved video stays in your finished folder. Undo brings it back until you quit the app.'

function Card(props: { job: Job; stage: Stage; running: boolean; act: (id: number, a: JobAction, own?: OwnChoice, brief?: Brief) => void; open: (id: number, toScript?: boolean) => void; edit: (id: number) => void; approve: (id: number) => void; fold?: { open: boolean; flip: () => void } }): ReactElement {
  const { job: j, stage, act, open } = props
  const inFlight = j.stage > 0 && j.status !== 'done'
  const unrendered = editsNotInVideo(j, stage)
  const failed = rerenderFailure(j, stage)
  const retry = retryOf(j)
  const tries = triesUsed(j)
  // With "Stop for my OK" off a script is just work in progress, like any other stage. The way into its text stays
  // on a card that is waiting for an OK anyway (the setting was on when it got there) or that stopped at Script.
  const scriptButton = stage.key === 'script' && (stage.gate || j.status === 'waiting' || j.status === 'stuck')
  // In the Approved column a card is just its title and when it was made, until it is opened up.
  if (props.fold && !props.fold.open)
    return (
      <div className="fold-row">
        <button type="button" className={`card ${j.status} folded`} aria-expanded={false} onClick={props.fold.flip} title="Show the whole card">
          <span className="t">{j.title}</span>
          <span className="m">
            <span>✓ {j.made ? `Made ${when(j.made)}` : 'Approved'}</span>
            <span aria-hidden="true">▸</span>
          </span>
        </button>
        <button type="button" className="btn fold-close" onClick={() => act(j.id, 'close')} title={CLOSE_HINT} aria-label={`Close ${j.title}`}>
          ✕ Close
        </button>
      </div>
    )
  return (
    <div className={`card ${j.status}`}>
      <div className="t">{j.title}</div>
      <div className="m">
        <span>{j.channel}</span>
        <span className="mono" title={j.idea ? 'Made from an idea, not from a source Short' : j.multiple === null ? 'This channel has too few Shorts to compare against, so this is its view count' : undefined}>
          {performance(j)}
        </span>
      </div>
      {when(j.published) && (
        <div className="m" title="When the source was posted">
          <span>Source posted {when(j.published)}</span>
        </div>
      )}
      {j.topic && (
        <div>
          <span className="tag topic" title="Found by researching this topic">
            Topic: {j.topic}
          </span>
        </div>
      )}
      {j.idea_from && (
        <div>
          <span className="tag topic" title="An idea taken from this stretch of a longer video. It is researched and written fresh, not copied.">
            Idea from: {j.idea_from}
          </span>
        </div>
      )}
      {j.status === 'candidate' && sourceLength(j) && (
        <div className="m" title="Every Short is written to run 70 to 90 seconds. A shorter source gets real, sourced context added; a longer one is tightened.">
          <span>{sourceLength(j)}</span>
        </div>
      )}
      {/* In words with a symbol, and it stays after approval: a clip that still has to be found and edited in by hand. */}
      {!!j.manual?.clips && (
        <div className="m flag" role="status" title="This Short plays a clip of someone else's recording. The original could not be found and verified, so that stretch comes from the source Short. Open the job: its Script section says which clip to look for.">
          <span>
            ✎ Find and replace {j.manual.clips} clip{j.manual.clips === 1 ? '' : 's'}
          </span>
        </div>
      )}
      {/* What the check of the finished video left for the user, in words with a symbol. Only while it waits at Review. */}
      {stage.key === 'review' && j.status === 'waiting' && !!j.qc && j.qc.issues > 0 && (
        <div className="m flag" role="status" title="The check of the finished video found shots it could not fix by itself. Open the job: the list is under the video.">
          <span>
            ▲ {j.qc.issues} shot{j.qc.issues === 1 ? ' needs' : 's need'} a look
          </span>
        </div>
      )}
      {/* A comparison that shows the wrong game. In words with a symbol; it stays until the footage is put right. */}
      {!!j.compare_missing && (
        <div className="m flag" role="status" title="This Short compares its main game with another game, and no usable footage of that other game was found, so those shots show a stand-in. Open the job: Shots and footage says which shots. Swap them in the editor before you approve.">
          <span>
            ▲ Comparison footage missing: {j.compare_missing} shot{j.compare_missing === 1 ? '' : 's'}
          </span>
        </div>
      )}
      {!!j.made && (
        <div className="m" title="When this video was made">
          <span>Made {when(j.made)}</span>
        </div>
      )}
      {j.under_floor && j.status !== 'candidate' && (
        <div className="m flag" role="status">
          <span>▼ Short: {j.under_floor}</span>
        </div>
      )}
      {inFlight && (
        <div className="prog" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(j.progress)}>
          <span style={{ width: `${j.progress}%` }} />
        </div>
      )}
      {/* Waiting to be tried again: said in words with its own symbol, and quietly. It needs nothing from the user. */}
      {retry && (
        <div className="m retry" role="status">
          <span>
            <RetryLine job={j} running={props.running} />
            {j.note && <span className="why">Last try: {j.note}</span>}
          </span>
        </div>
      )}
      {j.status === 'stuck' && (j.note || tries) && (
        <div className="m">
          <span>
            {tries && <b className="tries">Stopped after {tries} tries. </b>}
            {j.note}
          </span>
        </div>
      )}
      {/* Both in words with a symbol: the card's colour does not change for either. */}
      {failed && (
        <div className="m flag" role="status">
          <span>▲ {failed} The video is still the earlier one.</span>
        </div>
      )}
      {unrendered && (
        <div className="m flag" role="status">
          <span>✎ Edits not in the video yet</span>
        </div>
      )}
      <div className="row">
        <StatusPill status={j.status} retrying={!!retry} />
        {inFlight && <span className="mono pct">{Math.round(j.progress)}%</span>}
        <span style={{ flex: 1 }} />
        {/* On the card at every stage, for reference: the Short this job was found from. */}
        {j.url && <SourceButton jobId={j.id} url={j.url} title={j.title} />}
        {j.status === 'candidate' && (
          <>
            <button className="btn" onClick={() => act(j.id, 'skip')}>
              Skip
            </button>
            <button className="btn" onClick={() => act(j.id, 'pick')}>
              Pick
            </button>
          </>
        )}
        {scriptButton && (
          <button className="btn" onClick={() => open(j.id, true)}>
            Edit script
          </button>
        )}
        {j.status === 'waiting' && (
          <button className="btn hot" onClick={() => props.approve(j.id)}>
            {stage.key === 'script' ? 'Approve script' : 'Approve & save file'}
          </button>
        )}
        {j.status === 'stuck' && (
          <button className="btn" onClick={() => act(j.id, 'retry')}>
            Retry
          </button>
        )}
        {/* Waiting out the pause before its next try: this skips the rest of the wait. The count of tries stays. */}
        {retry && (
          <button className="btn" onClick={() => act(j.id, 'retry')} title="Do not wait: try again now. With Start off it tries as soon as Start is pressed.">
            Try now
          </button>
        )}
        {(j.status === 'done' || (stage.key === 'review' && j.status === 'waiting')) && (
          <RestartButton jobId={j.id} onPick={(action, own, brief) => act(j.id, action, own, brief)} />
        )}
        <button className="btn" onClick={() => open(j.id)}>
          Open
        </button>
        {j.status === 'done' && (
          <button className="btn" onClick={() => act(j.id, 'close')} title={CLOSE_HINT}>
            ✕ Close
          </button>
        )}
        {props.fold && (
          <button className="btn" aria-expanded={true} onClick={props.fold.flip} title="Back to just the title and date">
            ▴ Less
          </button>
        )}
        {/* Whether this Short can be edited is the engine's call, and it says so on every job of the state. */}
        <EditButton es={j.edit_state} atReview={stage.key === 'review' && j.status === 'waiting'} onEdit={() => props.edit(j.id)} onRender={() => act(j.id, 'rerender')} />
      </div>
    </div>
  )
}

/** How the user is told what the search or the watch of a longer video is doing, and what it found. */
function ResearchLine({ research }: { research: State['research'] }): ReactElement | null {
  if (!research.text) return null
  return (
    <div className={`topic-line ${research.busy ? 'busy' : research.ok ? 'found' : 'none'}`} role="status">
      <span className="sym" aria-hidden="true">
        {research.busy ? '●' : research.ok ? '✓' : '▲'}
      </span>
      <span className="msg">
        {research.text}
        {research.busy && '…'}
      </span>
    </div>
  )
}

/** The "Your own" tab of the Scan column: one form with a link box and an idea box, sent together. A link alone is
 *  remade; an idea alone is researched and written; with both, the link is the source and the idea is the user's
 *  direction for it. Which of the three will happen is said in words under the boxes as they are filled in. What
 *  was typed stays in the boxes when the engine refuses it. */
function AddOwn({ research, run }: { research: State['research']; run: (p: Promise<State>) => void }): ReactElement {
  const [url, setUrl] = useState('')
  const [idea, setIdea] = useState('')
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState('')
  const link = url.trim()
  const text = idea.trim()
  const submit = (e: FormEvent): void => {
    e.preventDefault()
    if ((!link && !text) || busy) return
    setBusy(true)
    setDone('')
    const p = api.addOwn(link, text)
    p.then((s) => {
      setUrl('')
      setIdea('')
      // A longer video is being watched: the line below says so. Anything else is a job already on its way.
      if (!s.research.busy) setDone(link ? 'Added. It starts at Breakdown, in the next column.' : 'Added. It is researched and written in the Script column.')
    })
      .catch(() => undefined)
      .finally(() => setBusy(false))
    run(p)
  }
  const what = link && text
    ? '▸ Both: the link is the source, and what you typed steers it (what to focus on, the angle to take).'
    : link
      ? '▸ Link only: it is remade as it is.'
      : text
        ? '▸ Idea only: its facts are researched and it is written from them. It stops if none are found.'
        : 'Fill in either box, or both. With both, the idea is your direction for that link.'
  return (
    <form className="topic" onSubmit={submit}>
      <label className="lbl" htmlFor="own-link">
        Link (optional)
      </label>
      <input id="own-link" placeholder="YouTube Short, TikTok, or a video up to 15 min" maxLength={300} autoComplete="off" value={url} onChange={(e) => setUrl(e.target.value)} />
      <label className="lbl" htmlFor="own-idea">
        {link ? 'Direction for that link (optional)' : 'Idea or direction (optional)'}
      </label>
      <textarea
        id="own-idea"
        className="idea-box"
        placeholder={link ? 'e.g. Only the part about the refund policy. Keep it fair to the studio.' : 'e.g. Why GTA 6 slipped to November, and what Take-Two said about it. Keep it fair to Rockstar.'}
        maxLength={link ? 1200 : 1500}
        value={idea}
        onChange={(e) => setIdea(e.target.value)}
      />
      <span className="small note" role="status">
        {what}
      </span>
      <div className="row">
        <button className="btn hot" type="submit" disabled={busy || (!link && !text)}>
          {busy ? (link ? 'Looking it up…' : 'Adding…') : '+ Add'}
        </button>
      </div>
      {done && (
        <div className="topic-line found" role="status">
          <span className="sym" aria-hidden="true">
            ✓
          </span>
          <span className="msg">{done}</span>
        </div>
      )}
      <ResearchLine research={research} />
      <span className="small note">
        A Short or a TikTok up to 3 minutes starts at Breakdown straight away. A longer YouTube video, up to 15 minutes, is watched for ideas you pick from below (one paid model call); a direction decides which ideas are offered.
      </span>
    </form>
  )
}

/** Type a topic, get Shorts about it from any channel as candidates. Told apart by words and symbols, never by colour. */
function TopicSearch({ research, run }: { research: State['research']; run: (p: Promise<State>) => void }): ReactElement {
  const [topic, setTopic] = useState('')
  const submit = (e: FormEvent): void => {
    e.preventDefault()
    const t = topic.trim()
    if (!t || research.busy) return
    run(api.research(t))
    setTopic('')
  }
  return (
    <form className="topic" onSubmit={submit}>
      <label className="lbl" htmlFor="topic-box">
        Research a topic
      </label>
      <input id="topic-box" placeholder="e.g. New games for December 2026" maxLength={120} autoComplete="off" value={topic} onChange={(e) => setTopic(e.target.value)} />
      <div className="row">
        <button className="btn hot" type="submit" disabled={research.busy || !topic.trim()}>
          Find Shorts
        </button>
        <span className="small note">Any channel, last 30 days</span>
      </div>
      {research.recent.length > 0 && (
        <div className="row" aria-label="Recent topics">
          {research.recent.map((t) => (
            <button key={t} type="button" className="btn again" title={`Put "${t}" back in the box`} onClick={() => setTopic(t)}>
              {t}
            </button>
          ))}
        </div>
      )}
      <ResearchLine research={research} />
      {!research.busy && research.cost > 0 && (
        <div className="small note" title="The one paid step of a search: a cheap model drops results that are off the topic. No Higgsfield credits are used.">
          This search cost ${research.cost.toFixed(4)} · all searches ${research.spent.toFixed(3)}
        </div>
      )}
    </form>
  )
}

/** Which half of the Scan column is shown: what the watched channels and searches turned up, or the user's own
 *  links and ideas. Each tab says how many candidates wait under it, so nothing waits unseen on the other one. */
export type ScanTab = 'found' | 'own'

function ScanTools({ channels, research, run, tab, setTab, found, own }: { channels: Channel[]; research: State['research']; run: (p: Promise<State>) => void; tab: ScanTab; setTab: (t: ScanTab) => void; found: number; own: number }): ReactElement {
  const [adding, setAdding] = useState(false)
  const [handle, setHandle] = useState('')
  const [role, setRole] = useState<'script' | 'footage'>('script')
  const [openId, setOpenId] = useState<number | null>(null)
  const opened = channels.find((c) => c.id === openId) ?? null
  const submit = (e: FormEvent): void => {
    e.preventDefault()
    const h = handle.trim()
    if (!h) return
    run(api.addChannel(h, role))
    setHandle('')
    setAdding(false)
  }
  const tabs = (
    <div className="scan-tabs" role="tablist" aria-label="What the Scan column shows">
      <button className="btn" type="button" role="tab" aria-selected={tab === 'found'} onClick={() => setTab('found')} title="Shorts found on the channels you watch and by topic search">
        {tab === 'found' ? '● ' : '○ '}Channels{found ? ` · ${found}` : ''}
      </button>
      <button className="btn" type="button" role="tab" aria-selected={tab === 'own'} onClick={() => setTab('own')} title="Add a Short yourself: a link, an idea of your own, or both together">
        {tab === 'own' ? '● ' : '○ '}+ Your own{own ? ` · ${own}` : ''}
      </button>
    </div>
  )
  if (tab === 'own')
    return (
      <>
        {tabs}
        <div className="add">
          <AddOwn research={research} run={run} />
          <div className="lbl" style={{ padding: '10px 8px 2px' }}>
            Ideas to pick
          </div>
        </div>
      </>
    )
  return (
    <>
      {tabs}
      <div>
        {channels.map((c) => (
          <button
            key={c.id}
            className={`chan ${c.enabled ? 'on' : 'off'} ${c.scanning ? 'scan' : ''}`}
            aria-haspopup="dialog"
            title="Click to pause or resume this creator, or to choose which of their games Shorts are taken from"
            onClick={() => setOpenId(c.id)}
          >
            <span className="dot" />
            <span>
              {c.name}
              {c.role === 'footage' && <span className="role">footage only</span>}
            </span>
            <span>{c.scanning ? 'checking…' : c.enabled ? (gamesNote(c) ?? c.subs ?? 'new') : 'paused'}</span>
          </button>
        ))}
        {opened && <ChannelDialog channel={opened} run={run} onClose={() => setOpenId(null)} />}
      </div>
      <div className="add">
        <div className="row">
          <button className="btn" onClick={() => setAdding((a) => !a)}>
            + Add channel
          </button>
          <button className="btn" onClick={() => run(api.scanNow())}>
            Scan now
          </button>
        </div>
        {adding && (
          <form onSubmit={submit}>
            <label className="lbl" htmlFor="add-handle">
              Channel handle or link
            </label>
            <input id="add-handle" placeholder="@handle" autoComplete="off" autoFocus value={handle} onChange={(e) => setHandle(e.target.value)} />
            <label className="lbl" htmlFor="add-role">
              Use it for
            </label>
            <select id="add-role" value={role} onChange={(e) => setRole(e.target.value as 'script' | 'footage')}>
              <option value="script">Scripts</option>
              <option value="footage">Footage only</option>
            </select>
            <div className="row">
              <button className="btn hot" type="submit">
                Add
              </button>
              <button className="btn" type="button" onClick={() => setAdding(false)}>
                Cancel
              </button>
            </div>
          </form>
        )}
        <TopicSearch research={research} run={run} />
        <div className="lbl" style={{ padding: '10px 8px 2px' }}>
          Over-performers
        </div>
      </div>
    </>
  )
}

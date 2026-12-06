import { useEffect, useState, type ReactElement } from 'react'
import { createPortal } from 'react-dom'
import { api, type Brief, type BriefLink, type JobAction, type OwnChoice, type OwnInfo } from './api'

/** The three places a finished Short can be made again from. Each makes a NEW job that takes the old one's place on the board. */
const WAYS: { action: JobAction; title: string; keeps: string; redo: string; cost: string }[] = [
  {
    action: 'restart',
    title: 'Everything',
    keeps: 'Keeps nothing but the topic.',
    redo: 'Breakdown, script, voice, shots, footage and video are all made again with what the app can do now.',
    cost: 'Costs a script, a full set of voice takes and, once approved, the covers.'
  },
  {
    action: 'restart_voice',
    title: 'From the voice',
    keeps: 'Keeps this script, word for word.',
    redo: 'The voice is recorded again, then new shots, new footage and a new video.',
    cost: 'Costs a full set of voice takes (nothing with the local voice) and, once approved, the covers.'
  },
  {
    action: 'restart_edit',
    title: 'From the footage',
    keeps: 'Keeps this script and these voice takes.',
    redo: 'New shot plan, new footage and a new video: the picture is made again, the sound is not.',
    cost: 'No voice credits. Covers once approved.'
  }
]

/** "Start again" on a finished card or in the job panel: asks, in the app's own dialog, how much to make again. */
/** The shares offered for the user's own footage. "set" = whatever Settings says. */
const SHARES: [string, string][] = [['auto', 'Automatic'], ['0', 'None'], ['25', '25%'], ['50', '50%'], ['75', '75%'], ['100', '100%']]

interface Row {
  url: string
  note: string
  from: string
  to: string
}
/** Seconds as m:ss, and back ("80", "1:20" and "0:01:20" all mean 80). null = not a time. */
const clock = (s: number): string => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`
const seconds = (text: string): number | null => {
  const parts = text.trim().split(':')
  if (!text.trim() || parts.length > 3 || parts.some((p) => !/^\d+(\.\d+)?$/.test(p))) return null
  return parts.reduce((sum, p) => sum * 60 + Number(p), 0)
}
const videoOf = (url: string): boolean => /(?:youtube\.com\/(?:watch\?(?:.*&)?v=|shorts\/|live\/|embed\/)|youtu\.be\/)[A-Za-z0-9_-]{11}/.test(url) || /^[A-Za-z0-9_-]{11}$/.test(url.trim())
/** A row's times: {} when both are empty, null when they cannot be used. */
const timesOf = (r: Row): { start?: number; end?: number } | null => {
  if (!r.from.trim() && !r.to.trim()) return {}
  const a = seconds(r.from)
  const b = seconds(r.to)
  return a === null || b === null || b - a < 2 ? null : { start: a, end: b }
}

export function RestartButton({ jobId, onPick }: { jobId: number; onPick: (action: JobAction, own?: OwnChoice, brief?: Brief) => void }): ReactElement {
  const [open, setOpen] = useState(false)
  // Own footage: what the engine knows of this Short's games, the share picked ("set" = as in Settings) and the games left unticked.
  const [info, setInfo] = useState<OwnInfo | null>(null)
  const [share, setShare] = useState('set')
  const [off, setOff] = useState<string[]>([])
  // What to change or focus on, and videos to take footage from. Times are typed as m:ss.
  const [notes, setNotes] = useState('')
  const [rows, setRows] = useState<Row[]>([])
  const [touched, setTouched] = useState(false)
  useEffect(() => {
    if (!open) return
    let live = true
    setInfo(null)
    setShare('set')
    setOff([])
    setNotes('')
    setRows([])
    setTouched(false)
    api.ownInfo(jobId).then(
      (i) => {
        if (!live) return
        setInfo(i)
        // What was asked of this job when it was itself started again is offered again, to keep or change.
        setNotes(i.brief?.notes ?? '')
        setRows((i.brief?.links ?? []).map((l) => ({ url: `https://www.youtube.com/watch?v=${l.video ?? ''}`, note: l.note, from: l.start === undefined ? '' : clock(l.start), to: l.end === undefined ? '' : clock(l.end) })))
      },
      () => undefined // an older engine, or the job just went: the window works without the own-footage part
    )
    return () => {
      live = false
    }
  }, [open, jobId])
  const indexed = info?.games.filter((g) => g.indexed) ?? []
  const setting = info ? (info.percent === null ? 'Automatic' : info.percent === 0 ? 'None' : `${info.percent}%`) : ''
  /** What to send with the Start again: nothing when nothing was changed here, so the new job follows Settings. */
  const choice = (): OwnChoice | undefined => {
    if (!info || indexed.length === 0 || (share === 'set' && off.length === 0)) return undefined
    const percent = share === 'set' ? (info.percent ?? 'auto') : share === 'auto' ? 'auto' : Number(share)
    return { percent, games: off.length === 0 ? null : indexed.filter((g) => !off.includes(g.name)).map((g) => g.name) }
  }
  const filled = rows.filter((r) => r.url.trim())
  /** Why the links cannot be sent as they stand, in plain words; '' when they can. */
  const trouble = filled.map((r, i) => (!videoOf(r.url) ? `Link ${i + 1} is not a YouTube video address.` : timesOf(r) === null ? `Link ${i + 1}: give both times as m:ss, the second at least 2 seconds after the first, or leave both empty.` : '')).find((t) => t) ?? ''
  /** Sent only when something here was typed or changed: left alone, the new job keeps what the old one was asked. */
  const brief = (): Brief | undefined => {
    if (!touched) return undefined
    return { notes: notes.trim(), links: filled.map((r): BriefLink => ({ url: r.url.trim(), note: r.note.trim(), ...(timesOf(r) ?? {}) })) }
  }
  const setRow = (i: number, change: Partial<Row>): void => {
    setTouched(true)
    setRows((all) => all.map((r, k) => (k === i ? { ...r, ...change } : r)))
  }
  useEffect(() => {
    if (!open) return
    const key = (e: KeyboardEvent): void => {
      if (e.key !== 'Escape') return
      e.stopImmediatePropagation() // Esc closes this dialog only, not the job panel under it
      e.preventDefault()
      setOpen(false)
    }
    addEventListener('keydown', key, true)
    return () => removeEventListener('keydown', key, true)
  }, [open])
  return (
    <>
      <button className="btn" title="Makes this topic again as a new job. You choose how much is made again. The new job replaces this card." onClick={() => setOpen(true)}>
        ↺ Start again…
      </button>
      {open &&
        createPortal(
        // Drawn on the page itself, over everything. A click in it must not reach the card it was opened from.
        <div onClick={(e) => e.stopPropagation()} onPointerDown={(e) => e.stopPropagation()}>
          <div className="scrim dlg-scrim" onClick={() => setOpen(false)} />
          <div className="dlg" role="dialog" aria-modal="true" aria-labelledby="dlg-restart-h">
            <h3 id="dlg-restart-h">Start this Short again</h3>
            <p>Makes a new job from the same topic, and <b>removes this card and its video from the app</b>. A file you already approved and saved stays in your finished folder. How much should be made again?</p>
            {info && info.games.length > 0 && (
              <div className="dlg-own">
                <b>Your own footage in the new Short</b>
                {!info.any ? (
                  <span>The app has found no index of your recordings. Set the index folder in Settings, under Your own footage. Until then the new Short uses trailers only.</span>
                ) : indexed.length === 0 ? (
                  <span>None of your recordings are indexed for {info.games.map((g) => g.name).join(', ')} yet, so the new Short uses trailers only.</span>
                ) : (
                  <>
                    <label>
                      <span>How much of each ticked game's shots</span>
                      <select aria-label="How much of the new Short shows your own footage" value={share} onChange={(e) => setShare(e.target.value)}>
                        <option value="set">As in Settings ({setting})</option>
                        {SHARES.map(([v, text]) => (
                          <option key={v} value={v}>
                            {text}
                          </option>
                        ))}
                      </select>
                    </label>
                    {info.games.map((g) => (
                      <label key={g.name} className="tick">
                        <input type="checkbox" disabled={!g.indexed || share === '0'} checked={g.indexed && !off.includes(g.name)} onChange={(e) => setOff((o) => (e.target.checked ? o.filter((n) => n !== g.name) : [...o, g.name]))} />
                        <span>
                          {g.name} <small>{g.indexed ? `${g.stretches} stretches indexed` : 'not indexed yet'}</small>
                        </span>
                      </label>
                    ))}
                    <span>Applies to whichever of the three ways you press below. Left alone, the new Short follows Settings.</span>
                  </>
                )}
              </div>
            )}
            <div className="dlg-own dlg-brief">
              <b>What to change or focus on</b>
              <textarea
                aria-label="Notes for the new Short"
                rows={3}
                maxLength={1200}
                placeholder="In your own words. For example: Shadow and Duelist are classes of this game, not other games. Show the death recap menu when it comes up."
                value={notes}
                onChange={(e) => {
                  setTouched(true)
                  setNotes(e.target.value)
                }}
              />
              <span>Steers the shot plan and the footage. With Everything, the script writer gets them too; the other two keep the script as it is.</span>
              <b>Footage links</b>
              {rows.map((r, i) => (
                <div key={i} className="brief-link">
                  <input aria-label={`Link ${i + 1}: YouTube address`} placeholder="YouTube address" value={r.url} onChange={(e) => setRow(i, { url: e.target.value })} />
                  <input aria-label={`Link ${i + 1}: what to take from it`} placeholder="What it shows, and where to use it" value={r.note} onChange={(e) => setRow(i, { note: e.target.value })} />
                  <input aria-label={`Link ${i + 1}: from`} className="brief-time" placeholder="from 1:20" value={r.from} onChange={(e) => setRow(i, { from: e.target.value })} />
                  <input aria-label={`Link ${i + 1}: to`} className="brief-time" placeholder="to 2:05" value={r.to} onChange={(e) => setRow(i, { to: e.target.value })} />
                  <button
                    type="button"
                    className="btn"
                    aria-label={`Remove link ${i + 1}`}
                    onClick={() => {
                      setTouched(true)
                      setRows((all) => all.filter((_r, k) => k !== i))
                    }}
                  >
                    ✕ Remove
                  </button>
                </div>
              ))}
              {rows.length < 5 && (
                <button type="button" className="btn" onClick={() => setRows((all) => [...all, { url: '', note: '', from: '', to: '' }])}>
                  + Add a link
                </button>
              )}
              <span>A link is used as footage of this Short's main subject. Without times the whole video is used (up to 15 minutes); with times, only that stretch (up to 3 minutes). Used when the footage is made again, which all three ways below do.</span>
              {trouble && (
                <span className="brief-trouble" role="alert">
                  ⚠ {trouble}
                </span>
              )}
            </div>
            <div className="dlg-ways">
              {WAYS.map((w, i) => (
                <button
                  key={w.action}
                  type="button"
                  className="dlg-way"
                  autoFocus={i === 0}
                  disabled={!!trouble}
                  onClick={() => {
                    setOpen(false)
                    onPick(w.action, choice(), brief())
                  }}
                >
                  <b>
                    {i + 1}. {w.title}
                  </b>
                  <span>{w.keeps}</span>
                  <span>{w.redo}</span>
                  <small>{w.cost}</small>
                </button>
              ))}
            </div>
            <p className="after">Only one render changed? “Edit” then “Save &amp; re-render” does that without a new job.</p>
            <div className="row">
              <button className="btn" onClick={() => setOpen(false)}>
                Cancel
              </button>
            </div>
          </div>
        </div>,
        document.body
        )}
    </>
  )
}

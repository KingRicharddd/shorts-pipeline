import { useEffect, useState, type ReactElement } from 'react'
import type { Job, Retry, State } from './api'

// A job whose stage failed is tried again by the engine on its own, up to three times. Everything the screen says
// about that lives here: the countdown (counted on this side between state updates, the engine is never asked for
// it), the wording, and remembering that a job which is now stuck got there by running out of tries.

/** The automatic retry a job is waiting for, or null. An older engine sends no such field. */
export function retryOf(j: Job): Retry | null {
  const r = j.retry
  if (!r || typeof r.attempt !== 'number' || typeof r.of !== 'number') return null
  return { attempt: r.attempt, of: r.of, in_seconds: Math.max(0, Math.round(Number(r.in_seconds) || 0)) }
}

/** When each waiting job's next try starts, by this PC's clock. Worked out once per state as it arrives, so a card
 *  and the job panel count down together and a panel opened late does not start from a stale number. */
const due = new Map<number, { attempt: number; at: number }>()

/** The last automatic retry seen for each job, to tell "stopped after 3 tries" from "stopped because it needs you":
 *  the state says `stuck` for both. Forgotten when the job leaves that stage or is retried by hand. */
const tried = new Map<number, { stage: number; attempt: number; of: number; stuck: boolean }>()

/** Call once per state, before the cards are drawn. */
export function noteRetries(state: State): void {
  const here = new Set<number>()
  for (const j of state.jobs) {
    here.add(j.id)
    const r = retryOf(j)
    if (r) {
      tried.set(j.id, { stage: j.stage, attempt: r.attempt, of: r.of, stuck: false })
      // The engine counts in whole seconds, so a new state that agrees with the running count to within a second and
      // a half leaves it alone (no jumping back and forth); anything further off, or a new try, sets it afresh.
      const at = Date.now() + r.in_seconds * 1000
      const d = due.get(j.id)
      if (!d || d.attempt !== r.attempt || Math.abs(d.at - at) > 1500) due.set(j.id, { attempt: r.attempt, at })
      continue
    }
    due.delete(j.id)
    const m = tried.get(j.id)
    if (!m) continue
    if (j.stage !== m.stage) tried.delete(j.id)
    else if (j.status === 'stuck') m.stuck = true
    else if (m.stuck || (j.status !== 'queued' && j.status !== 'working')) tried.delete(j.id)
  }
  for (const id of [...tried.keys(), ...due.keys()]) {
    if (!here.has(id)) {
      tried.delete(id)
      due.delete(id)
    }
  }
}

/** How many tries a stuck job used up before it stopped, or null when it stopped at its first try because it needs
 *  the user. The engine says so on the job (`tries`), also after a restart of the app; only an older engine, which
 *  sends no such field, is read from what this page saw. */
export function triesUsed(j: Job): number | null {
  if (j.status !== 'stuck') return null
  if (typeof j.tries === 'number') return j.tries > 1 ? j.tries : null
  const m = tried.get(j.id)
  return m && m.stage === j.stage && m.attempt >= m.of ? m.of : null
}

/** Whole seconds until the next try, counted down here four times a second. */
export function useRetryLeft(id: number, r: Retry | null): number {
  const [, tick] = useState(0)
  const at = r ? (due.get(id)?.at ?? 0) : 0
  useEffect(() => {
    if (!at || at <= Date.now()) return
    const iv = setInterval(() => {
      tick((n) => n + 1)
      if (Date.now() >= at) clearInterval(iv)
    }, 250)
    return () => clearInterval(iv)
  }, [at])
  return r ? Math.max(0, Math.ceil((at - Date.now()) / 1000)) : 0
}

export function retryWords(r: Retry, left: number, running: boolean): string {
  const which = `(try ${r.attempt} of ${r.of})`
  if (left > 0) return `Trying again in ${left} s ${which}`
  return running ? `Trying again as soon as there is room ${which}` : `Will try again when you press Start ${which}`
}

/** "↻ Trying again in 18 s (try 2 of 3)". A symbol and words: nothing here is told by colour. */
export function RetryLine({ job, running }: { job: Job; running: boolean }): ReactElement | null {
  const r = retryOf(job)
  const left = useRetryLeft(job.id, r)
  return r ? <span className="retry-line">↻ {retryWords(r, left, running)}</span> : null
}

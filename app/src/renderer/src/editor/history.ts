// Undo and redo for the edit plan (whole-plan snapshots, 100 deep, one entry per drag), and the playhead clock.
import { useCallback, useRef, useState, useSyncExternalStore } from 'react'
import type { EditPlan } from '../api'

const DEPTH = 100
export interface Hist {
  past: EditPlan[]
  cur: EditPlan
  fut: EditPlan[]
}
export interface History {
  plan: EditPlan
  canUndo: boolean
  canRedo: boolean
  /** A finished change: one undo step. */
  commit: (next: EditPlan) => void
  /** A change in the middle of a drag: shown at once, not yet an undo step. */
  live: (next: EditPlan) => void
  beginDrag: () => void
  /** Closes the drag: the whole drag becomes one undo step, or none if nothing moved. */
  endDrag: () => void
  undo: () => void
  redo: () => void
  /** Start over from this plan with nothing to undo (after loading). */
  reset: (p: EditPlan) => void
}

const same = (a: EditPlan, b: EditPlan): boolean => JSON.stringify(a) === JSON.stringify(b)

// The steps themselves, apart from React so they can be tried on their own (bench: history_check.mjs).
/** A drag that began at `base` closed into one undo step, or none if nothing moved. */
export const settle = (x: Hist, base: EditPlan | null): Hist => (base && !same(base, x.cur) ? { past: [...x.past.slice(-(DEPTH - 1)), base], cur: x.cur, fut: [] } : x)
export const commitStep = (x: Hist, next: EditPlan): Hist => (same(x.cur, next) ? x : { past: [...x.past.slice(-(DEPTH - 1)), x.cur], cur: next, fut: [] })
export const undoStep = (x: Hist): Hist => (x.past.length ? { past: x.past.slice(0, -1), cur: x.past[x.past.length - 1], fut: [x.cur, ...x.fut] } : x)
export const redoStep = (x: Hist): Hist => (x.fut.length ? { past: [...x.past, x.cur], cur: x.fut[0], fut: x.fut.slice(1) } : x)

export function useHistory(initial: EditPlan): History {
  const [h, setH] = useState<Hist>({ past: [], cur: initial, fut: [] })
  const dragBase = useRef<EditPlan | null>(null)
  const latest = useRef(h)
  latest.current = h
  /** The plan the open drag began at, and the drag is closed. A change made while a drag is open (a key pressed in
   *  the middle of one, or after a slider was moved with the arrow keys) first makes the drag so far its own step:
   *  it used to be pushed onto the undo list AFTER that change, which put the two steps in the wrong order. */
  const closeDrag = (): EditPlan | null => {
    const base = dragBase.current
    dragBase.current = null
    return base
  }

  const commit = useCallback((next: EditPlan) => {
    const base = closeDrag()
    setH((x) => commitStep(settle(x, base), next))
  }, [])
  const live = useCallback((next: EditPlan) => setH((x) => ({ ...x, cur: next })), [])
  const beginDrag = useCallback(() => {
    if (!dragBase.current) dragBase.current = latest.current.cur
  }, [])
  const endDrag = useCallback(() => {
    const base = closeDrag()
    if (base) setH((x) => settle(x, base))
  }, [])
  const undo = useCallback(() => {
    const base = closeDrag()
    setH((x) => undoStep(settle(x, base)))
  }, [])
  const redo = useCallback(() => {
    const base = closeDrag()
    setH((x) => redoStep(settle(x, base)))
  }, [])
  const reset = useCallback((p: EditPlan) => {
    dragBase.current = null
    setH({ past: [], cur: p, fut: [] })
  }, [])

  return { plan: h.cur, canUndo: h.past.length > 0, canRedo: h.fut.length > 0, commit, live, beginDrag, endDrag, undo, redo, reset }
}

/** Where the playhead is and whether the preview is playing. It changes 60 times a second while playing, so it lives
 *  outside React's state: only the few parts that show the time (playhead, captions, readouts) listen to it. */
export class Clock {
  t = 0
  playing = false
  private subs = new Set<() => void>()
  subscribe = (fn: () => void): (() => void) => {
    this.subs.add(fn)
    return () => this.subs.delete(fn)
  }
  set(t: number, playing = this.playing): void {
    if (t === this.t && playing === this.playing) return
    this.t = t
    this.playing = playing
    this.subs.forEach((fn) => fn())
  }
}

/** A value worked out from the clock. The part redraws only when that value changes, not on every frame. */
export function useClock<T>(clock: Clock, pick: (c: Clock) => T): T {
  return useSyncExternalStore(clock.subscribe, () => pick(clock))
}

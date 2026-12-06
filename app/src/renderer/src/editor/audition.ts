// "Hear": a sound from the library or a music track played by itself, before it is placed. One at a time for the whole
// editor, so a second one stops the first, and so playing the Short, a render or leaving the editor can stop it.
let now: { el: HTMLAudioElement; done: () => void } | null = null

/** Stop whatever is being heard. Its owner is told through the `done` it gave. */
export function stopAudition(): void {
  const was = now
  now = null
  if (!was) return
  was.el.pause()
  was.done()
}

/** Play one file by itself, stopping any other. `done` is called once, when it ends, fails or is stopped. */
export function audition(url: string, volume: number, done: () => void): void {
  stopAudition()
  const el = new Audio(url)
  el.volume = volume
  const mine = { el, done }
  const end = (): void => {
    if (now !== mine) return
    now = null
    done()
  }
  el.onended = end
  el.onerror = end
  now = mine
  void el.play().catch(end)
}

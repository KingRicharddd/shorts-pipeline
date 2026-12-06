import { useEffect, useSyncExternalStore, type ReactElement } from 'react'
import type { UpdateInfo } from './api'

/** What is known about updates, shared by the top bar's button and the Settings panel. */
interface Known {
  info: UpdateInfo | null
  checking: boolean
  /** Percent downloaded while an update is being fetched; null when none is. */
  percent: number | null
  /** The update is downloaded and checked: only a restart is left. */
  ready: boolean
  /** Why the last download or restart did not work, in plain words. */
  problem: string
}

let known: Known = { info: null, checking: false, percent: null, ready: false, problem: '' }
const listeners = new Set<() => void>()
const set = (next: Partial<Known>): void => {
  known = { ...known, ...next }
  listeners.forEach((f) => f())
}
const useKnown = (): Known =>
  useSyncExternalStore(
    (f) => {
      listeners.add(f)
      return () => void listeners.delete(f)
    },
    () => known
  )

/** Ask whether a newer version is out. Called once when the app opens, and by the Check for updates button. */
export async function checkForUpdate(): Promise<void> {
  const shell = window.shell?.update
  if (!shell || known.checking || known.percent !== null) return
  set({ checking: true, problem: '' })
  try {
    const info = await shell.check()
    set({ info, ready: info.ready && info.available, checking: false })
  } catch {
    set({ checking: false, info: null, problem: 'The check could not be made.' })
  }
}

async function install(): Promise<void> {
  const shell = window.shell?.update
  if (!shell || known.percent !== null) return
  set({ percent: 0, problem: '' })
  const stop = shell.onProgress((percent) => set({ percent }))
  let why: string
  try {
    why = await shell.download()
  } catch {
    why = 'The download could not be started.'
  }
  stop()
  set({ percent: null, ready: why === '', problem: why })
}

async function restart(): Promise<void> {
  const shell = window.shell?.update
  if (!shell) return
  try {
    const why = await shell.restart()
    if (why) set({ problem: why })
  } catch {
    set({ problem: 'The app could not be restarted. Quit it from the tray and open it again.' })
  }
}

/** The one button that matters right now, or nothing. Told in words and a mark, never by colour alone. */
function Action({ k }: { k: Known }): ReactElement | null {
  if (k.percent !== null)
    return (
      <button className="btn" type="button" disabled>
        Downloading {k.percent}%
      </button>
    )
  if (k.ready)
    return (
      <button className="btn hot" type="button" onClick={() => void restart()}>
        ↻ Restart to finish update
      </button>
    )
  if (k.info?.available && k.info.installed && k.info.custom)
    return (
      <span className="small update-custom" title="This copy has your own changes, so the new version is not installed over it. Ask your Claude: Bring in the new version of Shorts Pipeline.">
        ▲ Version {k.info.latest} is out · ask your Claude
      </span>
    )
  if (k.info?.available && k.info.installed)
    return (
      <button className="btn hot" type="button" onClick={() => void install()}>
        ▲ Install update {k.info.latest}
      </button>
    )
  return null
}

/** In the top bar: shows only when there is an update to install or a restart waiting. */
export function UpdateButton(): ReactElement | null {
  const k = useKnown()
  useEffect(() => {
    void checkForUpdate()
  }, [])
  return <Action k={k} />
}

/** In Settings: the version, what the last check found, and the Check for updates button. */
export function UpdatePanel(): ReactElement | null {
  const k = useKnown()
  if (!window.shell?.update) return null
  const i = k.info
  const status = k.checking
    ? 'Checking…'
    : k.ready
      ? `Version ${i?.latest ?? ''} is downloaded. Restart the app to finish installing it. Your Shorts and settings are kept.`
      : k.percent !== null
        ? `Downloading version ${i?.latest ?? ''}…`
        : !i
          ? 'Not checked yet.'
          : i.error
            ? `▲ ${i.error}`
            : i.available
              ? i.installed
                ? i.custom
                  ? `▲ Version ${i.latest} is out. You have ${i.current}, with your own changes, so it is not replaced from here. Ask your Claude: "Bring in the new version of Shorts Pipeline." It keeps your changes.`
                  : `▲ Version ${i.latest} is available. You have ${i.current}.`
                : `Version ${i.latest} is out. This is a working copy (${i.current}), so it is not updated from here.`
              : `✓ You have the newest version (${i.current}).`
  return (
    <div className="set-col">
      <span className="lbl">Updates</span>
      <div className="small" role="status">
        {status}
      </div>
      {i?.available && i.notes && !k.ready && <pre className="small update-notes">{i.notes}</pre>}
      {k.problem && <div className="small post-err">▲ {k.problem}</div>}
      <div className="row">
        <button className="btn" type="button" disabled={k.checking || k.percent !== null} onClick={() => void checkForUpdate()}>
          Check for updates
        </button>
        <Action k={k} />
      </div>
      <div className="small hint">The app checks when it opens. An update is downloaded from the app's GitHub page and checked before it is installed; installing needs a restart.</div>
    </div>
  )
}

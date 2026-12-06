import { useEffect, useRef, useState, type ReactElement } from 'react'
import { createPortal } from 'react-dom'
import { api, type Channel, type State } from './api'

/** What a creator's row says on its right: how many of their games are taken, when not all of them are. */
export function gamesNote(c: Channel): string | null {
  const g = c.games
  if (!g || g.all) return null
  const on = g.list.filter((x) => x.on).length
  const fresh = g.list.some((x) => x.new) ? ' · new' : ''
  return `${on} of ${g.list.length} games${fresh}`
}

/**
 * One creator: pause or resume the scan of them, choose which of the games they cover Shorts are taken from, or
 * take them off the list (asked twice, in words: a wrong handle is the usual reason).
 * The list comes from a look at their latest Shorts, made the first time this opens and again on "Rescan".
 * On and off are said in words and ticks, never by colour.
 */
export function ChannelDialog({ channel: c, run, onClose }: { channel: Channel; run: (p: Promise<State>) => void; onClose: () => void }): ReactElement {
  const g = c.games
  const asked = useRef(false)
  const [sure, setSure] = useState(false) // Remove was pressed once: the second press does it
  useEffect(() => {
    // Never scanned: look once, by itself, so the list is there to choose from.
    if (asked.current || !g || g.scanned || g.busy || g.problem || c.role !== 'script') return
    asked.current = true
    run(api.scanChannelGames(c.id))
  }, [c.id, c.role, g, run])
  useEffect(() => {
    const key = (e: KeyboardEvent): void => {
      if (e.key !== 'Escape') return
      e.stopImmediatePropagation()
      e.preventDefault()
      onClose()
    }
    addEventListener('keydown', key, true)
    return () => removeEventListener('keydown', key, true)
  }, [onClose])
  const set = (body: { all?: boolean; other?: boolean; games?: Record<string, boolean> }): void => run(api.setChannelGames(c.id, body))
  const on = g ? g.list.filter((x) => x.on).length : 0
  return createPortal(
    <div onClick={(e) => e.stopPropagation()} onPointerDown={(e) => e.stopPropagation()}>
      <div className="scrim dlg-scrim" onClick={onClose} />
      <div className="dlg chan-dlg" role="dialog" aria-modal="true" aria-labelledby="dlg-chan-h">
        <h3 id="dlg-chan-h">{c.name}</h3>
        <p>
          {c.handle}
          {c.subs ? ` · ${c.subs} subscribers` : ''}
          {c.role === 'footage' ? ' · footage only' : ''}
        </p>
        <label className="tick big">
          <input type="checkbox" checked={c.enabled} onChange={(e) => run(api.setChannel(c.id, e.target.checked))} />
          <span>
            Scan this creator <small>{c.enabled ? 'On: checked on every sweep' : 'Paused: skipped until switched back on'}</small>
          </span>
        </label>
        {c.role === 'script' && g && (
          <div className="dlg-own">
            <b>Games to take Shorts from</b>
            <label className="tick">
              <input type="checkbox" checked={g.all} onChange={(e) => set({ all: e.target.checked })} />
              <span>
                All games <small>{g.all ? 'Every over-performer is offered, including games they pick up later' : 'Off: only the games ticked below'}</small>
              </span>
            </label>
            {g.list.length === 0 && !g.busy && !g.problem && <span>{g.scanned ? 'No game could be named from their latest Shorts.' : 'Not scanned yet.'}</span>}
            {g.list.map((x) => (
              <label key={x.title} className="tick sub">
                <input type="checkbox" disabled={g.all} checked={g.all || x.on} onChange={(e) => set({ games: { [x.title]: e.target.checked } })} />
                <span>
                  {x.title} {x.new && <small className="new">NEW since you chose</small>}
                </span>
              </label>
            ))}
            {g.list.length > 0 && (
              <label className="tick sub">
                <input type="checkbox" disabled={g.all} checked={g.all || g.other} onChange={(e) => set({ other: e.target.checked })} />
                <span>
                  Anything else <small>Shorts about no one game: general news, lists</small>
                </span>
              </label>
            )}
            {!g.all && g.list.length > 0 && (
              <span>
                {on} of {g.list.length} games on. A game they start covering later is added here switched off and marked NEW.
              </span>
            )}
            {g.problem && <span className="warn">⚠ The scan of their games failed: {g.problem}</span>}
            <div className="row">
              <button className="btn" disabled={g.busy} title="Reads their latest Shorts again and adds any game not yet on the list. One small model request, a fraction of a cent." onClick={() => run(api.scanChannelGames(c.id))}>
                {g.busy ? 'Scanning their Shorts…' : '↻ Rescan games'}
              </button>
              <small>{g.scanned ? `Last scanned ${g.scanned}, from their latest 15 Shorts` : ''}</small>
            </div>
          </div>
        )}
        {sure && (
          <p className="warn" role="alert">
            Remove {c.handle} from the list? It is no longer scanned. Shorts already picked from it stay on the board.
          </p>
        )}
        <div className="row">
          {sure ? (
            <>
              <button
                className="btn hot"
                onClick={() => {
                  run(api.removeChannel(c.id))
                  onClose()
                }}
              >
                Yes, remove
              </button>
              <button className="btn" autoFocus onClick={() => setSure(false)}>
                Keep it
              </button>
            </>
          ) : (
            <>
              <button className="btn hot" autoFocus onClick={onClose}>
                Done
              </button>
              <button className="btn chan-remove" title="Takes this channel off the list. Use it when the handle was wrong." onClick={() => setSure(true)}>
                ✕ Remove channel
              </button>
            </>
          )}
        </div>
      </div>
    </div>,
    document.body
  )
}

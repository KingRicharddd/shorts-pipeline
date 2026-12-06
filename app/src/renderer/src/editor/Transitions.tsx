import { memo, useMemo, useState, type ReactElement } from 'react'
import { sfxUrl, type EditTransition, type SfxItem, type SfxLibrary } from '../api'
import { audition, stopAudition } from './audition'

/** The drag type a combo carries from this panel to a shot change on the timeline. */
export const TRANS_DRAG = 'text/transition'
const MINE_KEY = 'shorts.combos'

/** What a combo puts on a shot change: everything of a transition but which shot change and its id. */
export type Combo = Pick<EditTransition, 'kind' | 'seconds' | 'blur' | 'sound' | 'gain_db'>
export interface NamedCombo extends Combo {
  name: string
}

export const KINDS: Record<EditTransition['kind'], { name: string; mark: string; says: string }> = {
  push_left: { name: 'Push left', mark: '←', says: 'The next shot pushes this one out to the left.' },
  push_right: { name: 'Push right', mark: '→', says: 'The next shot pushes this one out to the right.' },
  push_up: { name: 'Push up', mark: '↑', says: 'The next shot pushes this one up and out.' },
  push_down: { name: 'Push down', mark: '↓', says: 'The next shot pushes this one down and out.' },
  fade: { name: 'Dissolve', mark: '◐', says: 'One shot melts into the next.' },
  zoom: { name: 'Zoom through', mark: '⊕', says: 'The shot zooms in and the next one comes out of it.' }
}

/** The app's own sounds the built-in combos use, by file name (engine sfx\earshot): found in the library by name. */
const SWISH = ['swish flick', 'whoosh fast tight', 'swish', 'whoosh']
const BIG = ['whoosh big gust', 'whoosh big', 'whoosh']

function find(lib: SfxItem[], wanted: string[]): string | null {
  const plain = (s: string): string => s.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()
  for (const w of wanted) {
    const hit = lib.find((s) => s.pack === 'Built in' && plain(s.name).includes(w)) ?? lib.find((s) => plain(s.name).includes(w))
    if (hit) return hit.id
  }
  return null
}

export function loadMine(): NamedCombo[] {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(MINE_KEY) ?? '[]')
    return Array.isArray(v) ? (v as NamedCombo[]).filter((c) => c && typeof c.name === 'string' && c.kind in KINDS) : []
  } catch {
    return []
  }
}
export function saveMine(list: NamedCombo[]): void {
  try {
    localStorage.setItem(MINE_KEY, JSON.stringify(list.slice(0, 24)))
  } catch {
    /* kept for this session only */
  }
}

/** The Transitions tab: ready-made transition and sound pairs, and the user's own, to drag onto a shot change. */
export const TransitionsPanel = memo(function TransitionsPanel(p: {
  lib: SfxLibrary | null
  /** Goes up when a combo was saved from the details panel, so the list is read again. */
  saved: number
  /** How many shot changes this Short has. */
  cuts: number
  onAdd: (c: Combo) => void
  onAll: (c: Combo) => void
}): ReactElement {
  const sounds = p.lib?.sounds ?? []
  const [mineN, setMineN] = useState(0)
  const [playing, setPlaying] = useState<string | null>(null)
  const mine = useMemo(loadMine, [p.saved, mineN])
  const builtIn = useMemo((): NamedCombo[] => {
    const swish = find(sounds, SWISH)
    const big = find(sounds, BIG)
    const push = (kind: EditTransition['kind']): NamedCombo => ({ name: `${KINDS[kind].name} + swish`, kind, seconds: 0.2, blur: true, sound: swish, gain_db: 0 })
    return [
      push('push_left'),
      push('push_right'),
      push('push_up'),
      push('push_down'),
      { name: 'Zoom through + whoosh', kind: 'zoom', seconds: 0.3, blur: false, sound: big, gain_db: -3 },
      { name: 'Dissolve, no sound', kind: 'fade', seconds: 0.3, blur: false, sound: null, gain_db: 0 }
    ]
  }, [sounds])
  const byId = useMemo(() => new Map(sounds.map((s) => [s.id, s])), [sounds])

  const hear = (key: string, c: Combo): void => {
    if (playing === key || !c.sound) return stopAudition()
    audition(sfxUrl(c.sound), 1, () => setPlaying((x) => (x === key ? null : x)))
    setPlaying(key)
  }
  const row = (c: NamedCombo, key: string, own: boolean): ReactElement => {
    const combo: Combo = { kind: c.kind, seconds: c.seconds, blur: c.blur, sound: c.sound, gain_db: c.gain_db }
    const snd = c.sound ? (byId.get(c.sound)?.name ?? (p.lib ? '▲ sound missing' : '…')) : 'no sound'
    return (
      <div
        key={key}
        className="ed-combo"
        draggable
        onDragStart={(e) => {
          e.dataTransfer.setData(TRANS_DRAG, JSON.stringify(combo))
          e.dataTransfer.effectAllowed = 'copy'
        }}
        onClick={() => hear(key, combo)}
        onDoubleClick={() => {
          stopAudition()
          p.onAdd(combo)
        }}
        title={`${KINDS[c.kind].says} Click to hear its sound. Drag it onto a shot change on the timeline, or double-click to put it on the shot change nearest the playhead.`}
      >
        <span className="ed-combo-mark" aria-hidden="true">
          {playing === key ? '■' : KINDS[c.kind].mark}
        </span>
        <span className="ed-snd-n">
          <b>{c.name}</b>
          <small>
            {c.seconds.toFixed(2)} s{c.blur && c.kind.startsWith('push') ? ' · motion blur' : ''} · {snd}
          </small>
        </span>
        <button
          type="button"
          className="btn ed-combo-all"
          title={`Puts this on all ${p.cuts} shot changes. Ctrl+Z takes it back.`}
          disabled={p.cuts < 1}
          onClick={(e) => {
            e.stopPropagation()
            p.onAll(combo)
          }}
          onDoubleClick={(e) => e.stopPropagation()}
        >
          All
        </button>
        {own && (
          <button
            type="button"
            className="ed-star"
            aria-label={`Remove my combo ${c.name}`}
            title="Remove this combo from the list"
            onClick={(e) => {
              e.stopPropagation()
              saveMine(mine.filter((m) => m.name !== c.name))
              setMineN((n) => n + 1)
            }}
            onDoubleClick={(e) => e.stopPropagation()}
          >
            ✕
          </button>
        )}
      </div>
    )
  }
  return (
    <aside className="ed-panel ed-lib" aria-label="Transitions">
      <div className="ed-panel-h">
        <h3>Transitions</h3>
        <span className="mono small">with sound</span>
      </div>
      <div className="ed-combos">
        {mine.length > 0 && <div className="ed-sub">My combos</div>}
        {mine.map((c) => row(c, `m:${c.name}`, true))}
        <div className="ed-sub">Built in</div>
        {builtIn.map((c) => row(c, `b:${c.name}`, false))}
      </div>
      <p className="ed-note">
        Drag one onto a shot change on the timeline. Click it there to change its direction, length or sound, then “Save as my combo” to keep your own. The preview shows the move and plays its sound; the motion blur is only in the render.
      </p>
    </aside>
  )
})

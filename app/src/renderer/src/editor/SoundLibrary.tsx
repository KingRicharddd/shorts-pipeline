import { memo, useEffect, useMemo, useRef, useState, type ReactElement } from 'react'
import { sfxUrl, type SfxItem, type SfxLibrary } from '../api'
import { audition, stopAudition } from './audition'
import { SFX_DRAG } from './Timeline'

const CATS = ['All', 'Impacts', 'Whooshes', 'Risers', 'Pops', 'Glitch', 'Shutter', 'Other', 'Favorites', 'Recent']
const FAV_KEY = 'shorts.sfxFav'
const RECENT_KEY = 'shorts.sfxRecent'
const ROW = 38 // px: every row is this tall, which is what lets the list draw only the rows in view
const SPARE = 6

/** Favourites and recently placed sounds live in this PC's browser storage. Storage that is full or switched off must never break the editor. */
function load(key: string): string[] {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(key) ?? '[]')
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []
  } catch {
    return []
  }
}
function store(key: string, v: string[]): void {
  try {
    localStorage.setItem(key, JSON.stringify(v))
  } catch {
    /* kept for this session only */
  }
}
/** Remember a sound as just used, newest first, 30 at most. */
export function noteRecent(id: string): void {
  store(RECENT_KEY, [id, ...load(RECENT_KEY).filter((x) => x !== id)].slice(0, 30))
}

export const SoundLibrary = memo(function SoundLibrary(p: {
  lib: SfxLibrary | null
  /** Why the list could not be loaded, when it could not. */
  problem: string
  /** False when the user has set no sounds folder: only the built-in sounds are listed. */
  hasFolder: boolean
  /** The sound last clicked: what Swap puts in. */
  hot: string | null
  setHot: (id: string | null) => void
  /** Goes up each time a sound is placed, so Recent is read again. */
  placed: number
  onAdd: (id: string) => void
}): ReactElement {
  const [q, setQ] = useState('')
  const [cat, setCat] = useState('All')
  const [pack, setPack] = useState('')
  const [fav, setFav] = useState<string[]>(() => load(FAV_KEY))
  const [playing, setPlaying] = useState<string | null>(null)
  const list = useRef<HTMLDivElement>(null)
  const [top, setTop] = useState(0)
  const [height, setHeight] = useState(300)
  const recent = useMemo(() => load(RECENT_KEY), [p.placed])

  const sounds = p.lib?.sounds ?? []
  /** Each sound with its searchable text, built once: typing then only compares strings. */
  const indexed = useMemo(() => sounds.map((s) => ({ s, text: `${s.name} ${s.category} ${s.pack}`.toLowerCase() })), [sounds])
  const favSet = useMemo(() => new Set(fav), [fav])
  const shown = useMemo(() => {
    const words = q.toLowerCase().split(/\s+/).filter(Boolean)
    if (cat === 'Recent') {
      const by = new Map(sounds.map((s) => [s.id, s]))
      return recent.map((id) => by.get(id)).filter((s): s is SfxItem => !!s && (!pack || s.pack === pack) && words.every((w) => `${s.name} ${s.category} ${s.pack}`.toLowerCase().includes(w)))
    }
    return indexed.filter(({ s, text }) => (cat === 'All' || (cat === 'Favorites' ? favSet.has(s.id) : s.category === cat)) && (!pack || s.pack === pack) && words.every((w) => text.includes(w))).map((x) => x.s)
  }, [indexed, sounds, q, cat, pack, favSet, recent])
  const counts = useMemo(() => {
    const n: Record<string, number> = { All: sounds.length, Favorites: sounds.filter((s) => favSet.has(s.id)).length, Recent: recent.filter((id) => sounds.some((s) => s.id === id)).length }
    for (const s of sounds) n[s.category] = (n[s.category] ?? 0) + 1
    return n
  }, [sounds, favSet, recent])

  useEffect(() => {
    const el = list.current
    if (!el) return
    const ro = new ResizeObserver(() => setHeight(el.clientHeight))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  // A new search or category starts at the top of its results.
  useEffect(() => {
    if (list.current) list.current.scrollTop = 0
    setTop(0)
  }, [q, cat, pack])
  useEffect(() => stopAudition, [])

  /** Hear a sound by itself. Clicking the one that is playing stops it. Anything else being heard stops first. */
  const hear = (id: string): void => {
    if (playing === id) return stopAudition()
    audition(sfxUrl(id), 1, () => setPlaying((x) => (x === id ? null : x)))
    setPlaying(id)
  }
  const stop = stopAudition
  const toggleFav = (id: string): void =>
    setFav((v) => {
      const next = v.includes(id) ? v.filter((x) => x !== id) : [...v, id]
      store(FAV_KEY, next)
      return next
    })

  const first = Math.max(0, Math.floor(top / ROW) - SPARE)
  const last = Math.min(shown.length, Math.ceil((top + height) / ROW) + SPARE)

  return (
    <aside className="ed-panel ed-lib" aria-label="Sounds">
      <div className="ed-panel-h">
        <h3>Sounds</h3>
        <span className="mono small">
          {shown.length.toLocaleString('en-US')} of {sounds.length.toLocaleString('en-US')}
        </span>
      </div>
      {(p.lib?.pending ?? 0) > 0 && (
        <div className="ed-note ed-measuring" role="status" title="The engine is reading your sound folder to find each sound's length and its hit. Every sound can be heard and placed meanwhile; one you hear or place is measured at once.">
          ● Measuring: {p.lib!.pending.toLocaleString('en-US')} to go. Use any meanwhile.
        </div>
      )}
      <div className="ed-find">
      <input
        id="ed-search"
        className="ed-input"
        type="search"
        placeholder="Search sounds  ( / )"
        autoComplete="off"
        spellCheck={false}
        value={q}
        onChange={(e) => setQ(e.target.value)}
        onKeyDown={(e) => {
          const pick = p.hot ?? shown[0]?.id
          if (e.key === 'Enter' && pick) {
            p.onAdd(pick)
            e.currentTarget.blur()
          }
        }}
      />
      {(p.lib?.packs.length ?? 0) > 1 && (
        <select className="ed-input" aria-label="Sound pack" value={pack} onChange={(e) => setPack(e.target.value)}>
          <option value="">All packs</option>
          {p.lib!.packs.map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
      )}
      </div>
      <div className="ed-cats" role="radiogroup" aria-label="Kind of sound">
        {CATS.filter((c) => c === 'All' || (counts[c] ?? 0) > 0).map((c) => (
          <button key={c} type="button" role="radio" aria-checked={cat === c} className="ed-cat" onClick={() => setCat(c)}>
            {c === 'Favorites' ? '★ ' : ''}
            {c}
            <span className="mono">{counts[c] ?? 0}</span>
          </button>
        ))}
      </div>
      <div className="ed-snd-list" ref={list} onScroll={(e) => setTop(e.currentTarget.scrollTop)}>
        <div style={{ height: shown.length * ROW, position: 'relative' }}>
          {shown.slice(first, last).map((s, k) => {
            const on = playing === s.id
            return (
              <div
                key={s.id}
                className={`ed-snd${p.hot === s.id ? ' hot' : ''}`}
                style={{ transform: `translateY(${(first + k) * ROW}px)` }}
                draggable
                onDragStart={(e) => {
                  e.dataTransfer.setData(SFX_DRAG, s.id)
                  e.dataTransfer.effectAllowed = 'copy'
                }}
                onClick={() => {
                  p.setHot(s.id)
                  hear(s.id)
                }}
                onDoubleClick={() => {
                  stop()
                  p.onAdd(s.id)
                }}
                title={`Click to hear it, click again to stop. Double-click puts it at the playhead. Or drag it onto the Sounds lane.${s.measured ? '' : ' Not measured yet: its length shows once the engine has read it, which hearing or placing it does at once.'}`}
              >
                <span className={`ed-snd-play${on ? ' on' : ''}`} aria-hidden="true">
                  {on ? '■' : '▶'}
                </span>
                <span className="ed-snd-n">
                  <b>{s.name}</b>
                  <small>
                    {s.category} · {s.pack}
                  </small>
                </span>
                <span className="mono ed-snd-len">{s.measured ? `${s.seconds.toFixed(1)}s` : 'measuring…'}</span>
                <button
                  type="button"
                  className={`ed-star${favSet.has(s.id) ? ' on' : ''}`}
                  aria-pressed={favSet.has(s.id)}
                  aria-label={favSet.has(s.id) ? `Remove ${s.name} from favourites` : `Add ${s.name} to favourites`}
                  onClick={(e) => {
                    e.stopPropagation()
                    toggleFav(s.id)
                  }}
                  onDoubleClick={(e) => e.stopPropagation()}
                >
                  {favSet.has(s.id) ? '★' : '☆'}
                </button>
              </div>
            )
          })}
        </div>
        {p.problem ? (
          <div className="ed-note warn">▲ The sound list could not be loaded. {p.problem}</div>
        ) : !p.lib ? (
          <div className="ed-note">Loading the sounds…</div>
        ) : (
          shown.length === 0 && <div className="ed-note">No sounds match.</div>
        )}
      </div>
      {p.lib && !p.hasFolder && <div className="ed-note">These are the built-in sounds. To use your own packs, set a Sound effects folder in Settings.</div>}
    </aside>
  )
})

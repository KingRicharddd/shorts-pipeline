import { memo, useEffect, useState, type ReactElement } from 'react'
import { audioUrl, type Chunk } from '../api'
import { audition, stopAudition } from './audition'
import { fmtTc } from './editMath'

export const MAX_CLIP_WORDS = 60 // engine/voice.py MAX_CHUNK_WORDS

const words = (s: string): number => s.split(/\s+/).filter(Boolean).length
const tidy = (s: string): string => s.split(/\s+/).filter(Boolean).join(' ')

/** The Voice tab: every clip of the voice track. Hear one, change what it says, have it said again. The video only
 *  changes at the next Save & re-render, which joins the track again and moves the shots, captions, sounds and
 *  zooms to fit the new length. */
export const VoicePanel = memo(function VoicePanel(p: {
  jobId: number
  chunks: Chunk[]
  /** Where each clip sits in the voice track the video was made with. */
  spans: { index: number; start: number; end: number }[]
  /** Which voice says a new take. */
  voice: string
  /** A take was changed and the video has not been rendered with it yet. */
  stale: boolean
  problem: string
  onRevoice: (index: number, text: string | null) => void
  /** Put an earlier take back. Costs nothing. */
  onUseTake: (index: number, take: number) => void
  onSeek: (t: number) => void
}): ReactElement {
  const [sel, setSel] = useState<number | null>(null)
  const [draft, setDraft] = useState('')
  const [playing, setPlaying] = useState<number | string | null>(null)
  const cur = sel === null ? undefined : p.chunks.find((c) => c.index === sel)
  // The text box follows the clip: a new take with new words shows them, a failed one shows the old words again.
  const curText = cur?.text ?? ''
  useEffect(() => setDraft(curText), [sel, curText])
  useEffect(() => stopAudition, [])

  const hear = (c: Chunk): void => {
    if (playing === c.index) return stopAudition()
    audition(audioUrl(p.jobId, c.index, c.take), 1, () => setPlaying((x) => (x === c.index ? null : x)))
    setPlaying(c.index)
  }
  const hearOld = (c: Chunk, take: number): void => {
    const key = `${c.index}:${take}`
    if (playing === key) return stopAudition()
    audition(audioUrl(p.jobId, c.index, take), 1, () => setPlaying((x) => (x === key ? null : x)))
    setPlaying(key)
  }
  const changed = !!cur && tidy(draft) !== cur.text
  const n = words(draft)
  const busy = p.chunks.some((c) => c.status === 'generating')
  return (
    <aside className="ed-panel ed-lib" aria-label="Voice">
      <div className="ed-panel-h">
        <h3>Voice</h3>
        <span className="mono small">{p.chunks.filter((c) => !c.clip).length} clips</span>
      </div>
      {p.stale && !busy && (
        <div className="ed-note warn" role="status">
          ! A new take is not in the video yet. Press Save &amp; re-render: the track is joined again and the shots, captions, sounds and zooms move to fit.
        </div>
      )}
      {p.problem && (
        <div className="ed-note warn" role="alert">
          ▲ {p.problem}
        </div>
      )}
      <div className="ed-voice-list">
        {p.chunks.map((c) => {
          const span = p.spans.find((s) => s.index === c.index)
          const on = sel === c.index
          const making = c.status === 'generating'
          return (
            <div key={c.index} className={`ed-vclip${on ? ' on' : ''}`}>
              <div className="ed-vclip-h">
                <button type="button" className={`ed-snd-play${playing === c.index ? ' on' : ''}`} disabled={!c.audio || making} aria-label={`Play clip ${c.index + 1}`} onClick={() => hear(c)}>
                  {playing === c.index ? '■' : '▶'}
                </button>
                <button
                  type="button"
                  className="ed-vclip-t"
                  aria-expanded={on}
                  onClick={() => {
                    setSel(on ? null : c.index)
                    if (!on && span) p.onSeek(span.start)
                  }}
                  title={c.clip ? 'A played clip with its own sound: there is no voice take to change.' : 'Open to change what this clip says, or to have it said again.'}
                >
                  <b>
                    {on ? '▼ ' : ''}
                    {c.index + 1}
                    {c.clip ? ' · played clip' : ''}
                  </b>
                  <span className="mono">
                    {span ? fmtTc(span.start) : ''}
                    {c.seconds ? ` · ${c.seconds.toFixed(1)} s` : ''} · take {c.take}
                  </span>
                  {!on && <span className="ed-vclip-x">{c.text}</span>}
                </button>
              </div>
              {making && (
                <div className="ed-note" role="status">
                  ● Saying it again… {Math.round(c.progress)}%
                </div>
              )}
              {c.note && !making && <div className="ed-note warn">▲ {c.note}</div>}
              {on && !c.clip && (
                <div className="ed-vclip-edit">
                  <textarea className="ed-input" rows={5} value={draft} disabled={making} spellCheck onChange={(e) => setDraft(e.target.value)} aria-label={`What clip ${c.index + 1} says`} />
                  <div className="ed-note">
                    {n} word{n === 1 ? '' : 's'}
                    {n > MAX_CLIP_WORDS ? ` · ▲ ${MAX_CLIP_WORDS} at most` : ''} · CAPITALS mark a stress word, as in the script
                  </div>
                  <div className="ed-btns">
                    <button className="btn hot" disabled={making || busy || !changed || n < 1 || n > MAX_CLIP_WORDS} onClick={() => p.onRevoice(c.index, tidy(draft))} title="Keeps the new words and has them said. The old take stays if the new one fails.">
                      Save words &amp; regenerate
                    </button>
                    <button className="btn" disabled={making || busy || changed} onClick={() => p.onRevoice(c.index, null)} title="The same words, said again">
                      Regenerate as is
                    </button>
                    {changed && (
                      <button className="btn" onClick={() => setDraft(c.text)}>
                        Undo typing
                      </button>
                    )}
                  </div>
                  {(c.earlier?.length ?? 0) > 0 && (
                    <div className="ed-takes">
                      <div className="ed-sub">Earlier takes (kept, free to go back to)</div>
                      {[...c.earlier!].reverse().map((t) => (
                        <div key={t.take} className="ed-take">
                          <button type="button" className={`ed-snd-play${playing === `${c.index}:${t.take}` ? ' on' : ''}`} aria-label={`Play take ${t.take} of clip ${c.index + 1}`} onClick={() => hearOld(c, t.take)}>
                            {playing === `${c.index}:${t.take}` ? '■' : '▶'}
                          </button>
                          <span className="ed-take-t">
                            <b className="mono">
                              take {t.take}
                              {t.seconds ? ` · ${t.seconds.toFixed(1)} s` : ''}
                            </b>
                            <small>{t.text === c.text ? 'Same words as now' : t.text}</small>
                          </span>
                          <button className="btn" disabled={making || busy} onClick={() => p.onUseTake(c.index, t.take)} title="Puts this take back, with its words. The take in use now is kept in its place. Costs nothing.">
                            Use this take
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>
      <p className="ed-note">
        New takes use {p.voice.split('. ')[0] || 'the chosen voice'}. A paid voice charges credits per take; the local voice is free. Nothing is spent until you press a Regenerate button. The last 3 takes a clip had are kept, and going back to one is free.
      </p>
    </aside>
  )
})

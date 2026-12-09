import { useEffect, useState, type ReactElement } from 'react'
import { createPortal } from 'react-dom'
import { sourceUrl } from './api'

/** YouTube's own player for a job's source Short, inside the app. The page in the frame comes from the engine and
 *  holds YouTube's player: YouTube plays for a page served from this computer, not for one opened from a file. */
export function SourceFrame({ jobId }: { jobId: number }): ReactElement {
  return <iframe className="src-frame" src={sourceUrl(jobId)} title="The source Short, played by the site it is on" allow="autoplay; encrypted-media; picture-in-picture; fullscreen" allowFullScreen />
}

/** "Source" on a card, at every stage: plays the Short the job was found from in the app's own dialog. */
export function SourceButton({ jobId, url, title }: { jobId: number; url: string; title: string }): ReactElement {
  const [open, setOpen] = useState(false)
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
      <button className="btn" title="Play the source Short here, for reference" onClick={() => setOpen(true)}>
        ▶ Source
      </button>
      {open &&
        createPortal(
          <div onClick={(e) => e.stopPropagation()} onPointerDown={(e) => e.stopPropagation()}>
            <div className="scrim dlg-scrim" onClick={() => setOpen(false)} />
            <div className="dlg src-dlg" role="dialog" aria-modal="true" aria-labelledby="dlg-source-h">
              <h3 id="dlg-source-h">Source Short</h3>
              <p>{title}</p>
              <div className="src-box">
                <SourceFrame jobId={jobId} />
              </div>
              <div className="row">
                <button className="btn" autoFocus onClick={() => setOpen(false)}>
                  Close
                </button>
                <a className="btn" href={url} target="_blank" rel="noreferrer" title="For when it will not play inside the app">
                  Open in browser ↗
                </a>
              </div>
            </div>
          </div>,
          document.body
        )}
    </>
  )
}

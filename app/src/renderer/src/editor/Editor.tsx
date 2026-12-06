import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement } from 'react'
import { api, NO_ENGINE, plateUrl, qcOpen, videoUrl, type QcIssue, type CaptionWord, type EditCaption, type EditMusic, type EditPlan, type EditSound, type EditState, type EditTransition, type EditZoom, type JobDetail, type MusicTrack, type SfxItem, type SfxLibrary, type State } from '../api'
import { stopAudition } from './audition'
import { cleanPlan, clamp, editPoints, emptyPlan, fmtTc, FPS, frameRound, MAX_CAPTION_FIXES, MAX_SOUNDS, MAX_TRANSITIONS, MAX_ZOOMS, nearestCut, newId, shotSpans, shownWords, soundSpan, transitionSounds, zoomRoom } from './editMath'
import { Clock, useHistory } from './history'
import { Inspector } from './Inspector'
import { usePlayer } from './player'
import { Preview } from './Preview'
import { noteRecent, SoundLibrary } from './SoundLibrary'
import { Timeline, type Sel } from './Timeline'
import { TransitionsPanel, type Combo } from './Transitions'
import { VoicePanel } from './VoicePanel'

/** The way into the editor for a job, from what the engine says about it (`edit_state`, on every job of the state,
 *  so no card asks the engine anything). Drawn for a Short waiting at Review and for one being rendered again;
 *  nothing for any other job. Edit when it can be edited. "Render again to edit" for a Short made by an older
 *  version, which only needs one free render. Otherwise Edit switched off, with the reason in words beside it
 *  (never only a tooltip). */
/** Which shot the editor should open on, set by whoever opens it (the job panel's "Open in the editor" beside a
 *  problem the check found) and used up when the editor has loaded. Null = nothing in particular. */
export const openAt: { shot: number | null } = { shot: null }

export function EditButton({ es, atReview, onEdit, onRender }: { es: EditState | undefined; atReview: boolean; onEdit: () => void; onRender: () => void }): ReactElement | null {
  if (!es || !(atReview || es.rendering)) return null
  if (es.needs_render) {
    return (
      <>
        <button className="btn" onClick={onRender} title="Renders this Short again, which makes it editable. Nothing is spent.">
          Render again to edit
        </button>
        <span className="ed-why">{es.why} It takes a minute or two and costs nothing.</span>
      </>
    )
  }
  return (
    <>
      <button className="btn" disabled={!es.can_edit} onClick={onEdit}>
        Edit
      </button>
      {!es.can_edit && (
        <span className="ed-why">
          {es.rendering ? '● ' : 'Edit is off: '}
          {es.why || 'this job cannot be edited right now.'}
        </span>
      )}
    </>
  )
}

const FIELD_WORDS: Record<string, string> = {
  t: 'its time',
  gain_db: 'its volume',
  max_s: 'the length it plays for',
  align: 'its cue point',
  t0: 'its start',
  t1: 'its end',
  amount: 'how far it zooms in',
  x: 'its aim across',
  y: 'its aim down',
  move: 'how it moves',
  start: 'where the song starts',
  fade_in: 'the fade in',
  fade_out: 'the fade out',
  seconds: 'its length',
  kind: 'the kind of move',
  cut: 'the shot change it sits on',
  blur: 'its motion blur',
  sound: 'its sound',
  text: 'the word',
  was: 'the word it stands for'
}

/** The engine refuses a plan with "<field>: <reason>" ("zooms[0].amount: this must be from 1.05 to 2."). The same in
 *  plain words, naming the sound or zoom as the user sees it, and which one to select so the eye lands on it. */
export function explainRefusal(msg: string, plan: EditPlan, lib: Map<string, SfxItem>): { text: string; sel: Sel } {
  const m = /^(sounds|zooms|transitions|captions|music|whoosh_on_cuts)(?:\[(\d+)\])?(?:\.(\w+))?: ([\s\S]*)$/.exec(msg)
  if (!m) return { text: msg, sel: null }
  const [, list, index, field, why] = m
  // "this must be from 1.05 to 2." reads as "how far it zooms in must be from 1.05 to 2." once the field has a name.
  const name = FIELD_WORDS[field ?? ''] ?? ''
  const said = name && why.startsWith('this ') ? `${name} ${why.slice(5)}` : why
  if (list === 'music') return { text: `The music: ${said}`, sel: null }
  if (list === 'whoosh_on_cuts') return { text: `The whoosh on shot changes: ${why}`, sel: null }
  if (index === undefined) return { text: why.charAt(0).toUpperCase() + why.slice(1), sel: null } // about the whole list: too many, or two zooms overlap
  const i = Number(index)
  if (list === 'captions') {
    const c = plan.captions[i]
    return c ? { text: `The caption word “${c.text ?? c.was}”: ${said}`, sel: { kind: 'word', c: c.c, w: c.w } } : { text: `Caption fix ${i + 1}: ${said}`, sel: null }
  }
  if (list === 'sounds') {
    const s = plan.sounds[i]
    return s ? { text: `The sound “${lib.get(s.sound)?.name ?? 'missing sound'}” at ${fmtTc(s.t)}: ${said}`, sel: { kind: 'sound', id: s.id } } : { text: `Sound ${i + 1}: ${said}`, sel: null }
  }
  if (list === 'transitions') {
    const t = plan.transitions[i]
    return t ? { text: `The transition into shot ${t.cut + 1}: ${said}`, sel: { kind: 'transition', id: t.id } } : { text: `Transition ${i + 1}: ${said}`, sel: null }
  }
  const z = plan.zooms[i]
  return z ? { text: `The zoom at ${fmtTc(z.t0)}: ${said}`, sel: { kind: 'zoom', id: z.id } } : { text: `Zoom ${i + 1}: ${said}`, sel: null }
}

const NONE: number[] = []
const NO_ISSUES: QcIssue[] = []
const NO_SPANS: { index: number; start: number; end: number }[] = []
const NO_WORDS: CaptionWord[] = []

/** Whether typing belongs to the thing that has the focus: a box text is typed in, or a list a letter picks from.
 *  A checkbox, a slider or a button is not such a thing, so the editor's keys (Space, Z, Delete...) still work
 *  after one was clicked. */
export function takesTyping(el: Element | null): boolean {
  if (!(el instanceof HTMLElement)) return false
  if (el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement || el.isContentEditable) return true
  return el instanceof HTMLInputElement && !/^(checkbox|radio|range|button|submit|reset|file|color|image)$/.test(el.type)
}

/** The full-window editor for one finished Short: sounds, zooms, music and shot swaps, then one re-render. */
export function Editor({ id, state, setState, up, onClose }: { id: number; state: State; setState: (s: State) => void; /** False while the engine cannot be reached. */ up: boolean; onClose: () => void }): ReactElement {
  const job = state.jobs.find((j) => j.id === id)
  const [detail, setDetail] = useState<JobDetail | null>(null)
  const [loadErr, setLoadErr] = useState('')
  const [lib, setLib] = useState<SfxLibrary | null>(null)
  const [libErr, setLibErr] = useState('')
  const [libTry, setLibTry] = useState(0)
  const [tracks, setTracks] = useState<MusicTrack[]>([])
  const [musicTry, setMusicTry] = useState(0)
  const hist = useHistory(useMemo(emptyPlan, []))
  const { plan } = hist
  /** The plan the engine holds, as text: the plan on screen is unsaved while it differs. */
  const [saved, setSaved] = useState('')
  const [sel, setSel] = useState<Sel>(null)
  const [hot, setHot] = useState<string | null>(null)
  const [placed, setPlaced] = useState(0)
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  /** The question asked on the way out: '' = none, 'unsaved' = the plan on screen is not saved, 'unrendered' = it is
   *  saved (or shots were moved, which is kept at once) but the video has not been rendered with it. */
  const [leaveAsk, setLeaveAsk] = useState<'' | 'unsaved' | 'unrendered'>('')
  /** True once the editor has been usable in this visit. From then on a job that cannot be edited for a while (a
   *  render, the video being saved) locks the screen where it is; nothing is taken down, so the timeline's zoom, the
   *  search text and the rest are still there when it unlocks. */
  const [opened, setOpened] = useState(false)
  const [stamp, setStamp] = useState(0)
  const [shotBusy, setShotBusy] = useState(false)
  const [shotProblem, setShotProblem] = useState('')
  const [lastMove, setLastMove] = useState<{ shot: number; src: number; at: number } | null>(null)
  /** Which list the left panel shows. */
  const [tab, setTab] = useState<'sounds' | 'transitions' | 'voice'>('sounds')
  const [comboSaved, setComboSaved] = useState(0)
  const [voiceProblem, setVoiceProblem] = useState('')
  const clock = useMemo(() => new Clock(), [])

  const shots = detail?.shots ?? []
  const words = detail?.words ?? NO_WORDS
  const dur = detail?.video?.seconds ?? (shots.length ? shots[shots.length - 1].end : 1)
  /** Where each shot really starts and ends in the video (the engine's cut times), for the timeline and snapping. */
  const spans = useMemo(() => shotSpans(detail?.shots ?? [], detail?.cuts ?? [], dur), [detail?.shots, detail?.cuts, dur])
  /** Shots moved since the video was rendered: the preview still shows their old footage. */
  const moved = detail?.moved ?? NONE
  /** What the check of the video found: every issue for the shot cards, and the shots still needing a look for the timeline. */
  const issues = detail?.qc?.issues ?? NO_ISSUES
  const flagged = useMemo(() => [...new Set(qcOpen(detail?.qc).map((it) => it.shot))], [detail?.qc])
  // Opened from a problem in the job panel: start on that shot, with the playhead at its first frame.
  const loadedShots = detail ? spans.length : 0
  useEffect(() => {
    const i = openAt.shot
    if (i === null || !loadedShots) return
    openAt.shot = null
    if (i >= 0 && i < loadedShots) {
      setSel({ kind: 'shot', i })
      player.seek(Math.min(spans[i].start + 0.02, spans[i].end)) // a hair inside it: on the cut itself the picture is still the shot before
    }
  }, [loadedShots]) // eslint-disable-line react-hooks/exhaustive-deps
  const libMap = useMemo(() => new Map((lib?.sounds ?? []).map((s) => [s.id, s])), [lib])
  // The preview also plays each transition's sound, where the render will put it.
  const heard = useMemo(() => (plan.transitions.some((t) => t.sound) ? { ...plan, sounds: [...plan.sounds, ...transitionSounds(plan, spans)] } : plan), [plan, spans])
  const player = usePlayer({ clock, dur, plan: heard, lib: libMap, onProblem: setProblem })
  /** The caption words as the preview draws them: the fixes made by hand laid over what the voice says. */
  const drawnWords = useMemo(() => shownWords(words, plan.captions), [words, plan.captions])
  /** A clip of the voice is being said again. The video cannot be rendered until its take is in. */
  const voiceBusy = !!detail?.chunks?.some((c) => c.status === 'generating')
  /** A take was changed since the voice track was joined: the next render joins it again and fits the Short to it. */
  const voiceStale = !!detail?.master?.stale
  // What the engine says about editing this job, from the board's live feed: it changes the moment a render starts
  // or ends. The detail's own copy is only as fresh as its last fetch (one fetched during a render went on saying
  // "cannot be edited" after the render had ended, and the whole editor was taken down until the next fetch landed).
  const es: EditState | undefined = job?.edit_state ?? detail?.edit_state
  const rendering = es?.rendering ?? false
  const canEdit = es?.can_edit ?? false
  const dirty = !!detail && JSON.stringify(plan) !== saved
  /** Why the last re-render did not make a new video, in the engine's words. It stays until one works. */
  const failed = !rendering && job?.status === 'waiting' && job.note ? job.note : ''
  useEffect(() => {
    if (detail && canEdit) setOpened(true)
  }, [detail, canEdit])
  /** Nothing of the editor is on screen: it could not be loaded, or this job could not be edited when it was opened. */
  const shut = !!loadErr || (!!detail && !canEdit && !rendering && !busy && !opened)
  /** The editor is on screen but must not be changed: the video is rendering, a save is on its way, or the engine says not now. */
  const locked = rendering || busy || !canEdit

  // ---- load the job. Only the job is needed to open; the sounds and the music follow.
  useEffect(() => {
    let live = true
    api.job(id).then(
      (d) => {
        if (!live) return
        const p = cleanPlan(d.edit)
        hist.reset(p)
        setSaved(JSON.stringify(p))
        setDetail(d)
      },
      (e: Error) => live && setLoadErr(e.message)
    )
    return () => {
      live = false
    }
  }, [id]) // eslint-disable-line react-hooks/exhaustive-deps
  // The music list. Asked for again when the engine comes back after being out of reach.
  useEffect(() => {
    let live = true
    api.music().then(
      (m) => live && setTracks(m.tracks),
      () => undefined
    )
    return () => {
      live = false
    }
  }, [musicTry])
  // The sound list. The engine lists a big folder at once and measures it in its own time (`pending`): ask again
  // every 2 s while any are left, so "measuring…" turns into lengths and cue points as they come. A sound that is
  // heard or placed is measured by the engine there and then, so while a placed sound is still unmeasured the list
  // is asked for sooner: its block gets its real length and place within a second. A list that could not be fetched
  // at all is asked for again the same way.
  const placedUnmeasured = plan.sounds.some((s) => libMap.get(s.sound)?.measured === false)
  useEffect(() => {
    if (lib && lib.pending <= 0) return // every sound is measured: nothing more to ask
    let live = true
    const to = setTimeout(
      () =>
        api.sfx().then(
          (l) => {
            if (!live) return
            setLib(l)
            setLibErr('')
          },
          (e: Error) => {
            if (!live) return
            if (!lib) setLibErr(e.message)
            setLibTry((n) => n + 1)
          }
        ),
      placedUnmeasured ? 600 : lib || libTry > 0 ? 2000 : 0
    )
    return () => {
      live = false
      clearTimeout(to)
    }
  }, [lib, libTry, placedUnmeasured])

  /** Take the engine's news about the job (shots, state, plate) without touching the plan being edited. */
  const refresh = useCallback(
    (): Promise<void> =>
      api.job(id).then(
        (d) => setDetail((old) => (old ? d : old)),
        (e: Error) => {
          if (e.message !== NO_ENGINE) setProblem(e.message) // losing the engine has its own notice
        }
      ),
    [id]
  )
  // The job moved on the board (a render started or ended): whatever the engine now says about it, read it.
  const sig = job ? `${job.stage}|${job.status}|${rendering}` : 'gone'
  const loaded = !!detail
  useEffect(() => {
    if (loaded && sig !== 'gone') void refresh()
  }, [sig, loaded, refresh])
  // While a voice clip is being said again, ask how it is going: its progress, then the new take or why it failed.
  useEffect(() => {
    if (!voiceBusy) return
    const iv = setInterval(() => void refresh(), 1500)
    return () => clearInterval(iv)
  }, [voiceBusy, refresh])
  // A finished render means a new video and plate: load them afresh.
  const wasRendering = useRef(false)
  useEffect(() => {
    if (wasRendering.current && !rendering) setStamp((s) => s + 1)
    wasRendering.current = rendering
  }, [rendering])
  // The engine is back after being out of reach: read the job again and load the picture and the lists afresh.
  // The plan on screen is not touched, so nothing unsaved is lost.
  const wasUp = useRef(up)
  useEffect(() => {
    if (up && !wasUp.current) {
      void refresh()
      setStamp((s) => s + 1)
      setMusicTry((n) => n + 1)
    }
    wasUp.current = up
  }, [up, refresh])
  useEffect(() => {
    if (job === undefined && detail) onClose() // the job was removed while the editor was open
  }, [job, detail, onClose])

  // A sound or track being heard by itself stops when the editor locks, and when the editor is left.
  useEffect(() => {
    if (locked) stopAudition()
  }, [locked])
  useEffect(() => stopAudition, [])
  // The shell is told while there are unsaved changes, so its "Reload window" and "Quit" can ask before losing them.
  const title = detail?.job.title ?? ''
  useEffect(() => {
    window.shell?.unsaved?.(dirty ? title || 'this Short' : null)
  }, [dirty, title])
  useEffect(() => () => window.shell?.unsaved?.(null), [])

  // ---- edits
  const live = useRef({ plan, sel, dur, spans, dirty, busy, rendering, canEdit, failed, changed: es?.changed ?? false, leaveAsk, detail, hot, lib, tracks, shots, voiceBusy })
  live.current = { plan, sel, dur, spans, dirty, busy, rendering, canEdit, failed, changed: es?.changed ?? false, leaveAsk, detail, hot, lib, tracks, shots, voiceBusy }
  const { commit, live: liveSet, beginDrag, endDrag, undo, redo } = hist
  /** True while a block or the aim box is being dragged with the pointer. The keys wait until it is let go: the drag
   *  works from the plan as it was when it began, so a Delete or Z in the middle would be undone by its next move. */
  const dragging = useRef(false)
  const dragStart = useCallback(() => {
    dragging.current = true
    beginDrag()
  }, [beginDrag])
  const dragStop = useCallback(() => {
    dragging.current = false
    endDrag()
  }, [endDrag])
  useEffect(() => {
    const over = (): void => void (dragging.current = false) // a release the timeline never saw (the window lost the pointer)
    addEventListener('blur', over)
    return () => removeEventListener('blur', over)
  }, [])

  const addSound = useCallback(
    (soundId: string, at?: number) => {
      const { plan: p, dur: d } = live.current
      if (p.sounds.length >= MAX_SOUNDS) return setProblem(`${MAX_SOUNDS} sounds is the most one Short can have. Delete one first.`)
      const s: EditSound = { id: newId('s'), sound: soundId, t: frameRound(clamp(at ?? clock.t, 0, d)), align: 'onset', gain_db: 0, max_s: null }
      commit({ ...p, sounds: [...p.sounds, s].sort((a, b) => a.t - b.t) })
      setSel({ kind: 'sound', id: s.id })
      noteRecent(soundId)
      setPlaced((n) => n + 1)
    },
    [clock, commit]
  )
  const addZoom = useCallback(() => {
    const { plan: p, dur: d } = live.current
    if (p.zooms.length >= MAX_ZOOMS) return setProblem(`${MAX_ZOOMS} zooms is the most one Short can have. Delete one first.`)
    const t0 = frameRound(clock.t)
    const t1 = zoomRoom(p, t0, d)
    if (t1 === null) return setProblem(p.zooms.some((z) => t0 >= z.t0 && t0 < z.t1) ? 'There is already a zoom here.' : 'There is no room for a zoom here: one needs at least 0.2 s.')
    const z: EditZoom = { id: newId('z'), t0, t1: frameRound(t1), amount: 1.25, x: 0.5, y: 0.5, move: 'hold' }
    commit({ ...p, zooms: [...p.zooms, z].sort((a, b) => a.t0 - b.t0) })
    setSel({ kind: 'zoom', id: z.id })
    player.pause()
  }, [clock, commit, player])
  const updSound = useCallback(
    (sid: string, f: Partial<EditSound>, isLive = false) => {
      const p = live.current.plan
      ;(isLive ? liveSet : commit)({ ...p, sounds: p.sounds.map((s) => (s.id === sid ? { ...s, ...f } : s)).sort((a, b) => a.t - b.t) })
    },
    [commit, liveSet]
  )
  const updZoom = useCallback(
    (zid: string, f: Partial<EditZoom>, isLive = false) => {
      const p = live.current.plan
      ;(isLive ? liveSet : commit)({ ...p, zooms: p.zooms.map((z) => (z.id === zid ? { ...z, ...f } : z)) })
    },
    [commit, liveSet]
  )
  const updMusic = useCallback(
    (f: Partial<EditMusic>, isLive = false) => {
      const p = live.current.plan
      ;(isLive ? liveSet : commit)({ ...p, music: { ...p.music, ...f } })
    },
    [commit, liveSet]
  )
  const setWhoosh = useCallback((on: boolean) => commit({ ...live.current.plan, whoosh_on_cuts: on }), [commit])
  /** Put a combo on a shot change (the one nearest the playhead when none is given). One transition per shot change:
   *  a new one takes the place of the one that was there. */
  const addTransition = useCallback(
    (c: Combo, cut?: number) => {
      const { plan: p, spans: sp } = live.current
      const at = cut ?? nearestCut(sp, clock.t)
      if (at === null || at < 1 || at >= sp.length) return setProblem('A transition goes between two shots, and this Short has only one.')
      const others = p.transitions.filter((t) => t.cut !== at)
      if (others.length >= MAX_TRANSITIONS) return setProblem(`${MAX_TRANSITIONS} transitions is the most one Short can have.`)
      const t: EditTransition = { id: newId('t'), cut: at, kind: c.kind, seconds: c.seconds, blur: c.blur, sound: c.sound, gain_db: c.gain_db }
      commit({ ...p, transitions: [...others, t].sort((a, b) => a.cut - b.cut) })
      setSel({ kind: 'transition', id: t.id })
    },
    [clock, commit]
  )
  /** The same combo on every shot change, as one undo step. */
  const allTransitions = useCallback(
    (c: Combo) => {
      const { plan: p, spans: sp } = live.current
      if (sp.length < 2) return setProblem('A transition goes between two shots, and this Short has only one.')
      const n = Math.min(sp.length - 1, MAX_TRANSITIONS)
      const list: EditTransition[] = Array.from({ length: n }, (_, i) => ({ id: newId(`t${i}`), cut: i + 1, kind: c.kind, seconds: c.seconds, blur: c.blur, sound: c.sound, gain_db: c.gain_db }))
      commit({ ...p, transitions: list })
      setSel(null)
    },
    [commit]
  )
  const allLike = useCallback(
    (tid: string) => {
      const t = live.current.plan.transitions.find((x) => x.id === tid)
      if (t) allTransitions(t)
    },
    [allTransitions]
  )
  const updTransition = useCallback(
    (tid: string, f: Partial<EditTransition>, isLive = false) => {
      const p = live.current.plan
      ;(isLive ? liveSet : commit)({ ...p, transitions: p.transitions.map((t) => (t.id === tid ? { ...t, ...f } : t)) })
    },
    [commit, liveSet]
  )
  /** Have a voice clip said again (with new words when given). The engine answers at once; the take follows. */
  const revoice = useCallback(
    (index: number, text: string | null) => {
      setVoiceProblem('')
      api.revoice(id, index, text).then(setDetail, (e: Error) => setVoiceProblem(e.message === NO_ENGINE ? 'The engine is not answering. Try again when it is back.' : e.message))
    },
    [id]
  )
  /** Put a caption word right (or, with null, back to what the voice says). A fix that changes nothing is dropped. */
  const setCaption = useCallback(
    (word: CaptionWord, f: Partial<EditCaption> | null) => {
      if (word.c === undefined || word.w === undefined) return
      const p = live.current.plan
      const old = p.captions.find((x) => x.c === word.c && x.w === word.w)
      const rest = p.captions.filter((x) => x !== old)
      const base: EditCaption = old && old.was === word.text ? old : { c: word.c, w: word.w, was: word.text, text: null, stress: null, hide: false }
      const next = f ? { ...base, ...f } : null
      const keeps = next && (next.text !== null || next.stress !== null || next.hide)
      if (keeps && rest.length >= MAX_CAPTION_FIXES) return setProblem(`${MAX_CAPTION_FIXES} caption fixes is the most one Short can have.`)
      commit({ ...p, captions: keeps ? [...rest, next].sort((a, b) => a.c - b.c || a.w - b.w) : rest })
    },
    [commit]
  )
  /** Put an earlier take of a voice clip back. */
  const useTake = useCallback(
    (index: number, take: number) => {
      setVoiceProblem('')
      api.useTake(id, index, take).then(setDetail, (e: Error) => setVoiceProblem(e.message === NO_ENGINE ? 'The engine is not answering. Try again when it is back.' : e.message))
    },
    [id]
  )
  const del = useCallback(() => {
    const { plan: p, sel: s } = live.current
    if (!s || s.kind === 'shot' || s.kind === 'word') return
    commit(s.kind === 'zoom' ? { ...p, zooms: p.zooms.filter((z) => z.id !== s.id) } : s.kind === 'transition' ? { ...p, transitions: p.transitions.filter((t) => t.id !== s.id) } : { ...p, sounds: p.sounds.filter((x) => x.id !== s.id) })
    setSel(null)
  }, [commit])
  const swap = useCallback(() => {
    const { sel: s, hot: h } = live.current
    if (s?.kind !== 'sound' || !h) return
    updSound(s.id, { sound: h, max_s: null })
    noteRecent(h)
    setPlaced((n) => n + 1)
  }, [updSound])
  const aimZoom = useCallback(
    (f: Partial<EditZoom>) => {
      const s = live.current.sel
      if (s?.kind === 'zoom') updZoom(s.id, f, true)
    },
    [updZoom]
  )

  const pick = useCallback((s: Sel) => {
    setSel(s)
    setShotProblem('')
  }, [])
  const showMusic = useCallback(() => document.getElementById('ed-music')?.scrollIntoView({ block: 'nearest', behavior: 'smooth' }), [])

  /** Move a shot to another place in its footage. The engine keeps it at once (so it is not an undo step) but makes
   *  no new picture until the next render: the preview goes on showing the footage as rendered, and the shot is
   *  marked as changed (`moved` in the detail) on the timeline and over the preview. */
  const moveShot = useCallback(
    (i: number, src: number, at: number, isUndo = false) => {
      const before = live.current.shots[i]
      setShotBusy(true)
      setShotProblem('')
      player.pause()
      api
        .moveShot(id, i, src, at)
        .then(
          (d) => {
            setDetail(d)
            setLastMove(isUndo || typeof before?.src !== 'number' || before.at === undefined ? null : { shot: i, src: before.src, at: before.at })
          },
          (e: Error) => setShotProblem(e.message === NO_ENGINE ? 'The engine is not answering. Try again when it is back.' : e.message)
        )
        .finally(() => setShotBusy(false))
    },
    [id, player]
  )

  /** Put a shot on a stretch of the user's own footage (the engine picks an unused one and cuts it out). Kept at once, like a move. */
  const ownShot = useCallback(
    (i: number) => {
      const before = live.current.shots[i]
      setShotBusy(true)
      setShotProblem('')
      player.pause()
      api
        .ownShot(id, i)
        .then(
          (d) => {
            setDetail(d)
            setLastMove(typeof before?.src !== 'number' || before.at === undefined ? null : { shot: i, src: before.src, at: before.at })
          },
          (e: Error) => setShotProblem(e.message === NO_ENGINE ? 'The engine is not answering. Try again when it is back.' : e.message)
        )
        .finally(() => setShotBusy(false))
    },
    [id, player]
  )

  /** Slide a shot's picture across its footage. Kept at once, like a move, and marked as changed until the next render. */
  const slideShot = useCallback(
    (i: number, focus: number | null) => {
      setShotBusy(true)
      setShotProblem('')
      api
        .slideShot(id, i, focus)
        .then(setDetail, (e: Error) => setShotProblem(e.message === NO_ENGINE ? 'The engine is not answering. Try again when it is back.' : e.message))
        .finally(() => setShotBusy(false))
    },
    [id]
  )

  /** A shot change dragged on the timeline. Kept at once by the engine, like a shot move. */
  const trimShot = useCallback(
    (i: number, t: number) => {
      setShotBusy(true)
      api
        .trimShot(id, i, frameRound(t))
        .then(setDetail, (e: Error) => setProblem(e.message === NO_ENGINE ? 'The engine is not answering. The shot change was not moved.' : `The shot change was not moved. ${e.message}`))
        .finally(() => setShotBusy(false))
    },
    [id]
  )
  /** Cut the shot under the playhead in two. Transitions on later shot changes stay on their shot changes: the engine
   *  renumbers the saved ones, and the plan on screen is renumbered the same way (which starts Undo afresh, since an
   *  older step would point at the wrong shot changes). */
  const splitShot = useCallback(() => {
    const { spans: sp, plan: p, dirty: wasDirty } = live.current
    const t = frameRound(clock.t)
    const i = sp.findIndex((s) => t >= s.start && t < s.end)
    if (i < 0) return
    player.pause()
    setShotBusy(true)
    api
      .splitShot(id, i, t)
      .then(
        (d) => {
          setDetail(d)
          setSel({ kind: 'shot', i: i + 1 })
          if (p.transitions.some((x) => x.cut > i)) {
            const mine = { ...p, transitions: p.transitions.map((x) => (x.cut > i ? { ...x, cut: x.cut + 1 } : x)) }
            hist.reset(mine)
            setSaved(JSON.stringify(wasDirty ? cleanPlan(d.edit) : mine))
          }
        },
        (e: Error) => setProblem(e.message === NO_ENGINE ? 'The engine is not answering. The shot was not split.' : `The shot was not split. ${e.message}`)
      )
      .finally(() => setShotBusy(false))
  }, [id, clock, player, hist])

  // ---- save and re-render, leave
  const save = useCallback(async () => {
    const now = live.current
    if (now.busy || now.rendering || !now.canEdit || !now.detail) return
    if (now.voiceBusy) return setProblem('A voice clip is still being said again. Save & re-render works as soon as its take is in.')
    if (!now.dirty && !now.changed && !now.failed) return setProblem('Nothing has changed since the last render, so there is nothing to render.')
    // Nothing the engine would refuse is ever sent. The sliders and drags keep every number inside its limits; what
    // is left is a sound or a track that has gone from its folder since it was placed.
    const lost = now.lib ? now.plan.sounds.find((s) => !now.lib!.sounds.some((x) => x.id === s.sound)) : undefined
    if (lost) {
      setSel({ kind: 'sound', id: lost.id })
      return setProblem(`The sound at ${fmtTc(lost.t)} is no longer in your sound library. Delete it or swap it for another, then save.`)
    }
    const lostT = now.lib ? now.plan.transitions.find((t) => t.sound && !now.lib!.sounds.some((x) => x.id === t.sound)) : undefined
    if (lostT) {
      setSel({ kind: 'transition', id: lostT.id })
      return setProblem(`The sound of the transition into shot ${lostT.cut + 1} is no longer in your sound library. Give it another sound, or none, then save.`)
    }
    if (now.plan.music.track && now.tracks.length > 0 && !now.tracks.some((t) => t.id === now.plan.music.track)) {
      showMusic()
      return setProblem('The music track is no longer in your music folder. Pick another track, or Off, then save.')
    }
    setBusy(true)
    setProblem('')
    player.pause()
    let step = 'Your changes could not be saved'
    let saving = now.dirty
    try {
      if (now.dirty) {
        const d = await api.saveEdit(id, now.plan)
        setSaved(JSON.stringify(now.plan))
        setDetail(d)
      }
      saving = false
      step = 'Your changes are saved, but the render could not start'
      setState(await api.action(id, 'rerender'))
      await refresh()
    } catch (e) {
      const said = (e as Error).message
      if (said === NO_ENGINE) setProblem(`${step}: the engine is not answering. Nothing is lost. Press Save & re-render again when it is back.`)
      else if (saving) {
        // The engine names the field it refused; say it in plain words and select the sound or zoom it means.
        const why = explainRefusal(said, now.plan, new Map((now.lib?.sounds ?? []).map((s) => [s.id, s])))
        if (why.sel) setSel(why.sel)
        setProblem(`${step}. ${why.text}`)
      } else setProblem(`${step}. ${said}`)
    } finally {
      setBusy(false)
    }
  }, [id, player, refresh, setState, showMusic])
  /** A Short made by an older version: one free render makes it editable. */
  const renderOld = useCallback(() => {
    api.action(id, 'rerender').then(setState, (e: Error) => setLoadErr(e.message))
  }, [id, setState])
  /** Leaving asks first when something would be lost (unsaved changes) or is easy to forget (edits and shot changes
   *  that are kept but not in the video yet: the card's Approve would save the video without them). */
  const tryLeave = useCallback(() => {
    const now = live.current
    if (now.dirty) setLeaveAsk('unsaved')
    else if (now.changed && now.canEdit && !now.rendering && !now.busy) setLeaveAsk('unrendered')
    else onClose()
  }, [onClose])

  const seekPoint = useCallback(
    (dir: -1 | 1) => {
      const pts = editPoints(live.current.plan, live.current.spans)
      const next = dir > 0 ? pts.find((x) => x > clock.t + 0.01) : [...pts].reverse().find((x) => x < clock.t - 0.01)
      if (next !== undefined) player.seek(next)
    },
    [clock, player]
  )
  const selSpan = (): [number, number] | null => {
    const { plan: p, sel: s, spans: sh } = live.current
    if (s?.kind === 'zoom') {
      const z = p.zooms.find((q) => q.id === s.id)
      return z ? [z.t0, z.t1] : null
    }
    if (s?.kind === 'sound') {
      const x = p.sounds.find((q) => q.id === s.id)
      return x ? soundSpan(x, libMap.get(x.sound)) : null
    }
    if (s?.kind === 'transition') {
      const t = p.transitions.find((q) => q.id === s.id)
      return t && sh[t.cut] ? [sh[t.cut].start - t.seconds / 2, sh[t.cut].start + t.seconds / 2] : null
    }
    if (s?.kind === 'word') {
      const w = live.current.detail?.words.find((x) => x.c === s.c && x.w === s.w)
      return w ? [w.start, w.end] : null
    }
    return s?.kind === 'shot' && sh[s.i] ? [sh[s.i].start, sh[s.i].end] : null
  }
  const playAround = (): void => {
    const span = selSpan()
    if (span) player.play(Math.max(0, span[0] - 1), Math.min(dur, span[1] + 1))
  }

  // ---- keyboard (ClipBait's keys, where they carry over). Nothing fires while typing in a field.
  const keys = useRef<(e: KeyboardEvent) => void>(() => undefined)
  keys.current = (e: KeyboardEvent) => {
    if (!detail || shut) return // nothing of the editor is on screen: no key may change a plan nobody can see
    const stop = (): void => {
      e.preventDefault()
      e.stopPropagation()
    }
    if (leaveAsk) {
      if (e.key === 'Escape') {
        stop()
        setLeaveAsk('')
      }
      return
    }
    if (dragging.current) return stop() // a block is being dragged: see `dragging`
    const k = e.key
    const ctrl = e.ctrlKey || e.metaKey
    // Ctrl+S saves wherever the keyboard is, a search box included.
    if (ctrl && (k === 's' || k === 'S')) {
      stop()
      return void save()
    }
    // Typing goes to the box it is typed in, and only to such a box: a checkbox or a slider that was clicked does
    // not take the editor's keys (Space used to switch Snap instead of playing, and Z and Ctrl+S did nothing).
    const el = document.activeElement
    if (takesTyping(el)) {
      if (k === 'Escape') {
        stop()
        ;(el as HTMLElement).blur()
      }
      return
    }
    // A slider reached with Tab is still moved by the arrow keys; every other key is the editor's.
    if (el instanceof HTMLInputElement && el.type === 'range' && /^(Arrow|Home$|End$|Page)/.test(k)) return
    if (locked) return // the plan is locked while the video renders
    if (ctrl && (k === 'z' || k === 'Z')) {
      stop()
      return e.shiftKey ? redo() : undo()
    }
    if (ctrl && (k === 'y' || k === 'Y')) {
      stop()
      return redo()
    }
    if (ctrl) return
    const fr = 1 / FPS
    if (k === 'Escape') {
      stop()
      return sel ? setSel(null) : tryLeave()
    }
    if (k === ' ') {
      stop()
      return e.shiftKey && sel ? playAround() : player.toggle()
    }
    if (k === 'z' || k === 'Z') {
      stop()
      return addZoom()
    }
    if (k === 's' || k === 'S') {
      stop()
      return splitShot()
    }
    if (k === 'Delete' || k === 'Backspace') {
      stop()
      return del()
    }
    if (k === 'j' || k === 'J') {
      stop()
      return player.seek(clock.t - 2)
    }
    if (k === 'k' || k === 'K') {
      stop()
      return player.pause()
    }
    if (k === 'l' || k === 'L') {
      stop()
      return player.play()
    }
    if (k === 'Home') {
      stop()
      return player.seek(0)
    }
    if (k === 'End') {
      stop()
      return player.seek(dur - fr)
    }
    if (k === '/') {
      stop()
      setTab('sounds')
      return void setTimeout(() => document.getElementById('ed-search')?.focus(), 0)
    }
    if (k === 'ArrowLeft' || k === 'ArrowRight') {
      stop()
      const d = (k === 'ArrowLeft' ? -1 : 1) * (e.shiftKey ? 1 : fr)
      if (!e.altKey) return player.seek(frameRound(clock.t + d))
      // Alt + arrow nudges the selection instead of the playhead.
      if (sel?.kind === 'sound') {
        const s = plan.sounds.find((q) => q.id === sel.id)
        if (s) updSound(s.id, { t: frameRound(clamp(s.t + d, 0, dur)) })
      } else if (sel?.kind === 'zoom') {
        const z = plan.zooms.find((q) => q.id === sel.id)
        if (!z) return
        const t0 = frameRound(clamp(z.t0 + d, 0, dur - (z.t1 - z.t0)))
        const t1 = frameRound(t0 + (z.t1 - z.t0))
        if (!plan.zooms.some((o) => o.id !== z.id && t0 < o.t1 - 1e-6 && t1 > o.t0 + 1e-6)) updZoom(z.id, { t0, t1 })
      }
      return
    }
    if (k === 'ArrowUp' || k === 'ArrowDown') {
      stop()
      seekPoint(k === 'ArrowDown' ? 1 : -1)
    }
  }
  useEffect(() => {
    const on = (e: KeyboardEvent): void => keys.current(e)
    addEventListener('keydown', on, true)
    return () => removeEventListener('keydown', on, true)
  }, [])

  // ---- draw
  // Shown only when the editor could not be opened at all. Once it has been open, a job that cannot be edited for a
  // while locks the editor in place instead (below). No button here takes the focus by itself: this screen can
  // appear under the user's hands, and a Space or Enter meant for the timeline must not press "Back to the board".
  if (shut) {
    const old = !loadErr && !!es?.needs_render
    return (
      <section className="ed">
        <div className="problem" role="alert">
          <h2>▲ This Short cannot be edited right now</h2>
          <p>{loadErr || es?.why || 'The engine did not say why.'}</p>
          {failed && <p>▲ {failed}</p>}
          {old && <p>Rendering it again takes a minute or two and costs nothing. The editor opens when it is done.</p>}
          {!up && <p>Lost contact with the engine. The app keeps trying to reach it.</p>}
          <div className="row">
            {old && (
              <button className="btn hot" disabled={!up} onClick={renderOld}>
                Render again to edit
              </button>
            )}
            <button className={`btn${old ? '' : ' hot'}`} onClick={onClose}>
              Back to the board
            </button>
          </div>
        </div>
      </section>
    )
  }
  if (!detail) {
    return (
      <section className="ed">
        <div className="boot">{up ? 'Opening the editor…' : 'The engine is not answering. Retrying…'}</div>
      </section>
    )
  }
  const changed = es?.changed ?? false
  const pct = job?.status === 'working' && job.progress > 0 && job.progress < 100 ? ` ${Math.round(job.progress)}%` : ''
  const shotsChanged = moved.length ? `${moved.length} shot${moved.length > 1 ? 's' : ''} changed` : ''
  const [stCls, stText] = rendering
    ? ['run', `● Rendering…${pct}`]
    : busy
      ? ['run', '● Saving…']
      : dirty
        ? ['warn', `✎ Unsaved changes${shotsChanged ? ` · ${shotsChanged}` : ''}`]
        : failed
          ? ['warn', '▲ Re-render failed, video not updated']
          : voiceBusy
            ? ['run', '● Saying a voice clip again…']
            : changed
              ? ['warn', `! ${[shotsChanged, voiceStale ? 'new voice take' : ''].filter(Boolean).join(' · ') || 'Saved'}, video not yet re-rendered`]
              : ['ok', '✓ Saved']
  // The preview video: the plate as it is now, or the one from before a shot moved (it still shows the old footage
  // there, and the preview says so). Only a Short with no plate at all falls back to the finished video.
  const hasPlate = detail.plate || detail.plate_old
  // The engine stamps every render; the count on top reloads the picture when a render ends or the engine comes back.
  const videoStamp = (detail.video?.stamp || Math.round((detail.video?.seconds ?? 0) * 100)) + stamp
  const selZoom = sel?.kind === 'zoom' ? (plan.zooms.find((z) => z.id === sel.id) ?? null) : null
  const selSound = sel?.kind === 'sound' ? (plan.sounds.find((s) => s.id === sel.id) ?? null) : null
  const hotItem = hot ? libMap.get(hot) : undefined
  const TABS: [typeof tab, string][] = [['sounds', 'Sounds'], ['transitions', 'Transitions'], ['voice', voiceStale || voiceBusy ? 'Voice !' : 'Voice']]
  const canSwap = !!selSound && !!hotItem && hot !== selSound.sound
  const musicName = plan.music.track ? (tracks.find((t) => t.id === plan.music.track)?.name ?? null) : null

  return (
    <section className="ed" aria-label="Edit Short">
      <header className="ed-head">
        <button className="btn" onClick={tryLeave} title="Back to the board (Esc)">
          ← Back
        </button>
        <div className="ed-title">
          <span className="lbl">Edit Short</span>
          <b title={detail.job.title}>{detail.job.title}</b>
        </div>
        <span className={`ed-state ${stCls}`} role="status">
          {stText}
        </span>
        <span style={{ flex: 1 }} />
        <button className="btn" disabled={!hist.canUndo || locked} onClick={undo} title="Undo (Ctrl+Z)">
          ↶ Undo
        </button>
        <button className="btn" disabled={!hist.canRedo || locked} onClick={redo} title="Redo (Ctrl+Y)">
          ↷ Redo
        </button>
        <button className="btn hot" disabled={!up || locked || voiceBusy || (!dirty && !changed && !failed)} onClick={() => void save()} title={voiceBusy ? 'A voice clip is still being said again. This works when its take is in.' : 'Save the changes and render the video again (Ctrl+S)'}>
          {rendering ? 'Rendering…' : failed && !dirty ? 'Render again' : 'Save & re-render'} <kbd>Ctrl S</kbd>
        </button>
      </header>
      {(problem || !up || failed) && (
        <div className="alerts">
          {failed && (
            <div className="alert ed-failed" role="alert">
              <span className="sym">▲</span>
              <span className="msg">
                <b>The last re-render did not work, so the video is still the one from before.</b> {failed} Your edits are kept. Put right what it names, then press {dirty ? 'Save & re-render' : 'Render again'}.
              </span>
            </div>
          )}
          {!up && (
            <div className="alert" role="alert">
              <span className="sym">▲</span>
              <span className="msg">
                Lost contact with the engine. Retrying…{' '}
                {dirty ? 'Your unsaved changes are kept on this screen: leave the editor open and save when the engine is back.' : 'Nothing is lost. Saving and shot changes work again when it is back.'}
              </span>
            </div>
          )}
          {problem && (
            <div className="alert" role="alert">
              <span className="sym">▲</span>
              <span className="msg">{problem}</span>
              <button onClick={() => setProblem('')}>Dismiss</button>
            </div>
          )}
        </div>
      )}
      {/* While the video renders the plan is locked, so what is on screen is what is being rendered. */}
      <div className="ed-work" inert={locked || !!leaveAsk}>
        <div className="ed-top">
          <div className="ed-left">
            <div className="ed-seg wide ed-tabs" role="tablist" aria-label="What the left panel lists">
              {TABS.map(([key, text]) => (
                <button key={key} type="button" role="tab" aria-selected={tab === key} aria-checked={tab === key} onClick={() => setTab(key)}>
                  {text}
                </button>
              ))}
            </div>
            {/* The sound list stays in place while another tab shows, so its search and its place in the list are kept. */}
            <div className="ed-tab" hidden={tab !== 'sounds'}>
              <SoundLibrary lib={lib} problem={libErr} hasFolder={state.folders.sounds !== ''} hot={hot} setHot={setHot} placed={placed} onAdd={addSound} />
            </div>
            {tab === 'transitions' && (
              <div className="ed-tab">
                <TransitionsPanel lib={lib} saved={comboSaved} cuts={Math.max(0, shots.length - 1)} onAdd={addTransition} onAll={allTransitions} />
              </div>
            )}
            {tab === 'voice' && (
              <div className="ed-tab">
                <VoicePanel jobId={id} chunks={detail.chunks} spans={detail.master?.chunks ?? NO_SPANS} voice={detail.voice} stale={voiceStale} problem={voiceProblem} onRevoice={revoice} onUseTake={useTake} onSeek={player.seek} />
              </div>
            )}
          </div>
          <Preview jobId={id} shots={shots} clock={clock} player={player} plan={plan} words={drawnWords} dur={dur} src={hasPlate ? plateUrl(id, videoStamp) : videoUrl(id, videoStamp)} hasPlate={hasPlate} source={job?.url ?? null} spans={spans} moved={moved}
            selZoom={selZoom} canAround={!!sel} onAim={aimZoom} onDragStart={dragStart} onDragEnd={dragStop} onStep={seekPoint} onAround={playAround} />
          <Inspector jobId={id} plan={plan} sel={sel} shots={shots} spans={spans} moved={moved} issues={issues} onSlideShot={slideShot} onOwnShot={ownShot} words={words} dur={dur} lib={libMap} tracks={tracks} hasMusicFolder={state.folders.music !== ''} hotName={canSwap ? hotItem!.name : null} hot={hotItem ?? null} onTransition={updTransition} onAllTransition={allLike} onComboSaved={() => setComboSaved((n) => n + 1)}
            shotBusy={shotBusy} shotProblem={shotProblem} lastMove={lastMove} onSound={updSound} onZoom={updZoom} onMusic={updMusic} onWhoosh={setWhoosh} onBegin={beginDrag} onEnd={endDrag} onSwap={swap}
            onSeek={player.seek} onDelete={del} onMoveShot={moveShot} onCaption={setCaption} />
        </div>
        <Timeline jobId={id} clock={clock} plan={plan} shots={shots} spans={spans} moved={moved} flagged={flagged} words={words} dur={dur} sel={sel} lib={libMap} musicName={musicName} onSel={pick} onSeek={player.seek} onLive={liveSet}
          onDragStart={dragStart} onDragEnd={dragStop} onAddZoom={addZoom} onDelete={del} onDropSound={addSound} onDropTransition={addTransition} onTrimShot={trimShot} onSplit={splitShot} onMusic={showMusic} />
      </div>
      {rendering && (
        <div className="ed-rendering" role="status">
          <b>● Rendering the video again…{pct}</b>
          <span>{es?.why ? es.why : 'The editor unlocks when it is done.'} You can go back to the board meanwhile; the render carries on.</span>
          <div className="prog">
            <span style={{ width: `${job?.status === 'working' ? job.progress : 5}%` }} />
          </div>
        </div>
      )}
      {/* Not rendering, yet not to be changed (the video is being saved, the voice track rebuilt, the Short approved):
          the editor stays as it is, locked, and says why. */}
      {!canEdit && !rendering && !busy && (
        <div className="ed-rendering" role="status">
          <b>❚❚ The editor is locked for now</b>
          <span>{es?.why || 'This Short cannot be edited right now.'} Nothing on this screen is lost.</span>
          <div className="row">
            <button className="btn" onClick={tryLeave}>
              Back to the board
            </button>
          </div>
        </div>
      )}
      {leaveAsk === 'unsaved' && (
        <>
          <div className="scrim" onClick={() => setLeaveAsk('')} />
          <div className="ed-dialog" role="dialog" aria-modal="true" aria-labelledby="ed-leave-h">
            <h3 id="ed-leave-h">Leave without saving?</h3>
            <p>
              Your changes to the sounds, zooms, transitions, caption words and music are not saved. The video stays as it is.
              {moved.length > 0 ? ` The ${shotsChanged} are already kept, but are not in the video either until it is rendered again.` : ' Shot changes you made are already kept.'}
            </p>
            <div className="row">
              <button className="btn hot" autoFocus onClick={() => setLeaveAsk('')}>
                Keep editing
              </button>
              <button className="btn" onClick={onClose}>
                Leave, drop my changes
              </button>
            </div>
          </div>
        </>
      )}
      {leaveAsk === 'unrendered' && (
        <>
          <div className="scrim" onClick={() => setLeaveAsk('')} />
          <div className="ed-dialog" role="dialog" aria-modal="true" aria-labelledby="ed-leave-h">
            <h3 id="ed-leave-h">Your edits are not in the video yet</h3>
            <p>
              {moved.length > 0 ? `You changed the footage of ${moved.length === 1 ? 'a shot' : `${moved.length} shots`}. That is kept` : 'Your edits are saved'}, but the video has not been rendered with{' '}
              {moved.length > 0 ? 'it' : 'them'}. Until it is, the card on the board says “Edits not in the video yet”, and approving the Short there would save the video without them.
            </p>
            <div className="row">
              <button
                className="btn hot"
                autoFocus
                disabled={!up}
                onClick={() => {
                  setLeaveAsk('')
                  void save()
                }}
              >
                Render now
              </button>
              <button className="btn" onClick={onClose}>
                Leave, render later
              </button>
              <button className="btn" onClick={() => setLeaveAsk('')}>
                Keep editing
              </button>
            </div>
          </div>
        </>
      )}
    </section>
  )
}

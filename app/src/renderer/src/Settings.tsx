import { UpdatePanel } from './Updates'
import { useEffect, useState, type FormEvent, type ReactElement } from 'react'
import { api, approvesScripts, type SettingsChange, type State } from './api'

// The thinking stages that use a paid model, in pipeline order, with what each one does.
const MODEL_STAGES: [string, string][] = [
  ['topics', 'Topic research (drops results that are off the topic)'],
  ['breakdown', 'Breakdown (watches the source Short)'],
  ['research', 'Research (finds real, sourced context when a source is too short)'],
  ['script', 'Script (writes the rewrite)'],
  ['shots', 'Shot plan (describes each shot)'],
  ['footage', 'Footage (picks official trailers)'],
  ['match', 'Footage match (fits each clip to the words)'],
  ['qc', 'Check of the video (looks at the finished Short)']
]

/** A folder is picked with the system's own folder window, never typed. In a plain browser (interface work) there is no such window, so it falls back to a text box. */
function Folder(props: { id: string; label: string; value: string; set: (v: string) => void }): ReactElement {
  const browse = async (): Promise<void> => {
    const picked = await window.shell?.pickFolder(props.value)
    if (picked) props.set(picked)
  }
  return (
    <>
      <span className="lbl" id={`${props.id}-lbl`}>
        {props.label}
      </span>
      {window.shell ? (
        <div className="row">
          <div className="path mono" aria-labelledby={`${props.id}-lbl`} title={props.value}>
            {props.value || 'Not set'}
          </div>
          <button className="btn" type="button" onClick={() => void browse()}>
            Browse
          </button>
        </div>
      ) : (
        <input aria-labelledby={`${props.id}-lbl`} spellCheck={false} autoComplete="off" value={props.value} onChange={(e) => props.set(e.target.value)} />
      )}
    </>
  )
}

/** Where files go, the pause between beats, which voice reads, whether scripts wait for an OK, and the model per thinking stage. */
export function Settings({ state, run, onClose }: { state: State; run: (p: Promise<State>) => void; onClose: () => void }): ReactElement {
  const [finished, setFinished] = useState(state.folders.finished)
  const [library, setLibrary] = useState(state.folders.library)
  // The editor's two folders ("" = none chosen).
  const [sounds, setSounds] = useState(state.folders.sounds)
  const [music, setMusic] = useState(state.folders.music)
  const [pause, setPause] = useState(String(state.beat_pause))
  const [models, setModels] = useState<Record<string, string>>(state.models)
  // The two below are drawn only when the engine sends them: an older engine has neither setting.
  const canGate = typeof state.approve_scripts === 'boolean'
  const reportsNow = typeof state.folders.reports === 'string' ? state.folders.reports : null
  const [gate, setGate] = useState(approvesScripts(state))
  const canPop = typeof state.popups === 'boolean'
  const [pop, setPop] = useState(state.popups !== false)
  const [reports, setReports] = useState(reportsNow ?? '')
  // The voice and where the local voice's files are. Drawn only when the engine sends them.
  const voiceNow = state.voice ?? null
  const [voice, setVoice] = useState(voiceNow?.id ?? '')
  const [clones, setClones] = useState(voiceNow?.clones_dir ?? '')
  const [qwen, setQwen] = useState(voiceNow?.qwen_python ?? '')
  const [whisper, setWhisper] = useState(voiceNow?.whisper_python ?? '')
  // The cloned voice on each paid service. Drawn only when the engine sends them (0.28.0 on).
  const canPasteVoice = voiceNow?.higgsfield_voice_id !== undefined
  const [hfVoice, setHfVoice] = useState(voiceNow?.higgsfield_voice_id ?? '')
  const [elVoice, setElVoice] = useState(voiceNow?.elevenlabs_voice_id ?? '')
  const [elModel, setElModel] = useState(voiceNow?.elevenlabs_model ?? '')
  // The user's own recordings as footage. Drawn only when the engine sends it. `ownShare` null = automatic.
  const ownNow = state.own ?? null
  const ownDirNow = state.folders.own ?? ''
  const [ownDir, setOwnDir] = useState(ownDirNow)
  const [ownShare, setOwnShare] = useState<number | null>(ownNow?.percent ?? null)

  // When the engine confirms a save, show what it actually stored.
  useEffect(() => {
    setFinished(state.folders.finished)
    setLibrary(state.folders.library)
    setSounds(state.folders.sounds)
    setMusic(state.folders.music)
    setPause(String(state.beat_pause))
    setModels(state.models)
    setGate(approvesScripts(state))
    setPop(state.popups !== false)
    setReports(reportsNow ?? '')
    setVoice(voiceNow?.id ?? '')
    setClones(voiceNow?.clones_dir ?? '')
    setQwen(voiceNow?.qwen_python ?? '')
    setWhisper(voiceNow?.whisper_python ?? '')
    setHfVoice(voiceNow?.higgsfield_voice_id ?? '')
    setElVoice(voiceNow?.elevenlabs_voice_id ?? '')
    setElModel(voiceNow?.elevenlabs_model ?? '')
    setOwnDir(ownDirNow)
    setOwnShare(ownNow?.percent ?? null)
  }, [voiceNow?.higgsfield_voice_id, voiceNow?.elevenlabs_voice_id, voiceNow?.elevenlabs_model, ownDirNow, ownNow?.percent, state.folders.finished, state.folders.library, state.folders.sounds, state.folders.music, state.beat_pause, JSON.stringify(state.models), state.approve_scripts, reportsNow, voiceNow?.id, voiceNow?.clones_dir, voiceNow?.qwen_python, voiceNow?.whisper_python])

  const change: SettingsChange = {}
  if (finished.trim() !== state.folders.finished) change.finished_dir = finished.trim()
  if (library.trim() !== state.folders.library) change.library_dir = library.trim()
  if (sounds.trim() !== state.folders.sounds) change.sounds_dir = sounds.trim()
  if (music.trim() !== state.folders.music) change.music_dir = music.trim()
  if (pause.trim() !== '' && Number(pause) !== state.beat_pause) change.beat_pause = Number(pause)
  if (canGate && gate !== state.approve_scripts) change.approve_scripts = gate
  if (canPop && pop !== state.popups) change.popups = pop
  if (reportsNow !== null && reports.trim() && reports.trim() !== reportsNow) change.reports_dir = reports.trim()
  if (voiceNow) {
    if (voice !== voiceNow.id) change.voice = voice
    if (clones.trim() !== voiceNow.clones_dir) change.clones_dir = clones.trim()
    if (qwen.trim() !== voiceNow.qwen_python) change.qwen_python = qwen.trim()
    if (whisper.trim() !== voiceNow.whisper_python) change.whisper_python = whisper.trim()
    if (canPasteVoice) {
      if (hfVoice.trim() !== voiceNow.higgsfield_voice_id) change.higgsfield_voice_id = hfVoice.trim()
      if (elVoice.trim() !== voiceNow.elevenlabs_voice_id) change.elevenlabs_voice_id = elVoice.trim()
      if (elModel.trim() !== voiceNow.elevenlabs_model) change.elevenlabs_model = elModel.trim()
    }
  }
  if (ownNow) {
    if (ownDir.trim() && ownDir.trim() !== ownDirNow) change.own_dir = ownDir.trim()
    if (ownShare !== ownNow.percent) change.own_percent = ownShare ?? 'auto'
  }
  const changedModels = Object.fromEntries(MODEL_STAGES.map(([k]) => [k, models[k] ?? '']).filter(([k, v]) => v !== state.models[k]))
  if (Object.keys(changedModels).length) change.models = changedModels
  const dirty = Object.keys(change).length > 0

  const save = (e: FormEvent): void => {
    e.preventDefault()
    if (dirty) run(api.settings(change))
  }

  return (
    <form className="settings" onSubmit={save}>
      <div className="set-col">
        <Folder id="set-finished" label="Finished Shorts are saved to" value={finished} set={setFinished} />
        <Folder id="set-library" label="Footage library (one folder per game, checked before YouTube)" value={library} set={setLibrary} />
        <Folder id="set-sounds" label="Sound effects folder (your sound packs, for the editor)" value={sounds} set={setSounds} />
        <Folder id="set-music" label="Music folder (background tracks, for the editor)" value={music} set={setMusic} />
        <label className="lbl" htmlFor="set-pause">
          Pause between beats, in seconds (0 to 1)
        </label>
        <input id="set-pause" className="short" type="number" min={0} max={1} step={0.05} value={pause} onChange={(e) => setPause(e.target.value)} />
        <div className="small hint">A new pause applies to voice tracks built from now on. Use Rebuild track on a job to apply it there.</div>
      </div>
      <div className="set-col">
        {MODEL_STAGES.map(([key, label]) => {
          const choices = state.model_choices[key] ?? []
          const current = models[key] ?? ''
          return (
            <div key={key}>
              <label className="lbl" htmlFor={`set-model-${key}`}>
                {label}
              </label>
              <select id={`set-model-${key}`} value={current} onChange={(e) => setModels({ ...models, [key]: e.target.value })}>
                {choices.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                    {c.recommended ? ' (recommended)' : ''} · {c.note}
                  </option>
                ))}
                {!choices.some((c) => c.id === current) && <option value={current}>{current} · set by hand</option>}
              </select>
            </div>
          )
        })}
        <div className="small hint">Only the recommended models have been run through this app. The others are real OpenRouter models, offered untested.</div>
      </div>
      {voiceNow && (
        <div className="set-col">
          <label className="lbl" htmlFor="set-voice">
            Voice
          </label>
          <select id="set-voice" value={voice} onChange={(e) => setVoice(e.target.value)}>
            {voiceNow.choices.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
          {canPasteVoice && voice === 'higgsfield' && (
            <>
              <label className="lbl" htmlFor="set-hf-voice">
                Higgsfield voice ID (the ID of your cloned voice on Higgsfield)
              </label>
              <input id="set-hf-voice" className="mono" spellCheck={false} autoComplete="off" value={hfVoice} onChange={(e) => setHfVoice(e.target.value)} />
              <div className="small hint">Needs the Higgsfield tool installed and signed in on this PC. No voice ID here means no voice can be made.</div>
            </>
          )}
          {canPasteVoice && voice === 'elevenlabs' && (
            <>
              <label className="lbl" htmlFor="set-el-voice">
                ElevenLabs voice ID (on elevenlabs.io: Voices, your voice, the three dots, Copy voice ID)
              </label>
              <input id="set-el-voice" className="mono" spellCheck={false} autoComplete="off" value={elVoice} onChange={(e) => setElVoice(e.target.value)} />
              <label className="lbl" htmlFor="set-el-model">
                ElevenLabs model (empty = the standard one)
              </label>
              <input id="set-el-model" className="mono" spellCheck={false} autoComplete="off" value={elModel} onChange={(e) => setElModel(e.target.value)} />
              <div className="small hint">
                The key is never typed here: it is read from the Windows setting ELEVENLABS_API_KEY. The balance and the daily cap count thousands of characters: a full Short is about 1.5.
              </div>
            </>
          )}
          <div className="small hint">
            A local clone is made on this PC's graphics card: free, about three times slower than real time, and never while a video renders. A new choice applies to takes made from now on, and to
            Regenerate; takes a job already has are kept as they are.
          </div>
          <Folder id="set-clones" label="Voice files folder (the V01.pt, V09.pt ... files of the local clones)" value={clones} set={setClones} />
          {/* The shell can only pick folders, so the two programs are typed or pasted as full paths. */}
          <label className="lbl" htmlFor="set-qwen">
            Local voice program (full path of the python.exe in its own environment)
          </label>
          <input id="set-qwen" className="mono" spellCheck={false} autoComplete="off" value={qwen} onChange={(e) => setQwen(e.target.value)} />
          <label className="lbl" htmlFor="set-whisper">
            Word check program (full path of a python.exe that has faster-whisper; empty = takes are not checked word for word)
          </label>
          <input id="set-whisper" className="mono" spellCheck={false} autoComplete="off" value={whisper} onChange={(e) => setWhisper(e.target.value)} />
        </div>
      )}
      {ownNow && (
        <div className="set-col">
          <Folder id="set-own" label="Your own footage: index folder (one folder per game, made by Claude from your recordings)" value={ownDir} set={setOwnDir} />
          <span className="lbl" id="set-own-lbl">
            How much of a Short shows your own footage
          </span>
          {/* Automatic or a number is told in words and by where the knob sits, never by colour. */}
          <button className="set-switch" type="button" role="switch" aria-checked={ownShare === null} onClick={() => setOwnShare((v) => (v === null ? ownNow.auto_percent : null))}>
            <span className="knob" aria-hidden="true" />
            <span className="what">Automatic (about {ownNow.auto_percent}% of the shots of a game you have footage of)</span>
            <b className="val">{ownShare === null ? 'On' : 'Off'}</b>
          </button>
          <div className="row">
            <input type="range" aria-labelledby="set-own-lbl" min={0} max={100} step={5} value={ownShare ?? ownNow.auto_percent} onChange={(e) => setOwnShare(Number(e.target.value))} />
            <b className="mono set-own-val">{ownShare === null ? `Auto (${ownNow.auto_percent}%)` : ownShare === 0 ? 'None (0%)' : `${ownShare}%`}</b>
          </div>
          <div className="small hint">
            Moving the slider turns Automatic off. The rest of the shots, and the opening shot, keep trailer footage (at 100% every shot is yours). Only games in the list below can use it; ask Alfred to index more.
            A stretch is cut out of your recording the first time a Short needs it and kept in the index folder for later Shorts.
          </div>
          <div className="small hint">
            {ownNow.games.length === 0
              ? 'No game is indexed in this folder yet.'
              : 'Indexed: ' + ownNow.games.map((g) => `${g.game} (${g.stretches} stretches, about ${g.minutes} min; ${g.saved} clips kept)`).join(' · ')}
          </div>
        </div>
      )}
      {(canGate || canPop || reportsNow !== null) && (
        <div className="set-col">
          {canPop && (
            <>
              <span className="lbl" id="set-pop-lbl">
                Pop-up pictures
              </span>
              <button className="set-switch" type="button" role="switch" aria-checked={pop} aria-describedby="set-pop-hint" onClick={() => setPop((g) => !g)}>
                <span className="knob" aria-hidden="true" />
                <span className="what">Show the people and articles a Short talks about</span>
                <b className="val">{pop ? 'On' : 'Off'}</b>
              </button>
              <div className="small hint" id="set-pop-hint">
                On: when a script names a real person or leans on an article, their photo or the headline fades in for those seconds. Costs a fraction of a cent per Short, plus 1 Higgsfield credit for each person cut out of their photo. Each one can be hidden in the job's panel.
              </div>
            </>
          )}
          {canGate && (
            <>
              <span className="lbl" id="set-gate-lbl">
                Script approval
              </span>
              {/* On or off is told three ways, none of them a colour: the word, where the knob sits, and whether it is filled. */}
              <button className="set-switch" type="button" role="switch" aria-checked={gate} aria-describedby="set-gate-hint" onClick={() => setGate((g) => !g)}>
                <span className="knob" aria-hidden="true" />
                <span className="what">Stop for my OK on each script before the voice is made</span>
                <b className="val">{gate ? 'On' : 'Off'}</b>
              </button>
              <div className="small hint" id="set-gate-hint">
                Off: a Short you pick goes straight through to the finished video, and its voice is made without a second look (with a paid voice, that spends credits). On: each script waits for you to read, edit and approve it.
              </div>
            </>
          )}
          {reportsNow !== null && (
            <>
              <Folder id="set-reports" label="Problem reports folder" value={reports} set={setReports} />
              <div className="small hint">
                A job that fails is tried again by itself. After the third failed try it stops, and a report of what went wrong (a text file) is written here, for working out a fix.
              </div>
            </>
          )}
        </div>
      )}
      <UpdatePanel />
      <div className="row set-actions">
        <button className="btn hot" type="submit" disabled={!dirty}>
          {dirty ? 'Save changes' : 'Saved'}
        </button>
        <button className="btn" type="button" onClick={onClose}>
          Close
        </button>
      </div>
    </form>
  )
}

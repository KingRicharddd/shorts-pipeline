// One place for everything the interface knows about the engine: the data shapes, the calls, the live feed.
// The engine is a local Python program; the shell (Electron) starts it and hands us its address and token.

export type Status = 'candidate' | 'queued' | 'working' | 'waiting' | 'stuck' | 'done'
export type Lane = 'gpu' | 'net' | 'cpu' | 'none'

export interface Stage {
  id: number
  key: string
  name: string
  hint: string
  /** The job stops here for the user's OK. Review: always. Script: only while `approve_scripts` is on. */
  gate: boolean
  lane: Lane
}
/** An automatic retry a job is waiting for: `attempt` is the try about to be made (2 or 3) out of `of`, and
 *  `in_seconds` the whole seconds until it starts (0 = only waiting for a free slot, or for Start). */
export interface Retry {
  attempt: number
  of: number
  in_seconds: number
}
export interface Channel {
  id: number
  name: string
  handle: string
  channel_id: string | null
  subs: string | null
  role: 'script' | 'footage'
  enabled: boolean
  scanning: boolean
  /** The games this creator covers and which of them Shorts are taken from. Absent from an older engine. */
  games?: ChannelGames
}
export interface ChannelGames {
  /** Every Short is taken whatever its game. Off: only the games that are `on`. */
  all: boolean
  /** Shorts about no one game (general news, lists) are taken. */
  other: boolean
  /** When the creator's latest Shorts were last read for their games (YYYY-MM-DD HH:MM), or null. */
  scanned: string | null
  list: { title: string; on: boolean; new: boolean }[]
  busy: boolean
  problem: string
}
export interface Job {
  id: number
  title: string
  channel: string
  /** Views against the channel's usual. Null when the channel has too few Shorts for a usual figure: show `views` instead. */
  multiple: number | null
  /** Views when the Short was found. Null for sample jobs. */
  views: number | null
  /** The topic the user researched to find this Short. Null when the channel scan found it. */
  topic: string | null
  /** Made from an idea the user typed: it has no source Short, and its script is written from researched facts. */
  idea: boolean
  /** The video an idea was taken from, in words ("Video title · 2:10 to 4:35"). Null for a typed idea and for a job with a source Short. */
  idea_from: string | null
  stage: number
  progress: number
  status: Status
  note: string
  /** The source Short on YouTube, when the scan found the job. */
  url: string | null
  /** Whether this job's Short can be edited now. On every job, so the board needs no extra call per card. */
  edit_state: EditState
  /** Set only while the job waits for the engine to try its stage again by itself: it is then `queued` and `note`
   *  holds why the last try failed. Missing from an older engine: read it with `retryOf`. */
  retry?: Retry | null
  /** How many tries of the job's current stage have failed: 3 on a job that stopped after three, 1 on one that
   *  needed the user at its first try, 0 normally. Missing from an older engine. */
  tries?: number
  /** Length of the source Short in seconds, when known. */
  source_seconds?: number | null
  /** Clips of this Short that still need finding and editing in by hand (they play from the source Short, or are narrated). */
  manual?: { clips: number } | null
  /** Why this Short will run under the 70 s floor, in plain words; null when it will not. */
  under_floor?: string | null
  /** When the job's current video was rendered, in ms since 1970; null while it has none. Missing from an older engine. */
  made?: number | null
  /** When the source Short was posted on YouTube (ISO 8601); null or missing when not known. */
  published?: string | null
  /** Shots about a compared game that show another game's footage (none of its own could be used); null when none. */
  compare_missing?: number | null
  /** The check of the job's video, in short: `issues` = how many shots still need a look; `error` = the check could
   *  not be run. Null before there is a checked video. Missing from an older engine. */
  qc?: { ok: boolean; issues: number; error?: boolean } | null
}
/** One fact the Script stage added from web research, with the page the search returned for it. */
export interface ResearchFact {
  text: string
  source_title: string
  source_url: string
  /** The day the source page was published (YYYY-MM-DD), when the search could tell. A page dated after the Short's
   *  upload is never used; null or missing = the date is not known. */
  source_date?: string | null
}
/** A played clip of the Short: someone else's recording that keeps its own picture and sound.
 *  `start`/`end` are in the finished video once the voice track exists (`in_video`), until then in the source Short. */
export interface PlayedClip {
  start: number
  end: number
  in_video?: boolean
  who: string
  said: string
  from: 'original' | 'source_short' | 'narrated'
  found_url: string | null
}
/** What one block of the last model-written draft is. */
export interface ScriptBlock {
  kind: 'beat' | 'added' | 'clip'
  from?: number[]
  facts?: number[]
  n?: number
}
export interface Alert {
  kind: 'stuck' | 'waiting' | 'engine'
  text: string
  job_id: number | null
}
export interface State {
  version: string
  /** The owner's channel name, shown small in the title bar; "" or missing = none. */
  brand?: string
  /** Goes up with every change in the engine. A state with a lower number than the one on screen is stale. */
  seq: number
  dev: boolean
  sample: boolean
  running: boolean
  parallel: number
  /** OpenRouter model per thinking stage, keyed by stage key. */
  models: Record<string, string>
  /** The models offered for each thinking stage; exactly one per stage is the recommended default. */
  model_choices: Record<string, { id: string; name: string; note: string; recommended: boolean }[]>
  stages: Stage[]
  channels: Channel[]
  jobs: Job[]
  /** Shorts approved today against the daily goal. The goal is a target, not a limit. */
  today: { finished: number; goal: number }
  /** The approved Shorts closed since the app started, the most recently closed first: what Undo brings back.
   *  Missing from an older engine. */
  closed?: { id: number; title: string }[]
  /** Full paths of the footage library and of the folder approved Shorts are saved to. */
  folders: {
    library: string
    finished: string
    /** The user's sound effects and music folders for the editor, "" when unset. */
    sounds: string
    music: string
    /** Where a problem report is written when a job has failed three times. Missing from an older engine. */
    reports?: string
    /** Where the indexes of the user's own recordings are (one folder per game). Missing from an older engine. */
    own?: string
  }
  /** The user's own recordings as footage: the share of a game's shots that show them (null = automatic, which is
   *  `auto_percent`), and what is indexed. Missing from an older engine. */
  own?: { percent: number | null; auto_percent: number; games: { game: string; stretches: number; minutes: number; saved: number }[] }
  /** On: every script waits at Script for the user's OK. Off (the default): a picked Short goes straight through
   *  to Voice. Missing from an older engine, which always waits: read it with `approvesScripts`. */
  approve_scripts?: boolean
  /** Pictures of the people and articles a Short talks about are added to it. Missing from an older engine. */
  popups?: boolean
  /** The Higgsfield balance; null when it is not known, and always null while the local voice is chosen. */
  credits: number | null
  /** Higgsfield credits spent on voice today, and the most the app may spend in a day. */
  spend: { today: number; cap: number }
  /** Which voice reads the scripts. `id`: "higgsfield" or "local:V09" (a cloned voice made on this PC, free).
   *  `local`: no credits are used. `choices`: what can be chosen, already worded for the list. The three paths are
   *  "" when unset: the folder of voice files, the python of the local voice's own environment, and the python that
   *  has faster-whisper for the word check. Missing from an older engine, which only has the Higgsfield voice. */
  voice?: {
    id: string
    label: string
    local: boolean
    choices: { id: string; name: string }[]
    clones_dir: string
    qwen_python: string
    whisper_python: string
    /** What the paid voice's balance and spend are counted in, worded for a label. Missing from an older engine. */
    unit?: string
    /** The cloned voice each paid service reads in (its ID there; "" = none yet) and the ElevenLabs model. */
    higgsfield_voice_id?: string
    elevenlabs_voice_id?: string
    elevenlabs_model?: string
  }
  /** Seconds of silence put between beats when the voice track is joined. */
  beat_pause: number
  /** Topic research: the search under way or last finished. `ok` is null while it runs (or before any), true when it
   *  found Shorts, false when it found none or failed. `cost` is the last search's model cost in dollars, `spent` all
   *  searches together. `recent` are the last few topics, newest first. */
  research: { busy: boolean; topic: string; text: string; ok: boolean | null; cost: number; spent: number; recent: string[] }
  alerts: Alert[]
}
export interface Chunk {
  index: number
  text: string
  take: number
  status: 'pending' | 'generating' | 'ready'
  progress: number
  /** Length of the current take, when it was measured. */
  seconds: number | null
  /** A warning about the take (cut short, or why a regeneration failed). Empty when fine. */
  note: string
  /** True when there is a real audio file to play. */
  audio: boolean
  /** Milliseconds cut from the start (the voice's opening blip). 0 = none found. null = not checked. */
  trimmed: number | null
  /** Which voice made the current take; null for a take from before voices could be chosen, and for a played clip. */
  voice?: string | null
  /** Set on a played clip: it has its own sound and no voice take. */
  clip?: unknown
  /** The takes this clip had before the current one that are still kept (the one last replaced is last). Going back to one costs nothing. */
  earlier?: { take: number; text: string; seconds: number | null; voice: string | null }[]
}
export interface Shot {
  start: number
  end: number
  what: string
  source: string
  credit: string | null
  missing: boolean
  /** What the plan asked for in this shot's footage (real jobs). */
  kind?: string
  /** What the chosen footage shows, when it was matched to the words; null when the shot was placed in trailer order. `source` ends with it too. */
  scene?: string | null
  /** What the words of this shot are about: a game's official title, or a console, company or person (real jobs). */
  subject?: string
  /** What the subject is in this Short: main, list, comparison, mention, or '' when not known. Missing on older jobs. */
  role?: string
  /** Set when no footage of `subject` could be used: the subject whose footage the shot shows instead. */
  fallback?: string | null
  /** Which of the job's footage sources this shot shows (see ShotOptions), and how many seconds into it. `src` is
   *  missing on a Short made before the editor, and null on a shot with no footage. */
  src?: number | null
  at?: number
  /** Where across its footage the shot's picture is centred, 0 (left edge) to 1 (right edge). Null or missing = the middle. */
  focus_x?: number | null
  /** This shot plays a clip with its own picture and sound (the voice-over is silent here). Its footage is the clip. */
  clip?: boolean
  clip_from?: 'original' | 'source_short'
  /** What kind of picture the footage is: gameplay stays in the middle, a subject (a face, an action) is slid onto. */
  framing?: 'gameplay' | 'subject' | 'unknown'
}
/** One thing the check of the finished video found. `shot` counts from 0. `fixed`: cured by itself (`how` says how);
 *  `tried`: what was tried without curing it. A "watermark" is a note: it is listed but does not count as a problem. */
export interface QcIssue {
  shot: number
  kind: string
  text: string
  fixed: boolean
  how?: string
  tried?: string
}
/** The check of the current video. `error` is set when the check itself could not be run. */
export interface QcResult {
  checked_at: string
  passes: number
  ok: boolean
  issues: QcIssue[]
  error?: string | null
}
/** The kinds of issue that are only notes. */
export const QC_NOTES = ['watermark']
/** The issues that still need a look: not fixed, and not a mere note. */
export const qcOpen = (qc: QcResult | null | undefined): QcIssue[] => (qc?.issues ?? []).filter((i) => !i.fixed && !QC_NOTES.includes(i.kind))

// The editor (sounds, zooms, music, shot swaps). All times are seconds in the finished video.
export interface EditSound {
  id: string
  /** A library id from `api.sfx()`. */
  sound: string
  /** Where the sound's cue point lands: 'onset' = the hit, 'peak' = the loudest point. */
  t: number
  align: 'onset' | 'peak'
  gain_db: number
  /** Cuts the tail. null = the whole sound. */
  max_s: number | null
}
export interface EditZoom {
  id: string
  t0: number
  t1: number
  amount: number
  /** The point of the game picture the zoom aims at, 0 to 1 each way. */
  x: number
  y: number
  move: 'punch' | 'hold' | 'push'
}
export interface EditMusic {
  /** A library id from `api.music()`. null = no music. */
  track: string | null
  gain_db: number
  /** Seconds into the song where it begins. */
  start: number
  fade_in: number
  fade_out: number
}
/** A move from one shot to the next, with its own sound. `cut` is the shot change it sits on: 1 = into the second shot. */
export interface EditTransition {
  id: string
  cut: number
  kind: 'push_left' | 'push_right' | 'push_up' | 'push_down' | 'fade' | 'zoom'
  /** How long the move takes, half of it each side of the shot change. */
  seconds: number
  /** Motion blur along the push. Only a push has it. */
  blur: boolean
  /** A library id from `api.sfx()`. null = silent. */
  sound: string | null
  gain_db: number
}
/** A caption word put right by hand. The word is named by its voice clip (`c`) and its place in it (`w`); `was` is
 *  the word as the voice track has it, so a fix is dropped by itself when that clip is given other words. */
export interface EditCaption {
  c: number
  w: number
  was: string
  /** The word to draw instead; null = as it is. */
  text: string | null
  /** Stress it (larger and warm yellow) or not; null = as the script has it. */
  stress: boolean | null
  /** Do not draw this word at all. */
  hide: boolean
}
export interface EditPlan {
  sounds: EditSound[]
  zooms: EditZoom[]
  transitions: EditTransition[]
  captions: EditCaption[]
  music: EditMusic
  whoosh_on_cuts: boolean
}
export interface EditState {
  can_edit: boolean
  /** The saved plan or a shot differs from what the current video was rendered with. */
  changed: boolean
  rendering: boolean
  /** The only thing in the way is that the video was made by an older version: rendering it again makes it editable. */
  needs_render: boolean
  /** Why the job cannot be edited, in plain words. */
  why: string
}
export interface CaptionWord {
  text: string
  start: number
  /** When the word leaves the screen: the next word's start, or shortly after it was said when a long silence follows. */
  end: number
  /** A stress word (capitals in the script): drawn warm yellow and 12% larger. */
  stress: boolean
  /** Which voice clip the word is in and its place in that clip. Missing on a Short rendered before 0.19.0. */
  c?: number
  w?: number
}
export interface SfxItem {
  id: string
  name: string
  category: string
  pack: string
  seconds: number
  /** Seconds into the file: the hit, and the loudest point. */
  onset: number
  peak: number
  /** False for a sound of the user's the engine has not read yet: `seconds`, `onset` and `peak` are then 0. It can
   *  be heard and placed; the engine measures it when it is first played, placed or rendered. */
  measured: boolean
}
export interface SfxLibrary {
  sounds: SfxItem[]
  categories: string[]
  packs: string[]
  /** How many sounds are still to be measured. The engine works through them by itself; ask again to see. */
  pending: number
}
export interface MusicTrack {
  id: string
  name: string
  seconds: number
}
export interface ShotOptions {
  sources: { src: number; label: string; seconds: number }[]
  /** Every place the shot could be moved to, best match first. `seconds` = how long that stretch is. */
  options: { src: number; at: number; what: string; seconds: number; focus_x?: number | null; own?: boolean }[]
  /** Set when the user's own footage of this shot's game is indexed: `left` = stretches no shot of this Short shows. */
  own?: { game: string; left: number } | null
  /** The lowest and highest `focus_x` the shot's own footage allows. Equal when there is nothing to slide (upright footage). */
  slide?: [number, number]
  /** True for a shot that plays a clip with its own picture and sound: it stays on the clip, so nothing else is offered. */
  clip?: boolean
}
export type CoverFont = 'auto' | 'brush' | 'clean'
export type CoverColor = 'auto' | 'white' | 'crimson' | 'yellow' | 'black'
/** Your own look for a cover's text. Anything left at its default stays the app's choice. */
export interface CoverStyle {
  /** 1 = the automatic size; 0.5 to 1.4. */
  scale: number
  /** Pixels down from the automatic place (negative = up); -400 to 400. */
  shift: number
  /** True = the text is drawn over the subject, not behind it. */
  front: boolean
  /** One per line. */
  fonts: CoverFont[]
  colors: CoverColor[]
}
export interface CoverView {
  lines: string[]
  shot: number
  /** Which line (from 1) is the accent line. Missing from an older engine. */
  punch?: number
  /** Other words the words pass considered, best first. */
  others?: string[][]
  /** The look set by hand; null or missing = all automatic. */
  style?: CoverStyle | null
  /** True when the words can be changed for free (the picture was kept). */
  editable?: boolean
}
export interface PublishKit {
  /** True while they are being made. */
  making: boolean
  /** What the user asked the cover to be the last time it was made; '' when nothing. Missing from an older engine. */
  direction?: string
  titles: string[]
  description: string
  hashtags: string[]
  /** Cover number k (from 1) is the picture at coverUrl(job, k, made). */
  covers: CoverView[]
  /** Higgsfield credits the cover picture cost. */
  credits: number
  /** Dollars the cover picture cost when OpenRouter made it; 0 otherwise. Missing from an older engine. */
  cover_cost?: number
  /** Who makes the next cover picture: 'Higgsfield' or 'OpenRouter'. Missing from an older engine. */
  service?: string
  /** When they were made, ms since 1970; 0 = never. */
  made: number
  error: string
  /** The folder the copies were saved in beside the approved video; '' when there are none. */
  saved: string
}
export interface JobDetail {
  job: Job
  source: { hook: string; beats: string[] }
  /** The source creator's verbal habits, to keep out of the rewrite. */
  tics: string[]
  /** Which game the Short is mainly about and what the others are named for, in one sentence; '' when not worked out. Missing from an older engine. */
  games?: string
  /** What the Short needs to be posted. null before there is a video (and on a sample job). Missing from an older engine. */
  publish?: PublishKit | null
  /** Dollars spent on paid model calls for this job so far. */
  cost: number
  /** Higgsfield credits spent on this job's voice. */
  credits: number
  /** Voice and model the chunks are made with. */
  voice: string
  /** The rendered Short, once Assemble has run. `saved` is the copy in the finished folder. `stamp` changes with
   *  every render (0 for a video made before the engine kept one): it goes in the video's address, so a player
   *  never keeps showing the render before. */
  video: { seconds: number; encoder: string; saved: string; stamp: number } | null
  /** `match`: the engine's gauge for the text as stored. `mode`: what the last model draft did with the source's
   *  length. `seconds`: how long it should run when voiced. `blocks`: what each block of that draft is. */
  script: { text: string; editable: boolean; match?: number | null; mode?: 'keep' | 'tighten' | 'expand' | 'present' | null; seconds?: number | null; blocks?: ScriptBlock[] }
  /** Context added from web research to a source that was too short. Null when none was looked for. */
  research?: { added_seconds: number; facts: ResearchFact[]; cost: number; note?: string } | null
  /** The clips this Short plays. */
  clips?: PlayedClip[]
  chunks: Chunk[]
  shots: Shot[]
  /** The finished voice track. `stale`: a chunk was regenerated since it was built. `chunks`: where each chunk sits in it. */
  master: {
    lufs: number
    peak: number
    seconds: number
    audio: boolean
    stale: boolean
    building: boolean
    chunks: { index: number; start: number; end: number }[]
  } | null
  history: { at: string; text: string }[]
  /** The saved edit plan; the empty plan when nothing is saved. */
  edit: EditPlan
  edit_state: EditState
  /** The caption words of the current video, in its own time; [] before a video exists. */
  words: CaptionWord[]
  /** When each shot starts in the current video (on a frame, within half a frame of the shot's planned `start`); [] before one exists. */
  cuts: number[]
  /** A caption-free preview video exists and shows the shots as they are now. */
  plate: boolean
  /** A shot has moved since the video was rendered. The earlier preview video is still served and shows the old
   *  footage in the shots listed in `moved` (counted from 0) until the next render. */
  plate_old: boolean
  moved: number[]
  /** Full path of the problem report written for the state this job is stuck in, else null. Missing from an older engine. */
  report?: string | null
  /** What the check of the current video found; null when it was never checked. Missing from an older engine. */
  qc?: QcResult | null
  /** The pictures that pop up over the Short; null when none were ever looked for. Missing from an older engine. */
  popups?: { items: Popup[]; notes: string[] } | null
}
/** One picture laid over the Short while its subject is talked about: a person's photo or an article's headline card. */
export interface Popup {
  kind: 'person' | 'article'
  name: string
  start: number
  end: number
  /** Where the picture or the article came from. */
  url: string
  /** Who the photo is by, when its licence asks for that to be said; else empty. */
  credit: string
  /** The person was cut out of their photo (true) or is shown in a card (false). */
  cutout?: boolean
  on: boolean
}
export type JobAction = 'pick' | 'skip' | 'approve' | 'retry' | 'remove' | 'rewrite' | 'regen_chunk' | 'remaster' | 'rerender' | 'kit' | 'restart' | 'restart_voice' | 'restart_edit' | 'close' | 'reopen'

/** How much of a Short started again shows the user's own footage, and of which of its games (null = every indexed one). */
export interface OwnChoice {
  percent: number | 'auto'
  games: string[] | null
}
/** What the user asks of a Short started again: notes in their own words, and YouTube videos to take footage from. */
export interface BriefLink {
  /** The address as typed (sent), or the video id (as the engine keeps it). */
  url?: string
  video?: string
  note: string
  start?: number
  end?: number
}
export interface Brief {
  notes: string
  links: BriefLink[]
}
/** What the Start again window needs to ask that: the setting in force and the games this Short is about. */
export interface OwnInfo {
  percent: number | null
  /** Whether the index folder holds any index at all. False: the folder is not set, or is the wrong one. */
  any: boolean
  games: { name: string; indexed: boolean; stretches: number }[]
  /** What was asked of this job when it was itself started again. Missing from an older engine. */
  brief?: Brief
}

export interface SettingsChange {
  parallel?: number
  credit_cap?: number
  beat_pause?: number
  library_dir?: string
  finished_dir?: string
  sounds_dir?: string
  music_dir?: string
  reports_dir?: string
  own_dir?: string
  own_percent?: number | 'auto'
  approve_scripts?: boolean
  popups?: boolean
  models?: Record<string, string>
  voice?: string
  clones_dir?: string
  qwen_python?: string
  whisper_python?: string
  higgsfield_voice_id?: string
  elevenlabs_voice_id?: string
  elevenlabs_model?: string
}
export interface EngineInfo {
  baseUrl: string
  token: string
  dev: boolean
  version: string
}
export interface ShellApi {
  engine(): Promise<EngineInfo>
  win: { minimize(): void; maximize(): void; close(): void; reload?(): void }
  /** Show a file in its folder. The shell only does it for a finished Short (.mp4) or a problem report (.md) that exists. */
  reveal(path: string): void
  /** Ask for a folder with the system's own picker. Null when cancelled. */
  pickFolder(current: string): Promise<string | null>
  /** Tell the shell whether the editor holds changes that are not saved (the Short's title, or null for none), so
   *  the tray's "Reload window" and "Quit" can ask before throwing them away. */
  unsaved?(title: string | null): void
  /** Updates from the app's GitHub releases. Missing from a shell older than 0.30.0. */
  update?: {
    check(): Promise<UpdateInfo>
    /** Resolves '' when the update is downloaded and checked, or why not. */
    download(): Promise<string>
    /** Closes the app, installs the downloaded update and opens the app again. Resolves why not, or ''. */
    restart(): Promise<string>
    onProgress(cb: (percent: number) => void): () => void
  }
  glass: boolean
}
export interface UpdateInfo {
  current: string
  /** The newest released version; '' when it could not be read. */
  latest: string
  available: boolean
  notes: string
  /** Why the check could not be made; '' when it was. */
  error: string
  /** False in a working copy, which is never updated from the page. */
  installed: boolean
  /** True for a copy built from changed code: it is never replaced from the page. Missing from a shell older than 0.31.0. */
  custom?: boolean
  /** True when that version is already downloaded and only a restart is left. */
  ready: boolean
}
declare global {
  interface Window {
    shell?: ShellApi
  }
}

/** Whether scripts wait for the user's OK. An engine from before the setting always waits. */
export const approvesScripts = (s: State): boolean => s.approve_scripts !== false

let info: EngineInfo | null = null

/** Inside the app the shell tells us where the engine is. In a plain browser (interface work), read it from the address bar:
 *  ?engine=http://127.0.0.1:8791&token=... */
export async function connect(): Promise<EngineInfo> {
  if (info) return info
  if (window.shell) info = await window.shell.engine()
  else {
    const q = new URLSearchParams(location.search)
    info = { baseUrl: q.get('engine') ?? 'http://127.0.0.1:8791', token: q.get('token') ?? '', dev: true, version: 'browser' }
  }
  return info
}

/** What a call says when the engine cannot be reached at all (stopped, or still starting). */
export const NO_ENGINE = 'The engine is not answering.'

async function call<T>(method: 'GET' | 'POST' | 'DELETE', path: string, body?: unknown): Promise<T> {
  const e = await connect()
  let res: Response
  try {
    res = await fetch(e.baseUrl + path, {
      method,
      headers: { 'X-Token': e.token, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      body: body === undefined ? undefined : JSON.stringify(body)
    })
  } catch {
    throw new Error(NO_ENGINE) // the browser's own words here are "Failed to fetch"
  }
  if (!res.ok) {
    let msg = `${res.status}`
    try {
      msg = ((await res.json()) as { error?: string }).error ?? msg
    } catch {
      /* keep the status code */
    }
    throw new Error(msg)
  }
  return (await res.json()) as T
}

export const api = {
  state: () => call<State>('GET', '/api/state'),
  run: (running: boolean) => call<State>('POST', '/api/run', { running }),
  settings: (s: SettingsChange) => call<State>('POST', '/api/settings', s),
  scanNow: () => call<State>('POST', '/api/scan'),
  research: (topic: string) => call<State>('POST', '/api/topics', { topic }),
  /** A Short by its YouTube address becomes a job, queued for Breakdown at once. */
  addLink: (url: string) => call<State>('POST', '/api/links', { url }),
  /** An idea in the user's own words becomes a job with no source Short: it is researched and written from the facts found. */
  addIdea: (text: string) => call<State>('POST', '/api/ideas', { text }),
  /** A Short of the user's own: a link, an idea, or both (the idea is then the direction for that link). */
  addOwn: (url: string, text: string) => call<State>('POST', '/api/own', { url, text }),
  addChannel: (handle: string, role: 'script' | 'footage') => call<State>('POST', '/api/channels', { handle, role }),
  setChannel: (id: number, enabled: boolean) => call<State>('POST', `/api/channels/${id}`, { enabled }),
  removeChannel: (id: number) => call<State>('DELETE', `/api/channels/${id}`),
  setChannelGames: (id: number, body: { all?: boolean; other?: boolean; games?: Record<string, boolean> }) => call<State>('POST', `/api/channels/${id}/games`, body),
  scanChannelGames: (id: number) => call<State>('POST', `/api/channels/${id}/games/scan`),
  job: (id: number) => call<JobDetail>('GET', `/api/jobs/${id}`),
  action: (id: number, action: JobAction, chunk?: number, own?: OwnChoice, brief?: Brief, direction?: string) =>
    call<State>('POST', `/api/jobs/${id}/action`, { action, ...(chunk === undefined ? {} : { chunk }), ...(own === undefined ? {} : { own }), ...(brief === undefined ? {} : { brief }), ...(direction === undefined ? {} : { direction }) }),
  ownInfo: (id: number) => call<OwnInfo>('GET', `/api/jobs/${id}/own`),
  /** Put a shot on a stretch of the user's own footage that this Short does not show yet. Kept at once; renders nothing. */
  ownShot: (id: number, shot: number) => call<JobDetail>('POST', `/api/jobs/${id}/shots/${shot}/own`, {}),
  /** Put your own words on cover n (from 1). Free: redrawn on the picture already bought. */
  coverWords: (id: number, n: number, lines: string[], punch: number, style: CoverStyle) =>
    call<JobDetail>('POST', `/api/jobs/${id}/cover/${n}`, { lines, punch, style }),
  saveScript: (id: number, text: string) => call<JobDetail>('POST', `/api/jobs/${id}/script`, { text }),
  saveEdit: (id: number, plan: EditPlan) => call<JobDetail>('POST', `/api/jobs/${id}/edit`, plan),
  /** Show or hide one pop-up picture, or look for them all again. Nothing is rendered: the next render shows it. */
  setPopup: (id: number, body: { index: number; on: boolean } | { again: true }) => call<JobDetail>('POST', `/api/jobs/${id}/popups`, body),
  /** The editor's Voice tab: have one clip said again, with new words when `text` is given. Costs what a take costs. */
  revoice: (id: number, idx: number, text: string | null) => call<JobDetail>('POST', `/api/jobs/${id}/chunks/${idx}/voice`, text === null ? {} : { text }),
  shotOptions: (id: number, shot: number) => call<ShotOptions>('GET', `/api/jobs/${id}/shots/${shot}/options`),
  moveShot: (id: number, shot: number, src: number, at: number, focus_x?: number | null) =>
    call<JobDetail>('POST', `/api/jobs/${id}/shots/${shot}`, focus_x === undefined ? { src, at } : { src, at, focus_x }),
  /** Slide a shot's picture across the footage it has (null = back to the middle). */
  slideShot: (id: number, shot: number, focus_x: number | null) => call<JobDetail>('POST', `/api/jobs/${id}/shots/${shot}`, { focus_x }),
  /** Move the change into shot `shot` (counted from 0) to `t` seconds. Kept at once; renders nothing. */
  trimShot: (id: number, shot: number, t: number) => call<JobDetail>('POST', `/api/jobs/${id}/shots/${shot}/trim`, { t }),
  /** Make two shots of one, at `t` seconds. Kept at once; renders nothing. */
  splitShot: (id: number, shot: number, t: number) => call<JobDetail>('POST', `/api/jobs/${id}/shots/${shot}/split`, { t }),
  /** Put an earlier take of a voice clip back. Costs nothing. */
  useTake: (id: number, idx: number, take: number) => call<JobDetail>('POST', `/api/jobs/${id}/chunks/${idx}/take`, { take }),
  sfx: () => call<SfxLibrary>('GET', '/api/sfx'),
  music: () => call<{ tracks: MusicTrack[] }>('GET', '/api/music')
}

/** Address of an engine file a media element or picture loads by itself (those cannot send the token header). */
function mediaUrl(path: string, query: Record<string, string | number>): string {
  if (!info) return ''
  const q = Object.entries({ ...query, token: info.token }).map(([k, v]) => `${k}=${encodeURIComponent(v)}`)
  return `${info.baseUrl}${path}?${q.join('&')}`
}
/** The engine's page that holds YouTube's player for the job's source Short. */
export const sourceUrl = (jobId: number): string => mediaUrl(`/api/jobs/${jobId}/source`, {})
/** The caption-free preview video. `stamp` only defeats caching after shots change or a re-render. */
export const plateUrl = (jobId: number, stamp: number): string => mediaUrl(`/api/jobs/${jobId}/plate`, { v: stamp })
/** One frame of a footage source, laid out as the Short shows it. */
export const frameUrl = (jobId: number, src: number, at: number, focus?: number | null): string =>
  mediaUrl(`/api/jobs/${jobId}/frame`, typeof focus === 'number' ? { src, at: at.toFixed(2), fx: focus.toFixed(2) } : { src, at: at.toFixed(2) })
/** One of a job's covers (numbered from 1). `stamp` only defeats caching after they are made again. */
export const coverUrl = (jobId: number, n: number, stamp: number): string => mediaUrl(`/api/jobs/${jobId}/cover/${n}`, { v: stamp })
export const sfxUrl = (id: string): string => mediaUrl('/api/sfx/file', { id })
export const musicUrl = (id: string): string => mediaUrl('/api/music/file', { id })

/** Address of a chunk's audio. The take number only defeats caching, so a new take is fetched fresh. */
export function audioUrl(jobId: number, index: number, take: number): string {
  if (!info) return ''
  return `${info.baseUrl}/api/jobs/${jobId}/chunks/${index}/audio?token=${encodeURIComponent(info.token)}&take=${take}`
}

/** Address of a job's rendered Short. */
export function videoUrl(jobId: number, stamp: number): string {
  if (!info) return ''
  return `${info.baseUrl}/api/jobs/${jobId}/video?token=${encodeURIComponent(info.token)}&v=${stamp}`
}

/** Address of a job's finished voice track. `stamp` only defeats caching after a rebuild. */
export function masterUrl(jobId: number, stamp: number): string {
  if (!info) return ''
  return `${info.baseUrl}/api/jobs/${jobId}/master/audio?token=${encodeURIComponent(info.token)}&v=${stamp}`
}

/** Live feed. Calls onState with every snapshot and onLink(false) while the engine can't be reached. Returns a stop function. */
export function subscribe(onState: (s: State) => void, onLink: (up: boolean) => void): () => void {
  let es: EventSource | null = null
  let stopped = false
  let retry: ReturnType<typeof setTimeout> | undefined
  const open = async (): Promise<void> => {
    const e = await connect()
    if (stopped) return
    es = new EventSource(`${e.baseUrl}/api/events?token=${encodeURIComponent(e.token)}`)
    es.addEventListener('state', (ev) => {
      onLink(true)
      onState(JSON.parse((ev as MessageEvent<string>).data) as State)
    })
    es.onerror = () => {
      onLink(false)
      es?.close()
      if (!stopped) retry = setTimeout(() => void open(), 1500)
    }
  }
  void open()
  return () => {
    stopped = true
    clearTimeout(retry)
    es?.close()
  }
}

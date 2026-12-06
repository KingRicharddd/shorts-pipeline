import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { createWriteStream, existsSync, mkdirSync, readdirSync, renameSync, rmSync, statSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'

/**
 * Updates come from the newest release of this GitHub repository: its installer, checked against the SHA-256 GitHub
 * publishes for it. Nothing about this PC or its owner is sent: the two requests are a plain read of a public page
 * and a plain download.
 */
export const REPO = 'KingRicharddd/shorts-pipeline'
const LATEST = `https://api.github.com/repos/${REPO}/releases/latest`
const AGENT = 'shorts-pipeline-updater'
const CHECK_TIMEOUT_MS = 20_000
const MOST_BYTES = 600 * 1024 * 1024

export interface UpdateInfo {
  current: string
  /** The newest released version; '' when it could not be read. */
  latest: string
  available: boolean
  /** What the release says changed, as plain text. */
  notes: string
  /** Why the check could not be made, in plain words; '' when it was. */
  error: string
}

interface Found {
  version: string
  url: string
  size: number
  sha256: string
}

let found: Found | null = null
let ready = ''

/** [0, 30, 1] from "v0.30.1"; null for anything else. */
export function parseVersion(text: unknown): number[] | null {
  const m = typeof text === 'string' ? /^v?(\d+)\.(\d+)\.(\d+)$/.exec(text.trim()) : null
  return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null
}

export function isNewer(latest: number[], current: number[]): boolean {
  for (let i = 0; i < 3; i++) if (latest[i] !== current[i]) return latest[i]! > current[i]!
  return false
}

/** Only GitHub's own download hosts, over https. */
function trustedUrl(url: unknown): url is string {
  if (typeof url !== 'string') return false
  try {
    const u = new URL(url)
    return u.protocol === 'https:' && (u.hostname === 'github.com' || u.hostname.endsWith('.githubusercontent.com'))
  } catch {
    return false
  }
}

/** The installer of a release, from GitHub's description of it; null when the release has none that can be checked. */
export function pickInstaller(release: unknown): Found | null {
  if (typeof release !== 'object' || release === null) return null
  const r = release as { tag_name?: unknown; draft?: unknown; prerelease?: unknown; assets?: unknown }
  const version = parseVersion(r.tag_name)
  if (!version || r.draft === true || r.prerelease === true || !Array.isArray(r.assets)) return null
  for (const a of r.assets as { name?: unknown; browser_download_url?: unknown; size?: unknown; digest?: unknown }[]) {
    const sha = typeof a.digest === 'string' ? /^sha256:([0-9a-f]{64})$/i.exec(a.digest) : null
    if (typeof a.name === 'string' && /Setup.*\.exe$/i.test(a.name) && trustedUrl(a.browser_download_url) && sha && typeof a.size === 'number' && a.size > 0 && a.size < MOST_BYTES) {
      return { version: version.join('.'), url: a.browser_download_url, size: a.size, sha256: sha[1]!.toLowerCase() }
    }
  }
  return null
}

export async function check(current: string): Promise<UpdateInfo> {
  const out: UpdateInfo = { current, latest: '', available: false, notes: '', error: '' }
  const mine = parseVersion(current)
  if (!mine) return { ...out, error: 'This copy has no version number, so it cannot be compared.' }
  let release: unknown
  try {
    const r = await fetch(LATEST, { headers: { Accept: 'application/vnd.github+json', 'User-Agent': AGENT }, signal: AbortSignal.timeout(CHECK_TIMEOUT_MS) })
    if (r.status === 404) return out // nothing has been released yet
    if (r.status === 403 || r.status === 429) return { ...out, error: 'GitHub is limiting requests from this connection. Try again in an hour.' }
    if (!r.ok) return { ...out, error: `GitHub answered ${r.status}. Try again later.` }
    release = await r.json()
  } catch {
    return { ...out, error: 'Could not reach GitHub. Check the internet connection.' }
  }
  const tag = parseVersion((release as { tag_name?: unknown } | null)?.tag_name)
  if (!tag) return { ...out, error: 'The newest release could not be read.' }
  out.latest = tag.join('.')
  if (!isNewer(tag, mine)) return out
  const pick = pickInstaller(release)
  if (!pick) return { ...out, error: `Version ${out.latest} is out, but its installer is not ready to download yet. Try again in a few minutes.` }
  const body = (release as { body?: unknown }).body
  found = pick
  return { ...out, available: true, notes: typeof body === 'string' ? body.replace(/\r/g, '').trim().slice(0, 2000) : '' }
}

/** Fetch the installer found by the last check into `dir` and prove it is the file GitHub published. Returns '' or why not. */
export async function download(dir: string, progress: (percent: number) => void): Promise<string> {
  const want = found
  if (!want) return 'Check for updates first.'
  const dest = join(dir, `Shorts Pipeline-Setup-${want.version}.exe`)
  try {
    mkdirSync(dir, { recursive: true })
    for (const old of readdirSync(dir)) if (join(dir, old) !== dest) rmSync(join(dir, old), { force: true })
    const part = dest + '.part'
    const r = await fetch(want.url, { headers: { 'User-Agent': AGENT }, redirect: 'follow' })
    if (!r.ok || !r.body || !trustedUrl(r.url)) return `The download did not start (GitHub answered ${r.status}).`
    const hash = createHash('sha256')
    let got = 0
    let shown = -1
    const body = Readable.fromWeb(r.body as import('node:stream/web').ReadableStream<Uint8Array>)
    body.on('data', (chunk: Buffer) => {
      hash.update(chunk)
      got += chunk.length
      const pct = Math.min(99, Math.floor((got / want.size) * 100))
      if (pct !== shown) progress((shown = pct))
      if (got > MOST_BYTES) body.destroy(new Error('too big'))
    })
    await pipeline(body, createWriteStream(part))
    if (hash.digest('hex') !== want.sha256 || statSync(part).size !== want.size) {
      rmSync(part, { force: true })
      return 'The download did not match what GitHub published, so it was thrown away. Try again.'
    }
    renameSync(part, dest)
  } catch {
    return 'The download was interrupted. Check the connection and free disk space, then try again.'
  }
  ready = dest
  progress(100)
  return ''
}

/** The downloaded, checked installer waiting to be run; '' when there is none. */
export const readyInstaller = (): string => (ready && existsSync(ready) ? ready : '')

/**
 * Start the installer with no questions, into the folder this copy runs from; it starts the app again when it is done.
 * Call it only once the engine has stopped and the app is about to exit: the installer replaces files both hold open.
 */
export function runInstaller(installer: string, exe: string): void {
  // NSIS takes /D last and unquoted, spaces and all, so the arguments are passed exactly as written.
  spawn(installer, ['--updated', '/S', '--force-run', `/D=${dirname(exe)}`], { detached: true, stdio: 'ignore', windowsVerbatimArguments: true, argv0: `"${installer}"` }).unref()
}

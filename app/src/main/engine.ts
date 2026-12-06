import { spawn, execFile, type ChildProcess } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { createServer } from 'node:net'
import { appendFileSync, existsSync, mkdirSync, renameSync, statSync } from 'node:fs'
import { join } from 'node:path'

export interface EngineLaunch {
  /** Python executable ('python' on PATH for a working copy, the bundled python.exe for an installed one). */
  python: string
  /** Working directory: the folder that contains the `engine` package. */
  cwd: string
  /** Engine data dir (<userData>\engine). */
  dataDir: string
  /** engine.log lives here. */
  logDir: string
  preferredPort: number
  /** Working copy: --dev --demo. Installed: neither. */
  dev: boolean
  /** Set when the interpreter could not be resolved: start() fails with this message. */
  problem?: string
}

const READY_TIMEOUT_MS = 20_000
const STOP_TIMEOUT_MS = 3_000
// The engine exits at once unless a voice take is being bought: it then waits up to 60 s for it, because the take is
// already paid for and killing the engine would lose it. The shell must outwait that before it kills anything.
const STOP_WAIT_MS = 65_000

/** True if something can listen on this port on loopback right now. */
function portFree(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const s = createServer()
    s.once('error', () => resolve(false))
    s.listen(port, '127.0.0.1', () => s.close(() => resolve(true)))
  })
}

async function pickPort(preferred: number): Promise<number> {
  if (await portFree(preferred)) return preferred
  return new Promise((resolve, reject) => {
    const s = createServer()
    s.once('error', reject)
    s.listen(0, '127.0.0.1', () => {
      const p = (s.address() as { port: number }).port
      s.close(() => resolve(p))
    })
  })
}

function killTree(pid: number): Promise<void> {
  return new Promise((resolve) => {
    execFile('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true }, () => resolve())
  })
}

export class Engine {
  readonly token = randomBytes(24).toString('hex')
  port = 0
  private child: ChildProcess | null = null
  private stopping = false
  private restarts = 0
  private tail: string[] = []
  private readonly logFile: string

  /** Called when the engine died twice and will not be restarted again. */
  onFatal: (lastLines: string) => void = () => {}

  constructor(private readonly cfg: EngineLaunch) {
    mkdirSync(cfg.logDir, { recursive: true })
    this.logFile = join(cfg.logDir, 'engine.log')
    // Rotating-ish: one previous generation, rolled at startup when the log passes 2 MB.
    try {
      if (existsSync(this.logFile) && statSync(this.logFile).size > 2_000_000) renameSync(this.logFile, this.logFile + '.1')
    } catch {
      /* ignore */
    }
  }

  get baseUrl(): string {
    return `http://127.0.0.1:${this.port}`
  }
  get lastLines(): string {
    return this.tail.slice(-12).join('\n')
  }
  get pid(): number | undefined {
    return this.child?.pid
  }

  private log(line: string): void {
    const text = line.replace(/\r?\n$/, '')
    this.tail.push(text)
    if (this.tail.length > 50) this.tail.shift()
    try {
      appendFileSync(this.logFile, `${new Date().toISOString()} ${text}\n`)
    } catch {
      /* ignore */
    }
  }

  /** Spawn the engine and resolve once it prints `READY <port>`. Rejects with the last output on failure. */
  async start(): Promise<void> {
    this.stopping = false
    if (this.cfg.problem) throw new Error(this.cfg.problem)
    if (!existsSync(join(this.cfg.cwd, 'engine', '__main__.py'))) throw new Error(`The engine isn't built yet.

Expected ${join(this.cfg.cwd, 'engine', '__main__.py')}`)
    if (!this.port) this.port = await pickPort(this.cfg.preferredPort)
    mkdirSync(this.cfg.dataDir, { recursive: true })
    try {
      await this.spawnOnce()
    } catch (e) {
      this.port = 0 // a retry picks a fresh port (another copy may have taken this one in the meantime)
      throw e
    }
  }

  private spawnOnce(): Promise<void> {
    const c = this.cfg
    // The token goes to the engine in its environment, never on the command line, which any program on the PC can list.
    const args = ['-m', 'engine', '--port', String(this.port), '--data', c.dataDir, '--parent-pid', String(process.pid)]
    if (c.dev) args.push('--demo', '--dev')
    this.log(`--- starting: ${c.python} ${args.join(' ')} (cwd ${c.cwd})`)
    return new Promise((resolve, reject) => {
      let settled = false
      let abandoned = false
      const done = (err?: Error): void => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        if (err) reject(err)
        else resolve()
      }
      const child = spawn(c.python, args, {
        cwd: c.cwd,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
        env: { ...process.env, PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8', PYTHONDONTWRITEBYTECODE: '1', SHORTS_PIPELINE_TOKEN: this.token }
      })
      this.child = child
      const timer = setTimeout(() => {
        this.log('engine did not print READY within 20 s; killing it')
        abandoned = true
        if (this.child === child) this.child = null
        if (child.pid) void killTree(child.pid)
        done(new Error('The engine did not become ready within 20 seconds.\n\n' + this.lastLines))
      }, READY_TIMEOUT_MS)

      let buf = ''
      child.stdout!.setEncoding('utf8')
      child.stdout!.on('data', (d: string) => {
        buf += d
        let i: number
        while ((i = buf.indexOf('\n')) >= 0) {
          const line = buf.slice(0, i).trim()
          buf = buf.slice(i + 1)
          if (!line) continue
          this.log(`[out] ${line}`)
          const m = /^READY (\d+)$/.exec(line)
          if (m) {
            this.port = Number(m[1])
            done()
          }
        }
      })
      child.stderr!.setEncoding('utf8')
      child.stderr!.on('data', (d: string) => {
        for (const l of d.split(/\r?\n/)) if (l.trim()) this.log(`[err] ${l}`)
      })
      child.once('error', (e) => {
        this.log(`spawn error: ${e.message}`)
        done(new Error(`Could not start Python (${c.python}): ${e.message}`))
      })
      child.once('exit', (code, signal) => {
        this.log(`engine exited (code ${code}, signal ${signal})`)
        const current = this.child === child
        if (current) this.child = null
        if (!settled) return done(new Error(`The engine exited during startup (code ${code}).\n\n` + this.lastLines))
        // A child the 20 s timeout gave up on (and killed), or one that is no longer ours, did not crash: restarting here
        // would start a second engine behind the Retry dialog.
        if (abandoned || !current || this.stopping) return
        void this.recover()
      })
    })
  }

  /** The engine died while the app is open: one automatic restart (same port and token, so the interface reconnects by itself). */
  private async recover(): Promise<void> {
    if (this.restarts >= 1) return this.onFatal(this.lastLines)
    this.restarts++
    this.log('restarting the engine once')
    try {
      await this.spawnOnce()
    } catch {
      this.onFatal(this.lastLines)
    }
  }

  /** Ask the engine to shut down, wait up to 3 s, then kill the whole process tree. Safe to call twice. */
  async stop(): Promise<void> {
    this.stopping = true
    const child = this.child
    if (!child || child.exitCode !== null || !child.pid) return
    const pid = child.pid
    const exited = new Promise<boolean>((resolve) => {
      child.once('exit', () => resolve(true))
      setTimeout(() => resolve(false), STOP_WAIT_MS)
    })
    try {
      await fetch(`${this.baseUrl}/api/shutdown`, { method: 'POST', headers: { 'X-Token': this.token }, signal: AbortSignal.timeout(STOP_TIMEOUT_MS) })
    } catch {
      /* engine already gone or not answering: the kill below covers it */
    }
    if (!(await exited)) {
      this.log('engine did not stop in 65 s; killing the process tree')
      await killTree(pid)
    }
  }

  async health(): Promise<{ version?: string } | null> {
    try {
      const r = await fetch(`${this.baseUrl}/api/health`, { headers: { 'X-Token': this.token }, signal: AbortSignal.timeout(2000) })
      return r.ok ? ((await r.json()) as { version?: string }) : null
    } catch {
      return null
    }
  }
}

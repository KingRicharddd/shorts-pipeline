import { execFileSync, spawn } from 'node:child_process'
import { appendFileSync, existsSync, mkdirSync, readFileSync } from 'node:fs'
import { dirname, join, normalize } from 'node:path'
import { fileURLToPath } from 'node:url'
import { app, BrowserWindow, dialog, ipcMain, Menu, nativeImage, screen, session, shell, Tray } from 'electron'
import { Engine, type EngineLaunch } from './engine'
import { DEV_NAME, isInstalled, PORT_DEV, PORT_INSTALLED } from './install'
import { loadSettings, saveSettings } from './settings'
import * as update from './update'

// The dev server address is honoured only by a working copy: a packaged build always loads its own page from disk.
const DEV_URL = app.isPackaged ? undefined : process.env['ELECTRON_RENDERER_URL']
const PAGE_FILE = join(__dirname, '../renderer/index.html')
const originOf = (url: string | undefined): string | null => {
  try {
    return url ? new URL(url).origin : null
  } catch {
    return null
  }
}
const DEV_ORIGIN = originOf(DEV_URL)
/** True for the app's own page and nothing else. Whole origins are compared, so a look-alike host that merely starts the same does not pass. */
function isOwnPage(url: string): boolean {
  try {
    const u = new URL(url)
    if (DEV_ORIGIN) return u.origin === DEV_ORIGIN
    return u.protocol === 'file:' && normalize(fileURLToPath(u)).toLowerCase() === normalize(PAGE_FILE).toLowerCase()
  } catch {
    return false
  }
}
/** A full path on a local drive (C:\...). Network paths (\\server\..., //server/...) are refused before the disk is touched: just checking one makes Windows contact that server. */
const isLocalPath = (p: unknown): p is string => typeof p === 'string' && !p.startsWith('\\\\') && !p.startsWith('//') && /^[a-zA-Z]:[\\/]/.test(p)

// ---- Working copy vs installed copy -------------------------------------------------------------------------------
// Tests pass a throwaway profile. Otherwise a build that is not installed (npm run dev, dist\win-unpacked) gets its own
// profile, port and engine, so it never reads, changes or locks the installed app's data. Electron keys the
// single-instance lock on userData, so the two copies can be open at the same time.
const INSTALLED = isInstalled()
if (process.env['SHORTS_PIPELINE_USER_DATA']) app.setPath('userData', process.env['SHORTS_PIPELINE_USER_DATA'])
else if (!INSTALLED) app.setPath('userData', devDataDir())

/** Where a working copy keeps its data: `dev-data` beside the project folder, not %APPDATA%. Windows gives any program
 *  started by a Microsoft Store app (a coding assistant's terminal, for one) its own private copy of %APPDATA%, so the
 *  same working copy started two ways used to see two different sets of jobs. A plain folder is the same for everyone.
 *  With no project folder to sit beside, it falls back to the old place. */
function devDataDir(): string {
  const root = findProjectRoot()
  const beside = existsSync(join(root, 'engine', '__main__.py')) && existsSync(join(root, 'package.json'))
  return beside ? join(dirname(root), 'dev-data') : join(app.getPath('appData'), DEV_NAME)
}

const TITLE = INSTALLED ? 'Shorts Pipeline' : 'Shorts Pipeline (dev build)'
app.setAppUserModelId(INSTALLED ? 'local.shortspipeline.app' : 'local.shortspipeline.app.dev')

/** Where the engine code and Python come from. Installed: only the app's own resources\. Working copy: the project folder. */
function engineLaunch(): EngineLaunch {
  const dataDir = join(app.getPath('userData'), 'engine')
  const logDir = join(app.getPath('userData'), 'logs')
  const bundled = { cwd: process.resourcesPath, python: join(process.resourcesPath, 'python', 'python.exe') }
  const base = { dataDir, logDir, dev: !INSTALLED, preferredPort: INSTALLED ? PORT_INSTALLED : PORT_DEV }
  if (INSTALLED) return { ...base, ...bundled }
  // Test switch: run an unpacked build on its own bundled engine instead of the project's.
  if (process.env['SHORTS_PIPELINE_BUNDLED'] === '1') return { ...base, ...bundled }
  const py = resolveWorkingPython()
  return { ...base, cwd: findProjectRoot(), python: py.path, problem: py.problem }
}

/**
 * Working copy only: never trust bare `python` on PATH (it can point into another tool's virtualenv).
 * Order: SHORTS_PIPELINE_PYTHON, then the Python 3.11 the `py` launcher reports. Venv and WindowsApps interpreters are rejected.
 */
function resolveWorkingPython(): { path: string; problem?: string } {
  // Windows paths use backslashes; match either separator.
  const bad = (p: string): boolean => /[\\/](\.?venv|WindowsApps)[\\/]/i.test(p)
  const hint = 'Install Python 3.11, or set the environment variable SHORTS_PIPELINE_PYTHON to the full path of a python.exe (not inside a venv or WindowsApps).'
  const override = process.env['SHORTS_PIPELINE_PYTHON']
  if (override) {
    if (bad(override)) return { path: override, problem: `SHORTS_PIPELINE_PYTHON points at a virtualenv or WindowsApps interpreter, which is not allowed:\n${override}\n\n${hint}` }
    if (!existsSync(override)) return { path: override, problem: `SHORTS_PIPELINE_PYTHON does not exist:\n${override}` }
    return { path: override }
  }
  try {
    const p = execFileSync('py', ['-3.11', '-c', 'import sys;print(sys.executable)'], { windowsHide: true, timeout: 10_000 }).toString().trim()
    if (p && existsSync(p) && !bad(p)) return { path: p }
    if (p && bad(p)) return { path: p, problem: `Python 3.11 was found only at a disallowed location:\n${p}\n\n${hint}` }
  } catch {
    /* py launcher missing or no 3.11 */
  }
  return { path: '', problem: `Python 3.11 was not found.\n\n${hint}` }
}

/** npm run dev: the app path is the project. Unpacked build: walk up from the exe until a folder holds engine\__main__.py. */
function findProjectRoot(): string {
  const ok = (d: string): boolean => existsSync(join(d, 'engine', '__main__.py')) && existsSync(join(d, 'package.json'))
  if (!app.isPackaged && ok(app.getAppPath())) return app.getAppPath()
  let d = dirname(process.execPath)
  for (let i = 0; i < 6; i++, d = dirname(d)) if (ok(d)) return d
  return app.isPackaged ? process.resourcesPath : app.getAppPath()
}

/** Resolved once and reused: in a working copy engineLaunch() runs `py -3.11`, which holds up the whole app while it answers. */
let launchCfg: EngineLaunch | undefined
const launch = (): EngineLaunch => (launchCfg ??= engineLaunch())

const iconPath = (): string => (app.isPackaged ? join(process.resourcesPath, 'icon.png') : join(app.getAppPath(), 'build', 'icon.png'))

// ---- State --------------------------------------------------------------------------------------------------------
let engine: Engine
let engineReady: Promise<boolean>
let engineVersion = app.getVersion()
let win: BrowserWindow | null = null
let tray: Tray | null = null
let quitting = false
let quitDone = false
/** The checked installer to run as the app exits (Restart to update); '' = an ordinary quit. */
let installOnQuit = ''
/** True for a copy built from changed code (scripts/build-info.mjs): the update button must never replace it. */
const CUSTOM = ((): boolean => {
  try {
    return JSON.parse(readFileSync(join(process.resourcesPath, 'build-info.json'), 'utf8')).custom === true
  } catch {
    return false
  }
})()
let recreating = false
/** The Short whose editor holds changes that are not saved, as the page last said ('' = none). Only ever used to word
 *  a question the user can answer either way: the page cannot stop a reload or a quit, it can only cause the asking. */
let unsavedTitle = ''

// ---- Window -------------------------------------------------------------------------------------------------------
/** One line in logs\shell.log. For the rare window trouble that leaves nothing on screen to read. */
function shellLog(text: string): void {
  try {
    const dir = join(app.getPath('userData'), 'logs')
    mkdirSync(dir, { recursive: true })
    appendFileSync(join(dir, 'shell.log'), `${new Date().toISOString()} ${text}\n`)
  } catch {
    /* a log line is never worth a crash */
  }
}

/** The engine token rides in some page addresses (the live feed, audio); it must never reach a log. */
const hideToken = (text: string): string => text.replace(/token=[^&\s"')]*/g, 'token=<hidden>')

/** Frosted glass: Windows blurs whatever is behind the see-through window (see engine\winblur.py for why it is done there).
 *  The strong blur makes Windows 10 drag a window slowly, so it drops to the light blur while the window is moved or resized. */
function attachBlur(w: BrowserWindow): void {
  const cfg = launch()
  if (cfg.problem) return
  const handle = w.getNativeWindowHandle()
  const hwnd = (handle.length >= 8 ? handle.readBigUInt64LE(0) : BigInt(handle.readUInt32LE(0))).toString()
  const child = spawn(cfg.python, ['-m', 'engine.winblur', hwnd, 'acrylic'], { cwd: cfg.cwd, windowsHide: true, stdio: ['pipe', 'ignore', 'ignore'] })
  child.on('error', (e) => shellLog(`blur helper did not start: ${e.message}`))
  child.on('exit', (code) => {
    if (code) shellLog(`blur helper exited with ${code}`)
  })
  child.stdin?.on('error', () => undefined)
  let light = false
  const set = (mode: 'acrylic' | 'blur'): void => {
    if (child.exitCode === null && child.stdin?.writable) child.stdin.write(mode + '\n')
  }
  const moving = (): void => {
    if (!light) set('blur')
    light = true
  }
  const landed = (): void => {
    light = false
    set('acrylic')
  }
  w.on('will-move', moving)
  w.on('will-resize', moving)
  w.on('moved', landed)
  w.on('resized', landed)
  w.on('closed', () => child.stdin?.end())
}

/** Glass mode does its own "maximise": it sizes the window to the screen's work area and remembers the size to go back to.
 *  What is actually known: for a see-through window Electron's own maximize() also just sets the bounds to the work area, so
 *  this is not avoiding some "true" maximise. The app does the fill itself for two reasons: (i) it can leave one pixel free
 *  when the taskbar auto-hides (see fillArea; a see-through window sized exactly to the monitor is the suspected trigger of
 *  the window going blank, unproven), and (ii) it owns the size the window goes back to.
 *  `back` is that size; `area` is the rectangle the window was filled to. */
const filled = new WeakMap<BrowserWindow, { back: Electron.Rectangle; area: Electron.Rectangle }>()
/** The area a filled window takes. With an auto-hiding taskbar the work area is the whole monitor, and a window exactly that size
 *  is treated by Windows as a full-screen app (the taskbar stops popping up), so one pixel is left free at the bottom. */
function fillArea(near: Electron.Rectangle): Electron.Rectangle {
  const d = screen.getDisplayMatching(near)
  const a = d.workArea
  const whole = a.x === d.bounds.x && a.y === d.bounds.y && a.width === d.bounds.width && a.height === d.bounds.height
  return { x: a.x, y: a.y, width: a.width, height: whole ? a.height - 1 : a.height }
}
/** Display scaling can round a window's bounds by a pixel, so "the same" allows 2. */
const close2 = (a: number, b: number): boolean => Math.abs(a - b) <= 2
const sameSize = (a: Electron.Rectangle, b: Electron.Rectangle): boolean => close2(a.width, b.width) && close2(a.height, b.height)
/**
 * 'filled': the window covers the work area. 'moved': it was filled and then dragged, so it is still that big but somewhere else;
 * the size to go back to is KEPT (the fill size is not a size anyone chose). 'free': an ordinary window, including one the user
 * resized after filling, which is a size they did choose.
 */
function fillState(w: BrowserWindow): 'filled' | 'moved' | 'free' {
  const f = filled.get(w)
  if (!f) return 'free'
  const b = w.getBounds()
  const a = fillArea(b)
  if (sameSize(b, a) && close2(b.x, a.x) && close2(b.y, a.y)) return 'filled'
  if (sameSize(b, f.area) || sameSize(b, a)) return 'moved'
  filled.delete(w)
  return 'free'
}
/** The maximise button in glass mode. Filled: go back. Moved: fill again, keeping the remembered size. Free: remember this size, then fill. */
function toggleFill(w: BrowserWindow): void {
  const state = fillState(w)
  const f = filled.get(w)
  if (state === 'filled' && f) {
    filled.delete(w)
    w.setBounds(f.back)
    return
  }
  const now = w.getBounds()
  const area = fillArea(now)
  filled.set(w, { back: state === 'moved' && f ? f.back : now, area })
  w.setBounds(area)
}

function startBounds(): Electron.Rectangle | { width: number; height: number } {
  const w = loadSettings().window
  if (w.x === undefined || w.y === undefined) return { width: w.width, height: w.height }
  const rect = { x: w.x, y: w.y, width: w.width, height: w.height }
  // Only reuse a saved position if the window would still be on a connected display.
  const visible = screen.getAllDisplays().some((d) => {
    const a = d.workArea
    return rect.x < a.x + a.width - 80 && rect.x + rect.width > a.x + 80 && rect.y < a.y + a.height - 40 && rect.y > a.y - 20
  })
  return visible ? rect : { width: w.width, height: w.height }
}

function createWindow(): BrowserWindow {
  const glass = loadSettings().glass
  const w = new BrowserWindow({
    ...startBounds(),
    minWidth: 1100,
    minHeight: 680,
    show: false,
    frame: false,
    // Glass: a see-through window; the interface paints nearly solid columns on top. Off: a plain opaque window.
    transparent: glass,
    maximizable: !glass,
    backgroundColor: glass ? '#00000000' : '#0b0708',
    title: TITLE,
    // A packaged app shows the icon built into its exe; a dev run needs it pointed at.
    ...(app.isPackaged ? {} : { icon: iconPath() }),
    webPreferences: {
      preload: join(__dirname, '../preload/index.js'),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      additionalArguments: [`--sp-glass=${glass ? 1 : 0}`]
    }
  })
  win = w

  w.once('ready-to-show', () => {
    if (glass) attachBlur(w)
    w.show()
    if (loadSettings().window.maximized) glass ? toggleFill(w) : w.maximize()
  })
  // Keep "(dev build)" in the title; the page's own <title> would replace it.
  if (!INSTALLED) w.on('page-title-updated', (e) => e.preventDefault())

  // Closing hides to the tray; only Quit (tray menu) really quits.
  w.on('close', (e) => {
    saveBounds(w)
    if (!quitting && !recreating) {
      e.preventDefault()
      w.hide()
    }
  })
  w.on('closed', () => {
    if (win === w) win = null
  })
  // A page that is loading afresh, or has died, holds no unsaved work any more, whatever it said before.
  w.webContents.on('did-start-loading', () => {
    if (win === w) unsavedTitle = ''
  })
  // The page died: bring it back, so the window is never left blank. At most 3 times a minute, or a page that dies on load would loop.
  const reloads: number[] = []
  w.webContents.on('render-process-gone', (_e, d) => {
    if (win === w) unsavedTitle = ''
    shellLog(`window page gone: ${d.reason} (exit ${d.exitCode})`)
    if (quitting || d.reason === 'clean-exit') return
    const now = Date.now()
    while (reloads.length && now - reloads[0] > 60_000) reloads.shift()
    if (reloads.length >= 3) return shellLog('window page gone 3 times in a minute; not reloading again (tray menu: Reload window)')
    reloads.push(now)
    const n = reloads.length
    setTimeout(() => {
      if (w.isDestroyed()) return
      shellLog(`reloading the window page (${n} of 3 this minute)`)
      w.webContents.reload()
    }, 250)
  })
  w.webContents.on('did-fail-load', (_e, code, desc, url, isMainFrame) => {
    // -3 is "aborted": a load that was replaced by another, not a failure.
    if (code !== -3) shellLog(`window page did not load: ${desc} (${code}) ${hideToken(url)}${isMainFrame ? '' : ' (inner frame)'}`)
  })
  // Page errors only, and at most 20 a minute: with the engine down the page logs a failed connection every couple of seconds.
  let errorsLogged = 0
  let errorsSince = 0
  w.webContents.on('console-message', (e) => {
    if (e.level !== 'error') return
    const now = Date.now()
    if (now - errorsSince > 60_000) {
      errorsSince = now
      errorsLogged = 0
    }
    if (++errorsLogged > 20) {
      if (errorsLogged === 21) shellLog('page error: more this minute, not logged')
      return
    }
    shellLog(`page error: ${hideToken(e.message).slice(0, 600)} (${hideToken(e.sourceId)}:${e.lineNumber})`)
  })
  // Cheap guard against a see-through window that comes back without repainting.
  const repaint = (): void => {
    if (!w.isDestroyed()) w.webContents.invalidate()
  }
  w.on('show', repaint)
  w.on('restore', repaint)
  w.on('unresponsive', () => shellLog('window stopped responding'))
  w.on('responsive', () => shellLog('window responding again'))
  let timer: ReturnType<typeof setTimeout> | undefined
  const later = (): void => {
    clearTimeout(timer)
    timer = setTimeout(() => saveBounds(w), 400)
  }
  w.on('resize', later)
  w.on('move', later)

  // Links never open inside the app window: https goes to the default browser, everything else is dropped.
  w.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://')) void shell.openExternal(url)
    return { action: 'deny' }
  })
  w.webContents.on('will-navigate', (event, url) => {
    // Only the app's own page, so the page can reload itself; nothing else ever loads in the window.
    if (!isOwnPage(url)) event.preventDefault()
  })
  if (!INSTALLED) {
    w.webContents.on('before-input-event', (_e, input) => {
      if (input.type === 'keyDown' && (input.key === 'F12' || (input.control && input.shift && input.key.toLowerCase() === 'i'))) w.webContents.toggleDevTools()
    })
  }

  if (DEV_URL) void w.loadURL(DEV_URL)
  else void w.loadFile(PAGE_FILE)
  return w
}

function saveBounds(w: BrowserWindow): void {
  if (w.isDestroyed() || w.isMinimized()) return
  // While the window is filled (or filled and then dragged) its own bounds are the fill rectangle, never the normal size.
  const state = fillState(w)
  const b = filled.get(w)?.back ?? w.getNormalBounds()
  saveSettings({ window: { x: b.x, y: b.y, width: b.width, height: b.height, maximized: state === 'filled' || w.isMaximized() } })
}

function showWindow(): void {
  if (!win || win.isDestroyed()) win = createWindow()
  if (win.isMinimized()) win.restore()
  win.show()
  win.focus()
}

/** Before a reload or a quit from the tray throws away unsaved editor changes: say what would be lost and ask, with
 *  the system's own box. True = go ahead. Nothing unsaved (or no window to hold it): true at once, nothing is asked.
 *  The safe answer is the default, and Esc or closing the box means it too. */
async function mayLoseEdits(doing: 'Reload' | 'Quit'): Promise<boolean> {
  if (!unsavedTitle || !win || win.isDestroyed()) return true
  const r = await dialog.showMessageBox({
    type: 'warning',
    title: TITLE,
    message: `The editor has changes that are not saved.`,
    detail: `Sounds, zooms or music you changed on “${unsavedTitle}” have not been saved. ${doing === 'Quit' ? 'Quitting' : 'Reloading the window'} now loses them. Shot changes are already kept.\n\nTo keep them: go back to the editor and press Save & re-render.`,
    buttons: ['Go back to the editor', doing === 'Quit' ? 'Quit and lose them' : 'Reload and lose them'],
    defaultId: 0,
    cancelId: 0,
    noLink: true
  })
  return r.response === 1
}

/** Tray menu: the way out when the window shows nothing or stops answering. Loads the page afresh; the engine and its jobs carry on. */
async function reloadWindow(): Promise<void> {
  if (!(await mayLoseEdits('Reload'))) return showWindow()
  const had = win && !win.isDestroyed() ? win : null
  shellLog('reload window asked for from the tray menu')
  showWindow()
  had?.webContents.reload()
}

/** Tray menu: Quit. Asks first only when the editor holds unsaved changes; once the answer is to quit, it quits. */
async function quitFromTray(): Promise<void> {
  if (!(await mayLoseEdits('Quit'))) return showWindow()
  unsavedTitle = ''
  app.quit()
}

/** Glass changes whether the window is transparent, which cannot change on a live window: save, then rebuild it. */
function setGlass(on: boolean): void {
  saveSettings({ glass: on })
  const old = win
  recreating = true
  win = createWindow()
  old?.destroy()
  recreating = false
  buildTrayMenu()
}

// ---- Tray ---------------------------------------------------------------------------------------------------------
function buildTrayMenu(): void {
  if (!tray) return
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: 'Open', click: showWindow },
      { label: 'Reload window', click: () => void reloadWindow() },
      // Switching it rebuilds the window, which loads the page afresh: the same question as Reload window first.
      {
        label: 'See-through window',
        type: 'checkbox',
        checked: loadSettings().glass,
        click: (item) =>
          void mayLoseEdits('Reload').then((go) => {
            if (go) return setGlass(item.checked)
            buildTrayMenu() // the tick goes back to what the window is
            showWindow()
          })
      },
      { label: 'Open logs folder', click: () => void shell.openPath(join(app.getPath('userData'), 'logs')) },
      { type: 'separator' },
      { label: 'Quit', click: () => void quitFromTray() }
    ])
  )
}

function createTray(): void {
  const img = nativeImage.createFromPath(iconPath()).resize({ width: 32, height: 32 })
  tray = new Tray(img)
  tray.setToolTip(TITLE)
  tray.on('click', showWindow)
  buildTrayMenu()
}

// ---- Engine -------------------------------------------------------------------------------------------------------
async function bringUpEngine(): Promise<boolean> {
  for (;;) {
    try {
      await engine.start()
      const h = await engine.health()
      if (h && typeof h.version === 'string') engineVersion = h.version
      return true
    } catch (e) {
      const r = await dialog.showMessageBox({
        type: 'error',
        title: TITLE,
        message: 'The engine did not start.',
        detail: (e as Error).message,
        buttons: ['Retry', 'Quit'],
        defaultId: 0,
        cancelId: 1,
        noLink: true
      })
      if (r.response === 1) return false
    }
  }
}

// ---- App ----------------------------------------------------------------------------------------------------------
// A packaged copy never runs with Chromium's remote-control port open: whoever connects to it can drive the window and read
// the engine token. (The working copy's own SHORTS_PIPELINE_DEBUG_PORT, below, is for test scripts and is left alone.)
const REMOTE_CONTROLLED = app.isPackaged && app.commandLine.hasSwitch('remote-debugging-port')
if (REMOTE_CONTROLLED || !app.requestSingleInstanceLock()) {
  app.quit()
} else {
  app.on('second-instance', () => showWindow())
  app.on('child-process-gone', (_e, d) => shellLog(`${d.type} process gone: ${d.reason} (exit ${d.exitCode})`))
  // Working copy only: lets a test script drive the window without anyone looking at the screen.
  if (!INSTALLED && /^\d+$/.test(process.env['SHORTS_PIPELINE_DEBUG_PORT'] ?? '')) app.commandLine.appendSwitch('remote-debugging-port', process.env['SHORTS_PIPELINE_DEBUG_PORT']!)

  ipcMain.handle('shell:engine', async (e) => {
    // The reply carries the engine token: only the app window's own page, in its top frame, gets it.
    const f = e.senderFrame
    if (!win || win.isDestroyed() || e.sender !== win.webContents || !f || f.parent !== null || !isOwnPage(f.url)) throw new Error('Not allowed.')
    await engineReady
    return { baseUrl: engine.baseUrl, token: engine.token, dev: !INSTALLED, version: engineVersion }
  })
  ipcMain.handle('shell:pick-folder', async (e, current: unknown) => {
    const w = BrowserWindow.fromWebContents(e.sender)
    const opts = { properties: ['openDirectory', 'createDirectory'] as ('openDirectory' | 'createDirectory')[], defaultPath: isLocalPath(current) && existsSync(current) ? current : undefined }
    const r = w ? await dialog.showOpenDialog(w, opts) : await dialog.showOpenDialog(opts)
    return r.canceled || !r.filePaths[0] ? null : r.filePaths[0]
  })
  // Updates. Only the app window's own page may ask, and it never names a file or an address: the shell decides both.
  const fromOwnPage = (e: Electron.IpcMainInvokeEvent): boolean => !!win && !win.isDestroyed() && e.sender === win.webContents && isOwnPage(e.senderFrame?.url ?? '')
  ipcMain.handle('shell:update-check', async (e) => {
    if (!fromOwnPage(e)) throw new Error('Not allowed.')
    const info = await update.check(app.getVersion())
    shellLog(`update check: current ${info.current}, latest ${info.latest || 'unknown'}${info.error ? `, ${info.error}` : ''}`)
    return { ...info, installed: INSTALLED, custom: CUSTOM, ready: !CUSTOM && update.readyInstaller() !== '' }
  })
  ipcMain.handle('shell:update-download', async (e) => {
    if (!fromOwnPage(e)) throw new Error('Not allowed.')
    if (!INSTALLED) return 'This is a working copy, not an installed app, so there is nothing to update.'
    if (CUSTOM) return 'This copy has your own changes, so it is not replaced from here. Ask your Claude to bring in the new version.'
    const why = await update.download(join(app.getPath('userData'), 'updates'), (pct) => {
      if (win && !win.isDestroyed()) win.webContents.send('shell:update-progress', pct)
    })
    shellLog(why ? `update download failed: ${why}` : 'update downloaded and checked')
    return why
  })
  ipcMain.handle('shell:update-restart', async (e) => {
    if (!fromOwnPage(e)) throw new Error('Not allowed.')
    const installer = update.readyInstaller()
    if (!INSTALLED || CUSTOM || !installer) return 'There is no downloaded update to install.'
    if (!(await mayLoseEdits('Quit'))) return ''
    installOnQuit = installer
    app.quit()
    return ''
  })
  ipcMain.on('shell:reveal', (_e, path: unknown) => {
    // Only ever a finished Short or a problem report that is really there, on a local drive: the page cannot use
    // this to open anything else. The file is shown in its folder, never opened or run.
    if (isLocalPath(path) && /\.(mp4|md)$/i.test(path) && existsSync(path)) shell.showItemInFolder(path)
  })
  ipcMain.on('shell:unsaved', (e, title: unknown) => {
    // Only the app window's own page is listened to, and what it says is only ever shown as a name in a question:
    // a short single line of plain text, nothing else.
    if (!win || win.isDestroyed() || e.sender !== win.webContents || !isOwnPage(e.senderFrame?.url ?? '')) return
    unsavedTitle = typeof title === 'string' ? title.replace(/[\u0000-\u001f\u007f]+/g, ' ').trim().slice(0, 120) : ''
  })
  ipcMain.on('shell:win', (e, action: string) => {
    const w = BrowserWindow.fromWebContents(e.sender)
    if (!w) return
    if (action === 'minimize') w.minimize()
    else if (action === 'maximize') {
      if (loadSettings().glass) toggleFill(w)
      else w.isMaximized() ? w.unmaximize() : w.maximize()
    }
    else if (action === 'reload') {
      shellLog('reload asked for by the page')
      w.webContents.reload()
    }
    else if (action === 'close') w.hide()
  })

  void app.whenReady().then(() => {
    Menu.setApplicationMenu(null)
    session.defaultSession.setPermissionRequestHandler((_wc, _perm, cb) => cb(false))
    engine = new Engine(launch())
    engine.onFatal = (last) => {
      void dialog.showMessageBox({
        type: 'error',
        title: TITLE,
        message: 'The engine stopped and could not be restarted.',
        detail: `Close and reopen Shorts Pipeline. Details are in the logs folder (tray menu).\n\n${last}`
      })
    }
    createTray()
    createWindow()
    engineReady = bringUpEngine().then((ok) => {
      if (!ok) app.quit()
      return ok
    })
  })

  app.on('window-all-closed', () => {
    /* the app lives in the tray; only Quit exits */
  })

  // Quit: ask the engine to shut down and wait for it (normally instant; up to about a minute if a voice take is being
  // bought), then kill its process tree if it is still there. No orphan python.
  app.on('before-quit', (e) => {
    if (quitDone) return
    e.preventDefault()
    if (quitting) return
    quitting = true
    void (engine ? engine.stop() : Promise.resolve()).finally(() => {
      tray?.destroy()
      quitDone = true
      if (installOnQuit) {
        // The engine has stopped, so nothing of ours holds the app's files open: the installer can replace them.
        shellLog(`starting the update installer: ${installOnQuit}`)
        try {
          update.runInstaller(installOnQuit, process.execPath)
        } catch (err) {
          shellLog(`the update installer could not be started: ${(err as Error).message}`)
        }
      }
      app.quit()
    })
  })
}

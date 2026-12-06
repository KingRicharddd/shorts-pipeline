import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { app } from 'electron'

export interface WindowState {
  x?: number
  y?: number
  width: number
  height: number
  maximized: boolean
}
export interface ShellSettings {
  glass: boolean
  window: WindowState
}

const DEFAULTS: ShellSettings = { glass: true, window: { width: 1500, height: 900, maximized: false } }
const file = (): string => join(app.getPath('userData'), 'shell.json')

let cache: ShellSettings | null = null

export function loadSettings(): ShellSettings {
  if (cache) return cache
  try {
    const raw = JSON.parse(readFileSync(file(), 'utf8')) as Partial<ShellSettings>
    cache = { glass: raw.glass !== false, window: { ...DEFAULTS.window, ...(raw.window ?? {}) } }
  } catch {
    cache = structuredClone(DEFAULTS)
  }
  return cache
}

export function saveSettings(patch: Partial<ShellSettings>): void {
  cache = { ...loadSettings(), ...patch }
  try {
    mkdirSync(app.getPath('userData'), { recursive: true })
    const tmp = file() + '.tmp'
    writeFileSync(tmp, JSON.stringify(cache, null, 2))
    renameSync(tmp, file())
  } catch {
    /* a failed settings write must never take the app down */
  }
}

// The page and the engine are separate programs and can be out of step: during development the page updates itself while an
// older engine keeps running, and an installed copy could in principle be the other way round. Drawing the board from a state
// that lacks a field this page reads is what used to blank the whole window, so the state is checked first.

/** THE list: every part of the engine's state this page cannot draw the board without, and the kind of value it must be. */
export const REQUIRED_STATE: Record<string, 'list' | 'group'> = {
  stages: 'list',
  jobs: 'list',
  channels: 'list',
  alerts: 'list',
  today: 'group',
  folders: 'group',
  models: 'group',
  model_choices: 'group',
  spend: 'group',
  research: 'group'
}

/** Names of the required parts that are missing or the wrong kind. Empty means the board can be drawn. */
export function missingState(state: unknown): string[] {
  if (typeof state !== 'object' || state === null) return Object.keys(REQUIRED_STATE)
  const s = state as Record<string, unknown>
  return Object.entries(REQUIRED_STATE)
    .filter(([name, kind]) => {
      const v = s[name]
      return kind === 'list' ? !Array.isArray(v) : typeof v !== 'object' || v === null || Array.isArray(v)
    })
    .map(([name]) => name)
}

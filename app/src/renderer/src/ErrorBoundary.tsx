import { Component, type ErrorInfo, type ReactElement, type ReactNode } from 'react'

// Without one of these, a single part of the screen that fails to draw makes React take the WHOLE page down, and on a
// frameless see-through window that leaves nothing at all: no title bar, no buttons, nothing to click.

interface Props {
  /** What to show in place of the part that failed. */
  fallback: (error: Error) => ReactNode
  /** Told once when the part fails (the job panel uses it to close itself). */
  onError?: (error: Error) => void
  children: ReactNode
}

export class ErrorBoundary extends Component<Props, { error: Error | null }> {
  state: { error: Error | null } = { error: null }

  static getDerivedStateFromError(e: unknown): { error: Error } {
    return { error: e instanceof Error ? e : new Error(String(e)) }
  }

  componentDidCatch(e: unknown, info: ErrorInfo): void {
    // console.error reaches logs\shell.log through the shell, so there is something to read afterwards.
    console.error('A part of the screen failed to draw:', e, info.componentStack)
    this.props.onError?.(e instanceof Error ? e : new Error(String(e)))
  }

  render(): ReactNode {
    return this.state.error ? this.props.fallback(this.state.error) : this.props.children
  }
}

/** Load the page afresh. The shell does it when it can (always works); otherwise the page reloads itself. */
export function reloadPage(): void {
  const viaShell = window.shell?.win.reload
  if (viaShell) viaShell()
  else location.reload()
}

/** Shown where the board would be when it failed to draw. The title bar above it is outside the failure, so the window still moves and closes. */
export function ScreenProblem({ error }: { error: Error }): ReactElement {
  return (
    <div className="problem" role="alert">
      <h2>▲ This screen hit a problem</h2>
      <p>Your jobs are safe: the engine is still running them. Reload to get the screen back.</p>
      <p className="mono detail">{error.message || 'No details were given.'}</p>
      <button className="btn hot" autoFocus onClick={reloadPage}>
        Reload
      </button>
    </div>
  )
}

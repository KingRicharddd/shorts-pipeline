import { contextBridge, ipcRenderer } from 'electron'

// The main process passes the glass setting as an argument, so it is known synchronously, before the page runs.
const glass = process.argv.includes('--sp-glass=1')

const shell = {
  engine: (): Promise<{ baseUrl: string; token: string; dev: boolean; version: string }> => ipcRenderer.invoke('shell:engine'),
  win: {
    minimize: (): void => void ipcRenderer.send('shell:win', 'minimize'),
    maximize: (): void => void ipcRenderer.send('shell:win', 'maximize'),
    close: (): void => void ipcRenderer.send('shell:win', 'close'),
    /** Load the page afresh (the way out of a screen that hit a problem). */
    reload: (): void => void ipcRenderer.send('shell:win', 'reload')
  },
  /** Open the folder holding a finished Short or a problem report, with the file selected. */
  reveal: (path: string): void => void ipcRenderer.send('shell:reveal', path),
  pickFolder: (current: string): Promise<string | null> => ipcRenderer.invoke('shell:pick-folder', current),
  /** The editor holds unsaved changes to this Short (its title), or none (null): the tray's Reload window and Quit ask before losing them. */
  unsaved: (title: string | null): void => void ipcRenderer.send('shell:unsaved', title),
  update: {
    /** Ask GitHub whether a newer version is out. Never throws for a network problem: `error` says why in plain words. */
    check: (): Promise<{ current: string; latest: string; available: boolean; notes: string; error: string; installed: boolean; custom: boolean; ready: boolean }> => ipcRenderer.invoke('shell:update-check'),
    /** Download and check the installer of the version the last check found. Resolves '' or why not. */
    download: (): Promise<string> => ipcRenderer.invoke('shell:update-download'),
    /** Close the app, install the downloaded update and open the app again. Resolves why not, or '' (and the app closes). */
    restart: (): Promise<string> => ipcRenderer.invoke('shell:update-restart'),
    /** Percent of the download so far (0 to 100). Returns the way to stop listening. */
    onProgress: (cb: (percent: number) => void): (() => void) => {
      const f = (_e: unknown, pct: number): void => cb(pct)
      ipcRenderer.on('shell:update-progress', f)
      return () => void ipcRenderer.removeListener('shell:update-progress', f)
    }
  },
  glass
}

contextBridge.exposeInMainWorld('shell', shell)

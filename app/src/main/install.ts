import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { app } from 'electron'

/**
 * True only for a copy put in place by the installer, which leaves its uninstaller beside the exe.
 * `npm run dev` and `dist\win-unpacked` are not installed, so they keep their own profile, port and engine
 * and never open (or lock) the installed app's data.
 */
export const isInstalled = (): boolean => app.isPackaged && existsSync(join(dirname(process.execPath), 'Uninstall Shorts Pipeline.exe'))

/** Folder name for the profile of builds that were not installed. */
export const DEV_NAME = 'Shorts Pipeline (dev)'

/** Preferred engine port per copy. If it is busy the shell picks a free one and tells the interface. */
export const PORT_INSTALLED = 8781
export const PORT_DEV = 8791

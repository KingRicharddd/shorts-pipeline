// Writes build/build-info.json, which ships inside the installer: is this the standard build, or someone's own?
//
// A copy whose code was changed must not be replaced by the app's Install update button (that would throw the
// changes away), so the app reads this file and, for a custom copy, only says a new version is out.
//
// Custom means either of:
//   - a file "MY CHANGES.md" exists beside the guides (the list their Claude keeps of what was changed), or
//   - this folder is a git copy that has the release tag of this version, and the source differs from that tag.
// The standard build is made before its tag exists, with no MY CHANGES.md, so it is never marked.
import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const app = join(dirname(fileURLToPath(import.meta.url)), '..')
const version = JSON.parse(readFileSync(join(app, 'package.json'), 'utf8')).version
const git = (args) => execFileSync('git', args, { cwd: app, stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true }).toString()

let custom = false
let why = 'standard build'
if (existsSync(join(app, '..', 'MY CHANGES.md')) || existsSync(join(app, 'MY CHANGES.md'))) {
  custom = true
  why = 'MY CHANGES.md is present'
} else {
  try {
    git(['rev-parse', '--verify', '--quiet', `refs/tags/v${version}`])
    let same = true
    try {
      git(['diff', '--quiet', `v${version}`, '--', '.'])
    } catch {
      same = false
    }
    if (!same || git(['status', '--porcelain', '--', '.']).trim() !== '') {
      custom = true
      why = `the source differs from release v${version}`
    }
  } catch {
    // no git here, or no tag for this version: nothing to compare with
  }
}
mkdirSync(join(app, 'build'), { recursive: true })
writeFileSync(join(app, 'build', 'build-info.json'), JSON.stringify({ version, custom }) + '\n')
console.log(`build-info: ${custom ? 'CUSTOM copy' : 'standard copy'} (${why})`)

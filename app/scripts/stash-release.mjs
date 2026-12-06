// After electron-builder: move the installer to releases/<version>/ with its SHA-256.
// Never overwrites an older version's folder: stops if releases/<version>/ already exists.
import { copyFileSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const { version, productName } = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'))
const installer = `${productName}-Setup-${version}.exe`
const dest = join(root, 'releases', version)
if (existsSync(dest)) {
  console.error(`releases/${version}/ already exists. Bump the version in package.json; an old release folder is never overwritten.`)
  process.exit(1)
}
mkdirSync(dest, { recursive: true })
const from = join(root, 'dist', installer)
try {
  renameSync(from, join(dest, installer))
} catch (e) {
  if (e.code !== 'EXDEV') throw e
  copyFileSync(from, join(dest, installer))
  rmSync(from)
}
rmSync(join(root, 'dist', `${installer}.blockmap`), { force: true })
const sha = createHash('sha256').update(readFileSync(join(dest, installer))).digest('hex')
writeFileSync(join(dest, 'SHA256.txt'), `${sha} *${installer}\n`)
console.log(`Released ${version}: releases/${version}/${installer}\nSHA-256 ${sha}`)

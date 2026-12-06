// Generates the app's icon (white Shorts on the oni red): build/icon.png (256) and build/icon.ico (16/32/48/256).
// Pure Node, no downloads. Run: npm run icons
import { deflateSync, crc32 } from 'node:zlib'
import { mkdirSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const outDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'build')
mkdirSync(outDir, { recursive: true })

const ACCENT = [229, 50, 45] // oni red
const WHITE = [255, 255, 255]

// The mark (Richard's pick, 2026-12-05): three Shorts moving down the line, the front one with a play cutout.
// Drawn on a 256 grid, back to front: [shape, colour, opacity]. Each frame gets a red edge so it parts from the one behind.
const box = (x, y, w, h, r) => (px, py) => {
  const cx = Math.min(Math.max(px, x + r), x + w - r)
  const cy = Math.min(Math.max(py, y + r), y + h - r)
  return (px - cx) ** 2 + (py - cy) ** 2 <= r * r
}
const seg = (px, py, ax, ay, bx, by) => {
  const t = Math.min(1, Math.max(0, ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)))
  return Math.hypot(px - ax - t * (bx - ax), py - ay - t * (by - ay))
}
/** A triangle with its corners rounded by `grow`. */
const tri = (pts, grow) => (px, py) => {
  const side = (i) => (pts[(i + 1) % 3][0] - pts[i][0]) * (py - pts[i][1]) - (pts[(i + 1) % 3][1] - pts[i][1]) * (px - pts[i][0])
  const s = [side(0), side(1), side(2)]
  if (s.every((v) => v >= 0) || s.every((v) => v <= 0)) return true
  return Math.min(...[0, 1, 2].map((i) => seg(px, py, ...pts[i], ...pts[(i + 1) % 3]))) <= grow
}
const LAYERS = [
  [box(0, 0, 256, 256, 56), ACCENT, 1],
  [box(50, 52, 74, 128, 14), WHITE, 0.38],
  [box(81, 63, 80, 134, 17), ACCENT, 1],
  [box(87, 69, 68, 122, 11), WHITE, 0.66],
  [box(115, 77, 86, 140, 18), ACCENT, 1],
  [box(121, 83, 74, 128, 12), WHITE, 1],
  [tri([[144, 122], [180, 147], [144, 172]], 3), ACCENT, 1]
]

/** RGBA pixels, 4x4 supersampled. */
function render(size) {
  const px = Buffer.alloc(size * size * 4)
  const SS = 4
  const k = 256 / size
  for (let y = 0; y < size; y++)
    for (let x = 0; x < size; x++) {
      const sum = [0, 0, 0, 0]
      for (let sy = 0; sy < SS; sy++)
        for (let sx = 0; sx < SS; sx++) {
          const u = (x + (sx + 0.5) / SS) * k
          const v = (y + (sy + 0.5) / SS) * k
          if (!LAYERS[0][0](u, v)) continue // outside the rounded square: clear
          const c = [0, 0, 0]
          for (const [inside, colour, alpha] of LAYERS) if (inside(u, v)) for (let i = 0; i < 3; i++) c[i] = c[i] * (1 - alpha) + colour[i] * alpha
          for (let i = 0; i < 3; i++) sum[i] += c[i]
          sum[3] += 1
        }
      const i = (y * size + x) * 4
      for (let j = 0; j < 3; j++) px[i + j] = sum[3] ? Math.round(sum[j] / sum[3]) : 0
      px[i + 3] = Math.round((sum[3] / (SS * SS)) * 255)
    }
  return px
}

function png(size) {
  const raw = Buffer.alloc((size * 4 + 1) * size)
  const px = render(size)
  for (let y = 0; y < size; y++) {
    raw[y * (size * 4 + 1)] = 0
    px.copy(raw, y * (size * 4 + 1) + 1, y * size * 4, (y + 1) * size * 4)
  }
  const chunk = (type, data) => {
    const len = Buffer.alloc(4)
    len.writeUInt32BE(data.length)
    const td = Buffer.concat([Buffer.from(type), data])
    const crc = Buffer.alloc(4)
    crc.writeUInt32BE(crc32(td) >>> 0)
    return Buffer.concat([len, td, crc])
  }
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(size, 0)
  ihdr.writeUInt32BE(size, 4)
  ihdr[8] = 8 // bit depth
  ihdr[9] = 6 // RGBA
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', ihdr), chunk('IDAT', deflateSync(raw)), chunk('IEND', Buffer.alloc(0))])
}

function ico(sizes) {
  const images = sizes.map((s) => png(s))
  const head = Buffer.alloc(6)
  head.writeUInt16LE(1, 2) // type: icon
  head.writeUInt16LE(sizes.length, 4)
  let offset = 6 + 16 * sizes.length
  const dir = sizes.map((s, i) => {
    const e = Buffer.alloc(16)
    e[0] = s >= 256 ? 0 : s
    e[1] = s >= 256 ? 0 : s
    e.writeUInt16LE(1, 4) // planes
    e.writeUInt16LE(32, 6) // bpp
    e.writeUInt32LE(images[i].length, 8)
    e.writeUInt32LE(offset, 12)
    offset += images[i].length
    return e
  })
  return Buffer.concat([head, ...dir, ...images])
}

writeFileSync(join(outDir, 'icon.png'), png(256))
writeFileSync(join(outDir, 'icon.ico'), ico([16, 32, 48, 256]))
console.log('wrote build/icon.png and build/icon.ico')

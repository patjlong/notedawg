/*
 * Generates the NoteDawg PWA icons as real PNG files with zero image deps.
 * Dark rounded square (#0f1419) with a paw print in accent purple (#7c5cff).
 * Run: node scripts/make-icons.mjs
 */
import { deflateSync } from "node:zlib";
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const outDir = join(dirname(fileURLToPath(import.meta.url)), "..", "public", "icons");
mkdirSync(outDir, { recursive: true });

/* ---- minimal PNG encoder (8-bit RGBA, no interlace) ---- */
const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const out = Buffer.alloc(12 + data.length);
  out.writeUInt32BE(data.length, 0);
  out.write(type, 4, "ascii");
  data.copy(out, 8);
  out.writeUInt32BE(crc32(out.subarray(4, 8 + data.length)), 8 + data.length);
  return out;
}

function encodePng(size, rgba) {
  const sig = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // color type RGBA
  const stride = size * 4 + 1;
  const raw = Buffer.alloc(size * stride);
  for (let y = 0; y < size; y++) {
    raw[y * stride] = 0; // filter: none
    rgba.copy(raw, y * stride + 1, y * size * 4, (y + 1) * size * 4);
  }
  return Buffer.concat([
    sig,
    chunk("IHDR", ihdr),
    chunk("IDAT", deflateSync(raw, { level: 9 })),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

/* ---- drawing ---- */
const BG = [0x0f, 0x14, 0x19];
const FG = [0x7c, 0x5c, 0xff];
const CORNER = 0.22; // rounded-corner radius as a fraction of the icon size

// Paw print in relative [0..1] coordinates.
const PAD = { cx: 0.5, cy: 0.615, rx: 0.15, ry: 0.118 };
const TOES = [
  { cx: 0.318, cy: 0.435, r: 0.068 },
  { cx: 0.435, cy: 0.372, r: 0.068 },
  { cx: 0.565, cy: 0.372, r: 0.068 },
  { cx: 0.682, cy: 0.435, r: 0.068 },
];

function inRoundedSquare(u, v) {
  const r = CORNER;
  const dx = Math.max(Math.abs(u - 0.5) - (0.5 - r), 0);
  const dy = Math.max(Math.abs(v - 0.5) - (0.5 - r), 0);
  return dx * dx + dy * dy <= r * r;
}

function inPaw(u, v) {
  const ex = (u - PAD.cx) / PAD.rx;
  const ey = (v - PAD.cy) / PAD.ry;
  if (ex * ex + ey * ey <= 1) return true;
  for (const t of TOES) {
    const tx = u - t.cx;
    const ty = v - t.cy;
    if (tx * tx + ty * ty <= t.r * t.r) return true;
  }
  return false;
}

function drawIcon(size, fullBleed) {
  const rgba = Buffer.alloc(size * size * 4);
  const SUB = 3; // 3x3 supersampling for smooth edges
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      let shapeHits = 0;
      let pawHits = 0;
      for (let sy = 0; sy < SUB; sy++) {
        for (let sx = 0; sx < SUB; sx++) {
          const u = (x + (sx + 0.5) / SUB) / size;
          const v = (y + (sy + 0.5) / SUB) / size;
          const inShape = fullBleed || inRoundedSquare(u, v);
          if (inShape) {
            shapeHits++;
            if (inPaw(u, v)) pawHits++;
          }
        }
      }
      const total = SUB * SUB;
      const alpha = shapeHits / total;
      const paw = shapeHits > 0 ? pawHits / shapeHits : 0;
      const i = (y * size + x) * 4;
      rgba[i] = Math.round(BG[0] * (1 - paw) + FG[0] * paw);
      rgba[i + 1] = Math.round(BG[1] * (1 - paw) + FG[1] * paw);
      rgba[i + 2] = Math.round(BG[2] * (1 - paw) + FG[2] * paw);
      rgba[i + 3] = Math.round(alpha * 255);
    }
  }
  return encodePng(size, rgba);
}

writeFileSync(join(outDir, "icon-192.png"), drawIcon(192, false));
writeFileSync(join(outDir, "icon-512.png"), drawIcon(512, false));
// iOS composites its own corner mask, so the touch icon is full bleed.
writeFileSync(join(outDir, "apple-touch-icon.png"), drawIcon(180, true));
console.log("icons written to", outDir);

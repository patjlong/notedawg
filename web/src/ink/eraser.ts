// NoteDawg stroke-level eraser hit testing. Pure TypeScript, no DOM use.
// A hit means the eraser point comes within `radius` (plus half the stroke's
// own width) of the stroke's polyline. Coordinates are page coordinates
// (PDF points), matching Stroke.pts.

import type { Stroke } from "../types";

/**
 * Returns the ids of every stroke whose polyline passes within `radius`
 * of the point (x, y). Per stroke: a quick bbox reject computed for this
 * call, then exact point-to-segment distance against the polyline.
 */
export function hitStrokes(
  strokes: Stroke[],
  x: number,
  y: number,
  radius: number
): string[] {
  const ids: string[] = [];

  for (const s of strokes) {
    const pts = s.pts;
    if (pts.length === 0) continue;

    // Allow for the stroke's own rendered half-width so fat strokes are
    // erasable by touching their visible edge, not just their centerline.
    const reach = radius + s.size / 2;

    // Quick bbox reject, precomputed per call.
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const p of pts) {
      const px = p[0];
      const py = p[1];
      if (px < minX) minX = px;
      if (px > maxX) maxX = px;
      if (py < minY) minY = py;
      if (py > maxY) maxY = py;
    }
    if (
      x < minX - reach ||
      x > maxX + reach ||
      y < minY - reach ||
      y > maxY + reach
    ) {
      continue;
    }

    const reach2 = reach * reach;
    let hit = false;

    if (pts.length === 1) {
      const p = pts[0]!;
      const dx = x - p[0];
      const dy = y - p[1];
      hit = dx * dx + dy * dy <= reach2;
    } else {
      for (let i = 0; i < pts.length - 1; i++) {
        const a = pts[i]!;
        const b = pts[i + 1]!;
        if (segmentDistSq(x, y, a[0], a[1], b[0], b[1]) <= reach2) {
          hit = true;
          break;
        }
      }
    }

    if (hit) ids.push(s.id);
  }

  return ids;
}

/** Squared distance from point (px, py) to segment (ax, ay)-(bx, by). */
function segmentDistSq(
  px: number,
  py: number,
  ax: number,
  ay: number,
  bx: number,
  by: number
): number {
  const dx = bx - ax;
  const dy = by - ay;
  const len2 = dx * dx + dy * dy;
  let t = len2 > 0 ? ((px - ax) * dx + (py - ay) * dy) / len2 : 0;
  if (t < 0) t = 0;
  else if (t > 1) t = 1;
  const cx = ax + t * dx;
  const cy = ay + t * dy;
  const ex = px - cx;
  const ey = py - cy;
  return ex * ex + ey * ey;
}

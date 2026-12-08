import { useEffect, useRef } from 'react';
import { usePreferencesStore } from '@/store/usePreferencesStore';

interface SmokeRibbonSpec {
  /** Normalized anchor points & wave parameters across viewport [0..1] */
  startX: number;
  startY: number;
  endX: number;
  endY: number;
  archX: number;
  archY: number;
  amp1: number;
  amp2: number;
  freq1: number;
  freq2: number;
  speed1: number;
  speed2: number;
  phase: number;
  maxWidthRatio: number;
  stops: readonly [number, string][];
}

/**
 * Seven full-viewport undulating silk-smoke streams spanning -16%..116% width & -6%..98% height.
 * Palette: #6EAFFE (Sky) · #9496FD (Iris) · #68E9C3 (Mint) · #F5FAA0 (Beam) · #FF6F78 (Coral)
 */
const LIGHT_RIBBONS: readonly SmokeRibbonSpec[] = [
  // 1. Sweeping Sky -> Iris stream from upper-left through center stage
  {
    startX: 0.1,
    startY: 0.12,
    endX: 0.9,
    endY: 0.62,
    archX: -0.05,
    archY: 0.11,
    amp1: 0.082,
    amp2: 0.042,
    freq1: 3.8,
    freq2: 7.2,
    speed1: 0.74,
    speed2: -1.06,
    phase: 0.2,
    maxWidthRatio: 0.135,
    stops: [
      [0, 'rgba(110, 175, 254, 0)'],
      [0.22, 'rgba(110, 175, 254, 0.56)'],
      [0.52, 'rgba(148, 150, 253, 0.53)'],
      [0.8, 'rgba(104, 233, 195, 0.45)'],
      [1, 'rgba(104, 233, 195, 0)'],
    ],
  },
  // 2. Sweeping Coral -> Iris -> Sky plume from upper-right across the hero to lower-left
  {
    startX: 0.9,
    startY: 0.14,
    endX: 0.12,
    endY: 0.66,
    archX: 0.04,
    archY: -0.09,
    amp1: 0.078,
    amp2: 0.04,
    freq1: 4.0,
    freq2: 6.9,
    speed1: 0.68,
    speed2: 0.98,
    phase: 1.9,
    maxWidthRatio: 0.13,
    stops: [
      [0, 'rgba(255, 111, 120, 0)'],
      [0.24, 'rgba(255, 111, 120, 0.48)'],
      [0.52, 'rgba(148, 150, 253, 0.51)'],
      [0.78, 'rgba(110, 175, 254, 0.47)'],
      [1, 'rgba(110, 175, 254, 0)'],
    ],
  },
  // 3. Billowing Mint -> Champagne -> Coral mist cradling the composer & recent canvases
  {
    startX: 0.12,
    startY: 0.56,
    endX: 0.88,
    endY: 0.44,
    archX: 0.02,
    archY: 0.14,
    amp1: 0.074,
    amp2: 0.038,
    freq1: 3.6,
    freq2: 6.6,
    speed1: -0.64,
    speed2: 0.9,
    phase: 3.4,
    maxWidthRatio: 0.14,
    stops: [
      [0, 'rgba(104, 233, 195, 0)'],
      [0.24, 'rgba(104, 233, 195, 0.49)'],
      [0.52, 'rgba(245, 250, 160, 0.58)'],
      [0.78, 'rgba(255, 111, 120, 0.44)'],
      [1, 'rgba(255, 111, 120, 0)'],
    ],
  },
  // 4. Left-arc curling Iris -> Sky smoke tendril framing the dialog box
  {
    startX: 0.2,
    startY: 0.8,
    endX: 0.46,
    endY: 0.08,
    archX: -0.12,
    archY: -0.03,
    amp1: 0.068,
    amp2: 0.034,
    freq1: 4.3,
    freq2: 8.0,
    speed1: 0.8,
    speed2: -1.14,
    phase: 4.7,
    maxWidthRatio: 0.115,
    stops: [
      [0, 'rgba(148, 150, 253, 0)'],
      [0.28, 'rgba(148, 150, 253, 0.49)'],
      [0.66, 'rgba(110, 175, 254, 0.54)'],
      [1, 'rgba(110, 175, 254, 0)'],
    ],
  },
  // 5. Right-arc curling Mint -> Champagne -> Coral smoke tendril framing the dialog box
  {
    startX: 0.8,
    startY: 0.78,
    endX: 0.54,
    endY: 0.08,
    archX: 0.12,
    archY: 0.03,
    amp1: 0.07,
    amp2: 0.035,
    freq1: 4.2,
    freq2: 7.7,
    speed1: -0.76,
    speed2: 1.1,
    phase: 2.6,
    maxWidthRatio: 0.115,
    stops: [
      [0, 'rgba(104, 233, 195, 0)'],
      [0.26, 'rgba(104, 233, 195, 0.46)'],
      [0.56, 'rgba(245, 250, 160, 0.53)'],
      [0.8, 'rgba(255, 111, 120, 0.48)'],
      [1, 'rgba(255, 111, 120, 0)'],
    ],
  },
  // 6. Upper aurora veil arching gently behind the headline
  {
    startX: 0.15,
    startY: 0.28,
    endX: 0.85,
    endY: 0.26,
    archX: 0,
    archY: -0.1,
    amp1: 0.062,
    amp2: 0.032,
    freq1: 4.6,
    freq2: 8.4,
    speed1: 0.7,
    speed2: -0.96,
    phase: 5.5,
    maxWidthRatio: 0.12,
    stops: [
      [0, 'rgba(110, 175, 254, 0)'],
      [0.26, 'rgba(110, 175, 254, 0.46)'],
      [0.5, 'rgba(148, 150, 253, 0.47)'],
      [0.76, 'rgba(255, 111, 120, 0.44)'],
      [1, 'rgba(255, 111, 120, 0)'],
    ],
  },
];

const DARK_RIBBONS: readonly SmokeRibbonSpec[] = LIGHT_RIBBONS.map((r) => ({
  ...r,
  stops: r.stops.map(([offset, color]) => [
    offset,
    color.replace(/,\s*([0-9.]+)\)$/, (_, a) => `, ${(Number(a) * 0.62).toFixed(3)})`),
  ]),
}));

function drawSmokeRibbon(
  ctx: CanvasRenderingContext2D,
  w: number,
  h: number,
  spec: SmokeRibbonSpec,
  t: number,
  widthScale: number,
  alphaScale: number,
  phaseShift: number,
) {
  const steps = 30;
  const upperX: number[] = [];
  const upperY: number[] = [];
  const lowerX: number[] = [];
  const lowerY: number[] = [];
  const spineX: number[] = [];
  const spineY: number[] = [];

  const diag = Math.hypot(w, h);
  const baseMaxW = diag * spec.maxWidthRatio * widthScale;

  const sx = spec.startX * w;
  const sy = spec.startY * h;
  const ex = spec.endX * w;
  const ey = spec.endY * h;
  const cx = (sx + ex) * 0.5 + spec.archX * w + Math.sin(t * 0.32 + spec.phase) * w * 0.06;
  const cy = (sy + ey) * 0.5 + spec.archY * h + Math.cos(t * 0.28 + spec.phase) * h * 0.06;

  for (let i = 0; i <= steps; i += 1) {
    const u = i / steps;
    const inv = 1 - u;
    // Quadratic Bezier base curve
    const bx = inv * inv * sx + 2 * inv * u * cx + u * u * ex;
    const by = inv * inv * sy + 2 * inv * u * cy + u * u * ey;

    // Tangent vector
    const tx = 2 * inv * (cx - sx) + 2 * u * (ex - cx);
    const ty = 2 * inv * (cy - sy) + 2 * u * (ey - cy);
    const tLen = Math.hypot(tx, ty) || 1;
    const nx = -ty / tLen;
    const ny = tx / tLen;

    // Travelling curl-wave harmonics
    const w1 = Math.sin(u * spec.freq1 - t * spec.speed1 + spec.phase + phaseShift);
    const w2 = Math.cos(u * spec.freq2 + t * spec.speed2 + spec.phase * 1.4 - phaseShift);
    const swirl = (w1 * spec.amp1 + w2 * spec.amp2) * Math.min(w, h);
    const driftAlong = Math.sin(u * 5.1 - t * 0.55 + spec.phase + phaseShift) * w * 0.025;

    const px = bx + nx * swirl + (tx / tLen) * driftAlong;
    const py = by + ny * swirl + (ty / tLen) * driftAlong;
    spineX.push(px);
    spineY.push(py);
  }

  for (let i = 0; i <= steps; i += 1) {
    const u = i / steps;
    const prev = Math.max(0, i - 1);
    const next = Math.min(steps, i + 1);
    const tx = spineX[next] - spineX[prev];
    const ty = spineY[next] - spineY[prev];
    const tLen = Math.hypot(tx, ty) || 1;
    const nx = -ty / tLen;
    const ny = tx / tLen;

    // Billowing smoke thickness profile: tapered ends + breathing eddies along the plume
    const taper = Math.pow(Math.sin(u * Math.PI), 0.72);
    const billow =
      0.58 +
      0.42 * Math.sin(u * 5.4 - t * 0.85 + spec.phase * 1.3 + phaseShift * 1.6);
    const halfW = baseMaxW * taper * billow * 0.5;

    upperX.push(spineX[i] + nx * halfW);
    upperY.push(spineY[i] + ny * halfW);
    lowerX.push(spineX[i] - nx * halfW);
    lowerY.push(spineY[i] - ny * halfW);
  }

  ctx.save();
  ctx.globalAlpha = alphaScale;

  const grad = ctx.createLinearGradient(spineX[0], spineY[0], spineX[steps], spineY[steps]);
  for (const [offset, col] of spec.stops) {
    grad.addColorStop(offset, col);
  }
  ctx.fillStyle = grad;

  ctx.beginPath();
  ctx.moveTo(upperX[0], upperY[0]);
  for (let i = 1; i <= steps; i += 1) {
    const mx = (upperX[i - 1] + upperX[i]) * 0.5;
    const my = (upperY[i - 1] + upperY[i]) * 0.5;
    ctx.quadraticCurveTo(upperX[i - 1], upperY[i - 1], mx, my);
  }
  ctx.lineTo(upperX[steps], upperY[steps]);
  ctx.lineTo(lowerX[steps], lowerY[steps]);
  for (let i = steps; i >= 1; i -= 1) {
    const mx = (lowerX[i] + lowerX[i - 1]) * 0.5;
    const my = (lowerY[i] + lowerY[i - 1]) * 0.5;
    ctx.quadraticCurveTo(lowerX[i], lowerY[i], mx, my);
  }
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}

function drawDriftingCloud(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  rx: number,
  ry: number,
  angle: number,
  innerColor: string,
  outerColor: string,
) {
  ctx.save();
  ctx.translate(cx, cy);
  ctx.rotate(angle);
  ctx.scale(1, ry / Math.max(1, rx));
  const g = ctx.createRadialGradient(0, 0, 0, 0, 0, rx);
  g.addColorStop(0, innerColor);
  g.addColorStop(0.55, outerColor);
  g.addColorStop(1, 'rgba(0, 0, 0, 0)');
  ctx.fillStyle = g;
  ctx.beginPath();
  ctx.arc(0, 0, rx, 0, Math.PI * 2);
  ctx.fill();
  ctx.restore();
}

/**
 * Full-viewport GPU-friendly swirling aurora smoke background.
 * Renders multi-layered billowing Bezier smoke ribbons + wide drifting clouds on a compact
 * offscreen-scaled canvas softened by CSS blur so wispy curls and silk folds remain visible.
 */
export function HomeAuroraCanvas() {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d', { alpha: true });
    if (!ctx) return;

    const isDark = resolvedTheme === 'dark';
    const ribbons = isDark ? DARK_RIBBONS : LIGHT_RIBBONS;
    const reducedMotion =
      typeof window !== 'undefined' &&
      window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

    let width = 640;
    let height = 400;

    const syncSize = () => {
      const vw = window.innerWidth || 1440;
      const vh = window.innerHeight || 900;
      width = Math.max(480, Math.min(780, Math.round(vw * 0.42)));
      height = Math.max(300, Math.min(500, Math.round(vh * 0.42)));
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
    };
    syncSize();

    let rafId = 0;
    const startMs = performance.now();

    const renderFrame = (nowMs: number) => {
      const t = reducedMotion ? 2.4 : (nowMs - startMs) * 0.001;
      ctx.clearRect(0, 0, width, height);
      ctx.globalCompositeOperation = isDark ? 'screen' : 'source-over';

      // 1. Balanced central-stage mist clouds (focused around center ~68% and fading before edges)
      drawDriftingCloud(
        ctx,
        width * (0.33 + 0.08 * Math.sin(t * 0.34)),
        height * (0.28 + 0.08 * Math.cos(t * 0.29)),
        width * 0.33,
        height * 0.26,
        t * 0.16,
        isDark ? 'rgba(110, 175, 254, 0.26)' : 'rgba(110, 175, 254, 0.38)',
        isDark ? 'rgba(110, 175, 254, 0.06)' : 'rgba(110, 175, 254, 0.11)',
      );
      drawDriftingCloud(
        ctx,
        width * (0.67 - 0.08 * Math.cos(t * 0.31)),
        height * (0.3 + 0.08 * Math.sin(t * 0.27)),
        width * 0.32,
        height * 0.25,
        -t * 0.14,
        isDark ? 'rgba(255, 111, 120, 0.22)' : 'rgba(255, 111, 120, 0.33)',
        isDark ? 'rgba(148, 150, 253, 0.06)' : 'rgba(148, 150, 253, 0.11)',
      );
      drawDriftingCloud(
        ctx,
        width * (0.38 + 0.09 * Math.cos(t * 0.26)),
        height * (0.56 - 0.07 * Math.sin(t * 0.33)),
        width * 0.34,
        height * 0.26,
        0.4 + t * 0.12,
        isDark ? 'rgba(148, 150, 253, 0.24)' : 'rgba(148, 150, 253, 0.36)',
        isDark ? 'rgba(104, 233, 195, 0.05)' : 'rgba(104, 233, 195, 0.1)',
      );
      drawDriftingCloud(
        ctx,
        width * (0.63 - 0.08 * Math.sin(t * 0.28)),
        height * (0.55 + 0.08 * Math.cos(t * 0.35)),
        width * 0.33,
        height * 0.25,
        -0.5 - t * 0.15,
        isDark ? 'rgba(104, 233, 195, 0.22)' : 'rgba(104, 233, 195, 0.35)',
        isDark ? 'rgba(245, 250, 160, 0.05)' : 'rgba(245, 250, 160, 0.13)',
      );

      // 2. Swirling multi-pass silk-smoke ribbons (outer diffuse mist + mid body + inner curling wisp)
      for (let i = 0; i < ribbons.length; i += 1) {
        const spec = ribbons[i];
        drawSmokeRibbon(ctx, width, height, spec, t, 1.46, 0.48, 0);
        drawSmokeRibbon(ctx, width, height, spec, t, 0.83, 0.74, 0.42);
        drawSmokeRibbon(ctx, width, height, spec, t, 0.35, 0.9, 0.95);
      }

      if (!reducedMotion && !document.hidden) {
        rafId = window.requestAnimationFrame(renderFrame);
      }
    };

    rafId = window.requestAnimationFrame(renderFrame);

    const handleVisibility = () => {
      window.cancelAnimationFrame(rafId);
      if (!document.hidden && !reducedMotion) {
        rafId = window.requestAnimationFrame(renderFrame);
      }
    };

    window.addEventListener('resize', syncSize, { passive: true });
    document.addEventListener('visibilitychange', handleVisibility);

    return () => {
      window.cancelAnimationFrame(rafId);
      window.removeEventListener('resize', syncSize);
      document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [resolvedTheme]);

  return (
    <div className="lm-home-aurora" aria-hidden="true">
      <canvas ref={canvasRef} className="lm-home-aurora-canvas" />
      <div className="lm-home-aurora-veil" />
    </div>
  );
}

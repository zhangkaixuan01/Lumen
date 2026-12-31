import { REDUCED_MOTION } from '@/lib/motion';
import { useEffect, useRef } from 'react';
import { usePreferencesStore } from '@/store/usePreferencesStore';

type Rgb = readonly [number, number, number];

interface OrganicClusterSpec {
  /** Asymmetric rounded cloud home offset (in baseRadius units) */
  homeX: number;
  homeY: number;
  roamX: number;
  roamY: number;
  roamFreqX: number;
  roamFreqY: number;
  /** Cohesive rolling orbital drift */
  orbitSpeed: number;
  orbitRx: number;
  orbitRy: number;
  /** Plush, pillowy-round proportions (max aspect ratio ~1.18:1 -> zero pointy ends) */
  sizeX: number;
  sizeY: number;
  spinSpeed: number;
  pulseAmp: number;
  pulseSpeed: number;
  alphaWaveSpeed: number;
  phase: number;
  /** Position along the unified continuous hue ring [0..1) so neighboring lobes stay harmonically adjacent */
  hueOffset: number;
  lightAlpha: number;
  darkAlpha: number;
}

/**
 * Single continuous, closed chromatic ring inspired by the reference mist orb.
 * Every adjacent stop is a smooth perceptual neighbor — cool aqua/blue ALWAYS bridges
 * through soft periwinkle -> lavender -> blush rose into warm apricot/coral (and back
 * through airy mist violet), eliminating muddy RGB gray zones.
 */
const UNIFIED_SPECTRUM: readonly Rgb[] = [
  [114, 224, 248], // 0.00 Ice Aqua
  [116, 194, 250], // 0.12 Sky Azure
  [124, 158, 246], // 0.24 Periwinkle Cobalt
  [164, 146, 244], // 0.36 Soft Iris Lavender
  [212, 154, 218], // 0.48 Dreamy Orchid Lilac
  [242, 168, 186], // 0.60 Soft Petal Rose
  [248, 188, 138], // 0.72 Warm Apricot Glow
  [244, 138, 118], // 0.84 Muted Coral Peach
  [208, 174, 222], // 0.92 Silky Mist Violet
  [114, 224, 248], // 1.00 Ice Aqua
];

const ORGANIC_CLUSTERS: readonly OrganicClusterSpec[] = [
  {
    homeX: -0.56,
    homeY: -0.26,
    roamX: 0.22,
    roamY: 0.18,
    roamFreqX: 0.31,
    roamFreqY: 0.24,
    orbitSpeed: 0.34,
    orbitRx: 0.2,
    orbitRy: 0.16,
    sizeX: 1.06,
    sizeY: 0.96,
    spinSpeed: 0.14,
    pulseAmp: 0.14,
    pulseSpeed: 0.52,
    alphaWaveSpeed: 0.38,
    phase: 0.15,
    hueOffset: 0.0,
    lightAlpha: 0.5,
    darkAlpha: 0.36,
  },
  {
    homeX: -0.06,
    homeY: -0.44,
    roamX: 0.24,
    roamY: 0.16,
    roamFreqX: 0.28,
    roamFreqY: 0.34,
    orbitSpeed: 0.31,
    orbitRx: 0.22,
    orbitRy: 0.16,
    sizeX: 0.96,
    sizeY: 0.88,
    spinSpeed: -0.15,
    pulseAmp: 0.15,
    pulseSpeed: 0.48,
    alphaWaveSpeed: 0.41,
    phase: 1.25,
    hueOffset: 0.16,
    lightAlpha: 0.46,
    darkAlpha: 0.34,
  },
  {
    homeX: 0.5,
    homeY: -0.24,
    roamX: 0.22,
    roamY: 0.2,
    roamFreqX: 0.33,
    roamFreqY: 0.26,
    orbitSpeed: 0.36,
    orbitRx: 0.2,
    orbitRy: 0.18,
    sizeX: 0.94,
    sizeY: 0.86,
    spinSpeed: 0.16,
    pulseAmp: 0.16,
    pulseSpeed: 0.55,
    alphaWaveSpeed: 0.44,
    phase: 2.45,
    hueOffset: 0.33,
    lightAlpha: 0.46,
    darkAlpha: 0.34,
  },
  {
    homeX: 0.46,
    homeY: 0.26,
    roamX: 0.24,
    roamY: 0.18,
    roamFreqX: 0.27,
    roamFreqY: 0.35,
    orbitSpeed: 0.33,
    orbitRx: 0.2,
    orbitRy: 0.18,
    sizeX: 0.96,
    sizeY: 0.88,
    spinSpeed: -0.14,
    pulseAmp: 0.16,
    pulseSpeed: 0.5,
    alphaWaveSpeed: 0.39,
    phase: 3.6,
    hueOffset: 0.52,
    lightAlpha: 0.48,
    darkAlpha: 0.35,
  },
  {
    homeX: 0.08,
    homeY: 0.44,
    roamX: 0.26,
    roamY: 0.18,
    roamFreqX: 0.35,
    roamFreqY: 0.28,
    orbitSpeed: 0.35,
    orbitRx: 0.22,
    orbitRy: 0.16,
    sizeX: 0.94,
    sizeY: 0.86,
    spinSpeed: 0.15,
    pulseAmp: 0.15,
    pulseSpeed: 0.56,
    alphaWaveSpeed: 0.43,
    phase: 4.75,
    hueOffset: 0.72,
    lightAlpha: 0.48,
    darkAlpha: 0.35,
  },
  {
    homeX: -0.42,
    homeY: 0.24,
    roamX: 0.24,
    roamY: 0.2,
    roamFreqX: 0.3,
    roamFreqY: 0.32,
    orbitSpeed: 0.32,
    orbitRx: 0.2,
    orbitRy: 0.18,
    sizeX: 0.9,
    sizeY: 0.84,
    spinSpeed: -0.13,
    pulseAmp: 0.14,
    pulseSpeed: 0.49,
    alphaWaveSpeed: 0.37,
    phase: 5.65,
    hueOffset: 0.88,
    lightAlpha: 0.44,
    darkAlpha: 0.33,
  },
];

interface DiffusionWaveSpec {
  offset: number;
  periodSec: number;
  angleBias: number;
  hueShift: number;
}

const DIFFUSION_WAVES: readonly DiffusionWaveSpec[] = [
  { offset: 0.0, periodSec: 8.4, angleBias: -2.0, hueShift: 0.05 },
  { offset: 0.34, periodSec: 8.4, angleBias: 0.2, hueShift: 0.38 },
  { offset: 0.67, periodSec: 8.4, angleBias: 2.2, hueShift: 0.72 },
];

function rgba(rgb: Rgb, alpha: number): string {
  return `rgba(${Math.round(rgb[0])}, ${Math.round(rgb[1])}, ${Math.round(rgb[2])}, ${Math.max(0, Math.min(1, alpha)).toFixed(3)})`;
}

function sampleSpectrum(phase01: number): Rgb {
  const n = UNIFIED_SPECTRUM.length - 1;
  const scaled = (((phase01 % 1) + 1) % 1) * n;
  const idx = Math.floor(scaled);
  const f = scaled - idx;
  const s = f * f * f * (f * (f * 6 - 15) + 10);
  const a = UNIFIED_SPECTRUM[idx];
  const b = UNIFIED_SPECTRUM[Math.min(n, idx + 1)];
  return [
    a[0] + (b[0] - a[0]) * s,
    a[1] + (b[1] - a[1]) * s,
    a[2] + (b[2] - a[2]) * s,
  ];
}

/**
 * Draw a velvety Gaussian-bell radial cloud (7 C2-smooth stops) so overlapping color
 * lobes blend seamlessly like wet-on-wet watercolor with zero discernible circle rings.
 */
function drawSoftCloud(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  rx: number,
  ry: number,
  angle: number,
  rgb: Rgb,
  peakAlpha: number,
) {
  if (peakAlpha <= 0.004 || rx <= 1 || ry <= 1) return;
  ctx.save();
  ctx.translate(cx, cy);
  ctx.rotate(angle);
  ctx.scale(1, ry / Math.max(1, rx));
  const g = ctx.createRadialGradient(0, 0, 0, 0, 0, rx);
  g.addColorStop(0.0, rgba(rgb, peakAlpha));
  g.addColorStop(0.18, rgba(rgb, peakAlpha * 0.91));
  g.addColorStop(0.36, rgba(rgb, peakAlpha * 0.7));
  g.addColorStop(0.54, rgba(rgb, peakAlpha * 0.44));
  g.addColorStop(0.72, rgba(rgb, peakAlpha * 0.21));
  g.addColorStop(0.88, rgba(rgb, peakAlpha * 0.06));
  g.addColorStop(1.0, rgba(rgb, 0));
  ctx.fillStyle = g;
  ctx.beginPath();
  ctx.arc(0, 0, rx, 0, Math.PI * 2);
  ctx.fill();
  ctx.restore();
}

function drawEdgeDiffusionWave(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  baseRadius: number,
  t: number,
  globalHue: number,
  wave: DiffusionWaveSpec,
  isDark: boolean,
) {
  const p = ((t / wave.periodSec) + wave.offset) % 1;
  const env = Math.sin(p * Math.PI);
  const strength = env * env * (isDark ? 0.14 : 0.2);
  if (strength < 0.004) return;

  const angle = t * 0.34 + wave.angleBias;
  const expand = 0.8 + p * 0.48;
  const rx = baseRadius * expand * 1.04;
  const ry = baseRadius * expand * 0.94;
  const ox = Math.cos(angle) * baseRadius * (0.14 + p * 0.18);
  const oy = Math.sin(angle) * baseRadius * (0.12 + p * 0.15);

  const rgbA = sampleSpectrum(globalHue + wave.hueShift);
  const rgbB = sampleSpectrum(globalHue + wave.hueShift + 0.18);

  drawSoftCloud(ctx, cx + ox, cy + oy, rx, ry, angle * 0.45, rgbA, strength);
  drawSoftCloud(ctx, cx - ox * 0.78, cy - oy * 0.74, rx * 0.94, ry * 1.02, -angle * 0.4, rgbB, strength * 0.82);
}

/**
 * Serene, compact, rounded asymmetric watercolor cloud with seamless wet-on-wet
 * chromatic transitions and outward misty diffusion halos.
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
    const motion = window.matchMedia?.(REDUCED_MOTION);

    let width = 620;
    let height = 420;

    const syncSize = () => {
      const vw = window.innerWidth || 1440;
      const vh = window.innerHeight || 900;
      width = Math.max(460, Math.min(760, Math.round(vw * 0.44)));
      height = Math.max(320, Math.min(520, Math.round(vh * 0.46)));
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
    };
    syncSize();

    let rafId = 0;
    const startMs = performance.now();

    const MOTION_SPEED = 1.65;

    const renderFrame = (nowMs: number) => {
      const t = motion?.matches ? 1.4 : (nowMs - startMs) * 0.001 * MOTION_SPEED;
      ctx.clearRect(0, 0, width, height);

      const centerX = width * (0.5 + 0.03 * Math.sin(t * 0.3) + 0.016 * Math.cos(t * 0.2));
      const centerY = height * (0.47 + 0.026 * Math.cos(t * 0.26) + 0.014 * Math.sin(t * 0.18));
      const baseRadius = Math.min(width * 0.235, height * 0.335);
      const globalHue = t * 0.078;

      ctx.globalCompositeOperation = isDark ? 'screen' : 'source-over';

      // 1. Soft central bridge cushion
      const bridgeRgb = sampleSpectrum(globalHue + 0.42);
      drawSoftCloud(
        ctx,
        centerX,
        centerY,
        baseRadius * 1.32,
        baseRadius * 1.22,
        t * 0.1,
        bridgeRgb,
        isDark ? 0.21 : 0.26,
      );

      // 2. Outward-breathing misty diffusion halos
      for (let i = 0; i < DIFFUSION_WAVES.length; i += 1) {
        drawEdgeDiffusionWave(ctx, centerX, centerY, baseRadius, t, globalHue, DIFFUSION_WAVES[i], isDark);
      }

      // 3. Ordered harmonious rounded organic lobes
      for (let i = 0; i < ORGANIC_CLUSTERS.length; i += 1) {
        const cl = ORGANIC_CLUSTERS[i];
        const orbAngle = cl.phase + t * cl.orbitSpeed;
        const roamOffsetX =
          (cl.homeX + cl.roamX * Math.sin(t * cl.roamFreqX + cl.phase * 1.15)) * baseRadius;
        const roamOffsetY =
          (cl.homeY + cl.roamY * Math.cos(t * cl.roamFreqY + cl.phase * 0.85)) * baseRadius;

        const lx = centerX + roamOffsetX + Math.cos(orbAngle) * baseRadius * cl.orbitRx;
        const ly = centerY + roamOffsetY + Math.sin(orbAngle) * baseRadius * cl.orbitRy;

        const sizeWave = 1 + cl.pulseAmp * Math.sin(t * cl.pulseSpeed + cl.phase);
        const aspectMorph = 1 + 0.07 * Math.cos(t * 0.48 + cl.phase * 1.3);
        const rx = baseRadius * cl.sizeX * sizeWave * aspectMorph;
        const ry = (baseRadius * cl.sizeY * sizeWave) / Math.sqrt(aspectMorph);

        const lobeHue = globalHue + cl.hueOffset + 0.035 * Math.sin(t * 0.42 + cl.phase);
        const liveRgb = sampleSpectrum(lobeHue);
        const alphaWave = 0.78 + 0.22 * Math.sin(t * cl.alphaWaveSpeed + cl.phase * 1.4);
        const peakAlpha = (isDark ? cl.darkAlpha : cl.lightAlpha) * alphaWave;
        const tilt = cl.phase * 0.7 + t * cl.spinSpeed + 0.24 * Math.sin(t * 0.3 + cl.phase);

        drawSoftCloud(ctx, lx, ly, rx, ry, tilt, liveRgb, peakAlpha);
      }

      // 4. Whisper-soft luminous upper glaze fusing adjacent transitions cleanly
      ctx.globalCompositeOperation = 'screen';
      const glazeRgbA = sampleSpectrum(globalHue + 0.08);
      const glazeRgbB = sampleSpectrum(globalHue + 0.56);
      drawSoftCloud(
        ctx,
        centerX + Math.cos(t * 0.38 - 1.6) * baseRadius * 0.36,
        centerY + Math.sin(t * 0.34 - 1.2) * baseRadius * 0.28,
        baseRadius * 0.88,
        baseRadius * 0.8,
        t * 0.16,
        glazeRgbA,
        isDark ? 0.12 : 0.22,
      );
      drawSoftCloud(
        ctx,
        centerX - Math.cos(t * 0.35 - 0.8) * baseRadius * 0.34,
        centerY - Math.sin(t * 0.31 - 0.6) * baseRadius * 0.26,
        baseRadius * 0.82,
        baseRadius * 0.76,
        -t * 0.14,
        glazeRgbB,
        isDark ? 0.1 : 0.18,
      );

      if (!motion?.matches && !document.hidden) {
        rafId = window.requestAnimationFrame(renderFrame);
      }
    };

    rafId = window.requestAnimationFrame(renderFrame);

    const handleVisibility = () => {
      window.cancelAnimationFrame(rafId);
      if (!document.hidden) {
        rafId = window.requestAnimationFrame(renderFrame);
      }
    };

    const resize = () => {
      syncSize();
      if (motion?.matches) handleVisibility();
    };
    motion?.addEventListener?.('change', handleVisibility);
    window.addEventListener('resize', resize, { passive: true });
    document.addEventListener('visibilitychange', handleVisibility);

    return () => {
      window.cancelAnimationFrame(rafId);
      motion?.removeEventListener?.('change', handleVisibility);
      window.removeEventListener('resize', resize);
      document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [resolvedTheme]);

  return (
    <div className="lm-home-aurora" aria-hidden="true">
      <canvas ref={canvasRef} className="lm-home-aurora-canvas" />
      <div className="lm-home-aurora-grain" />
      <div className="lm-home-aurora-veil" />
    </div>
  );
}

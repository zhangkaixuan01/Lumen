import { useEffect, useId, useState } from 'react';

interface LumenLogoProps {
  className?: string;
  /** Rendered height in px (icon is 1:1 square; full lockup scales width by 404.01 / 86.65). */
  size?: number;
  /**
   * 'light' (default): White `lumen` wordmark for dark surfaces (`logo 白字.svg`)
   * 'dark': Obsidian `#040000` `lumen` wordmark for light surfaces (`logo黑字.svg`)
   */
  tone?: 'light' | 'dark';
  /** Render the full `Logo + lumen` lockup (`logo 白字.svg` / `logo黑字.svg`) instead of the icon mark only. */
  showWordmark?: boolean;
  /**
   * Play the entrance motion ONCE when the webpage first loads (matching `动态logo.webm`
   * ribbon sweep -> wordmark reveal), then remain completely static for the rest of the session.
   */
  animateOnBoot?: boolean;
}

const MARK_PATH =
  'M69.52,86.61a7.07,7.07,0,0,1-2.39-.38,7.36,7.36,0,0,1-4.78-7V67.89L48.89,84a6.85,6.85,0,0,1-7.73,2.1,7.36,7.36,0,0,1-4.78-7V53.09L12.6,83.84c0,.09-.09.09-.09.19a6.84,6.84,0,0,1-8.69,1.72A7.5,7.5,0,0,1,.38,77L19,4.2a5.51,5.51,0,0,1,6.88-4,5.51,5.51,0,0,1,4,6.88L16,60.92,35,36.38c0-.09.09-.09.09-.19a6.86,6.86,0,0,1,7.74-2.1,7.37,7.37,0,0,1,4.77,7V67.89L61.11,51.75a6.86,6.86,0,0,1,7.74-2.1,7.37,7.37,0,0,1,4.77,7V67.89l3.06-3.63a5.63,5.63,0,0,1,8.69,7.17L74.86,84A6.86,6.86,0,0,1,69.52,86.61Z';

/** Ordered strictly left-to-right (`l` -> `u` -> `m` -> `e` -> `n`) from `logo 文字.svg` / `logo 白字.svg`. */
const WORDMARK_LETTER_PATHS = [
  // l
  'M139.9,85V0h11.3V85Z',
  // u
  'M195.37,81a12.72,12.72,0,0,1-3.28,2.43,25.21,25.21,0,0,1-5,1.82,20.11,20.11,0,0,1-5.35.73,26.2,26.2,0,0,1-6.19-.73A22.6,22.6,0,0,1,170,83.33a16.49,16.49,0,0,1-4.49-3.77,19.81,19.81,0,0,1-2.92-5.71,29.23,29.23,0,0,1-1-8V24.17H173V65.11a14.27,14.27,0,0,0,1.09,6.07,7.66,7.66,0,0,0,3.4,3.4,13.12,13.12,0,0,0,5.35,1,13.79,13.79,0,0,0,4.85-.85,13.21,13.21,0,0,0,4-2.55,10.9,10.9,0,0,0,3.65-8.38V24.17h11.17V85H195.37Z',
  // m
  'M284.29,43.49a9.93,9.93,0,0,0-1-4.5,7.9,7.9,0,0,0-2.43-3.16A11,11,0,0,0,277.25,34a11.81,11.81,0,0,0-4.13-.73,18.66,18.66,0,0,0-3.52.37,22.5,22.5,0,0,0-4.13,1.21,36.08,36.08,0,0,0-4.38,2.07,15,15,0,0,1,.49,2.91c.08,1,.12,2.15.12,3.28V85H250.77V43.49a10.07,10.07,0,0,0-1-4.5,8.53,8.53,0,0,0-2.31-3.16A9.8,9.8,0,0,0,244,34a12.89,12.89,0,0,0-4.26-.73,19.78,19.78,0,0,0-3.76.37,15.79,15.79,0,0,0-3.65,1.21,41,41,0,0,0-3.88,1.82V85h-11.3V24.17h11.3v3.4a28.37,28.37,0,0,1,3.52-1.94,33.27,33.27,0,0,1,4.49-1.7,18,18,0,0,1,5.23-.73,29.34,29.34,0,0,1,6.07.61,18.54,18.54,0,0,1,5.47,2.06,14.14,14.14,0,0,1,4.37,3.53,33.59,33.59,0,0,1,5-3,29.62,29.62,0,0,1,5.95-2.31,25,25,0,0,1,6.56-.85,27.24,27.24,0,0,1,7.78,1.09,15.92,15.92,0,0,1,6.43,3.41,15.27,15.27,0,0,1,4.38,6.19,22.44,22.44,0,0,1,1.7,9.23V85H284.29Z',
  // e
  'M316.78,67.54a10.59,10.59,0,0,0,.6,3.76A9.18,9.18,0,0,0,319.2,74a8.79,8.79,0,0,0,2.92,1.71,13.84,13.84,0,0,0,3.77.48,26.16,26.16,0,0,0,7.89-1.34A61.17,61.17,0,0,0,342,71.3l4.13,9.48a40.48,40.48,0,0,1-20.28,5.83,29,29,0,0,1-8.14-1.1,18.77,18.77,0,0,1-6.56-3,15,15,0,0,1-4.38-5.59,21,21,0,0,1-1.45-8.26V43.73a21.25,21.25,0,0,1,2.91-11.54,18.78,18.78,0,0,1,8.14-6.92A27.38,27.38,0,0,1,327.83,23a25.57,25.57,0,0,1,11.3,2.31,16.29,16.29,0,0,1,7.4,6.8,21.69,21.69,0,0,1,2.68,11.29v18L316.78,63Zm21.25-22a16.46,16.46,0,0,0-1.09-6.07,10.32,10.32,0,0,0-3.28-4.5,8.49,8.49,0,0,0-6-1.45,11.67,11.67,0,0,0-6.44,1.57,8.36,8.36,0,0,0-3.52,4.26,19.23,19.23,0,0,0-1,6.56V52.6L338,51.38Z',
  // n
  'M393,43.36a10.75,10.75,0,0,0-.85-4.37,8,8,0,0,0-2.43-3.16,8.77,8.77,0,0,0-3.52-1.94,11.62,11.62,0,0,0-4.13-.73,19.89,19.89,0,0,0-3.77.37,23.47,23.47,0,0,0-3.76,1.09,29.53,29.53,0,0,0-4.13,1.94V85.15H359.23v-61h11.18v3.28a24.5,24.5,0,0,1,3.64-1.94,35.09,35.09,0,0,1,4.74-1.7,19.18,19.18,0,0,1,5.34-.73,25.32,25.32,0,0,1,6.2.73,17,17,0,0,1,5.46,2.06,15.08,15.08,0,0,1,4.38,3.77A16.46,16.46,0,0,1,403,35.35,24.13,24.13,0,0,1,404.05,43V85.15H393Z',
] as const;

const LOCKUP_ASPECT = 404.01 / 86.65;

/**
 * Session-scoped guard: plays the boot animation ONCE when the webpage first opens,
 * allowing simultaneous initial mounts (and React StrictMode double-invocations within 180ms),
 * then locks permanently static for all subsequent route transitions and interactions.
 */
let bootIntroStartedAt: number | null = null;
let bootIntroCompleted = false;

function shouldPlayBootIntro(animateOnBoot: boolean): boolean {
  if (!animateOnBoot || bootIntroCompleted) return false;
  const now = typeof performance !== 'undefined' ? performance.now() : Date.now();
  if (bootIntroStartedAt === null) {
    bootIntroStartedAt = now;
    return true;
  }
  if (now - bootIntroStartedAt <= 180) {
    return true;
  }
  bootIntroCompleted = true;
  return false;
}

export function LumenLogo({
  className,
  size = 24,
  tone = 'light',
  showWordmark = false,
  animateOnBoot = false,
}: LumenLogoProps) {
  const uid = useId().replace(/:/g, '');
  const gradId = `lumenRibbonGrad_${uid}`;

  const [playingIntro, setPlayingIntro] = useState<boolean>(() =>
    shouldPlayBootIntro(animateOnBoot),
  );

  useEffect(() => {
    if (!playingIntro) return;
    const timer = window.setTimeout(() => {
      bootIntroCompleted = true;
      setPlayingIntro(false);
    }, 1300);
    return () => window.clearTimeout(timer);
  }, [playingIntro]);

  const wordFill = tone === 'light' ? '#FFFFFF' : '#040000';

  if (showWordmark) {
    const computedWidth = Math.round(size * LOCKUP_ASPECT * 100) / 100;
    return (
      <svg
        width={computedWidth}
        height={size}
        viewBox="0 0 404.01 86.65"
        fill="none"
        role="img"
        aria-label="lumen"
        className={className}
        style={{ overflow: 'visible' }}
      >
        <defs>
          <linearGradient
            id={gradId}
            x1="0.04"
            y1="43.31"
            x2="86.61"
            y2="43.31"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0" stopColor="#e37534" />
            <stop offset="0.35" stopColor="#d83e56" />
            <stop offset="0.46" stopColor="#c45274" />
            <stop offset="0.59" stopColor="#ac6092" />
            <stop offset="0.66" stopColor="#a0659e" />
            <stop offset="0.8" stopColor="#856eaa" />
            <stop offset="0.92" stopColor="#6e74af" />
            <stop offset="1" stopColor="#6474b1" />
          </linearGradient>
        </defs>

        <g transform="translate(-0.04 0.02)">
          <g className={playingIntro ? 'lumen-logo-boot-lockup-shift' : undefined}>
            <svg
              x="0"
              y="0"
              width="86.65"
              height="86.65"
              viewBox="0 0 86.65 86.65"
              fill="none"
              style={{ overflow: 'visible' }}
            >
              <path
                d={MARK_PATH}
                fill={`url(#${gradId})`}
                className={playingIntro ? 'lumen-logo-boot-wipe' : undefined}
              />
            </svg>
          </g>

          {WORDMARK_LETTER_PATHS.map((d, idx) => (
            <path
              key={idx}
              d={d}
              fill={wordFill}
              className={playingIntro ? 'lumen-logo-boot-letter' : undefined}
              style={
                playingIntro
                  ? { animationDelay: `${430 + idx * 55}ms` }
                  : undefined
              }
            />
          ))}
        </g>
      </svg>
    );
  }

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 86.58 86.65"
      fill="none"
      aria-hidden="true"
      className={className}
      style={{ overflow: 'visible' }}
    >
      <defs>
        <linearGradient
          id={gradId}
          x1="0.04"
          y1="43.31"
          x2="86.61"
          y2="43.31"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#e37534" />
          <stop offset="0.35" stopColor="#d83e56" />
          <stop offset="0.46" stopColor="#c45274" />
          <stop offset="0.59" stopColor="#ac6092" />
          <stop offset="0.66" stopColor="#a0659e" />
          <stop offset="0.8" stopColor="#856eaa" />
          <stop offset="0.92" stopColor="#6e74af" />
          <stop offset="1" stopColor="#6474b1" />
        </linearGradient>
      </defs>

      <g transform="translate(-0.04 0.02)">
        <g className={playingIntro ? 'lumen-logo-boot-icon-pop' : undefined}>
          <path
            d={MARK_PATH}
            fill={`url(#${gradId})`}
            className={playingIntro ? 'lumen-logo-boot-wipe' : undefined}
          />
        </g>
      </g>
    </svg>
  );
}

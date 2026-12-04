import type { CSSProperties } from 'react';

/**
 * Six restrained, brand-harmonized avatar gradients derived from the LumenLogo spectrum.
 * Deterministically hashed by user/team identifier so every collaborator keeps a stable hue.
 */
const AVATAR_GRADIENTS: readonly [string, string][] = [
  ['#e37534', '#a0659e'],
  ['#c45274', '#6474b1'],
  ['#5fbf95', '#3b8fb0'],
  ['#856eaa', '#4f5fa3'],
  ['#d87a4a', '#b84a62'],
  ['#5b8bc4', '#7a68b0'],
];

export function getAvatarGradient(seed?: string | null): string {
  const clean = (seed || 'lumen').trim();
  let hash = 2166136261;
  for (let i = 0; i < clean.length; i += 1) {
    hash ^= clean.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  const [from, to] = AVATAR_GRADIENTS[(hash >>> 0) % AVATAR_GRADIENTS.length];
  return `linear-gradient(135deg, ${from} 0%, ${to} 100%)`;
}

export function getAvatarStyle(seed?: string | null): CSSProperties {
  return { backgroundImage: getAvatarGradient(seed) };
}

export function getAvatarInitials(label?: string | null, maxChars = 1): string {
  const trimmed = (label || '').trim();
  if (!trimmed) return 'U';
  const chars = Array.from(trimmed);
  const first = chars[0] || 'U';
  // Single CJK character looks much cleaner inside compact 24-32px circles
  if (/[\u4e00-\u9fff]/.test(first)) {
    return first;
  }
  return chars.slice(0, maxChars).join('').toUpperCase();
}

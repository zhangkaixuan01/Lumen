import { expect, it } from 'vitest';
import { audioLengthWarning } from '@/config/models';

it.each([
  ['volcengine:seed-audio-1.0', 3000],
  ['volcengine:doubao-seed-audio-1-5-261128', 10000],
  ['volcengine:seed-icl-2.0', 3000],
  ['dashscope:qwen3-tts-vc-realtime-2026-01-15', 5000],
  ['dashscope:cosyvoice-v3-flash', 5000],
  ['minimax:speech-2.8-hd', 10000],
  ['deepseek:deepseek-tts', 5000],
] as const)('counts Unicode characters for %s', (model, limit) => {
  const boundary = '字'.repeat(limit - 1) + '🌙';
  expect(audioLengthWarning(model, boundary, 'voice')).toBe('');
  expect(audioLengthWarning(model, boundary + '末', 'voice')).toContain(String(limit));
});

it('counts the effective spoken script and ignores dubbing input and MiniMax music', () => {
  expect(audioLengthWarning('volcengine:seed-icl-2.0', '参考 @音频1 的音色，以自然温和的语气说：' + '字'.repeat(3000), 'voice')).toBe('');
  expect(audioLengthWarning('volcengine:doubao-seed-audio-1-5-261128', '声'.repeat(10001), 'dubbing')).toBe('');
  expect(audioLengthWarning('minimax:music-3.0', '声'.repeat(10001), 'music')).toBe('');
});

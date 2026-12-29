/** Subtitle import is transactional. The caller must explicitly accept a partial track. */
import { TIMELINE_LIMITS } from './types';

import { type ParsedCue, SubtitleImportError, invalidCaption } from '@/lib/subtitleText';
export { type ParsedCue, SubtitleImportError, invalidCaption, parseSrtText } from '@/lib/subtitleText';

export type ImportWarning = (message: string) => void;

export function limitCaptions(parsed: ParsedCue[], duration: number, onWarning?: ImportWarning) {
  const limit = TIMELINE_LIMITS.MAX_SUB_CUES;
  let cropped = 0, skipped = 0, long = 0, short = 0;
  const eligible: ParsedCue[] = [];
  for (const p of parsed) {
    if (invalidCaption(p.text)) throw new SubtitleImportError(`字幕正文含残留时间码，请检查「${p.text.slice(0, 70)}」`);
    const end = duration > 0 ? Math.min(duration, p.end_sec) : p.end_sec;
    if (end <= p.start_sec) { skipped++; continue; }
    if (end - p.start_sec < 0.05 - 1e-6) { short++; continue; }
    if (p.end_sec > end) cropped++;
    const letters = Array.from(p.text);
    if (letters.length > 500) long++;
    eligible.push({ ...p, end_sec: end, text: letters.slice(0, 500).join('') });
  }
  const excess = Math.max(0, eligible.length - limit);
  const count = Math.min(eligible.length, limit);
  if (skipped || cropped || long || excess || short) {
    const message = [
      `共解析 ${parsed.length} 条字幕，可上轨 ${count} 条。`,
      skipped && `${skipped} 条完全超出片长，将跳过。`,
      short && `${short} 条有效时长不足 50 毫秒，将跳过。`,
      cropped && `${cropped} 条超过片尾，将缩短至片尾。`,
      excess && `${excess} 条超出 ${limit} 条上限，将跳过。`,
      long && `${long} 条正文超过 500 字，将截短。`,
    ].filter(Boolean).join('\n');
    if (!count || !onWarning) throw new SubtitleImportError(message);
    onWarning(message);
  }
  return eligible.slice(0, limit);
}

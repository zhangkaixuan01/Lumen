/** Subtitle import is transactional. The caller must explicitly accept a partial track. */
import { TIMELINE_LIMITS } from './types';

export class SubtitleImportError extends Error {}

export interface ParsedCue {
  start_sec: number;
  end_sec: number;
  text: string;
}

const CLOCK = /^(?:(\d{1,3}):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?$/;
const RANGE = /(?:\[(?:spk\d+|说话人[^\]\r\n]{0,16})\][ \t]*)?\[\s*((?:\d+:){0,2}\d+(?:[.,]\d+)?)\s*(m?s)?\s*(?:-->|[-~–—]|to)\s*((?:\d+:){0,2}\d+(?:[.,]\d+)?)\s*(m?s)?\s*\]/gi;

export function invalidCaption(text: string): boolean {
  if (/-->|\[\s*[+-]?\d{1,9}(?:[.,:]\d+\s*(?:[-~–—]|to)|(?:[.,]\d+)?\s*m?s\s*[-~–—:：])/i.test(text)) return true;
  let previous: number | null = null;
  for (const m of text.matchAll(RANGE)) {
    if (/^\[(?:spk|说话人)/i.test(m[0])) return true;
    if (m[2] || m[4] || /[.,:]/.test(m[1] + m[3]) || previous === Number(m[1])) return true;
    previous = Number(m[3]);
  }
  return false;
}

function timecode(raw: string): number {
  const m = raw.match(CLOCK);
  if (!m || Number(m[2]) >= 60 || Number(m[3]) >= 60) {
    throw new SubtitleImportError(`字幕时间码格式异常，请检查「${raw.slice(0, 70)}」`);
  }
  const ms = Number((m[4] ?? '0').padEnd(3, '0'));
  return Number(m[1] ?? 0) * 3600 + Number(m[2]) * 60 + Number(m[3]) + ms / 1000;
}

export function parseSrtText(raw: string): ParsedCue[] {
  const text = raw.replace(/\r\n?/g, '\n').trim();
  const target = /(?:^|\n)##\s*目标语言字幕\s*\n([\s\S]*?)(?=\n##\s+|$)/.exec(text);
  const lines = (target?.[1] ?? text).trim().replace(/^```[\w-]*\s*/, '').replace(/\s*```$/, '')
    .split('\n').map(line => line.trim());
  const cues: ParsedCue[] = [];
  for (let i = 0; i < lines.length;) {
    const line = lines[i++];
    if (!line || line.startsWith('#') || /^\d+$/.test(line)) continue;
    const match = /^(\S+)\s*-->\s*(\S+)(?:\s+[A-Za-z]+:.*)?$/.exec(line);
    if (!match) throw new SubtitleImportError(`需要标准 SRT 时间区间，请检查「${line.slice(0, 70)}」`);
    const start = timecode(match[1]), end = timecode(match[2]);
    if (end <= start || (cues.length && start < cues[cues.length - 1].start_sec)) {
      throw new SubtitleImportError(`字幕区间无效或倒序，请检查「${line.slice(0, 70)}」`);
    }
    const parts = [];
    while (i < lines.length && lines[i] && !lines[i].includes('-->')) {
      if (/^\d+$/.test(lines[i]) && lines[i + 1]?.includes('-->')) break;
      parts.push(lines[i++]);
    }
    const body = parts.join('\n');
    if (!body || invalidCaption(body)) {
      throw new SubtitleImportError(`字幕正文为空或残留时间码，请修正后重试。片段预览　${(body || line).slice(0, 70)}`);
    }
    cues.push({ start_sec: start, end_sec: end, text: body });
  }
  return cues;
}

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

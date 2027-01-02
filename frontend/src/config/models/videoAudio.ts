import { resolveCanonicalNodeModel } from './normalization';

export function videoSound(model: unknown, raw?: Record<string, unknown> | null, audioReference = false) {
  const spec = resolveCanonicalNodeModel('video', model);
  const params = raw ?? {};
  const seedance = spec.includes('seedance');
  const values = [params.generate_audio, params.with_audio];
  if (seedance && typeof params.audio === 'boolean') values.push(params.audio);
  if (spec.startsWith('kling:')) values.push(params.sound);
  const flags = values.filter(v => v != null).map(v => {
    if (typeof v !== 'boolean' && typeof v !== 'string' && typeof v !== 'number') return null;
    const token = String(v).trim().toLowerCase();
    if (['1', 'true', 'on', 'yes', 'native'].includes(token)) return true;
    if (['0', 'false', 'off', 'no', 'mute', 'silent'].includes(token)) return false;
    return null;
  });
  const hailuo = /hailuo-2[.-]3/.test(spec);
  const enabled = flags[0] ?? !hailuo;
  const reference = audioReference || params.has_audio_reference === true || 'audio_drive_duration' in params ||
    [params.reference_audios, params.reference_audio_url, params.reference_audio_urls, params.audio_url,
      typeof params.audio !== 'boolean' && params.audio].some(v => Array.isArray(v) ? v.length : Boolean(v));
  const conflict = flags.some(v => v !== enabled) || (enabled && hailuo) ||
    (!enabled && ((seedance && reference) || spec.includes('wan2.2-s2v')));
  return { enabled, conflict };
}

export function isSoundEffect(p: Record<string, unknown>) {
  const action = String(p.audio_task_type || p.purpose || '').trim().toLowerCase();
  return ['sfx', 'sound_effect'].includes(String(p.purpose || action).trim().toLowerCase()) &&
    ['generate', 'sfx', 'sound_effect'].includes(action);
}

export function soundEffectSeconds(p: Record<string, unknown>) {
  for (const key of ['duration', 'duration_sec', 'estimated_duration', 'duration_ms']) {
    const value = p[key];
    if (typeof value !== 'string' && typeof value !== 'number') continue;
    const pattern = key === 'duration_ms' ? /^(\d+(?:\.\d+)?)\s*(?:ms|毫秒)?$/i : /^(\d+(?:\.\d+)?)\s*(?:s|秒)?$/i;
    const match = pattern.exec(String(value).trim());
    const seconds = Number(match?.[1]) / (key === 'duration_ms' ? 1000 : 1);
    if (seconds > 0 && seconds <= 3600) return seconds;
  }
  // Match sound_effect_seconds in core/pricing.py. Never price a timestamp or a list of cues.
  const prompt = String(p.prompt || '').trim();
  const mentions = prompt.match(/(?<![\d.])\d+(?:\.\d+)?\s*(?:秒|s(?:ec(?:onds?)?)?\b)/gi);
  if (mentions?.length !== 1) return null;
  const match = /(?:^|时长|時長|\bduration)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(?:秒|s(?:ec(?:onds?)?)?\b)/i.exec(prompt);
  if (!match || /^\s*(?:后|後|处|處|开始|開始|[时時](?![长長])|later\b|in\b)/i.test(prompt.slice(match.index + match[0].length))) return null;
  const seconds = Number(match[1]);
  return seconds > 0 && seconds <= 3600 ? seconds : null;
}

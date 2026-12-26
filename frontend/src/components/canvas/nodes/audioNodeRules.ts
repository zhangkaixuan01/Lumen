import { getAudioModelCapabilities } from '@/config/models/audio';
import { type AudioFormat, type AudioPurpose } from '@/config/models/catalog';
import {
  isCosyVoiceAudioModel,
  isQwen3TtsVcModel,
  isSeedAudio15Model,
  isVoiceCloneAudioModel,
  isVolcengineIcl20Model,
} from '@/config/models/names';
import { resolveCanonicalNodeModel } from '@/config/models/normalization';
import {
  AUDIO_PURPOSES,
  MINIMAX_SPEECH_EMOTIONS,
  type MinimaxSpeechEmotion,
} from '@/config/models/options';

export function resolveAudioVoiceFromParams(params?: Record<string, unknown>): string {
  if (!params) return 'auto';
  for (const key of ['voice_id', 'voice_type', 'speaker', 'voice'] as const) {
    const raw = params[key];
    if (typeof raw === 'string' && raw.trim()) {
      return raw.trim();
    }
  }
  return 'auto';
}

export function resolveAudioFormatExt(
  audioUrl: string,
  mimeType: string | undefined,
  fallbackFormat: AudioFormat,
): string {
  const urlMatch = /\.([a-z0-9]{2,5})(?:[?#]|$)/i.exec(audioUrl);
  if (urlMatch) {
    const candidate = urlMatch[1].toLowerCase();
    if (['mp3', 'wav', 'ogg', 'opus', 'flac', 'aac', 'm4a', 'webm'].includes(candidate)) {
      return candidate;
    }
  }
  const mime = (mimeType || '').toLowerCase();
  if (mime.includes('mpeg') || mime.includes('mp3')) return 'mp3';
  if (mime.includes('wav')) return 'wav';
  if (mime.includes('ogg') || mime.includes('opus')) return 'ogg';
  if (mime.includes('flac')) return 'flac';
  if (mime.includes('mp4') || mime.includes('m4a')) return 'm4a';
  if (mime.includes('aac')) return 'aac';
  if (mime.includes('webm')) return 'webm';
  return fallbackFormat === 'ogg_opus' ? 'ogg' : fallbackFormat;
}

export function isPurposeSupportedByAudioCaps(
  p: AudioPurpose,
  caps: ReturnType<typeof getAudioModelCapabilities>,
): boolean {
  switch (p) {
    case 'voice':
      return Boolean(caps.supportsVoice);
    case 'music':
      return Boolean(caps.supportsMusic);
    case 'sfx':
      return Boolean(caps.supportsSfx);
    case 'separate':
      return Boolean(caps.supportsSeparate);
    case 'dubbing':
      return Boolean(caps.supportsDubbing);
    default:
      return false;
  }
}

export function pickDefaultPurposeForAudioCaps(
  caps: ReturnType<typeof getAudioModelCapabilities>,
  is15: boolean,
): AudioPurpose {
  if (is15 && caps.supportsVoice) return 'voice';
  if (caps.supportsVoice && !caps.supportsMusic) return 'voice';
  if (caps.supportsMusic && !caps.supportsVoice) return 'music';
  if (!is15 && caps.supportsMusic) return 'music';
  if (caps.supportsVoice) return 'voice';
  if (caps.supportsMusic) return 'music';
  if (caps.supportsSfx) return 'sfx';
  return 'voice';
}

export function resolveAudioEmotionFromParams(params?: Record<string, unknown>): MinimaxSpeechEmotion {
  const raw = String(params?.emotion ?? 'auto').trim().toLowerCase();
  const matched = MINIMAX_SPEECH_EMOTIONS.find((e) => e.id === raw);
  return matched ? matched.id : 'auto';
}

function normalizeExplicitAudioPurposeToken(rawVal: unknown): AudioPurpose | null {
  if (typeof rawVal !== 'string') return null;
  const v = rawVal.trim().toLowerCase();
  if (!v) return null;
  if (v === 'music' || v === 'bgm' || v === 'instrumental') return 'music';
  if (v === 'sfx' || v === 'foley' || v === 'sound_effect' || v === 'sound_effects') return 'sfx';
  if (
    v === 'voice' ||
    v === 'vocal' ||
    v === 'vocals' ||
    v === 'speaker' ||
    v === 'tts' ||
    v === 'speech' ||
    v === 'voiceover'
  ) {
    return 'voice';
  }
  if (v === 'separate' || v === 'split' || v === 'stem' || v === 'stems') return 'separate';
  if (v === 'dubbing' || v === 'dub' || v === 'translate_dub') return 'dubbing';
  return null;
}

function inferAudioPurposeFromKeywords(title?: string | null, prompt?: string | null): AudioPurpose | null {
  const combined = `${title ?? ''} ${prompt ?? ''}`.trim();
  if (!combined) return null;
  if (/配乐|BGM|背景音乐|伴奏|纯音乐/i.test(combined)) return 'music';
  if (/音效|拟音|环境音|雨声|脚步|刺啦|SFX|Foley/i.test(combined)) return 'sfx';
  if (/配音|旁白|独白|台词|对白|人声/i.test(combined)) return 'voice';
  return null;
}

export function resolveSemanticAudioPurposeHint(meta?: {
  output?: Record<string, unknown> | null;
  params?: Record<string, unknown> | null;
  title?: string | null;
  prompt?: string | null;
}): AudioPurpose | null {
  if (!meta) return null;
  const out = meta.output;
  const activeVerNum = typeof out?.active_version === 'number' ? out.active_version : undefined;
  const outVersions = Array.isArray(out?.versions) ? (out.versions as Record<string, unknown>[]) : [];
  const activeVer =
    (activeVerNum !== undefined ? outVersions.find((v) => v?.version === activeVerNum) : null) ??
    outVersions[outVersions.length - 1] ??
    null;
  const candidates: unknown[] = [
    activeVer?.purpose,
    out?.purpose,
    activeVer?.track_type,
    out?.track_type,
    meta.params?.purpose,
    meta.params?.source_purpose,
  ];
  for (const c of candidates) {
    const parsed = normalizeExplicitAudioPurposeToken(c);
    if (parsed) return parsed;
  }
  return inferAudioPurposeFromKeywords(meta.title, meta.prompt);
}

export function resolveAudioPurposeFromParams(
  params?: Record<string, unknown>,
  model?: unknown,
  extraMeta?: {
    output?: Record<string, unknown> | null;
    title?: string | null;
    prompt?: string | null;
  },
): AudioPurpose {
  const canonical = resolveCanonicalNodeModel('audio', model);
  if (isVoiceCloneAudioModel(canonical)) {
    return 'voice';
  }
  const caps = getAudioModelCapabilities(canonical);
  const is15 = isSeedAudio15Model(canonical);
  const rawPurpose = String(params?.purpose ?? '').trim().toLowerCase();
  const rawTask = String(params?.audio_task_type ?? '').trim().toLowerCase();
  const isSeparateToken = (v: string) =>
    v === 'separate' || v === 'split' || v === 'stem' || v === 'stems';
  const isDubbingToken = (v: string) =>
    v === 'dubbing' || v === 'dub' || v === 'translate_dub';
  const isExplicitGenerateTask = (v: string) =>
    v === 'generate' || v === 'tts' || v === 'voice' || v === 'music' || v === 'sfx';

  if (caps.supportsSeparate || caps.supportsDubbing) {
    if (caps.supportsSeparate && isSeparateToken(rawTask)) {
      return 'separate';
    }
    if (caps.supportsDubbing && isDubbingToken(rawTask)) {
      return 'dubbing';
    }
    if (!isExplicitGenerateTask(rawTask)) {
      if (caps.supportsSeparate && isSeparateToken(rawPurpose)) {
        return 'separate';
      }
      if (caps.supportsDubbing && isDubbingToken(rawPurpose)) {
        return 'dubbing';
      }
      const rawDub = params?.dubbing_config;
      if (
        caps.supportsDubbing &&
        !rawPurpose &&
        !rawTask &&
        rawDub &&
        typeof rawDub === 'object' &&
        !Array.isArray(rawDub) &&
        Object.keys(rawDub as Record<string, unknown>).length > 0
      ) {
        return 'dubbing';
      }
    }
  }

  const semanticHint = resolveSemanticAudioPurposeHint({
    output: extraMeta?.output ?? null,
    params: params ?? null,
    title: extraMeta?.title,
    prompt: extraMeta?.prompt,
  });
  if (semanticHint && isPurposeSupportedByAudioCaps(semanticHint, caps)) {
    return semanticHint;
  }

  if (AUDIO_PURPOSES.some((p) => p.id === rawPurpose)) {
    const candidate = rawPurpose as AudioPurpose;
    if (isPurposeSupportedByAudioCaps(candidate, caps)) {
      return candidate;
    }
  }
  return pickDefaultPurposeForAudioCaps(caps, is15);
}

export const AUDIO_STEM_TYPE_LABELS: Record<string, string> = {
  speaker: '人声轨',
  vocal: '人声轨',
  voice: '人声轨',
  bgm: '配乐轨',
  music: '配乐轨',
  sfx: '音效轨',
  composite: '复合轨',
};

export function validateCustomAudioVoiceId(
  raw: string,
  targetModel?: string,
): { valid: boolean; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { valid: false };
  if (/\s/.test(trimmed)) {
    return { valid: false, error: '音色 ID 不能包含空格或空白字符' };
  }
  if (targetModel && isVolcengineIcl20Model(targetModel)) {
    if (/^S_[A-Za-z0-9_-]{2,}$/.test(trimmed) || /^vcl_[A-Za-z0-9_-]{2,}$/.test(trimmed)) {
      return { valid: true };
    }
    return {
      valid: false,
      error: '火山 ICL 2.0 仅支持 S_... 槽位 ID 或 vcl_... 复刻音色 ID',
    };
  }
  if (targetModel && isCosyVoiceAudioModel(targetModel)) {
    if (
      /^cosyvoice-[A-Za-z0-9_.-]{2,}$/i.test(trimmed) ||
      /^vcl_[A-Za-z0-9_-]{2,}$/.test(trimmed)
    ) {
      return { valid: true };
    }
    return {
      valid: false,
      error: 'CosyVoice 复刻仅支持 cosyvoice-... 或 vcl_... 音色 ID',
    };
  }
  if (targetModel && isQwen3TtsVcModel(targetModel)) {
    if (
      /^qwen3?-tts-vc-[A-Za-z0-9_.-]{2,}$/i.test(trimmed) ||
      /^vcl_[A-Za-z0-9_-]{2,}$/.test(trimmed)
    ) {
      return { valid: true };
    }
    return {
      valid: false,
      error: 'Qwen3-TTS-VC 仅支持 qwen-tts-vc-... / qwen3-tts-vc-... 或 vcl_... 音色 ID',
    };
  }
  const match = /^(speaker|file):\/\/(.+)$/.exec(trimmed);
  if (!match || !match[2].trim()) {
    return {
      valid: false,
      error: '自定义音色须以 speaker:// 或 file:// 开头且包含非空 ID',
    };
  }
  return { valid: true };
}

export function probeLocalAudioDuration(file: File, timeoutMs = 4000): Promise<number | undefined> {
  return new Promise((resolve) => {
    if (typeof Audio === 'undefined' || typeof URL === 'undefined' || !URL.createObjectURL) {
      resolve(undefined);
      return;
    }
    const objectUrl = URL.createObjectURL(file);
    const el = new Audio();
    el.preload = 'metadata';
    let settled = false;
    const finish = (val: number | undefined) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      el.onloadedmetadata = null;
      el.ondurationchange = null;
      el.onerror = null;
      try {
        el.removeAttribute('src');
        el.load();
      } catch {
        // ignore cleanup error
      }
      URL.revokeObjectURL(objectUrl);
      resolve(val);
    };
    const tryReadDuration = () => {
      if (Number.isFinite(el.duration) && el.duration > 0) {
        finish(Math.round(el.duration * 100) / 100);
      }
    };
    const timer = window.setTimeout(() => finish(undefined), timeoutMs);
    el.onloadedmetadata = tryReadDuration;
    el.ondurationchange = tryReadDuration;
    el.onerror = () => finish(undefined);
    el.src = objectUrl;
  });
}

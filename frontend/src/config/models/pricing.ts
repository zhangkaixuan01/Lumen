import { isSoundEffect, videoSound, soundEffectSeconds } from '@/config/models/videoAudio';
import { coerceParamBool } from '@/lib/mediaParams';
import {
  isCosyVoiceV3FlashModel,
  isCosyVoiceV3PlusModel,
  isDashScopeImageModel,
  isHappyWanVideoModel,
  isKling45VideoModel,
  isKlingOmniVideoModel,
  isKlingVideoModel,
  isMiniMaxH3Model,
  isMiniMaxHailuo23FastModel,
  isMiniMaxHailuo23Model,
  isMiniMaxMusicModel,
  isMiniMaxSpeechModel,
  isMiniMaxSpeechTurboModel,
  isQwen3TtsVcModel,
  isQwenImage30ProModel,
  isSeedAudio15Model,
  isSeedance20Model,
  isSeedance26Model,
  isSeedream50FlashModel,
  isSeedream50ProModel,
  isVoiceCloneAudioModel,
  isVolcengineIcl20Model,
  isWan22S2vModel,
  isWan30VideoModel,
} from './names';
import { tryNormalizeNodeModel, type NodeModalityKey } from './normalization';

// Match Python round(value, 4) on the original non-negative binary value.
// toFixed avoids double rounding. Exact halfway values are odd multiples
// of 1/32 (the binary-representable multiples of 1/20000 with odd numerator).
function roundQuote(value: number): number {
  if ((value * 32) % 2 === 1) return Math.round(value * 5000) / 5000;
  return Number(value.toFixed(4));
}

function numericParam(value: unknown): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value !== 'string' || !value.trim()) return NaN;
  const n = Number(value);
  return Number.isFinite(n) ? n : NaN;
}

function coerceDurationSec(
  val: unknown,
  fallback = 5,
  autoDuration?: number,
): number {
  if (typeof val === 'boolean') return fallback;
  if (typeof val === 'number' && Number.isFinite(val)) {
    const iv = Math.trunc(val);
    if (iv === -1) return autoDuration !== undefined ? autoDuration : fallback;
    return Math.max(1, iv);
  }
  if (typeof val === 'string') {
    const s = val.trim().toLowerCase();
    if (s === '-1' || s === 'auto' || s === 'adaptive') {
      return autoDuration !== undefined ? autoDuration : fallback;
    }
    const m = s.match(/-?\d+/);
    if (m) {
      const iv = Number.parseInt(m[0], 10);
      if (iv === -1) return autoDuration !== undefined ? autoDuration : fallback;
      return Math.max(1, iv);
    }
  }
  return fallback;
}

export const HIGH_COST_APPROVAL_THRESHOLD_CNY = 10;

/** Centralized CNY estimation tariffs (verified 2026-12; exact vendor usage settles post-completion). */
export const DOMESTIC_MODELS_TARIFF_VERIFIED_DATE = '2026-12';
export const ESTIMATED_TARIFF_CNY = {
  seedreamPerImg: {
    '5.5': [0.28, 0.35],
    '5.0-pro': [0.30, 0.38],
    '5.0-lite': [0.22, 0.30],
    flash: [0.12, 0.18],
    default: [0.25, 0.35],
  },
  seedancePerMillion: {
    '2.6': { noVideo: 70, withVideo: 42 },
    '2.5': { noVideo: 70, withVideo: 42 },
    '2.5-flash': { noVideo: 37, withVideo: 22 },
    '2.0': { noVideo: 46, withVideo: 28 },
    '2.0-flash': { noVideo: 28, withVideo: 18 },
    '1.5': { noVideo: 16, withVideo: 16, noAudio: 8 },
    '1.5-flash': { noVideo: 10, withVideo: 10, noAudio: 5 },
  },
  dashscopeImagePerImg: 0.5,
  minimaxSpeechHdPer1kChars: 0.7,
  minimaxSpeechTurboPer1kChars: 0.4,
  minimaxMusicPerSong: 0.8,
  wan22S2vPerSec: { '480p': 0.52, '720p': 0.93 } as const,
  bailianWanPerSec: {
    standard: { '480p': 0.3, '720p': 0.6, '1080p': 1.2 },
    prime: { '480p': 0.45, '720p': 0.9, '1080p': 1.8 },
  } as const,
  minimaxH3PerSec: { '480p': 0.35, '768p': 0.7, '2k': 1.4 } as const,
  minimaxHailuo23Clip: {
    fast: { '768p_6': 1.4, '768p_10': 2.3, '1080p_6': 2.4 },
    standard: { '768p_6': 2.0, '768p_10': 3.3, '1080p_6': 3.5 },
  } as const,
  klingV3PerSec: {
    stdSilent: 0.48,
    stdSound: 0.6,
    proSilent: 0.8,
    proSound: 0.95,
  } as const,
  klingV3OmniPerSec: {
    stdSilent: 0.6,
    stdSound: 0.72,
    proSilent: 0.95,
    proSound: 1.1,
  } as const,
  kling45PerSec: { '480p': 0.11, '1080p': 0.57 } as const,
} as const;

const IMAGE_WXH_RE = /(\d+)\s*[xX*×]\s*(\d+)/;
const SEEDREAM_2K_MAX_PIXELS = 4_624_220;

function is4kImageSize(rawSize: unknown): boolean {
  const s = String(rawSize ?? '').trim().toUpperCase();
  if (!s) return false;
  if (s.includes('4K')) return true;
  const m = IMAGE_WXH_RE.exec(s);
  if (m) {
    const w = Number.parseInt(m[1], 10);
    const h = Number.parseInt(m[2], 10);
    if (Number.isFinite(w) && Number.isFinite(h)) {
      return w * h > SEEDREAM_2K_MAX_PIXELS;
    }
  }
  return s.includes('3840') || s.includes('4096');
}

function seedreamTier(spec: string): keyof typeof ESTIMATED_TARIFF_CNY.seedreamPerImg {
  if (spec.includes('flash')) return 'flash';
  if (/5[-.]5/.test(spec)) return '5.5';
  if (/5[-.]0-pro/.test(spec)) return '5.0-pro';
  if (/5[-.]0/.test(spec)) return '5.0-lite';
  return 'default';
}

const seedanceFramePixels: Readonly<Record<string, number>> = {
  '480p': 854 * 480,
  '720p': 1280 * 720,
  '1080p': 1920 * 1080,
  '4k': 3840 * 2160,
};

function quoteSeedance(
  spec: string,
  p: Record<string, unknown>,
  resolution: string,
  duration: unknown,
  draft: boolean,
): number {
  const fast = /flash|fast|mini|lite/.test(spec);
  const tier = isSeedance26Model(spec) ? '2.6'
    : isSeedance20Model(spec) ? fast ? '2.0-flash' : '2.0'
    : /seedance-?1[-.]5/.test(spec) ? fast ? '1.5-flash' : '1.5'
    : fast ? '2.5-flash' : '2.5';
  const rates = ESTIMATED_TARIFF_CNY.seedancePerMillion[tier];
  const taskType = String(p.omni_reference_task_type || p.video_mode || '').trim().toLowerCase();
  const hasVideo = [p.reference_videos, p.reference_video_urls, p.reference_video_url]
    .some(v => Array.isArray(v) ? v.length > 0 : Boolean(v)) ||
    coerceParamBool(p.video_input) ||
    ['edit', 'extend'].includes(taskType);
  const rate = 'noAudio' in rates && p.generate_audio != null && !coerceParamBool(p.generate_audio)
    ? rates.noAudio
    : hasVideo ? rates.withVideo : rates.noVideo;
  const max = tier.startsWith('2.0') ? 15 : 30;
  const seconds = Math.max(4, Math.min(max, coerceDurationSec(duration, 5, 10)));
  if (tier === '2.5' && String(p.draft_task_id || '').trim()) {
    resolution = resolution === '4k' ? '4k' : '1080p';
  } else if (tier === '2.6' && resolution === '480p') {
    resolution = '720p';
  } else if (draft && tier.startsWith('2.5')) {
    resolution = '480p';
  } else if (tier.endsWith('-flash') && ['1080p', '4k'].includes(resolution)) {
    resolution = '720p';
  }
  // Use the same 24 fps + endpoint and reference duration policy as the backend.
  let frames = 24 * seconds + 1;
  if (hasVideo) {
    const source = numericParam(p.reference_video_duration);
    const inputFrames = Math.ceil(24 * Math.min(source > 0 ? source : seconds, max));
    if (source > 0 && taskType === 'edit') {
      frames = Math.max(4 * 24, inputFrames) + 1;
    }
    frames += inputFrames;
  }
  const pixels = Object.hasOwn(seedanceFramePixels, resolution)
    ? seedanceFramePixels[resolution]
    : seedanceFramePixels['720p'];
  const tokens = Math.floor(pixels * frames / 1024);
  return roundQuote(tokens * rate / 1_000_000);
}

const hanCharacter = /[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u{20000}-\u{2fa1f}\u{30000}-\u{323af}]/u;

/** Exact frontend mirror of `backend/app/core/pricing.py:estimate_generation_cost_cny`. */
export function estimateGenerationCostCny(
  modality: NodeModalityKey,
  modelSpec?: string | null,
  params?: Record<string, unknown> | null,
): number {
  const sound = modality === 'video' ? videoSound(modelSpec, params) : null;
  const p = sound && !sound.conflict ? { ...params, generate_audio: sound.enabled } : params ?? {};
  const normalizedSpec = tryNormalizeNodeModel(modality, modelSpec) ?? String(modelSpec ?? '');
  const mspec = normalizedSpec.toLowerCase();
  if (modality === 'text') return 0.02;
  if (modality === 'audio') {
    if (isMiniMaxMusicModel(normalizedSpec)) {
      return ESTIMATED_TARIFF_CNY.minimaxMusicPerSong;
    }
    if (isMiniMaxSpeechModel(normalizedSpec)) {
      const textSample = String(p.prompt || p.text || '').trim();
      const rate1k = isMiniMaxSpeechTurboModel(normalizedSpec)
        ? ESTIMATED_TARIFF_CNY.minimaxSpeechTurboPer1kChars
        : ESTIMATED_TARIFF_CNY.minimaxSpeechHdPer1kChars;
      if (textSample) {
        const chars = Array.from(textSample).reduce((n, ch) => n + (hanCharacter.test(ch) ? 2 : 1), 0);
        return roundQuote((chars / 1000) * rate1k);
      }
      // Without text the server uses its minimum estimate regardless of duration.
      return 0.05;
    }
    if (isVoiceCloneAudioModel(mspec)) {
      let rate10k = 1.6;
      if (isCosyVoiceV3PlusModel(mspec)) {
        rate10k = 2.0;
      } else if (isCosyVoiceV3FlashModel(mspec)) {
        rate10k = 1.0;
      } else if (isVolcengineIcl20Model(mspec)) {
        rate10k = 4.5;
      }
      const textSample = String(p.text || p.prompt || '').trim();
      const rawVcDur = p.duration || p.estimated_duration;
      let estChars = 150;
      if (textSample) {
        estChars = Math.max(20, Array.from(textSample).length);
      } else if (rawVcDur !== undefined && rawVcDur !== null && String(rawVcDur).trim() !== '') {
        estChars = Math.max(50, coerceDurationSec(rawVcDur, 15) * 5);
      }
      const synthCost = Math.max(0.01, (estChars / 10_000) * rate10k);
      const hasCachedClone = Boolean(String(p.voice_clone_id || '').trim());
      const enrollExtra = isQwen3TtsVcModel(mspec) && !hasCachedClone ? 0.01 : 0.0;
      return roundQuote(synthCost + enrollExtra);
    }
    const isSa15 = isSeedAudio15Model(mspec);
    let baseUnit = isSa15 ? 0.5 : 0.08;
    const purposeA = String(p.audio_task_type || p.purpose || '').trim().toLowerCase();
    const hasDubbingConfig = Boolean(
      p.dubbing_config &&
        typeof p.dubbing_config === 'object' &&
        !Array.isArray(p.dubbing_config) &&
        Object.keys(p.dubbing_config as Record<string, unknown>).length > 0,
    );
    if (isSa15 && ['separate', 'split', 'stem', 'stems'].includes(purposeA)) {
      // The server selects one source before parsing it, even for invalid legacy inputs.
      const stems = Math.trunc(numericParam(p.stem_count || p.estimated_stems || p.stems));
      const estStems = stems >= 1 ? Math.min(6, stems) : 3;
      const duration = p.input_duration || p.upstream_duration || p.duration || p.estimated_duration;
      let sepDurSec = 30;
      if (duration != null && String(duration).trim() !== '') {
        sepDurSec = coerceDurationSec(duration, 0) || 30;
      } else {
        const ms = numericParam(p.duration_ms);
        if (ms > 0) sepDurSec = ms / 1000;
      }
      const durFactor = Math.max(0.5, sepDurSec / 30.0);
      return roundQuote(baseUnit * estStems * durFactor);
    } else if (
      isSa15 &&
      (['dubbing', 'dub', 'translate_dub'].includes(purposeA) || (!purposeA && hasDubbingConfig))
    ) {
      baseUnit = 0.75;
    }
    if (isSoundEffect(p)) {
      const seconds = soundEffectSeconds(p);
      if (seconds) return Math.max(0.0001, roundQuote(baseUnit * seconds / 30));
    }
    const rawAudDur = p.duration || p.estimated_duration;
    if (rawAudDur !== undefined && rawAudDur !== null && String(rawAudDur).trim() !== '') {
      const audDur = coerceDurationSec(rawAudDur, 0);
      if (audDur > 30) {
        return roundQuote(baseUnit * (audDur / 30.0));
      }
    }
    return roundQuote(baseUnit);
  }
  if (modality === 'image') {
    if (isDashScopeImageModel(normalizedSpec)) {
      const unitDs = ESTIMATED_TARIFF_CNY.dashscopeImagePerImg;
      const bareImg = (mspec.includes(':') ? mspec.split(':')[1] : mspec)
        .trim()
        .replace(/_/g, '-');
      let multDs = 1;
      if (isQwenImage30ProModel(normalizedSpec) || bareImg.startsWith('qwen-image')) {
        multDs = 1;
      } else {
        let enableSeqDs =
          coerceParamBool(p.enable_sequential) ||
          ['auto', 'true', 'enabled'].includes(
            String(p.sequential_image_generation ?? '')
              .trim()
              .toLowerCase(),
          );
        const seqOptObj =
          p.sequential_image_generation_options &&
          typeof p.sequential_image_generation_options === 'object' &&
          !Array.isArray(p.sequential_image_generation_options)
            ? (p.sequential_image_generation_options as Record<string, unknown>)
            : null;
        const rawCntDs =
          p.n ?? p.image_count ?? p.sequential_count ?? seqOptObj?.max_images;
        const count = Math.trunc(numericParam(rawCntDs));
        const parsedCntDs = count > 1 ? Math.min(8, count) : 1;
        if (
          parsedCntDs > 1 &&
          (enableSeqDs ||
            'sequential_count' in p ||
            'sequential_image_generation_options' in p)
        ) {
          enableSeqDs = true;
        }
        if (enableSeqDs) {
          multDs = parsedCntDs > 1 ? Math.max(2, Math.min(8, parsedCntDs)) : 4;
        } else if (parsedCntDs > 1) {
          multDs = Math.min(4, parsedCntDs);
        } else {
          multDs = 1;
        }
      }
      return roundQuote(unitDs * multDs);
    }

    const size = String(p.size || p.resolution || '2K').toUpperCase();
    const unit = ESTIMATED_TARIFF_CNY.seedreamPerImg[seedreamTier(mspec)][is4kImageSize(size) ? 1 : 0];
    const options = p.sequential_image_generation_options;
    const seqOpt = options && typeof options === 'object' && Object.keys(options).length === 0
      ? p.sequential_count
      : options || p.sequential_count;
    let mult = 1;
    if (typeof seqOpt === 'object' && seqOpt !== null && 'max_images' in seqOpt) {
      const count = Math.trunc(numericParam(seqOpt.max_images));
      if (count > 1) mult = Math.min(10, count);
    } else if (typeof seqOpt === 'number' && Number.isInteger(seqOpt)) {
      // Unlike options.max_images, a bare count is only accepted as a JSON integer.
      mult = Math.max(1, Math.min(10, seqOpt));
    }
    if (coerceParamBool(p.layer_decomposition)) {
      const isSr50 = isSeedream50ProModel(mspec) || isSeedream50FlashModel(mspec);
      const layerOpts =
        p.layer_decomposition_options &&
        typeof p.layer_decomposition_options === 'object' &&
        !Array.isArray(p.layer_decomposition_options)
          ? (p.layer_decomposition_options as Record<string, unknown>)
          : null;
      const layerCount = Math.trunc(numericParam(layerOpts?.max_images ?? p.layer_max_images ?? p.max_images));
      const layerMult = isSr50 ? 17 : layerCount >= 2 ? Math.min(100, layerCount) : 10;
      mult = Math.max(mult, layerMult);
    }
    return roundQuote(unit * mult);
  }
  if (modality === 'video') {
    // Estimate persisted inputs the way core/pricing.py reads them. Clamping to
    // the current UI options would change the tier for older nodes.
    const draft = coerceParamBool(p.is_draft === undefined ? p.draft : p.is_draft);
    const resStr = String(p.resolution || '720p').trim().toLowerCase();
    const hasExplicitDur =
      p.duration !== undefined && p.duration !== null && String(p.duration).trim() !== '';
    const drive = numericParam(p.audio_drive_duration);
    const mode = String(p.omni_reference_task_type || p.video_mode || '').trim().toLowerCase();
    const rawAudioDur = drive > 0 ? (mode === 'first_last' ? undefined : Math.ceil(drive))
      : p.duration_sec || p.audio_duration || p.estimated_duration;
    const hasRawAudioDur =
      rawAudioDur !== undefined && rawAudioDur !== null && String(rawAudioDur).trim() !== '';

    if (isWan22S2vModel(normalizedSpec)) {
      // S2V bills fractional seconds from the driving audio before node duration.
      const raw = 'audio_drive_duration' in p ? p.audio_drive_duration || 5 : rawAudioDur || p.duration;
      const seconds = numericParam(raw);
      const dur = Math.max(1, Math.min(20,
        seconds > 0 ? seconds : coerceDurationSec(raw, 5),
      ));
      const rate =
        draft || resStr.includes('480')
          ? ESTIMATED_TARIFF_CNY.wan22S2vPerSec['480p']
          : ESTIMATED_TARIFF_CNY.wan22S2vPerSec['720p'];
      return roundQuote(rate * dur);
    }

    if (isHappyWanVideoModel(normalizedSpec) || isWan30VideoModel(normalizedSpec)) {
      const isPrime = mspec.includes('prime');
      const maxWanDur = isWan30VideoModel(normalizedSpec) ? 30 : 45;
      let dur = 5;
      if (hasExplicitDur) {
        const rawDStr = String(p.duration).trim().toLowerCase();
        dur =
          rawDStr === '-1' || rawDStr === 'auto' || rawDStr === 'adaptive'
            ? 5
            : Math.max(2, Math.min(maxWanDur, coerceDurationSec(p.duration, 5)));
      } else if (hasRawAudioDur) {
        dur = Math.max(2, Math.min(maxWanDur, coerceDurationSec(rawAudioDur, 5)));
      }
      const tierRates = isPrime
        ? ESTIMATED_TARIFF_CNY.bailianWanPerSec.prime
        : ESTIMATED_TARIFF_CNY.bailianWanPerSec.standard;
      let rate: number = tierRates['720p'];
      if (draft || resStr === '480p') {
        rate = tierRates['480p'];
      } else if (resStr === '1080p' || resStr === '4k') {
        rate = tierRates['1080p'];
      }
      return roundQuote(rate * dur);
    }

    const highResolution = /1080|2k|4k/.test(resStr);
    const durationInput = hasExplicitDur ? p.duration : rawAudioDur;
    if (isMiniMaxHailuo23Model(normalizedSpec)) {
      const effDur = coerceDurationSec(durationInput, 6);
      const table = isMiniMaxHailuo23FastModel(normalizedSpec)
        ? ESTIMATED_TARIFF_CNY.minimaxHailuo23Clip.fast
        : ESTIMATED_TARIFF_CNY.minimaxHailuo23Clip.standard;
      if (highResolution) return table['1080p_6'];
      return effDur >= 8 ? table['768p_10'] : table['768p_6'];
    }

    if (isMiniMaxH3Model(normalizedSpec)) {
      const dur = Math.max(4, Math.min(15, coerceDurationSec(durationInput, 6)));
      const rate: number =
        draft || resStr.includes('480')
          ? ESTIMATED_TARIFF_CNY.minimaxH3PerSec['480p']
          : highResolution
            ? ESTIMATED_TARIFF_CNY.minimaxH3PerSec['2k']
            : ESTIMATED_TARIFF_CNY.minimaxH3PerSec['768p'];
      return roundQuote(rate * dur);
    }

    if (isKling45VideoModel(normalizedSpec)) {
      let dur = 5;
      if (hasExplicitDur) {
        dur = Math.max(3, Math.min(45, coerceDurationSec(p.duration, 5)));
      } else if (hasRawAudioDur) {
        dur = Math.max(3, Math.min(45, coerceDurationSec(rawAudioDur, 5)));
      }
      const isDraft45 = draft || resStr === '480p';
      const rate = isDraft45
        ? ESTIMATED_TARIFF_CNY.kling45PerSec['480p']
        : ESTIMATED_TARIFF_CNY.kling45PerSec['1080p'];
      return roundQuote(rate * dur);
    }

    if (isKlingVideoModel(normalizedSpec)) {
      let dur = 5;
      if (hasExplicitDur) {
        dur = Math.max(3, Math.min(15, coerceDurationSec(p.duration, 5)));
      } else if (hasRawAudioDur) {
        dur = Math.max(3, Math.min(15, coerceDurationSec(rawAudioDur, 5)));
      }
      const rawMode = String(p.kling_mode || p.mode || '').trim().toLowerCase();
      const isPro = rawMode === 'pro' || (rawMode !== 'std' && highResolution);
      const sound = String(p.sound ?? '').trim().toLowerCase();
      const hasSound = sound
        ? ['on', 'true', '1', 'yes', 'native'].includes(sound)
        : String(p.generate_audio ?? '').trim() === '' || coerceParamBool(p.generate_audio);
      const rates = isKlingOmniVideoModel(normalizedSpec)
        ? ESTIMATED_TARIFF_CNY.klingV3OmniPerSec
        : ESTIMATED_TARIFF_CNY.klingV3PerSec;
      const rate = isPro
        ? hasSound
          ? rates.proSound
          : rates.proSilent
        : hasSound
          ? rates.stdSound
          : rates.stdSilent;
      return roundQuote(rate * dur);
    }

    return quoteSeedance(mspec, p, resStr, durationInput, draft);
  }
  return 0;
}

export const estimateFrontendNodeCostCny = estimateGenerationCostCny;

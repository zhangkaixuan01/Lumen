import {
  isMiniMaxMusicModel, isMiniMaxSpeechModel, isVoiceCloneAudioModel, isSeedAudio15Model,
  isVolcengineIcl20Model, isCosyVoiceAudioModel, isQwen3TtsVcModel,
} from './names';
import { tryNormalizeNodeModel } from './normalization';

/* ==========================================================================
   7. Director-Prompt -> Verbatim Spoken-Script Extractor
      (Exact 1:1 mirror of `backend/app/services/tts_prompt_sanitizer.py`)
   ========================================================================== */

const TTS_QUOTED_SPAN_RE =
  /“([^”]{1,2000})”|「([^」]{1,2000})」|『([^』]{1,2000})』|"([^"\r\n]{1,2000})"/g;

const TTS_SEEDANCE_INLINE_SPEECH_RE = /\{[^{}\r\n]{1,120}\+\{([^{}]{1,1000})\}\}/g;

const TTS_AT_AUDIO_REF_RE =
  /@(?:音频|视频|Audio|Video)\s*\d+|(?:参考|借鉴|沿用|使用|复刻|克隆|模仿)\s*@[A-Za-z0-9_\u4e00-\u9fff-]{1,32}/i;

const TTS_DIRECTOR_TIMBRE_CUE_RE =
  /(?:(?:音色|声线|嗓音)\s*(?:严格)?(?:参考|借鉴|沿用|保持|对齐|一致|复刻|克隆)|(?:只|仅)(?:借鉴|参考|保留|提取)[^。！？!?\r\n]{0,16}(?:音色|声线|嗓音)|参考\s*(?:上传|原片|原|所给|上述|该|这段)?(?:音频|原声|干声|录音|样本|人声|视频|片段)[^。！？!?\r\n“”"「」『』]{0,28}(?:音色|声线|嗓音))/i;

const TTS_SPEECH_MANNER_CUE_RE =
  /(?:以|用|带着|按|保持)[^“”"「」『』\r\n]{1,90}(?:语气|口吻|语调|语速|嗓音|童声|男声|女声|音色|情绪)[^“”"「」『』\r\n]{0,40}(?:说|道|喊|问|宣布|开口|念|朗读|读出|讲|唱|吼|嚷|叹|低语|嘀咕)\s*[：:]?/;

const TTS_RECORDING_META_CUE_RE =
  /(?:无配乐|不加背景音乐|无背景音乐|无背景音|无\s*BGM|无伴奏|无环境杂音|无混响|只有(?:干净|清晰)(?:的)?(?:人声|干声|童声|男声|女声|口播)|干净干声|纯干声|纯人声干声|重音(?:轻)?落在|句间(?:只)?留[^，,。；;]{0,12}气口|不要(?:带)?哭腔|去掉(?:剧烈)?哭腔)/i;

const TTS_META_QUOTE_PREFIX_RE =
  /(?:重音(?:轻)?落在|强调|突出(?:关键词)?|不要(?:念|读|说)|勿(?:念|读|说)|禁(?:念|读|说)|避免(?:念出)?|关键词(?:为|是)?)\s*[：:]?\s*$/;

const TTS_CHAINED_QUOTE_GLUE_RE = /^[\s、，,和与及或/]+$/;

const TTS_CHAINED_DIALOGUE_GLUE_RE = /^[\s、，,。；;！？!?…—\-]+$/;

const TTS_DESCRIPTIVE_QUOTE_PREFIX_RE =
  /(?:像|如同?|仿佛|好似|类似|所谓|名为|叫做|称为)\s*$/;

const TTS_DESCRIPTIVE_QUOTE_SUFFIX_RE =
  /^\s*(?:一样|一般|似的|般|的?(?:风格|感觉|质感|腔调|口吻))/;

const TTS_SPEECH_VERB_PREFIX_RE =
  /(?:说|说道|喊|喊道|大吼|怒吼|吼|吼道|嚷|嚷道|喝问|质问|追问|反问|问|问道|宣布|开口(?:说)?|念(?:道|出)?|朗读|读出|讲(?:述|道)?|唱(?:道|出)?|叹(?:气|道)|嘀咕|低语|轻声(?:说)?|冷笑(?:道)?|哽咽(?:道)?|咆哮(?:道)?|呢喃|喃喃(?:道)?|回应|回答|补一句|接着(?:说)?|台词(?:内容)?(?:为|是|逐字为|逐字是)?)\s*[：:]?\s*$/;

const TTS_COLON_INTRO_PREFIX_RE = /[：:]\s*$/;

const TTS_UNQUOTED_AT_AUDIO_PREFIX_RE =
  /^\s*(?:参考\s*)?[^。！？!?\r\n]{0,80}(?:@(?:音频|视频|Audio|Video)\s*\d+|(?:参考|借鉴|沿用|使用|复刻|克隆)\s*@[A-Za-z0-9_\u4e00-\u9fff-]{1,32})[^：:\r\n]{0,90}(?:说|说道|喊|问|宣布|念|朗读|唱|吼|嚷|台词(?:内容)?(?:为|是)?)\s*[：:]\s*([\s\S]+?)\s*$/i;

const TTS_TRAILING_RECORDING_CLAUSE_RE =
  /[；;。！？!?][”"」』]?\s*(?:(?:只有(?:干净|清晰)[^。；;\r\n]{0,20}|干净干声|纯干声)[，,、\s]*)?(?:无配乐|不加背景音乐|无背景音乐|无背景音|无\s*BGM)(?:[、，,\s]*无其他声音)?[。！!]?\s*$/i;

const TTS_TERMINAL_PUNCT_CHARS = new Set([...'。！？!?…；;，,、：:.']);

const TTS_ASCII_ALNUM_RE = /^[A-Za-z0-9]/;

function joinTtsDialoguePieces(pieces: string[]): string {
  const cleaned: string[] = [];
  for (const p of pieces) {
    const s = p.trim();
    if (s) cleaned.push(s);
  }
  if (cleaned.length === 0) return '';
  if (cleaned.length === 1) return cleaned[0];
  const buf: string[] = [];
  for (let idx = 0; idx < cleaned.length; idx += 1) {
    const seg = cleaned[idx];
    if (idx > 0) {
      const prev = buf[buf.length - 1];
      const lastChar = prev[prev.length - 1] ?? '';
      const bothAscii =
        lastChar.length > 0 && lastChar.charCodeAt(0) < 128 && TTS_ASCII_ALNUM_RE.test(seg);
      if (!TTS_TERMINAL_PUNCT_CHARS.has(lastChar)) {
        buf.push(bothAscii ? ', ' : '，');
      } else if (bothAscii) {
        buf.push(' ');
      }
    }
    buf.push(seg);
  }
  return buf.join('');
}

/**
 * Extract pure spoken dialogue when `rawPrompt` is an LLM / Seed Audio 1.5 director prompt.
 * Guarantees zero false-positive mangling on normal spoken lines, tutorials, or audiobook
 * narration containing quotation marks.
 */
export function extractSpokenScriptForVerbatimTts(
  rawPrompt: string | null | undefined,
): { text: string; wasExtracted: boolean } {
  const text = (rawPrompt ?? '').trim();
  if (!text) {
    return { text: '', wasExtracted: false };
  }

  // 1. Seedance inline speech blocks `{lang+style+role+{dialogue}}`
  const seedanceMatches = Array.from(text.matchAll(TTS_SEEDANCE_INLINE_SPEECH_RE))
    .map((m) => (m[1] ?? '').trim())
    .filter(Boolean);
  if (seedanceMatches.length > 0) {
    const joinedSd = joinTtsDialoguePieces(seedanceMatches);
    if (joinedSd && joinedSd !== text) {
      return { text: joinedSd, wasExtracted: true };
    }
  }

  // 2. Quoted dialogue inside director-framed prompt
  const matches = Array.from(text.matchAll(TTS_QUOTED_SPAN_RE));
  if (matches.length > 0) {
    const outsideParts: string[] = [];
    let cursor = 0;
    for (const m of matches) {
      const start = m.index ?? 0;
      const end = start + m[0].length;
      outsideParts.push(text.slice(cursor, start));
      outsideParts.push(' ');
      cursor = end;
    }
    outsideParts.push(text.slice(cursor));
    const outsideText = outsideParts.join('');

    const hasAtAudio = TTS_AT_AUDIO_REF_RE.test(outsideText);
    const hasDirectorTimbre = TTS_DIRECTOR_TIMBRE_CUE_RE.test(outsideText);
    const hasMannerAndMeta =
      TTS_SPEECH_MANNER_CUE_RE.test(outsideText) && TTS_RECORDING_META_CUE_RE.test(outsideText);
    const isDirectorPrompt = hasAtAudio || hasDirectorTimbre || hasMannerAndMeta;

    if (isDirectorPrompt) {
      const speechVerbPieces: string[] = [];
      const nonMetaPieces: string[] = [];
      let prevWasMeta = false;
      let prevWasSpeech = false;
      let sawSpeechIntro = false;
      let prevEnd = -1;

      for (const m of matches) {
        const inner = ([m[1], m[2], m[3], m[4]].find((g) => g !== undefined) ?? '').trim();
        if (!inner) continue;
        const start = m.index ?? 0;
        const end = start + m[0].length;
        const between = prevEnd >= 0 ? text.slice(prevEnd, start) : text.slice(0, start);
        const prefixWindow = text.slice(Math.max(0, start - 32), start);
        const suffixWindow = text.slice(end, Math.min(text.length, end + 16));

        const isChainedMeta =
          prevWasMeta && prevEnd >= 0 && TTS_CHAINED_QUOTE_GLUE_RE.test(between);
        const isDirectMeta = TTS_META_QUOTE_PREFIX_RE.test(prefixWindow);

        if (isDirectMeta || isChainedMeta) {
          prevWasMeta = true;
          prevWasSpeech = false;
          prevEnd = end;
          continue;
        }

        prevWasMeta = false;
        const isSpeechIntro = TTS_SPEECH_VERB_PREFIX_RE.test(prefixWindow);
        const isDescriptive =
          !isSpeechIntro &&
          (TTS_DESCRIPTIVE_QUOTE_PREFIX_RE.test(prefixWindow) ||
            TTS_DESCRIPTIVE_QUOTE_SUFFIX_RE.test(suffixWindow));
        if (isDescriptive) {
          prevWasSpeech = false;
          prevEnd = end;
          continue;
        }

        const isFollowupSpeech =
          sawSpeechIntro &&
          (TTS_COLON_INTRO_PREFIX_RE.test(prefixWindow) ||
            (prevWasSpeech && prevEnd >= 0 && TTS_CHAINED_DIALOGUE_GLUE_RE.test(between)));

        prevEnd = end;
        nonMetaPieces.push(inner);
        if (isSpeechIntro || isFollowupSpeech) {
          sawSpeechIntro = true;
          prevWasSpeech = true;
          speechVerbPieces.push(inner);
        } else {
          prevWasSpeech = false;
        }
      }

      const chosen = speechVerbPieces.length > 0 ? speechVerbPieces : nonMetaPieces;
      const joined = joinTtsDialoguePieces(chosen);
      if (joined && joined !== text) {
        return { text: joined, wasExtracted: true };
      }
    }
  }

  // 3. Unquoted `@音频1 ... 说：...` fallback
  const unquotedMatch = TTS_UNQUOTED_AT_AUDIO_PREFIX_RE.exec(text);
  if (unquotedMatch) {
    let body = (unquotedMatch[1] ?? '').trim();
    body = body.replace(TTS_TRAILING_RECORDING_CLAUSE_RE, '').trim();
    if (body && body !== text) {
      return { text: body, wasExtracted: true };
    }
  }

  return { text, wasExtracted: false };
}

const NON_VERBATIM_SEED10_PURPOSES = new Set([
  'music',
  'song',
  'sfx',
  'bgm',
  'sound_effect',
  'separate',
  'split',
  'stem',
  'stems',
  'dubbing',
  'dub',
  'translate_dub',
]);

// Spoken generation still needs text for instruction-based models such as Seed
// Audio 1.5. The absence of verbatim TTS does not make the prompt optional.
export function isSpokenAudioRequest(model: string, params: Record<string, unknown>): boolean {
  if (isMiniMaxSpeechModel(model)) return true;
  return !isMiniMaxMusicModel(model) && [params.purpose, params.audio_task_type].every(
    value => !NON_VERBATIM_SEED10_PURPOSES.has(String(value ?? '').trim().toLowerCase()),
  );
}

const MINIMAX_TTS_PARALINGUISTIC_TAG_RE =
  /<#\d+(?:\.\d+)?#>|\((?:laughs|chuckle|coughs|clear-throat|groans|breath|pant|inhale|exhale|gasps|sniffs|sighs|snorts|burps|lip-smacking|humming|hissing|emm|whistles|sneezes|crying|applause|yawns)\)/gi;

export function stripMiniMaxTtsTags(rawText: string | null | undefined): string {
  const s = String(rawText ?? '');
  if (!s) return '';
  return s
    .replace(MINIMAX_TTS_PARALINGUISTIC_TAG_RE, '')
    .replace(/[ \t]{2,}/g, ' ')
    .trim();
}

export function isVerbatimTtsAudioTarget(
  canonicalModel: string,
  purpose?: string | null,
): boolean {
  const normModel = String(canonicalModel ?? '').trim();
  if (!normModel) return false;
  if (
    isVoiceCloneAudioModel(normModel) ||
    isMiniMaxSpeechModel(normModel) ||
    normModel.toLowerCase() === 'deepseek:deepseek-tts'
  ) {
    return true;
  }
  const normalizedAudioModel = tryNormalizeNodeModel('audio', normModel) ?? normModel;
  if (isMiniMaxSpeechModel(normalizedAudioModel)) {
    return true;
  }
  if (normalizedAudioModel === 'volcengine:seed-audio-1.0') {
    const normPurpose = String(purpose ?? '').trim().toLowerCase();
    return !NON_VERBATIM_SEED10_PURPOSES.has(normPurpose);
  }
  return false;
}

const REVERSIBLE_AUDIO_PROMPT_CACHE_LIMIT = 200;
const reversibleAudioPromptCache = new Map<
  string,
  { directorPrompt: string; extractedScript: string }
>();

function setReversibleAudioPromptCache(
  key: string,
  entry: { directorPrompt: string; extractedScript: string },
): void {
  if (!key) return;
  if (reversibleAudioPromptCache.has(key)) {
    reversibleAudioPromptCache.delete(key);
  } else if (reversibleAudioPromptCache.size >= REVERSIBLE_AUDIO_PROMPT_CACHE_LIMIT) {
    const oldestKey = reversibleAudioPromptCache.keys().next().value;
    if (oldestKey !== undefined) {
      reversibleAudioPromptCache.delete(oldestKey);
    }
  }
  reversibleAudioPromptCache.set(key, entry);
}

export function resolveAudioPromptForModelSwitch(
  cacheKey: string,
  nextCanonicalModel: string,
  nextPurpose: string | null | undefined,
  currentPrompt: string,
): { nextPrompt: string; action: 'extracted' | 'restored' | 'unchanged' } {
  const key = String(cacheKey ?? '').trim();
  const prevCached = key ? reversibleAudioPromptCache.get(key) : undefined;

  if (isVerbatimTtsAudioTarget(nextCanonicalModel, nextPurpose)) {
    if (!currentPrompt.trim()) {
      return { nextPrompt: currentPrompt, action: 'unchanged' };
    }
    const isTargetMiniMaxSpeech = isMiniMaxSpeechModel(nextCanonicalModel);
    const extracted = extractSpokenScriptForVerbatimTts(currentPrompt);
    const candidateText = extracted.wasExtracted && extracted.text ? extracted.text : currentPrompt;
    const sanitizedText = isTargetMiniMaxSpeech
      ? candidateText
      : stripMiniMaxTtsTags(candidateText);
    if (sanitizedText && sanitizedText !== currentPrompt) {
      const directorPrompt =
        prevCached && currentPrompt.trim() === prevCached.extractedScript.trim()
          ? prevCached.directorPrompt
          : currentPrompt;
      setReversibleAudioPromptCache(key, {
        directorPrompt,
        extractedScript: sanitizedText,
      });
      return { nextPrompt: sanitizedText, action: 'extracted' };
    }
    return { nextPrompt: currentPrompt, action: 'unchanged' };
  }

  if (prevCached) {
    if (currentPrompt.trim() === prevCached.extractedScript.trim()) {
      return { nextPrompt: prevCached.directorPrompt, action: 'restored' };
    }
    if (key) {
      reversibleAudioPromptCache.delete(key);
    }
  }
  return { nextPrompt: currentPrompt, action: 'unchanged' };
}

/** The server performs the final check after replacing dynamic card labels. */
export function audioLengthWarning(model: string, prompt = '', purpose?: string, sanitized = false): string {
  if (prompt.length <= 3000) return '';
  const id = tryNormalizeNodeModel('audio', model) ?? model;
  const seed15 = isSeedAudio15Model(id);
  if (seed15 && (purpose === 'dubbing' || prompt.includes('@'))) return '';
  const limit = isVolcengineIcl20Model(id) || id === 'volcengine:seed-audio-1.0' ? 3000
    : isQwen3TtsVcModel(id) || isCosyVoiceAudioModel(id) || id === 'deepseek:deepseek-tts' ? 5000
    : seed15 || isMiniMaxSpeechModel(id) ? 10000 : 0;
  if (!limit || prompt.length <= limit) return '';
  const text = sanitized ? prompt.trim() : resolveAudioPromptForModelSwitch('', id, purpose, prompt).nextPrompt.trim();
  if (text.startsWith('@') && isVerbatimTtsAudioTarget(id, purpose)) return '';
  const count = Array.from(text).length;
  if (count <= limit) return '';
  const action = isVerbatimTtsAudioTarget(id, purpose) ? '单次朗读' : '单次输入';
  return action + '最多 ' + limit + ' 字符，当前 ' + count + ' 字符，请拆分后重试';
}

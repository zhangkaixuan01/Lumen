export function isQwenImage30ProModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('qwen-image-3.0') ||
    low.includes('qwen-image-3-0') ||
    low.includes('qwenimage3.0') ||
    low.includes('qwenimage-3') ||
    low === 'qwen-image' ||
    low === 'dashscope:qwen-image'
  );
}

export function isWan27ImageProModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('wan2.7-image') ||
    low.includes('wan-2.7-image') ||
    low.includes('wan2-7-image') ||
    low.includes('wan-2-7-image') ||
    low.includes('wan27-image') ||
    low === 'wan2.7' ||
    low === 'wan-2.7'
  );
}

export function isDashScopeImageModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase();
  return (
    isQwenImage30ProModel(rawModel) ||
    isWan27ImageProModel(rawModel) ||
    low.startsWith('dashscope:') ||
    low.startsWith('bailian:')
  );
}

export function isSeedream50ProModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isDashScopeImageModel(rawModel)) return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedream-5-0-pro') ||
    low.includes('doubao-seedream-5.0-pro') ||
    low.includes('seedream-5-0-pro') ||
    low.includes('seedream-5.0-pro') ||
    low === 'seedream-pro' ||
    low === 'pro'
  );
}

export function isSeedream50FlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isDashScopeImageModel(rawModel)) return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedream-5-0-flash') ||
    low.includes('doubao-seedream-5.0-flash') ||
    low.includes('seedream-5-0-flash') ||
    low.includes('seedream-5.0-flash') ||
    low === 'seedream-flash' ||
    low === 'flash' ||
    low === 'lite' ||
    low === 'fast'
  );
}

export function isHappyWanVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return low.includes('happywan') || low.includes('happy-wan');
}

export function isWan30VideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('wan3.0') ||
    low.includes('wan-3.0') ||
    low.includes('wan3-0') ||
    low.includes('wan-3-0') ||
    low.includes('wan30')
  );
}

export function isWan22S2vModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  const bare = low.includes(':') ? low.split(':').slice(1).join(':') : low;
  return (
    low.includes('wan2.2-s2v') ||
    low.includes('wan-2.2-s2v') ||
    low.includes('wan2-2-s2v') ||
    low.includes('wan-2-2-s2v') ||
    low.includes('wan22-s2v') ||
    low.includes('wan-s2v') ||
    bare === 's2v'
  );
}

export function isDashScopeVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase();
  if (
    isQwenImage30ProModel(rawModel) ||
    isWan27ImageProModel(rawModel) ||
    isQwen3TtsVcModel(rawModel) ||
    isCosyVoiceAudioModel(rawModel) ||
    low.includes('qwen3.8-omni')
  ) {
    return false;
  }
  return (
    isHappyWanVideoModel(rawModel) ||
    isWan30VideoModel(rawModel) ||
    isWan22S2vModel(rawModel) ||
    low.startsWith('dashscope:') ||
    low.startsWith('bailian:')
  );
}

export function isMiniMaxH3Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    compact.includes('minimax-h3') ||
    compact.includes('hailuo-h3') ||
    bare === 'h3'
  );
}

export function isMiniMaxHailuo23FastModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('hailuo-2.3-fast') ||
    compact.includes('hailuo-2-3-fast') ||
    compact.includes('hailuo2.3-fast') ||
    compact.includes('hailuo23-fast')
  );
}

export function isMiniMaxHailuo23Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('hailuo-2.3') ||
    compact.includes('hailuo-2-3') ||
    compact.includes('hailuo2.3') ||
    compact.includes('hailuo23')
  );
}

export function isMiniMaxVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase();
  if (
    isMiniMaxSpeechModel(rawModel) ||
    isMiniMaxMusicModel(rawModel) ||
    isMiniMaxM4Model(rawModel)
  ) {
    return false;
  }
  return (
    isMiniMaxH3Model(rawModel) ||
    isMiniMaxHailuo23Model(rawModel) ||
    low.startsWith('minimax:') ||
    low.startsWith('hailuo:')
  );
}

export function isKlingOmniVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return compact.includes('kling') && compact.includes('omni');
}

export function isKling45VideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('kling-4.5') ||
    compact.includes('kling-4-5') ||
    compact.includes('kling-v4.5') ||
    compact.includes('kling-v4-5') ||
    compact.includes('kling4.5') ||
    compact.includes('kling45')
  );
}

export function isKlingVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.startsWith('kling:') ||
    compact.includes('kling-v3') ||
    compact.includes('kling-3') ||
    compact.includes('kling3') ||
    isKlingOmniVideoModel(rawModel) ||
    isKling45VideoModel(rawModel)
  );
}

export function isSeedance26Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedance-2-6') ||
    low.includes('doubao-seedance-2.6') ||
    low.includes('seedance-2-6') ||
    low.includes('seedance-2.6') ||
    low.includes('seedance2.6') ||
    low.includes('seedance26')
  );
}

export function isSeedance25FlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedance-2-5-flash') ||
    low.includes('seedance-2-5-flash') ||
    low.includes('seedance-2.5-flash')
  );
}

export function isSeedance20Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedance-2-0') ||
    low.includes('seedance-2-0') ||
    low.includes('seedance-2.0')
  );
}

export function isSeedance25FlagshipModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (
    isDashScopeVideoModel(rawModel) ||
    isMiniMaxVideoModel(rawModel) ||
    isKlingVideoModel(rawModel) ||
    isSeedance26Model(rawModel) ||
    isSeedance25FlashModel(rawModel) ||
    isSeedance20Model(rawModel)
  ) {
    return false;
  }
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('seedance-2-5') ||
    low.includes('seedance-2.5') ||
    low.startsWith('volcengine:ep-') ||
    low.startsWith('ep-') ||
    low === 'pro' ||
    low === 'seedance'
  );
}

export function isSeedanceFlagshipModel(rawModel?: unknown): boolean {
  return isSeedance25FlagshipModel(rawModel) || isSeedance26Model(rawModel);
}

export function isSeedanceVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (
    isDashScopeVideoModel(rawModel) ||
    isMiniMaxVideoModel(rawModel) ||
    isKlingVideoModel(rawModel)
  ) {
    return false;
  }
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    isSeedance25FlagshipModel(rawModel) ||
    isSeedance26Model(rawModel) ||
    isSeedance25FlashModel(rawModel) ||
    isSeedance20Model(rawModel) ||
    low.startsWith('volcengine:') ||
    low.startsWith('ark:') ||
    low.startsWith('ep-') ||
    low.includes('seedance')
  );
}

export function isMiniMaxSpeechTurboModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('speech-2.8-turbo') ||
    bare.startsWith('speech-2-8-turbo') ||
    bare.startsWith('speech2.8-turbo') ||
    bare.includes('speech-2.8-turbo') ||
    bare.includes('speech-2-8-turbo')
  );
}

export function isMiniMaxSpeechHdModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isMiniMaxSpeechTurboModel(rawModel)) return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('speech-2.8-hd') ||
    bare.startsWith('speech-2-8-hd') ||
    bare.startsWith('speech2.8-hd') ||
    bare === 'speech-2.8' ||
    bare === 'speech-2-8' ||
    bare.includes('speech-2.8-hd')
  );
}

export function isMiniMaxSpeechModel(rawModel?: unknown): boolean {
  return isMiniMaxSpeechHdModel(rawModel) || isMiniMaxSpeechTurboModel(rawModel);
}

export function isMiniMaxMusicModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare === 'music-3.0' ||
    bare === 'music-3-0' ||
    bare === 'music3.0' ||
    bare === 'music-3' ||
    bare === 'minimax-music-3.0' ||
    bare === 'minimax-music' ||
    bare.includes('music-3.0') ||
    bare.includes('music-3-0')
  );
}

export function isQwen3TtsVcModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('qwen3-tts-vc') ||
    bare.startsWith('qwen-tts-vc') ||
    bare === 'qwen3-tts' ||
    bare === 'qwen-vc' ||
    bare.includes('qwen3-tts-vc')
  );
}

export function isCosyVoiceV3FlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('cosyvoice-v3-flash') ||
    bare === 'cosyvoice-flash' ||
    bare === 'cosyvoice3-flash' ||
    bare.includes('cosyvoice-v3-flash')
  );
}

export function isCosyVoiceV3PlusModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isCosyVoiceV3FlashModel(rawModel)) return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('cosyvoice-v3-plus') ||
    bare === 'cosyvoice-v3' ||
    bare === 'cosyvoice-plus' ||
    bare === 'cosyvoice3-plus' ||
    bare.includes('cosyvoice-v3')
  );
}

export function isCosyVoiceAudioModel(rawModel?: unknown): boolean {
  return isCosyVoiceV3PlusModel(rawModel) || isCosyVoiceV3FlashModel(rawModel);
}

export function isVolcengineIcl20Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare === 'seed-icl-2.0' ||
    bare === 'seed-icl-2-0' ||
    bare === 'seed-icl' ||
    bare === 'icl-2.0' ||
    bare === 'icl-2-0' ||
    bare === 'icl2.0' ||
    bare === 'icl2' ||
    bare.includes('seed-icl-2') ||
    bare.includes('doubao-icl-2')
  );
}

export function isVoiceCloneAudioModel(rawModel?: unknown): boolean {
  return (
    isQwen3TtsVcModel(rawModel) ||
    isCosyVoiceV3PlusModel(rawModel) ||
    isCosyVoiceV3FlashModel(rawModel) ||
    isVolcengineIcl20Model(rawModel)
  );
}

export function isSeedAudio15Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const trimmed = rawModel.trim().toLowerCase();
  if (!trimmed) return false;
  const compact = trimmed.replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  if (bare.startsWith('ep-')) {
    return !compact.includes(':') || compact.startsWith('volcengine:');
  }
  if (
    bare === '1.5' ||
    bare === '1-5' ||
    bare === 'audio-1.5' ||
    bare === 'audio-1-5' ||
    bare === 'seedaudio15' ||
    bare === 'seedaudio1.5' ||
    bare === 'seedaudio-1-5' ||
    bare === 'seedaudio-1.5' ||
    bare === 'seed-audio-1-5' ||
    bare === 'seed-audio-1.5' ||
    bare === 'doubao-seed-audio-1-5' ||
    bare === 'doubao-seed-audio-1.5'
  ) {
    return true;
  }
  return (
    bare.includes('seed-audio-1-5') ||
    bare.includes('seed-audio-1.5') ||
    bare.includes('seedaudio1.5') ||
    bare.includes('seedaudio-1-5') ||
    bare.includes('seedaudio-1.5') ||
    bare.includes('seedaudio15')
  );
}

export function isDoubaoSeedEvolvingModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return compact.includes('doubao-seed-evolving') || compact.includes('seed-evolving');
}

export function isQwen38OmniFlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('qwen3.8-omni') ||
    compact.includes('qwen-3.8-omni') ||
    compact.includes('qwen3-8-omni')
  );
}

export function isMiniMaxM4Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return compact.includes('minimax-m4') || bare === 'm4';
}

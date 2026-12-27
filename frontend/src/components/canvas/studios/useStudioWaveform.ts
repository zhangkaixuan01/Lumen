import { useEffect, useState } from 'react';

// Avoid decoding long tracks or large, range-only media into a second full
// PCM buffer just to draw the scrubber. Seeking always works without peaks.
const MAX_SECONDS = 300;
const MAX_BYTES = 12 * 1024 * 1024;

export function samplePeaks(buffer: Pick<AudioBuffer, 'length' | 'numberOfChannels' | 'getChannelData'>, bars = 96) {
  const count = Math.min(buffer.length, bars);
  const peaks = Array<number>(count).fill(0);
  for (let channel = 0; channel < buffer.numberOfChannels; channel++) {
    const samples = buffer.getChannelData(channel);
    for (let i = 0; i < count; i++) {
      const end = Math.floor((i + 1) * samples.length / count);
      let peak = peaks[i];
      for (let j = Math.floor(i * samples.length / count); j < end; j++) {
        peak = Math.max(peak, Math.abs(samples[j]));
      }
      peaks[i] = peak;
    }
  }
  return peaks.map(value => Math.min(100, Math.max(2, Math.round(100 * value))));
}

async function loadPeaks(url: string, signal: AbortSignal) {
  const response = await fetch(url, { signal, credentials: 'same-origin' });
  const length = Number(response.headers.get('content-length'));
  if (!response.ok || !(length > 0 && length <= MAX_BYTES)) {
    await response.body?.cancel();
    return;
  }
  const bytes = await response.arrayBuffer();
  if (signal.aborted || !bytes.byteLength || bytes.byteLength > MAX_BYTES) return;
  const context = new OfflineAudioContext(1, 1, 8000);
  const decoded = await context.decodeAudioData(bytes);
  if (!signal.aborted && decoded.duration <= MAX_SECONDS) return samplePeaks(decoded);
}

export function useStudioWaveform(url: string, key: string) {
  const [metadataKey, setMetadataKey] = useState('');
  const [preview, setPreview] = useState<{ key: string; peaks: number[] }>();
  const eligible = !!url && metadataKey === key;
  useEffect(() => {
    if (!eligible || preview?.key === key || typeof OfflineAudioContext === 'undefined') return;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12_000);
    void loadPeaks(url, controller.signal).then(peaks => {
      if (!controller.signal.aborted && peaks?.length) setPreview({ key, peaks });
    }).catch(() => {
      // Non-CORS media can still play through the native audio element.
    }).finally(() => clearTimeout(timeout));
    return () => { clearTimeout(timeout); controller.abort(); };
  }, [eligible, key, preview?.key, url]);
  return {
    peaks: eligible && preview?.key === key ? preview.peaks : undefined,
    observeDuration: (duration: number) => setMetadataKey(duration > 0 && duration <= MAX_SECONDS ? key : ''),
  };
}

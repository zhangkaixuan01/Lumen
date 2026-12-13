import { getOrCreateDevSingleton } from '@/store/devSingleton';

const voiceAsrBag = getOrCreateDevSingleton<{ activeStopFn: (() => void) | null }>(
  'voiceAsrCoordinator:bag',
  () => ({ activeStopFn: null }),
);

export function claimActiveVoiceAsr(stopFn: () => void): void {
  const prev = voiceAsrBag.activeStopFn;
  voiceAsrBag.activeStopFn = stopFn;
  if (prev && prev !== stopFn) {
    try {
      prev();
    } catch {
      // ignore cleanup error from previous ASR session
    }
  }
}

export function releaseActiveVoiceAsr(stopFn: () => void): void {
  if (voiceAsrBag.activeStopFn === stopFn) {
    voiceAsrBag.activeStopFn = null;
  }
}

export function stopActiveVoiceAsrSession(): void {
  const prev = voiceAsrBag.activeStopFn;
  voiceAsrBag.activeStopFn = null;
  if (prev) {
    try {
      prev();
    } catch {
      // ignore cleanup error
    }
  }
}

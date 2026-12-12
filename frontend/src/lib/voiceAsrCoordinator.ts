let activeStopFn: (() => void) | null = null;

export function claimActiveVoiceAsr(stopFn: () => void): void {
  const prev = activeStopFn;
  activeStopFn = stopFn;
  if (prev && prev !== stopFn) {
    try {
      prev();
    } catch {
      // ignore cleanup error from previous ASR session
    }
  }
}

export function releaseActiveVoiceAsr(stopFn: () => void): void {
  if (activeStopFn === stopFn) {
    activeStopFn = null;
  }
}

export function stopActiveVoiceAsrSession(): void {
  const prev = activeStopFn;
  activeStopFn = null;
  if (prev) {
    try {
      prev();
    } catch {
      // ignore cleanup error
    }
  }
}

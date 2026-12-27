// Keep the implicit tail tied to the file, even when metadata is refined after loading.
export function clipDuration(raw: number, fallback: number): number {
  return Number.isFinite(raw) && raw > 0 ? raw : fallback;
}

export function updateTail(end: number, previousDuration: number, nextDuration: number): number {
  return end >= previousDuration ? nextDuration : Math.min(end, nextDuration);
}

/** Omit an untrimmed end. The server can decode to EOF without truncating the last frame/sample. */
export function clipRange(start: number, end: number, duration: number) {
  const limit = Math.round(duration * 1000);
  const first = Math.min(Math.max(0, Math.round(start * 1000)), Math.max(0, limit - 200));
  const last = Math.max(first + 200, Math.round(end * 1000));
  return { start_sec: first / 1000, ...(last < limit ? { end_sec: last / 1000 } : {}) };
}

export function clipSeconds(value: number): string {
  return String(Math.round(value * 1000) / 1000);
}

import { electStream } from './streamElection';

// HTTP/1.1 browsers typically allow six connections per origin. Leave room for
// the shared notification stream and at least one ordinary request. Streams
// keep their own auth and cursors. No canvas payload crosses a tab boundary.
type Lease = { release: () => void; queued: boolean };

async function takeSlot(
  index: number,
  signal: AbortSignal,
  queue: boolean,
  yieldStream: () => void,
): Promise<Lease | null> {
  return new Promise((resolve, reject) => {
    const options = queue ? { signal } : { ifAvailable: true };
    const name = 'lumen:canvas-sse:' + index;
    void navigator.locks.request(name, options, async lock => {
      if (!lock || signal.aborted) return resolve(null);
      // Only the last slot rotates, and only if other tabs are actually queued.
      // Closing or switching canvases releases all slots immediately.
      let timer: number | undefined;
      const held = new Promise<void>(release => {
        const stop = () => {
          window.clearInterval(timer);
          signal.removeEventListener('abort', stop);
          release();
        };
        signal.addEventListener('abort', stop, { once: true });
        if (index === 3) {
          timer = window.setInterval(() => {
            void navigator.locks.query().then(({ pending }) => {
              if (pending?.some(item => item.name === name)) yieldStream();
            }).catch(yieldStream);
          }, 3500);
        }
        resolve({ release: stop, queued: queue });
      });
      await held;
    }).catch(reject);
  });
}

// A cached document has an empty nextHopProtocol. The canvas bootstrap
// request is a better indication of the transport used by this API.
export function needsStreamLimit(
  origin: string,
  entries: Pick<PerformanceResourceTiming, 'name' | 'nextHopProtocol'>[],
  navigation?: string,
) {
  let protocol = navigation;
  for (const item of entries) {
    if (item.name.startsWith(origin + '/api/v1/') && item.nextHopProtocol) protocol = item.nextHopProtocol;
  }
  return !protocol || protocol.startsWith('http/1.');
}

function reserveByElection(signal: AbortSignal, yieldStream: () => void): Promise<Lease | null> {
  return new Promise(resolve => {
    if (signal.aborted) return resolve(null);
    const release = () => {
      signal.removeEventListener('abort', release);
      leave?.();
      resolve(null); // also wake a cancelled waiter
    };
    const leave = electStream('canvas', 4, (own, queued) => {
      if (own) resolve({ release, queued });
      else yieldStream();
    }, yieldStream);
    if (!leave) return resolve(null);
    signal.addEventListener('abort', release, { once: true });
  });
}

export async function reserveCanvasStream(signal: AbortSignal, yieldStream: () => void) {
  if (typeof window === 'undefined') return null;
  try {
    const [navigation] = performance.getEntriesByType('navigation') as PerformanceNavigationTiming[];
    const resources = performance.getEntriesByType('resource') as PerformanceResourceTiming[];
    if (!needsStreamLimit(location.origin, resources, navigation?.nextHopProtocol)) return null;
    if (!navigator.locks?.request || !navigator.locks.query) return reserveByElection(signal, yieldStream);
    for (let i = 0; i < 4 && !signal.aborted; i++) {
      const lease = await takeSlot(i, signal, false, yieldStream);
      if (lease) return lease;
    }
    if (!signal.aborted) return await takeSlot(3, signal, true, yieldStream);
  } catch {
    return reserveByElection(signal, yieldStream);
  }
  return null;
}

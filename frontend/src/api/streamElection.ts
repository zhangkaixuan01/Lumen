// Ordinary HTTP pages can use BroadcastChannel but lack Web Locks. Each
// contender announces only a temporary ticket. No session or canvas data is
// stored. A new contender waits for older tabs to answer before opening SSE.
export function electStream(
  name: string, capacity: number, changed: (own: boolean, waited: boolean) => void,
  rotate?: () => void,
): (() => void) | undefined {
  let channel: BroadcastChannel;
  try {
    channel = new BroadcastChannel('lumen:stream-slots:' + name);
  } catch {
    return;
  }
  if (typeof channel.postMessage !== 'function') {
    channel.close();
    return;
  }
  const ticket = Date.now() + '-' + Math.random().toString(36).slice(2);
  const peers = new Map<string, number>();
  let ready = false, closed = false, owner = false, waited = false;
  let rotation: number | undefined;
  const announce = (kind: 'join' | 'live' | 'leave') => channel.postMessage({ ticket, kind });
  const update = () => {
    if (!ready || closed) return;
    let rank = 0;
    for (const other of peers.keys()) if (other < ticket) rank++;
    const next = rank < capacity;
    if (!next) waited = true;
    if (rotate && rank === capacity - 1 && peers.size >= capacity) {
      rotation ??= window.setTimeout(rotate, 3500);
    } else {
      window.clearTimeout(rotation);
      rotation = undefined;
    }
    if (owner === next) return;
    owner = next;
    changed(owner, waited);
  };
  channel.onmessage = ({ data }) => {
    const other = data?.ticket;
    if (closed || typeof other !== 'string' || other === ticket || !/^\d{13}-[a-z0-9]{1,16}$/.test(other)) return;
    if (data.kind === 'leave') peers.delete(other);
    else if (data.kind === 'join' || data.kind === 'live') {
      peers.set(other, Date.now());
      if (data.kind === 'join') announce('live');
    } else return;
    update();
  };
  announce('join');
  const start = window.setTimeout(() => { ready = true; update(); }, 80);
  const heartbeat = window.setInterval(() => {
    const expired = Date.now() - 15_000;
    for (const [key, last] of peers) if (last < expired) peers.delete(key);
    announce('live');
    update();
  }, 3000);
  return () => {
    if (closed) return;
    closed = true;
    window.clearTimeout(start);
    window.clearTimeout(rotation);
    window.clearInterval(heartbeat);
    announce('leave');
    channel.close();
  };
}

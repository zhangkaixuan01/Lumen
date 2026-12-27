import { useEffect, useState } from 'react';

// Read wall time on resume instead of counting ticks. Background tabs can
// throttle the interval for minutes, including while a provider is rendering.
export function useGenerationNow(active: boolean) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!active) return;
    const tick = () => setNow(last => Math.max(last, Date.now()));
    tick();
    const timer = window.setInterval(tick, 1000);
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [active]);
  return now;
}

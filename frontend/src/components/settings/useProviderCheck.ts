import { useCallback, useLayoutEffect, useRef, useState } from 'react';

/** A response belongs to a single draft, including endpoint and authentication mode. */
export function useProviderCheck<Args extends unknown[], Result>(
  request: (...args: Args) => Promise<Result>,
  fallback: string,
  draft: readonly unknown[],
) {
  const seq = useRef(0);
  const previous = useRef(draft);
  const [result, setResult] = useState<Result | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const invalidate = useCallback(() => {
    seq.current++;
    setResult(null);
    setLoading(false);
    setError('');
  }, []);
  useLayoutEffect(() => {
    if (draft.some((value, index) => !Object.is(previous.current[index], value))) {
      invalidate();
    }
    previous.current = draft;
  }, [draft, invalidate]);
  useLayoutEffect(() => () => { seq.current++; }, []);

  const run = useCallback(async (...args: Args) => {
    const id = ++seq.current;
    setResult(null);
    setLoading(true);
    setError('');
    try {
      const response = await request(...args);
      if (id === seq.current) setResult(response);
    } catch (err) {
      if (id !== seq.current) return;
      setResult(null);
      setError(err instanceof Error ? err.message : fallback);
    } finally {
      if (id === seq.current) setLoading(false);
    }
  }, [request, fallback]);

  return { result, loading, error, setError, run, invalidate };
}

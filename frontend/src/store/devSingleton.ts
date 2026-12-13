/**
 * Development-only singleton guard to make Zustand stores immune to Vite HMR
 * split-brain (where a static import with `?t=<ts>` and a dynamic `import()`
 * without `?t=` evaluate the same store module twice within one page session).
 *
 * In production builds (`import.meta.env.DEV === false`), both helpers collapse
 * directly to the raw factory / callback with zero runtime overhead.
 */
interface LumenDevSingletonGlobal {
  __LUMEN_DEV_SINGLETONS__?: Record<string, unknown>;
  __LUMEN_DEV_ONCE__?: Record<string, boolean>;
}

export function getOrCreateDevSingleton<T>(key: string, factory: () => T): T {
  if (!import.meta.env.DEV || typeof globalThis === 'undefined') {
    return factory();
  }
  const g = globalThis as typeof globalThis & LumenDevSingletonGlobal;
  const bag = (g.__LUMEN_DEV_SINGLETONS__ ??= {});
  if (!(key in bag)) {
    bag[key] = factory();
  }
  return bag[key] as T;
}

export function runDevSingletonOnce(key: string, fn: () => void): void {
  if (!import.meta.env.DEV || typeof globalThis === 'undefined') {
    fn();
    return;
  }
  const g = globalThis as typeof globalThis & LumenDevSingletonGlobal;
  const flags = (g.__LUMEN_DEV_ONCE__ ??= {});
  if (flags[key]) return;
  flags[key] = true;
  fn();
}

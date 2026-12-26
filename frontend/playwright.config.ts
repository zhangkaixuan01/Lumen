import { defineConfig } from '@playwright/test';

// Tests create disposable local accounts and canvases. Never use a running developer server.
if (process.env.APP_ENV !== 'test' || !process.env.DATABASE_URL || !process.env.REDIS_URL) {
  throw new Error('Run against an isolated test database and Redis (see docs/STABILITY.md)');
}

export default defineConfig({
  testDir: 'e2e',
  timeout: 60_000,
  expect: { timeout: 12_000 },
  use: {
    baseURL: 'http://127.0.0.1:4179',
    ...(process.env.PLAYWRIGHT_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHANNEL } : {}),
  },
  webServer: [
    {
      command: 'cd ../backend && uv run --frozen uvicorn app.main:app --host 127.0.0.1 --port 8000',
      // Run canvas pixel reads through the same-origin /static proxy.
      env: { STORAGE_PUBLIC_BASE_URL: 'http://127.0.0.1:4179/static/storage' },
      url: 'http://127.0.0.1:8000/api/v1/health',
      timeout: 90_000,
    },
    { command: 'npm run preview -- --host 127.0.0.1 --port 4179 --strictPort', port: 4179 },
  ],
});

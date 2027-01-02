import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { devServer, guardWebPort, readDevPorts } from '../devServer';

describe('local developer endpoints', () => {
  it('uses only the same root .env as the API and honors explicit process overrides', () => {
    const root = mkdtempSync(join(tmpdir(), 'lumen-ports-'));
    const file = join(root, '.env');
    try {
      expect(readDevPorts(file, {})).toEqual({});
      writeFileSync(file, 'LUMEN_TEST_PRIVATE=fixture\nLUMEN_API_PORT="19001"\nLUMEN_WEB_PORT=19002\n');
      writeFileSync(file + '.local', 'LUMEN_API_PORT=19999\n');
      writeFileSync(file + '.development', 'LUMEN_WEB_PORT=19999\n');
      expect(readDevPorts(file, { LUMEN_WEB_PORT: '19300' })).toEqual({
        LUMEN_API_PORT: '19001', LUMEN_WEB_PORT: '19300',
      });
      expect(process.env.LUMEN_TEST_PRIVATE).toBeUndefined();
      expect(() => readDevPorts(root, {})).toThrow(/\.env/);
    } finally {
      rmSync(root, { recursive: true });
    }
  });

  it('shares one API target for HTTP, ASR and media without pinning HMR', () => {
    const server = devServer({ LUMEN_WEB_PORT: '15173', LUMEN_API_PORT: '18000' });
    expect(server.host).toBe('127.0.0.1');
    expect(server.port).toBe(15173);
    expect(server.strictPort).toBe(true);
    expect(server.hmr).toBeUndefined();
    const target = 'http://127.0.0.1:18000';
    expect(server.proxy?.['/api']).toMatchObject({ target, ws: true });
    expect(server.proxy?.['/static']).toMatchObject({ target });
    expect(devServer({})).toMatchObject({ host: 'localhost', port: 5173 });
  });

  it.each(['0', '-2', '65536', '01234', '8000', '2.1', 'auto', ''])('rejects invalid or duplicate port %s', web => {
    expect(() => devServer({ LUMEN_WEB_PORT: web })).toThrow();
  });

  it('rejects a contradictory CLI port', () => {
    const check = guardWebPort(15173).configResolved as (config: { server: { port: number } }) => void;
    expect(() => check({ server: { port: 5173 } })).toThrow(/LUMEN_WEB_PORT/);
    expect(() => check({ server: { port: 15173 } })).not.toThrow();
  });
});

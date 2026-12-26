// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import * as api from '@/api/mcpConnectors';
import { registerAuthAccessor, type AuthAccessor } from '@/store/authAccess';
import { useMcpConnectorsStore as connectors } from '@/store/useMcpConnectorsStore';

function session(id: string) {
  registerAuthAccessor(() => ({ user: { id } } as AuthAccessor));
}

function result(id: string): api.McpConnectorsListResponse {
  return {
    connectors: [{ id } as api.McpConnectorItem],
    presets: [],
    limits: { max_connectors: 10, max_enabled: 5 },
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  connectors.getState().reset();
  registerAuthAccessor(() => null);
});

it('only applies the newest connector response, even across a same-user reset', async () => {
  session('u');
  let deliver!: (data: api.McpConnectorsListResponse) => void;
  let fail!: (err: Error) => void;
  vi.spyOn(api, 'fetchMcpConnectorsApi')
    .mockReturnValueOnce(new Promise((resolve) => { deliver = resolve; }))
    .mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }))
    .mockResolvedValueOnce(result('latest'));
  const beforeReset = connectors.getState().ensureLoaded();
  connectors.getState().reset();
  const first = connectors.getState().ensureLoaded();
  await connectors.getState().ensureLoaded(true);
  deliver(result('old'));
  fail(new Error('stale request'));
  await Promise.all([beforeReset, first]);
  expect(connectors.getState()).toMatchObject({
    connectors: [{ id: 'latest' }], loading: false, error: null, loadedForUserId: 'u',
  });
});

it('does not attach a stale connector mutation to another session', async () => {
  session('u');
  vi.spyOn(api, 'createMcpConnectorApi').mockResolvedValue({ id: 'old' } as api.McpConnectorItem);
  const creating = connectors.getState().createConnector({} as api.McpConnectorCreatePayload);
  connectors.getState().reset();
  session('u');
  await creating;
  expect(connectors.getState().connectors).toEqual([]);
});

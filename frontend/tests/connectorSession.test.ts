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

it('keeps the new transport if a previous sync response arrives after an edit', async () => {
  session('u');
  const old = {
    id: 'c', transport: 'streamable_http', updated_at: '2026-05-01T00:00:00.000001+00:00',
  } as api.McpConnectorItem;
  const saved = { ...old, transport: 'sse' as const, updated_at: '2026-05-01T00:00:00.000002+00:00' };
  connectors.setState({ connectors: [old] });
  let finish!: (value: api.McpConnectorItem) => void;
  vi.spyOn(api, 'syncMcpConnectorToolsApi').mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  vi.spyOn(api, 'updateMcpConnectorApi').mockResolvedValue(saved);
  const syncing = connectors.getState().syncConnectorTools(old.id);
  await connectors.getState().updateConnector(old.id, { transport: 'sse' });
  finish(old);
  await syncing;
  expect(connectors.getState().connectors).toEqual([saved]);
});

it('reconciles a late list with confirmed edits, new connectors and removals', async () => {
  session('u');
  const old = { id: 'edited', updated_at: '2026-05-01T00:00:00Z' } as api.McpConnectorItem;
  const edited = { ...old, updated_at: '2026-05-01T00:00:01Z', name: 'new' };
  const deleted = { ...old, id: 'removed' };
  const added = { ...old, id: 'added' };
  connectors.setState({ connectors: [old, deleted], loadedForUserId: 'u' });
  let finish!: (data: api.McpConnectorsListResponse) => void;
  vi.spyOn(api, 'fetchMcpConnectorsApi').mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  vi.spyOn(api, 'createMcpConnectorApi').mockResolvedValue(added);
  vi.spyOn(api, 'updateMcpConnectorApi').mockResolvedValue(edited);
  vi.spyOn(api, 'deleteMcpConnectorApi').mockResolvedValue({ ok: true, deleted_id: deleted.id });
  const reload = connectors.getState().ensureLoaded(true);
  await connectors.getState().updateConnector(old.id, { name: 'new' });
  await connectors.getState().deleteConnector(deleted.id);
  await connectors.getState().createConnector({} as api.McpConnectorCreatePayload);
  finish({ ...result('old'), connectors: [old, deleted] });
  await reload;
  expect(connectors.getState().connectors).toEqual([edited, added]);
  vi.spyOn(api, 'fetchMcpConnectorsApi').mockResolvedValue(result('remote'));
  await connectors.getState().ensureLoaded(true);
  expect(connectors.getState().connectors).toEqual([{ id: 'remote' }]);
});

it('does not duplicate a connector if a list sees a committed create before its acknowledgement', async () => {
  session('u');
  const item = result('new').connectors[0];
  let finish!: (item: api.McpConnectorItem) => void;
  vi.spyOn(api, 'createMcpConnectorApi').mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  vi.spyOn(api, 'fetchMcpConnectorsApi').mockResolvedValue(result('new'));
  const creation = connectors.getState().createConnector({} as api.McpConnectorCreatePayload);
  await connectors.getState().ensureLoaded(true);
  finish(item);
  await creation;
  expect(connectors.getState().connectors).toEqual([item]);
});

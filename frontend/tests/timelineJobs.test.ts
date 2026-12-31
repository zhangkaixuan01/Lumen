// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { AuthUser } from '@/api/auth';
import type { TimelineRenderJob } from '@/api/timeline';
import { TimelineJobMonitor, requestTimelineCancel, timelineDraftJobs, timelineOrigin } from '@/components/canvas/studios/timeline/useTimelineJobPolling';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';

const runtime = useRuntimeStore.getState;
const before = { auth: useAuthStore.getState(), canvas: useCanvasStore.getState(), runtime: runtime() };
const job: TimelineRenderJob = { job_id: 'file', canvas_id: 'A', kind: 'render', quality: 'final',
  save_mode: 'update_node', status: 'queued', client_revision_label: 'r3', client_timeline_node_id: 'cut',
  progress: 0, error: null, result: null };
const remote = { ...job, user_id: 'me', status: 'running' as const, progress: 55 };
const done = { ...remote, status: 'done' as const, result: { url: '/final.mp4' }, progress: 100 };
const get = vi.fn<typeof fetch>();
const advance = (ms = 3000) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
let root: ReturnType<typeof createRoot>;
function visit(canvasId: string) {
  act(() => {
    runtime().resetRuntime();
    useCanvasStore.setState({ activeCanvasId: canvasId, canEditActiveCanvas: true });
  });
}
beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  get.mockReset();
  vi.stubGlobal('fetch', get);
  useAuthStore.getState().setSession('fake', { id: 'me' } as AuthUser);
  visit('A');
  root = createRoot(document.createElement('div'));
  act(() => root.render(createElement(TimelineJobMonitor)));
});
afterEach(() => {
  act(() => root.unmount());
  useRuntimeStore.setState(before.runtime, true);
  useCanvasStore.setState(before.canvas, true);
  useAuthStore.getState().logout();
  useAuthStore.setState(before.auth, true);
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it.each(['final', 'proxy', 'bundle'] as const)('aborts %s reads on navigation and resumes only in the original canvas', async kind => {
  const metadata = kind === 'bundle'
    ? { ...remote, kind, save_mode: 'export_only' as const }
    : { ...remote, quality: kind, save_mode: kind === 'proxy' ? 'export_only' as const : job.save_mode };
  const wait = Promise.withResolvers<Response>();
  get.mockReturnValueOnce(wait.promise).mockResolvedValueOnce(Response.json({ ...metadata, status: 'done', result: { url: '/ok' } }));
  act(() => { timelineOrigin('A').track(metadata); });
  await advance();
  const [url, init] = get.mock.calls[0];
  expect(url).toContain('/canvases/A/render-jobs/file');
  expect(init?.signal?.aborted).toBe(false);
  visit('B');
  expect(init?.signal?.aborted).toBe(true);
  wait.resolve(Response.json(done));
  await advance(30000);
  expect(get).toHaveBeenCalledTimes(1);
  expect(runtime().timelineRenderJobs).toEqual({});
  expect(runtime().timelineSubscriptions.file).not.toHaveProperty('result');
  visit('A');
  await advance();
  expect(runtime().timelineRenderJobs.file).toMatchObject({
    status: 'done', result: { url: '/ok' }, client_timeline_node_id: 'cut', client_revision_label: 'r3',
  });
  visit('B');
  visit('A');
  await advance(30000);
  expect(get).toHaveBeenCalledTimes(2);
  expect(runtime().timelineSubscriptions).toEqual({});
});

it('remembers a late submission without publishing results into a new canvas or a new login', async () => {
  const origin = timelineOrigin('A');
  visit('B');
  act(() => { expect(origin.track(job)).toBe(false); });
  expect(runtime().timelineRenderJobs).toEqual({});
  expect(runtime().timelineSubscriptions.file.canvas_id).toBe('A');
  act(() => { runtime().resetRuntimeSession(); useAuthStore.setState({ user: { id: 'other' } as AuthUser }); });
  visit('A');
  act(() => { expect(origin.track(job)).toBe(false); });
  await advance();
  expect(get).not.toHaveBeenCalled();
  expect(runtime().timelineSubscriptions).toEqual({});
});

it('retains an early SSE terminal result while adding client metadata once and never polls again', async () => {
  act(() => {
    runtime().upsertTimelineRenderJob({ ...done, client_timeline_node_id: undefined, client_revision_label: undefined });
    timelineOrigin('A').track(job);
    runtime().upsertTimelineRenderJob(remote);
    runtime().upsertTimelineRenderJob({ ...remote, status: 'cancelled' });
  });
  expect(runtime().timelineRenderJobs.file).toMatchObject({ ...done, client_revision_label: 'r3' });
  await advance();
  expect(get).not.toHaveBeenCalled();
});

it.each(['bundle', 'proxy', 'final'] as const)('binds the pending %s on first save without restarting an in-flight read', async kind => {
  const draft = timelineDraftJobs('A');
  const ticket: TimelineRenderJob = {
    ...job, client_timeline_node_id: null, client_revision_label: '草稿-编辑中',
    kind: kind === 'bundle' ? 'bundle' : 'render', save_mode: 'export_only',
    quality: kind === 'proxy' ? 'proxy' : 'final',
  };
  const response = Promise.withResolvers<Response>();
  get.mockReturnValueOnce(response.promise);
  act(() => { timelineOrigin('A', draft).track(ticket); });
  await advance();
  expect(get).toHaveBeenCalledOnce();
  act(() => { draft.bind('created'); });
  expect(get.mock.calls[0][1]?.signal?.aborted).toBe(false);
  expect(runtime().timelineSubscriptions.file.client_timeline_node_id).toBe('created');
  response.resolve(Response.json({ ...ticket, user_id: 'me', status: 'done', progress: 100, result: { url: '/ready' } }));
  await advance(10000);
  expect(get).toHaveBeenCalledOnce();
  expect(runtime().timelineSubscriptions).toEqual({});
  expect(runtime().timelineRenderJobs.file).toMatchObject({
    client_timeline_node_id: 'created', client_revision_label: '草稿-编辑中', result: { url: '/ready' },
  });
});

it('keeps early and late results with their first saved project, including two drafts on the same canvas', async () => {
  const first = timelineDraftJobs('A');
  const second = timelineDraftJobs('A');
  const start = timelineOrigin('A', first);
  const file = { ...done, client_timeline_node_id: null };
  act(() => {
    start.track(file);
    timelineOrigin('A', second).track({ ...file, job_id: 'other' });
    first.bind('original');
    first.bind('replacement');
    start.track({ ...file, job_id: 'late' });
    timelineOrigin('A', first).track({ ...file, job_id: 'fixed', client_timeline_node_id: 'existing' });
  });
  const owner = (id: string) => runtime().timelineRenderJobs[id].client_timeline_node_id;
  expect(['file', 'late', 'other', 'fixed'].map(owner)).toEqual(['original', 'original', null, 'existing']);
  act(() => second.bind('different'));
  expect(owner('other')).toBe('different');
  await advance();
  expect(get).not.toHaveBeenCalled();
});

it('waits for a terminal status after cancellation, ignores a duplicate click and lets completion win', async () => {
  get.mockResolvedValueOnce(Response.json({ ok: true })).mockResolvedValueOnce(Response.json(done));
  act(() => { timelineOrigin('A').track(remote); });
  const selected = runtime().timelineRenderJobs.file;
  await act(async () => { await Promise.all([requestTimelineCancel(selected), requestTimelineCancel(selected)]); });
  expect(get).toHaveBeenCalledOnce();
  expect(runtime().timelineRenderJobs.file).toMatchObject({ status: 'running', client_cancelling: true });
  await advance();
  expect(runtime().timelineRenderJobs.file).toMatchObject({ status: 'done', client_cancelling: false });
  expect(runtime().timelineSubscriptions).toEqual({});
});

it.each([{ user_id: 'other' }, { canvas_id: 'B' }, { job_id: 'other' }, { quality: 'proxy' }, { kind: 'bundle' },
  { code: 403 }, { code: 404 }, { code: 410 }])('discards an inaccessible or mismatched result %j', async fields => {
  get.mockResolvedValueOnce('code' in fields ? new Response('', { status: fields.code }) : Response.json({ ...done, ...fields }));
  act(() => { timelineOrigin('A').track(job); });
  await advance(30000);
  expect(get).toHaveBeenCalledOnce();
  expect(runtime().timelineSubscriptions).toEqual({});
  expect(runtime().timelineRenderJobs.file.result).toBeNull();
});

it('stops reading after loss of edit rights, while a legitimate viewer can still preview', async () => {
  get.mockResolvedValueOnce(Response.json({ ...done, save_mode: 'export_only', quality: 'proxy', job_id: 'preview' }));
  act(() => { timelineOrigin('A').track(job); });
  act(() => useCanvasStore.setState({ canEditActiveCanvas: false }));
  act(() => { timelineOrigin('A').track({ ...job, save_mode: 'export_only', quality: 'proxy', job_id: 'preview' }); });
  await advance();
  expect(get).toHaveBeenCalledOnce();
  expect(runtime().timelineRenderJobs.preview.status).toBe('done');
  expect(runtime().timelineRenderJobs.file.status).toBe('queued');
});

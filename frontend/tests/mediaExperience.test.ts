import { versionOutput } from '@/lib/mediaNodeRules';
import { selectedTimelineInputs } from '@/lib/mediaTools';
import { resolveShotAspectRatio } from '@/components/canvas/studios/timeline/canvasMedia';
// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { layoutMediaBatch, placeGraphCopies } from '@/lib/viewportGeometry';
import { assetDescription, assetEntries, fromAsset, mediaSoundRole, resultSource, revisionDetails, staleTimelineNotice } from '@/lib/mediaFacts';
import { versionLineage, versionOutput } from '@/lib/mediaNodeRules';
import { withTimelineTarget } from '@/lib/timelineTarget';
import { frameCandidates, frameShape } from '@/components/canvas/FrameCandidates';
import { switchAudioDraft } from '@/components/canvas/nodes/audioDrafts';
import { originalClips, selectShots } from '@/components/canvas/studios/timeline/TimelineIntake';
import { describeShot } from '@/components/canvas/studios/timeline/describeShot';
import { createEmptySpec, planInitialTimeline } from '@/components/canvas/studios/timeline/timelineMath';
import { formatDurationClock, storyboardDocument } from '@/components/canvas/studios/timeline/storyboardExport';
import { deliveryName, deliveryStatus, projectDelivery } from '@/components/canvas/studios/timeline/Delivery';
import { studioActions, imageFileBase } from '@/components/canvas/studios/ImageStudioPlan';
import { unresolvedMentions } from '@/components/chat/ComposerScope';
import { countMentionOccurrences, detectAtMentionAtCursor, stripSingleMentionTokenFromText } from '@/components/common/AtMentionMenu';
import { resolvePromptCharacterIds } from '@/components/chat/drawerHelpers';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useAuthStore } from '@/store/useAuthStore';
import type { AssetItem, CharacterCardItem, LumenMediaNode, MediaNodeData } from '@/types/canvas';
import type { TimelineRenderJob } from '@/api/timeline';

const media = (id: string, patch: Partial<MediaNodeData> = {}): LumenMediaNode => ({
  id, type: 'mediaNode', position: { x: 0, y: 0 },
  data: { title: id, modality: 'image', prompt: '', executionMode: 'manual', ...patch },
});
const runtime = useRuntimeStore.getState();
const canvas = useCanvasStore.getState();
const auth = useAuthStore.getState();
afterEach(() => {
  useRuntimeStore.setState(runtime, true);
  useCanvasStore.setState(canvas, true);
  useAuthStore.setState(auth, true);
  sessionStorage.clear();
  vi.restoreAllMocks();
});

it.each([1, 3, 4, 9])('places a batch of %i unknown-size files clear of locked cards and one another', count => {
  const fixed = media('fixed', { locked: true, cardWidth: 420, cardHeight: 420 });
  const next = layoutMediaBatch({ x: 200, y: 200 }, [fixed],
    Array.from({ length: count }, (_, i) => ({ modality: i % 2 ? 'video' : 'image', patch: {} })));
  expect(next).toHaveLength(count);
  const all = [fixed, ...next].map(n => n.position);
  all.forEach(({ x, y }, i) => all.slice(i + 1).forEach(b => {
    expect(Math.max(Math.abs(x - b.x), Math.abs(y - b.y))).toBeGreaterThanOrEqual(420);
  }));
  expect(fixed.position).toEqual({ x: 0, y: 0 });
});

it('translates pasted geometry and API payloads together', () => {
  const copies = ['left', 'right'].map(id => ({ node: media(id), apiPayload: { position_x: 0, position_y: 0 } }));
  copies[1].node.position.x = copies[1].apiPayload.position_x = 670;
  placeGraphCopies(copies, [media('old')]);
  expect(copies[0].node.position).not.toEqual({ x: 0, y: 0 });
  expect(copies[1].node.position.x - copies[0].node.position.x).toBe(670);
  for (const c of copies) expect(c.apiPayload).toMatchObject({ position_x: c.node.position.x, position_y: c.node.position.y });
});

it('keeps measured metadata and a negative track probe through library reuse and version changes', () => {
  const asset = { id: 'saved', url: '/trim.mp4', media_type: 'video', title: '短片', entry_kind: 'snapshot',
    source: 'upload', operation: '视频修剪', width: 320, height: 180, duration: 4.08, fps: 24,
    has_audio: false, origin_version: 3 } as AssetItem;
  const files = [asset, { ...asset, id: 'copy', entry_kind: 'copy' as const }];
  expect(assetDescription(asset, assetEntries(files).get(asset.url))).toMatch(/节点快照.*v3.*320×180.*4.08s.*同源 2/);
  const { patch } = fromAsset(asset);
  const v = versionOutput(patch.output!.versions![0]);
  expect(v).toMatchObject({ width: 320, height: 180, duration: 4.08, fps: 24, has_audio: false, operation: '视频修剪' });
  expect(resultSource(media('saved', { output: v, model: 'planned' }).data)).toBe('本地素材 · 视频修剪');
  expect(versionOutput({ version: 2, url: '/other.mp4', prompt: '', created_at: '' }, v).has_audio).toBeUndefined();
});

it('does not infer narration from a file name or the next model', () => {
  const audio = media('配音', { modality: 'audio', params: { purpose: 'voice' }, output: { url: '/x', is_uploaded: true } });
  expect(mediaSoundRole(audio.data)).toBe('unknown');
  audio.data.output!.purpose = 'sfx';
  expect(mediaSoundRole(audio.data)).toBe('sfx');
});

it('isolates audio text and controls by user, purpose and compatible model', () => {
  useAuthStore.setState({ user: { id: 'one' } as NonNullable<typeof auth.user> });
  useCanvasStore.setState({ activeCanvasId: 'c' });
  const music = switchAudioDraft('a', 'voice', 'music', 'tts', '台词', { voice_id: 'speaker', speed_ratio: 1.2, token: 'secret' }, 'bgm');
  expect(music.text).toBe('');
  expect(music.apply({ voice_id: 'speaker' })).not.toHaveProperty('voice_id');
  const voice = switchAudioDraft('a', 'music', 'voice', 'bgm', '音乐', { duration: 4 }, 'tts');
  expect(voice.text).toBe('台词');
  expect(voice.apply({})).toEqual({ voice_id: 'speaker', speed_ratio: 1.2 });
  expect(JSON.stringify(sessionStorage)).not.toContain('secret');
  const other = switchAudioDraft('a', 'sfx', 'voice', 'fx', '音效', {}, 'new');
  expect(other.otherModel).toBe(true);
  expect(other.apply({})).not.toHaveProperty('voice_id');
  useAuthStore.setState({ user: { id: 'two' } as NonNullable<typeof auth.user> });
  expect(switchAudioDraft('a', 'music', 'voice', 'bgm', '', {}, 'tts').text).toBe('');
});

it('distinguishes duplicate and unbound names, renames, multiword names and email', () => {
  const refs = [{ id: 'a', title: '树' }, { id: 'b', title: '树' }, { id: 'c', title: 'Night sky' }];
  expect(unresolvedMentions('给 @树，@缺图！', [], refs)).toEqual([
    { token: '树', reason: '同名待选', startIndex: 2, endIndex: 4 },
    { token: '缺图', reason: '未绑定', startIndex: 5, endIndex: 8 },
  ]);
  expect(unresolvedMentions('给 @树，@Night sky。', refs.slice(1), refs)).toEqual([]);
  expect(unresolvedMentions('@旧名', refs, refs)).toEqual([{ token: '旧名', reason: '未绑定', startIndex: 0, endIndex: 3 }]);
  expect(unresolvedMentions('a+b@mail.com', [], refs)).toEqual([]);
  expect(detectAtMentionAtCursor('a+b@mail', 8)).toBeNull();
  expect(resolvePromptCharacterIds('a+b@mail.com', [{ id: 'c', name: 'mail' } as CharacterCardItem], [])).toEqual([]);
});

it('keeps the email and other handwritten spacing when unlinking a matching name', () => {
  const text = 'a+b@mail.com  原样 @mail.com 修改';
  expect(countMentionOccurrences(text, 'mail.com')).toBe(1);
  expect(stripSingleMentionTokenFromText(text, 'mail.com')).toBe('a+b@mail.com  原样 修改');
  expect(stripSingleMentionTokenFromText('a+b@mail.com  原样', 'mail.com')).toBe('a+b@mail.com  原样');
});

it('keeps a human-readable range only while the target is referenced', () => {
  const spec = createEmptySpec();
  spec.voice_clips = ['vo_internal_1', 'vo_internal_2'].map(clip_id =>
    ({ clip_id, title: '同名', in_sec: 1, out_sec: 3, start_sec: 4.5 })) as typeof spec.voice_clips;
  const detail = describeShot({ kind: 'voice', id: 'vo_internal_2' }, spec, { by_id: {}, clips: [], total_duration_sec: 10 });
  expect(detail).toMatch(/A1 配音 2.*04.50.*06.50/);
  expect(detail).not.toContain('vo_');
  const timelineTarget = { nodeId: 'target', detail };
  useRuntimeStore.setState({ timelineTarget, composerDraft: '加快', composerRefNodeIds: ['target'] });
  expect(withTimelineTarget('加快', timelineTarget, ['target'])).toContain(detail);
  expect(withTimelineTarget('加快', timelineTarget, ['other'])).toBe('加快');
  for (const command of ['停止', '停下', 'STOP']) {
    expect(withTimelineTarget(command, timelineTarget, ['target'])).toBe(command);
  }
  useRuntimeStore.getState().removeComposerRefNode('target');
  expect(useRuntimeStore.getState().timelineTarget).toBeUndefined();
  expect(useRuntimeStore.getState().composerDraft).toBe('加快');
});

it('asks about actual parentage and keeps the matching voice when omitting a parent', () => {
  const a = media('base', { modality: 'video', output: { url: '/a.mp4' } });
  const b = media('trim', { modality: 'video', output: { url: '/b.mp4', origin_node_id: a.id, operation: '视频修剪' } });
  const c = media('base · 截取片段', { modality: 'video', output: { url: '/c.mp4' } });
  const plan = planInitialTimeline([a, b, c], [], []);
  expect(originalClips(plan, [])).toEqual(new Set(['base']));
  const chosen = selectShots({ ...plan, perClipVoice: plan.videos }, new Set(['base']));
  expect(chosen.videos).toHaveLength(2);
  expect(chosen.perClipVoice).toEqual(chosen.videos);
  expect(originalClips(planInitialTimeline([a, b], [], ['trim']), [])).toEqual(new Set());
  expect(originalClips(planInitialTimeline([a, c], [], []), [])).toEqual(new Set());
});

it('offers only visible, usable picture versions, even far outside the viewport', () => {
  const a = media('山', { output: { url: '/image', active_version: 3 } });
  a.position.x = 250000;
  const b = media('海', { modality: 'video', output: { url: '/movie' } });
  expect(frameCandidates([a, b, media('图'), { ...a, hidden: true }], 'v3')).toEqual([a]);
  expect(frameShape(1920, 1080)).toBe('16:9');
  expect(frameShape(512, 512)).toBe('1:1');
  expect(frameShape()).toBe('待确认');
});

it('labels every studio action and uses the same crop constraints as the local export', () => {
  const input = { title: '海', model: 'm', size: '2K', input: { w: 640, h: 400 }, output: { w: 320, h: 180 },
    rect: { x: 0.5, y: 0, w: 0.8, h: 0.5 }, grid: 3, hasPrompt: false, ratio: '16:9', layers: false };
  expect(studioActions({ ...input, tool: 'crop' })).toEqual({ local: '320×200', ai: null });
  for (const tool of ['crop', 'split', 'resize', 'annotate'] as const) {
    expect(studioActions({ ...input, tool }).ai).toBeNull();
  }
  for (const tool of ['relight', 'annotate', 'inpaint', 'erase', 'outpaint', 'angle', 'cutout'] as const) {
    const act = studioActions({ ...input, tool, hasPrompt: true });
    expect(act.ai).toBeTruthy();
    expect(Boolean(act.local)).toBe(['relight', 'annotate'].includes(tool));
  }
  expect(imageFileBase('山/海', 3)).toBe('山_海_v3');
});

it('builds an escaped printable document with centiseconds without opening a window', async () => {
  const open = vi.spyOn(window, 'open');
  const html = await storyboardDocument({ canvasTitle: '画布', sheetTitle: '<script>alert(1)</script>',
    shots: [{ title: '海', node: media('a'), startSec: 0, durationSec: 4.5 }], totalDurationSec: 4.5,
    audioTitles: [], subtitleText: '' });
  expect(open).not.toHaveBeenCalled();
  expect(html).not.toMatch(/<script|onclick=/i);
  expect(html).toContain('&lt;script&gt;');
  expect(html).toContain('00:04.50');
  expect(formatDurationClock(59.999)).toBe('01:00.00');
});

it('distinguishes render, write-back and download intent across revisions', () => {
  const job = { job_id: 'j', status: 'done', result: { revision: 12, url: '/file', width: 640, height: 320,
    duration_sec: 4.5, node_id: 'n' } } as TimelineRenderJob;
  expect(deliveryName('旅程', 'r1', job)).toBe('旅程_r12_640x320');
  expect(deliveryStatus(job)).toContain('已写回画布 · 可下载');
  expect(deliveryStatus(job, false, 'j')).toContain('下载已发起');
  expect(deliveryStatus(job, false, 'previous')).toContain('可下载');
  expect(deliveryStatus(job, false, 'j', 'j')).toContain('下载失败，可重试');
  expect(deliveryStatus({ ...job, status: 'failed' })).toContain('失败');
});

it('keeps selected sound and captions with shots and opens saved edits alone', () => {
  const shot = media('image', { output: { url: '/image', width: 360, height: 640, ratio: '16:9' } });
  const music = media('score', { modality: 'audio', output: { url: '/music.mp3', purpose: 'music' } });
  const subs = media('字幕', { modality: 'text', output: { text: '1\n00:00:00,000 --> 00:00:01,000\n清晨' } });
  const project = media('project', { modality: 'video', params: { timeline_spec: {} } });
  for (const n of [shot, music, subs, project]) n.selected = true;
  const nodes = [shot, music, subs, media('other', { output: { url: '/other' } })];
  const plan = planInitialTimeline(nodes, [], selectedTimelineInputs(nodes));
  expect(plan.videos).toEqual([shot]);
  expect(plan.bgm).toBe(music);
  expect(plan.subtitleNode).toBe(subs);
  expect(selectedTimelineInputs([project, music, subs])).toEqual([project.id]);
  expect(resolveShotAspectRatio(shot)).toBe('9:16');
});

it('reopens only the saved project’s own files and labels a concurrent render by the revision used', () => {
  const job: TimelineRenderJob = { job_id: 'mine', canvas_id: 'c', user_id: 'me', kind: 'render', status: 'done',
    result: { url: '/out', node_id: 'n', revision: 7, base_revision: 5, spec_overwritten: false }, progress: 100, error: null };
  const jobs = { mine: job, theirs: { ...job, user_id: 'other' }, preview: { ...job, quality: 'proxy' as const } };
  expect(projectDelivery(jobs, 'c', 'n', 'me', 'render')).toBe(job);
  expect(projectDelivery(jobs, 'c', 'other', 'me', 'render')).toBeUndefined();
  expect(projectDelivery(jobs, 'other', 'n', 'me', 'render')).toBeUndefined();
  expect(projectDelivery(jobs, 'c', null, 'me', 'render')).toBeUndefined();
  expect(deliveryName('成片', 'r7', job)).toBe('成片_r5');
  expect(deliveryStatus(job)).toContain('r5 · 已存历史版本');
  const zip: TimelineRenderJob = { ...job, kind: 'bundle', result: { url: '/zip' },
    client_timeline_node_id: 'n', client_revision_label: 'r4' };
  expect(projectDelivery({ zip }, 'c', 'n', 'me', 'bundle')).toBe(zip);
  expect(deliveryName('工程', 'r7', zip)).toBe('工程_r4');
});

it('places a generated duplicate clear of both its source and its neighbour', () => {
  const source = media('art', { output: { url: '/cover.png', width: 1600, height: 900, source: 'generated' },
    cardWidth: 420, cardHeight: 236 });
  const neighbour = media('fixed', { locked: true, cardWidth: 420, cardHeight: 420 });
  neighbour.position = { x: 476, y: 0 };
  useCanvasStore.setState({ nodes: [source, neighbour], edges: [], activeCanvasId: '', canEditActiveCanvas: true });
  const id = useCanvasStore.getState().duplicateNode(source.id);
  const copy = useCanvasStore.getState().nodes.find(n => n.id === id)!;
  expect(copy.selected).toBe(true);
  const { x, y } = copy.position;
  for (const n of [source, neighbour]) {
    expect(x >= n.position.x + 420 || x + 420 <= n.position.x || y + 236 <= 0 || y >= n.data.cardHeight!).toBe(true);
  }
});

it('shows only measured facts for the version under review', () => {
  const gap = { original_sec: 1.12, new_sec: 1.42, delta_sec: .3, at_sec: 3, threshold_db: -40, minimum_sec: .18 };
  expect(revisionDetails({ pause_edit: gap })).toContain('1.120s → 1.420s（+0.300s）');
  const sample = { frame_index: 1, pts: 2100, time_base: '1/1000', presentation_sec: .1 };
  const request = { which: 'before', exact: true, timestamp_sec: .5 };
  const item = { prompt: '', created_at: '', version: 2, frame_request: request, frame_sample: sample, origin_version: 3 };
  const output = versionOutput(item);
  expect(revisionDetails(output)).toContain('源 v3 · 请求 0.5s 前一帧 · 第 1 帧');
  expect(revisionDetails(output)).toContain('PTS 2100 × 1/1000');
  expect(revisionDetails(versionOutput({ prompt: '', created_at: '', version: 1 }, output))).toBe('');
  expect(revisionDetails({ frame_request: request })).toBe('');
  expect(revisionDetails({ ...item, frame_sample: { ...sample, time_base: '1/0' } })).toBe('');
  expect(revisionDetails({ ...item, frame_request: { ...request, which: 'invalid' } })).toBe('');
});

it('only shows a revision warning when both the displayed render and draft are identified', () => {
  const render = { version: 2, prompt: '', created_at: '', rendered_revision: 3 };
  expect(staleTimelineNotice(render, 4)).toBe('预览 r3 · 草稿 r4');
  expect(staleTimelineNotice(render, 3)).toBe('');
  expect(staleTimelineNotice(render, undefined)).toBe('');
  expect(staleTimelineNotice(undefined, 4)).toBe('');
});

it('does not substitute an earlier source or disclose missing IDs when the direct parent is unavailable', () => {
  const output = { origin_node_id: 'private', origin_version: 2, ancestor_node_id: 'earlier', ancestor_version: 7 };
  expect(versionLineage(output, [media('earlier')])).toBe('原来源不可用');
  expect(versionLineage(output, [media('private', { title: '初稿' })])).toBe('来源「初稿」 v2 · 更早来源不可用');
});

it('distinguishes a downloadable file, a saved project, and a missing result', () => {
  const job: TimelineRenderJob = { job_id: 'my-job', canvas_id: 'c', kind: 'render', status: 'done',
    result: { url: '/render.mp4', spec_overwritten: false, base_revision: 7 }, progress: 100, error: null };
  expect(deliveryStatus(job)).toBe('r7 · 成片已生成 · 可下载');
  expect(deliveryStatus({ ...job, result: null })).toContain('未取得文件');
  expect(deliveryStatus({ ...job, result: { url: '', node_id: 'x' } })).not.toContain('已写回');
  expect(deliveryStatus({ ...job, result: { url: '/out', node_id: 'x', target_deleted_fallback: true } }))
    .toContain('已新建画布节点');
  expect(deliveryStatus({ ...job, status: 'running', progress: 55 })).toContain('正在渲染 55%');
  expect(deliveryStatus({ ...job, status: 'cancelled' })).toContain('已取消');
  const version = { version: 1, created_at: '', prompt: '', origin_version: 2, subtitle_position: 'top' as const };
  const captioned = versionOutput(version);
  expect(revisionDetails(captioned)).toBe('源 v2 · 顶部字幕');
  expect(versionOutput({ version: 2, created_at: '', prompt: '' }, captioned).subtitle_position).toBeUndefined();
});

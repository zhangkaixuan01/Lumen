// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { buildUploadedNodeOutput, uploadAssetFile } from '@/api/library';
import { mediaExtension, mediaDownloadName, validateMediaUploadFile } from '@/lib/mediaFileRules';
import { captureVideoFrameToFile, splitGridImageToFiles } from '@/lib/mediaTools';
import { isUploadedMedia, versionOutput } from '@/lib/mediaNodeRules';
import { samplePeaks } from '@/components/canvas/studios/useStudioWaveform';
import { exportGrid, gridExportMessage } from '@/components/canvas/studios/gridExport';

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([
  ['file.txt', 'text/plain'], ['file.md', 'text/markdown'], ['file.csv', 'application/vnd.ms-excel'],
  ['file.json', 'application/json'], ['file.md', ''],
])('keeps source and editable body for a canvas import of %s', async (name, type) => {
  const text = '中文\n第二行';
  const file = new File([text], name, {type});
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    id: 'asset', url: '/file', media_type: 'text',
  })));
  const asset = await uploadAssetFile(file, { nodeModality: 'text' });
  const output = buildUploadedNodeOutput(asset, { file });
  expect(output).toMatchObject({ asset_id: 'asset', url: '/file', text, versions: [{ url: '/file', text }] });
  expect(await uploadAssetFile(file)).not.toHaveProperty('text');
});

it('retains empty documents, rejects binary text before upload, and checks the returned media type', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ id: 'asset', url: '/empty', media_type: 'text' })));
  const opts = { nodeModality: 'text' as const };
  await expect(uploadAssetFile(new File(['a\0b'], 'test.txt'), opts)).rejects.toThrow('UTF-8');
  expect(fetch).not.toHaveBeenCalled();
  expect((await uploadAssetFile(new File([], 'empty.md'), opts)).text).toBe('');
  await expect(uploadAssetFile(new File([], 'sound.webm'), { nodeModality: 'audio' })).rejects.toThrow('不匹配');
});

it('disambiguates WebM and enforces the corresponding limits and accepted types', () => {
  const check = (name: string, type: string, size = 1024) => validateMediaUploadFile({ name, type, size } as File);
  expect(check('mic.webm', 'audio/webm; codecs=opus', 50 * 1024 ** 2)).toEqual({ ok: true, modality: 'audio' });
  expect(check('mic.webm', 'audio/webm', 50 * 1024 ** 2 + 1).ok).toBe(false);
  for (const mime of ['video/webm', '', 'application/octet-stream']) {
    expect(check('movie.WEBM', mime)).toEqual({ ok: true, modality: 'video' });
  }
  for (const [name, mime] of [['bad.svg', 'image/svg+xml'], ['bad.m4v', 'video/mp4'], ['movie.mp4', 'audio/wav']]) {
    expect(check(name, mime).ok).toBe(false);
  }
});

it.each([
  ['audio', 'audio/mp4', 'm4a'], ['audio', 'audio/x-flac', 'flac'], ['audio', 'audio/webm', 'webm'],
  ['audio', 'audio/aac', 'aac'], ['audio', 'audio/ogg; codecs=opus', 'ogg'], ['image', 'image/gif', 'gif'],
  ['image', 'image/jpeg', 'jpg'], ['video', 'video/quicktime', 'mov'], ['video', 'video/webm', 'webm'],
] as const)('chooses the actual %s extension from %s and signed URLs', (kind, type, ext) => {
  expect(mediaExtension(kind, 'storage?file=.png', type)).toBe(ext);
  expect(mediaExtension(kind, 'file.' + ext + '?signed=1')).toBe(ext);
  expect(mediaDownloadName('file.' + mediaExtension(kind, 'opaque'), type)).toBe('file.' + ext);
  expect(mediaDownloadName('file.' + ext, 'application/octet-stream')).toBe('file.' + ext);
});

it('prioritizes snapshot source over stale upload parameters and preserves a split asset identity', () => {
  const data = { title: 'v1', modality: 'video' as const, executionMode: 'manual' as const, prompt: '' };
  const v = { version: 1, prompt: 'scene', created_at: '', url: '/movie', asset_id: 'asset' };
  for (const metadata of [{source:'generated'}, {model_id:'model'}, {vendor_task_id:'task'}]) {
    const output = versionOutput({ ...v, ...metadata });
    expect(isUploadedMedia({ ...data, output, params: {is_uploaded:true} })).toBe(false);
  }
  const output = versionOutput({ ...v, prompt: '本地上传：片头' });
  expect(isUploadedMedia({ ...data, output })).toBe(true);
  expect(output.asset_id).toBe('asset');
});

it.each([2, 3, 4])('exhaustively tiles every source pixel for a %s × %s grid', async dimension => {
  const width = 31, height = 27;
  const visits = new Uint8Array(width * height);
  vi.stubGlobal('Image', class {
    naturalWidth = width;
    naturalHeight = height;
    onload!: () => void;
    set src(_: string) { this.onload(); }
  });
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage: (_: unknown, sx: number, sy: number, sw: number, sh: number, _x: number, _y: number, w: number, h: number) => {
      expect([sw, sh]).toEqual([w, h]);
      for (let y = sy; y < sy + sh; y++) for (let x = sx; x < sx + sw; x++) visits[y * width + x]++;
    },
  } as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation(cb => cb(new Blob()));
  const result = await splitGridImageToFiles('grid.png', dimension, dimension);
  expect(result).toHaveLength(dimension ** 2);
  expect(visits.every(n => n === 1)).toBe(true);
});

it('only retries failed grid cells and avoids duplicating unconfirmed canvas writes', async () => {
  const cells = Array.from({length: 9}, (_, i) => ({row: Math.floor(i / 3), col: i % 3}));
  const save = vi.fn(async (_: unknown, i: number, created: () => void) => {
    if (i === 5) throw new Error('上传失败');
    created();
    if (i === 8) throw new Error('保存超时');
    return 'node' + i;
  });
  const first = await exportGrid(3, cells, null, () => true, save);
  expect(first).toMatchObject({failed: [5], unconfirmed: [8]});
  expect(gridExportMessage(first!, 9)).toContain('7/9');
  const next = vi.fn(async () => 'node5');
  const retried = await exportGrid(3, cells, first!, () => true, next);
  expect(next).toHaveBeenCalledExactlyOnceWith(cells[4], 5, expect.any(Function));
  expect(retried?.completed).toHaveLength(8);
  expect(retried?.unconfirmed).toEqual([8]);
});

it.each([24, 25, 60])('seeks inside the actual first and last frame at %s fps', async fps => {
  const draws: number[] = [];
  const duration = 2;
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage: (video: CanvasImageSource) => {
      if (video instanceof HTMLVideoElement) draws.push(Math.floor(video.currentTime * fps));
    },
  } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation(cb => cb(new Blob()));
  const create = document.createElement.bind(document);
  vi.spyOn(document, 'createElement').mockImplementation((tag: string) => {
    const el = create(tag);
    if (tag === 'video') {
      Object.defineProperties(el, {
        duration: {value: duration}, readyState: {value: 2}, pause: {value: () => {}}, load: {value: () => {}},
        src: {set: () => {
          el.dispatchEvent(new Event('loadedmetadata'));
          el.dispatchEvent(new Event('seeked'));
        }},
      });
    }
    return el;
  });
  for (const mode of ['first', 'last'] as const) await captureVideoFrameToFile('blob:offline', mode);
  expect(draws).toEqual([0, duration * fps - 1]);
});

it('samples actual silence, stereo peaks and a final transient', () => {
  const channels = [new Float32Array([0,0,0,0.5,0,0,0]), new Float32Array([0,0,0,0,0,0,-1])];
  expect(samplePeaks({length:7, numberOfChannels:2, getChannelData:index => channels[index]}, 3)).toEqual([2,50,100]);
});

it('rejects non-UTF8 bytes without replacing the original words, but accepts a literal replacement character', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ id: 'asset', url: '/file', media_type: 'text' })));
  const opts = { nodeModality: 'text' as const };
  const malformed = new File([Uint8Array.of(0xd6, 0xd0, 0xce, 0xc4)], 'legacy.txt');
  await expect(uploadAssetFile(malformed, opts)).rejects.toThrow('UTF-8');
  expect(fetch).not.toHaveBeenCalled();
  const valid = await uploadAssetFile(new File(['\ufeff合法文本�'], 'new.txt'), opts);
  expect(valid.text).toBe('合法文本�');
});

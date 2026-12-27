import { resolve } from 'node:path';
import { it, expect } from 'vitest';
import { execFileSync } from 'node:child_process';
import * as m from '@/config/models';

it('matches the backend quotes for all supported model families and Unicode text', () => {
  const samples = [];
  for (const key of ['text', 'audio', 'image', 'video']) {
    for (const { id } of m[key.toUpperCase() + '_MODELS']) {
      const test = (params) =>
        samples.push([key, id, params, m.estimateGenerationCostCny(key, id, params)]);
      test({});
      if (key === 'video') {
        for (const flag of [undefined, null, false, true, 0, 1, '', ' OFF ', 'yes', 'legacy']) {
          test({ generate_audio: flag });
          test({ sound: flag, generate_audio: true });
          test({ draft: flag });
          test({ is_draft: flag, draft: true });
        }
        for (const duration of [0, 1, 2.75, '6.5', -1, 'auto', 8, 46]) {
          for (const resolution of ['480p', '720p', '1080P', '2k', '4K']) {
            test({ duration, resolution });
          }
        }
        test({ duration: 5, resolution: '1080p', generate_audio: false });
        test({ duration: 4, resolution: '480p', generate_audio: false });
        test({ duration: 6, reference_videos: ['input'] });
        test({ duration: 6, reference_videos: [] });
        test({ duration: 6, video_input: true });
        test({ duration: 4, video_input: true, reference_video_duration: 10.5 });
        test({ duration: -1, omni_reference_task_type: 'edit', reference_video_duration: 4.25 });
        test({ duration: 8, omni_reference_task_type: 'extend' });
        test({ duration: 9, draft_task_id: 'prior', resolution: '480p', draft: true });
        test({ duration: 13, audio_drive: true, generate_audio: false });
        test({ duration: 6, draft_task_id: false, resolution: '720p' });
        test({ duration_sec: 7.5, audio_duration: 12 });
        test({ duration: 12, audio_drive_duration: 3.25 });
        test({ audio_drive_duration: 7.1 });
        test({ duration: 12, audio_drive_duration: 0 });
        test({ kling_mode: 'std', duration: 20 });
        test({ kling_mode: 'draft', duration: 20 });
        test({ is_draft: true, draft_task_id: 'prior', resolution: '480p' });
        const caps = m.getVideoModelCapabilities(id);
        for (const resolution of caps.resolutions) {
          for (const duration of new Set(
            [
              caps.minDuration,
              5,
              10,
              caps.maxDuration,
              ...m.getVideoDurationPresetsForModel(id, resolution),
            ].map((d) => m.clampVideoDurationForModel(d, id, resolution)),
          )) {
            test({ duration, resolution });
            if (caps.supportsAudioGenerate) test({ duration, resolution, generate_audio: true });
            if (caps.supportsDraft) test({ duration, resolution, is_draft: true });
          }
        }
      }
      if (key === 'audio') {
        test({ duration: 30 });
        test({ estimated_duration: 90, voice_clone_id: 'cached' });
        test({ text: '', prompt: '测试🎬'.repeat(125) });
        test({ text: '音'.repeat(23) });
        test({ text: 'old', prompt: '寄给明天：愿你醒来，还听得见海。' });
        test({ text: '𠀀あ愛㐀豈😀, 123' });
        test({ purpose: 'split', input_duration: 'auto', duration_ms: 45670 });
        test({ purpose: 'separate', stem_count: -1, estimated_stems: 5, upstream_duration: 70 });
        test({ purpose: 'separate', duration_ms: 45670 });
        test({ purpose: 'dubbing', audio_task_type: ' ' });
        for (const text of ['测试', '测试'.repeat(80), '测试🎬'.repeat(100)]) test({ text });
      }
      if (key === 'image') {
        test({ sequential_count: '4' });
        test({ sequential_count: 3.5 });
        test({ sequential_count: 5, sequential_image_generation_options: {} });
        test({ sequential_count: 6, sequential_image_generation_options: { max_images: '7' } });
        test({ layer_decomposition: true, layer_decomposition_options: { max_images: 1 }, layer_max_images: 6 });
        for (const resolution of m.getImageModelCapabilities(id).resolutions)
          for (const n of [1, 2, 4]) test({ resolution, n });
      }
    }
  }
  const { quotes, catalog, tiers } = JSON.parse(
    execFileSync(
      resolve('../backend/.venv/bin/python'),
      [
        '-c',
        `
import json, sys
from app.core.model_catalog import NODE_MODEL_CATALOG, ECONOMY_NODE_MODELS, QUALITY_NODE_MODELS
from app.core.pricing import estimate_generation_cost_cny
print(json.dumps({
    "tiers": {"economy": ECONOMY_NODE_MODELS, "quality": QUALITY_NODE_MODELS},
    "catalog": {k: [item[0] for item in models] for k, models in NODE_MODEL_CATALOG.items()},
    "quotes": [estimate_generation_cost_cny(k,m,p)[0] for k,m,p,v in json.load(sys.stdin)],
}))
`,
      ],
      { cwd: '../backend', input: JSON.stringify(samples), encoding: 'utf8', timeout: 15_000 },
    ),
  );
  // DeepSeek TTS remains readable by the server but is not offered for new nodes.
  for (const key of ['text', 'audio', 'image', 'video']) {
    const options = m.NODE_MODEL_LISTS[key].map(({ id }) => id);
    const expected = catalog[key].filter(id => key !== 'audio' || id !== 'deepseek:deepseek-tts');
    expect(options).toEqual(expected);
  }
  for (const key of ['image', 'video']) {
    for (const tier of ['economy', 'quality']) {
      expect(m.resolveDefaultModelForTier(key, tier)).toBe(tiers[tier][key]);
    }
    expect(m.resolveDefaultModelForTier(key, 'auto')).toBeUndefined();
  }
  expect(samples.length).toBeGreaterThan(1800);
  expect(quotes).toHaveLength(samples.length);
  const mismatches = samples.filter((row, i) =>
    !Number.isFinite(row[3]) || !Number.isFinite(quotes[i]) || Math.abs(row[3] - quotes[i]) > 1e-6,
  );
  expect(mismatches).toEqual([]);
}, 20_000);


it('quotes the field sample generation tasks at approval precision', () => {
  expect(m.estimateGenerationCostCny('video', 'volcengine:doubao-seedance-2-5-flash', {
    duration: 4, resolution: '480p', ratio: '16:9', generate_audio: false,
  })).toBe(1.4367);
  expect(m.estimateGenerationCostCny('image', 'volcengine:doubao-seedream-5-0-flash', {
    size: '2816x1584',
  })).toBe(0.12);
  expect(m.estimateGenerationCostCny('audio', 'minimax:speech-2.8-turbo', {
    prompt: '寄给明天：愿你醒来，还听得见海。', text: 'old',
  })).toBe(0.0116);
});

it('counts connected video duration once and excludes derived and frame-only edges', async () => {
  const { approvalReferences } = await import('@/components/chat/approvalReferences');
  const source = (id, duration) => ({
    id, type: 'mediaNode', data: { modality: 'video', output: { duration } },
  });
  const refs = approvalReferences(
    [source('src', 4.5), source('src2', 6000), source('src3')],
    [
      { source: 'src', target: 'result' },
      { source: 'src', target: 'result', data: { slot: 'reference' } },
      { source: 'src2', target: 'result', data: { slot: 'video_ref' } },
      { source: 'src', target: 'frame', data: { slot: 'first_frame' } },
      { source: 'src2', target: 'frame', data: { slot: 'last_frame' } },
      { source: 'src', target: 'derived', data: { relation: 'derived' } },
      { source: 'src3', target: 'pending' },
    ],
  );
  expect(Object.fromEntries(refs.videoQuoteByTargetId)).toEqual({
    result: { video_input: true, reference_video_duration: 10.5 },
    pending: { video_input: true },
  });
  expect(refs.imageInputTargetIds.has('frame')).toBe(true);
});

it('propagates real and unresolved driving audio lengths into S2V quotes', async () => {
  const { approvalReferences } = await import('@/components/chat/approvalReferences');
  const audio = (id, duration) => ({
    id, type: 'mediaNode', data: { modality: 'audio', output: { duration } },
  });
  const refs = approvalReferences(
    [audio('a', 18000), audio('b', 20), audio('unknown')],
    [
      { source: 'a', target: 'result', data: { slot: 'audio_drive' } },
      { source: 'b', target: 'result', data: { slot: 'audio_drive', relation: 'derived' } },
      { source: 'b', target: 'result', data: { slot: 'reference' } },
      { source: 'unknown', target: 'pending', data: { slot: 'audio_drive' } },
    ],
  );
  const quotes = Object.fromEntries(refs.videoQuoteByTargetId);
  expect(quotes).toEqual({ result: { audio_drive_duration: 18 }, pending: { audio_drive_duration: 0 } });
  const quote = (inputs) => m.estimateGenerationCostCny('video', 'dashscope:wan2.2-s2v', {
    resolution: '720p', duration: 12, ...inputs,
  });
  expect(quote(quotes.result)).toBe(16.74);
  expect(quote(quotes.pending)).toBe(4.65);
});

it('quotes Kling 4.5 using the V2 resolution before any fallback', () => {
  const quote = (params) => m.estimateGenerationCostCny('video', 'kling:kling-4.5-preview', {
    duration: 20, ...params,
  });
  expect(quote({ kling_mode: 'std' })).toBe(11.4);
  expect(quote({ kling_mode: 'draft' })).toBe(11.4);
  expect(quote({ resolution: '480p' })).toBe(2.2);
});

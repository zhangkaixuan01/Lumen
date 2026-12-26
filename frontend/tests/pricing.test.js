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
        test({ duration: 13, audio_drive: true, generate_audio: false });
        test({ duration: 6, draft_task_id: false, resolution: '720p' });
        test({ duration_sec: 7.5, audio_duration: 12 });
        test({ duration: 12, audio_drive_duration: 3.25 });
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

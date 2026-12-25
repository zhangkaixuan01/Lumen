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
      if (key === 'audio')
        for (const text of ['测试', '测试'.repeat(80), '测试🎬'.repeat(100)]) test({ text });
      if (key === 'image')
        for (const resolution of m.getImageModelCapabilities(id).resolutions)
          for (const n of [1, 2, 4]) test({ resolution, n });
    }
  }
  const quotes = JSON.parse(
    execFileSync(
      resolve('../backend/.venv/bin/python'),
      [
        '-c',
        'import json,sys; from app.core.pricing import estimate_generation_cost_cny as estimate; print(json.dumps([estimate(k,m,p)[0] for k,m,p,v in json.load(sys.stdin)]))',
      ],
      { cwd: '../backend', input: JSON.stringify(samples), encoding: 'utf8' },
    ),
  );
  expect(samples.length).toBeGreaterThan(600);
  expect(samples.filter((row, i) => Math.abs(row[3] - quotes[i]) > 1e-6)).toEqual([]);
});

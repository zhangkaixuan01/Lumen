// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import matrix from '../../backend/tests/fixtures/model_credentials.json';
import { mapProviderSettingsToRuntimeStatus } from '../src/api/settings';
import { isNodeModelProviderConfigured } from '../src/config/models/selection';
import { estimateGenerationCostCny } from '../src/config/models/pricing';
import { versionOutput } from '../src/lib/mediaNodeRules';
import { videoSound } from '../src/config/models/videoAudio';

describe('personal generation credentials', () => {
  for (const row of matrix.cases) {
    it('matches the shared matrix for ' + (row.fields.join(' + ') || 'empty'), () => {
      const has = (key: string) => row.fields.includes(key);
      const status = mapProviderSettingsToRuntimeStatus({
        fields: Object.fromEntries(row.fields.map(key => [key, { configured: true, value: '••' }])),
        deepseek_enabled: has('deepseek_api_key'),
        ark_enabled: has('volcengine_ark_api_key'),
        speech_enabled: has('volcengine_speech_api_key') ||
          (has('volcengine_speech_app_id') && has('volcengine_speech_access_token')),
        dashscope_key_enabled: has('dashscope_api_key'),
        dashscope_enabled: has('dashscope_api_key') && has('dashscope_endpoint'),
        kling_enabled: has('kling_api_key') || (has('kling_access_key') && has('kling_secret_key')),
      });
      expect(status.volcengineIclTrainEnabled).toBe(row.training);
      expect(matrix.models.map((model, index) =>
        Number(isNodeModelProviderConfigured(index < 3 ? 'audio' : 'video', model, status)))).toEqual(row.allowed);
    });
  }
});

it('does not convert a reference into a video sound switch', () => {
  const seedance = 'volcengine:doubao-seedance-2-5-260628';
  for (const key of ['generate_audio', 'with_audio', 'audio']) {
    expect(videoSound(seedance, { [key]: false })).toEqual({ enabled: false, conflict: false });
  }
  expect(videoSound(seedance, { audio: 'false' }).enabled).toBe(true);
  expect(videoSound(seedance, { audio: false }, true).conflict).toBe(true);
  expect(videoSound(seedance, { audio: false, has_audio_reference: true }).conflict).toBe(true);
  expect(videoSound(seedance, { generate_audio: ['false'] }).conflict).toBe(true);
  expect(videoSound(seedance, { audio: true }, true).conflict).toBe(false);
  expect(videoSound(seedance, { audio: true, with_audio: 'off' }).conflict).toBe(true);
  expect(videoSound(seedance, { audio: false, reference_audios: ['ref'] }).conflict).toBe(true);
  expect(videoSound(seedance, { audio: false, reference_audios: [] }).conflict).toBe(false);
  expect(videoSound('kling:kling-v3', { audio: false }).enabled).toBe(true);
  expect(videoSound('kling:kling-v3', { sound: 'off' }).enabled).toBe(false);
  expect(estimateGenerationCostCny('video', 'kling:kling-v3', { with_audio: false }))
    .toEqual(estimateGenerationCostCny('video', 'kling:kling-v3', { sound: 'off' }));
});

it('quotes known short sound effects by duration, leaving speech and unknown duration unchanged', () => {
  const model = 'volcengine:doubao-seed-audio-1-5-261128';
  for (const params of [{ duration: 4 }, { duration_sec: '4s' }, { duration_ms: 4000 }, { duration_ms: '4000ms' }, { prompt: '4 秒海浪' }, { prompt: '4s海浪' }, { prompt: '音效，时长：4秒' }]) {
    expect(estimateGenerationCostCny('audio', model, { ...params, purpose: 'sfx' })).toBe(0.0667);
  }
  expect(estimateGenerationCostCny('audio', model, { purpose: 'sfx' })).toBe(0.5);
  expect(estimateGenerationCostCny('audio', model, { purpose: 'voice', duration: 4 })).toBe(0.5);
});

it('does not interpret a cue or multiple durations as a short sound effect', () => {
  expect(estimateGenerationCostCny('audio', matrix.models[2], { purpose: 'sfx', duration_ms: '4秒' })).toBe(0.5);
  expect(estimateGenerationCostCny('audio', matrix.models[2], { purpose: 'sfx', duration_ms: 1 })).toBe(0.0001);
  for (const prompt of ['第4秒敲鼓', '4-6s', '4 秒海浪，3 秒风声', '4 秒后敲鼓', '4s later, bells ring']) {
    expect(estimateGenerationCostCny('audio', matrix.models[2], { audio_task_type: 'sound_effect', prompt })).toBe(0.5);
  }
});

it('shows measured audio facts only for their own video version', () => {
  const first = { version: 1, url: 'v1', has_audio: true, has_audio_signal: true, audio_mismatch: true, duration_sec: 4 };
  const old = versionOutput(first);
  expect(old).toMatchObject({ has_audio_signal: true, audio_mismatch: true, duration_sec: 4 });
  const next = versionOutput({ version: 2, url: 'v2', has_audio: false }, old);
  expect(next.has_audio).toBe(false);
  expect(next.has_audio_signal).toBeUndefined();
  expect(next.audio_mismatch).toBeUndefined();
  expect(next.duration_sec).toBeUndefined();
});

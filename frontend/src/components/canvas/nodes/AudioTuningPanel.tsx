import { formatSpeechRate } from './audioParams';
import { SegmentedControl, Slider, Switch } from '@/components/ui';
import {
  AUDIO_DIALOGUE_ENHANCEMENT_OPTIONS, type AudioFormat, type AudioDialogueEnhancement,
} from '@/config/models';
import { LAYERS } from '@/lib/layers';

interface AudioTuning {
  format: AudioFormat;
  speed_ratio: number;
  volume_ratio: number;
  pitch: number;
  dialogue_enhancement: AudioDialogueEnhancement;
  include_video: boolean;
  subtitles: boolean;
}

interface AudioTuningProps {
  menuPopDirectionCls: string;
  supportsFormatSelect: boolean;
  availableFormatOptions: readonly { id: AudioFormat; label: string }[];
  isDefaultTuning: boolean;
  isMiniMaxMusic: boolean;
  supportsSpeedSlider: boolean;
  supportsPitchSlider: boolean;
  supportsVolumeSlider: boolean;
  isSpeedLockedByVideo: boolean;
  isDubbingMode: boolean;
  showVideoToggle: boolean;
  isSeparateMode: boolean;
  values: AudioTuning;
  onChange: (patch: Partial<AudioTuning>) => void;
}

export function AudioTuningPanel({
  menuPopDirectionCls, supportsFormatSelect, availableFormatOptions, isDefaultTuning, isMiniMaxMusic,
  supportsSpeedSlider, supportsPitchSlider, supportsVolumeSlider, isSpeedLockedByVideo, isDubbingMode,
  showVideoToggle, isSeparateMode, values, onChange,
}: AudioTuningProps) {
  const hasAnyTuningSlider = supportsSpeedSlider || supportsPitchSlider || supportsVolumeSlider;
  const {
    format: effectiveAudioFormat, speed_ratio: speedRatio, pitch, volume_ratio: volumeRatio,
    dialogue_enhancement: dialogueEnhancement, include_video: includeVideo, subtitles: subtitlesOn,
  } = values;
  return (
    <div
      style={{ zIndex: LAYERS.INLINE_POPOVER }}
      className={`${menuPopDirectionCls} nodrag nopan absolute left-0 max-h-[min(360px,calc(var(--lumen-stage-h,100vh)-180px))] w-[268px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] space-y-3 overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-3.5 shadow-lm-lg`}
    >
      {supportsFormatSelect ? (
        <div>
          <div className="mb-1.5 flex items-center justify-between">
            <span className="text-[11px] font-medium text-fg-faint">输出格式</span>
            {!isDefaultTuning && (
              <button
                type="button"
                onClick={() => {
                  onChange({
                    speed_ratio: 1.0,
                    pitch: 0,
                    volume_ratio: 1.0,
                    subtitles: false,
                    dialogue_enhancement: 'off',
                  });
                }}
                className="text-[11px] font-medium text-accent hover:underline cursor-pointer"
              >
                重置参数
              </button>
            )}
          </div>
          <SegmentedControl<AudioFormat>
            ariaLabel="输出格式"
            size="sm"
            fullWidth
            value={effectiveAudioFormat}
            onChange={(val) => {
              onChange({ format: val });
            }}
            options={availableFormatOptions.map((f) => ({
              value: f.id,
              label: f.label,
            }))}
          />
        </div>
      ) : (
        <div className="flex items-center justify-between text-[11px] text-fg-faint">
          <span>
            {isMiniMaxMusic
              ? '输出格式：MP3（44.1kHz / 256kbps）'
              : '输出格式：WAV（Qwen3-TTS 固定）'}
          </span>
          {!isDefaultTuning && (
            <button
              type="button"
              onClick={() => {
                onChange({ subtitles: false });
              }}
              className="font-medium text-accent hover:underline cursor-pointer"
            >
              重置参数
            </button>
          )}
        </div>
      )}

      {hasAnyTuningSlider && (
        <div className="space-y-2.5">
          {supportsSpeedSlider && (
            <div
              title={isSpeedLockedByVideo ? '同步输出视频时语速自动锁定原速' : undefined}
              className={`space-y-1 ${isSpeedLockedByVideo ? 'opacity-60' : ''}`}
            >
              <div className="flex items-center justify-between text-[12px]">
                <span className="text-fg-muted">语速</span>
                <span className="font-medium tabular-nums text-fg">
                  {isSpeedLockedByVideo ? '1.0x (原速)' : formatSpeechRate(speedRatio)}
                </span>
              </div>
              <Slider
                min={0.5}
                max={2.0}
                step={0.01}
                value={isSpeedLockedByVideo ? 1.0 : speedRatio}
                disabled={isSpeedLockedByVideo}
                ariaLabel="语速"
                onChange={(val) => {
                  onChange({ speed_ratio: val });
                }}
              />
            </div>
          )}

          {supportsPitchSlider && (
            <div className="space-y-1">
              <div className="flex items-center justify-between text-[12px]">
                <span className="text-fg-muted">声调</span>
                <span className="font-medium tabular-nums text-fg">
                  {pitch > 0 ? `+${pitch}` : pitch}
                </span>
              </div>
              <Slider
                min={-12}
                max={12}
                step={1}
                value={pitch}
                ariaLabel="声调"
                onChange={(val) => {
                  onChange({ pitch: val });
                }}
              />
            </div>
          )}

          {supportsVolumeSlider && (
            <div className="space-y-1">
              <div className="flex items-center justify-between text-[12px]">
                <span className="text-fg-muted">音量</span>
                <span className="font-medium tabular-nums text-fg">
                  {volumeRatio.toFixed(1)}x
                </span>
              </div>
              <Slider
                min={0.5}
                max={2.0}
                step={0.1}
                value={volumeRatio}
                ariaLabel="音量"
                onChange={(val) => {
                  onChange({ volume_ratio: val });
                }}
              />
            </div>
          )}
        </div>
      )}

      {isDubbingMode && (
        <div title="压低背景音">
          <div className="mb-1.5 text-[11px] font-medium text-fg-faint">
            人声增强
          </div>
          <SegmentedControl<AudioDialogueEnhancement>
            ariaLabel="人声增强"
            size="sm"
            fullWidth
            value={dialogueEnhancement}
            onChange={(val) => {
              onChange({ dialogue_enhancement: val });
            }}
            options={AUDIO_DIALOGUE_ENHANCEMENT_OPTIONS.map((o) => ({
              value: o.value,
              label: o.label,
            }))}
          />
        </div>
      )}

      {showVideoToggle && (
        <div className="flex items-center justify-between gap-3 border-t border-line pt-2.5">
          <span className="text-[12px] text-fg-muted">
            {isDubbingMode ? '同步输出「翻配视频」节点' : '同步输出「配音视频」节点'}
          </span>
          <Switch
            size="sm"
            checked={includeVideo}
            ariaLabel="同步输出视频节点"
            onChange={(val) => {
              onChange({ include_video: val });
            }}
          />
        </div>
      )}

      {!isSeparateMode && (
        <div className="flex items-center justify-between gap-3 border-t border-line pt-2.5">
          <span className="text-[12px] text-fg-muted">
            {isDubbingMode ? '自动生成「双语字幕」节点' : '自动生成「音频字幕」节点'}
          </span>
          <Switch
            size="sm"
            checked={subtitlesOn}
            ariaLabel="自动生成音频字幕节点"
            onChange={(val) => {
              onChange({ subtitles: val });
            }}
          />
        </div>
      )}
    </div>
  );
}

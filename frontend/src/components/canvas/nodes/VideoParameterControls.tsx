import { useMemo } from 'react';
import { Badge } from '@/components/ui';
import {
  clampVideoDurationForModel, getVideoDurationPresetsForModel, getVideoModelCapabilities,
  isMiniMaxH3Model, VIDEO_RATIO_SPECS, type VideoRatio, type VideoResolution,
} from '@/config/models';
import { MiniRatioFrame } from './shared/NodePinColorMenu';

export function VideoRatioControl({
  selectedModel, hasAnyVisualRef, effectiveDisplayRatio, isRatioLockedByMode, handleSelectRatio,
}: {
  selectedModel: string;
  hasAnyVisualRef: boolean;
  effectiveDisplayRatio: VideoRatio;
  isRatioLockedByMode: boolean;
  handleSelectRatio: (ratio: VideoRatio) => void;
}) {
  const modelCaps = getVideoModelCapabilities(selectedModel);
  const displayedRatioSpecs = useMemo(() => {
    const allowed = modelCaps.allowedRatios;
    let filtered =
      Array.isArray(allowed) && allowed.length > 0
        ? VIDEO_RATIO_SPECS.filter((sp) => allowed.includes(sp.ratio))
        : VIDEO_RATIO_SPECS;
    if (isMiniMaxH3Model(selectedModel) && !hasAnyVisualRef) {
      filtered = filtered.filter((sp) => sp.ratio !== 'adaptive');
    }
    return filtered.length > 0 ? filtered : VIDEO_RATIO_SPECS;
  }, [modelCaps.allowedRatios, selectedModel, hasAnyVisualRef]);
  return (
    <div>
      <div className="mb-1.5 flex items-center justify-between gap-2 text-[11px] font-medium text-fg-muted">
        <span>画面比例</span>
        {isRatioLockedByMode && (
          <Badge tone="accent" className="text-[10px]">
            自动对齐输入
          </Badge>
        )}
      </div>
      <div
        className={`grid gap-1 ${
          displayedRatioSpecs.length <= 3
            ? 'grid-cols-3'
            : displayedRatioSpecs.length <= 4
              ? 'grid-cols-4'
              : displayedRatioSpecs.length <= 6
                ? 'grid-cols-6'
                : 'grid-cols-7'
        } ${isRatioLockedByMode ? 'opacity-50' : ''}`}
      >
        {displayedRatioSpecs.map((sp) => {
          const isAct = isRatioLockedByMode
            ? sp.ratio === 'adaptive'
            : effectiveDisplayRatio === sp.ratio;
          return (
            <button
              key={sp.ratio}
              type="button"
              disabled={isRatioLockedByMode}
              title={
                isRatioLockedByMode
                  ? 'Seedance 旗舰模型首尾帧 / 编辑 / 延长模式自动沿用输入画幅'
                  : undefined
              }
              onClick={() => handleSelectRatio(sp.ratio)}
              className={`flex flex-col items-center justify-center gap-1 rounded-[8px] border py-1.5 transition-colors ${
                isRatioLockedByMode
                  ? 'cursor-not-allowed'
                  : 'cursor-pointer'
              } ${
                isAct
                  ? 'border-accent/40 bg-accent-soft text-accent'
                  : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
              }`}
            >
              <MiniRatioFrame
                iconW={sp.iconW}
                iconH={sp.iconH}
                active={isAct}
              />
              <span className="text-[10px] font-medium tabular-nums">
                {sp.label}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}

export function VideoDurationControl({
  selectedModel, resolution, duration, isHailuo23Locked1080p, isDurationLockedByMode, handleSelectDuration,
}: {
  selectedModel: string;
  resolution: VideoResolution;
  duration: number;
  isHailuo23Locked1080p: boolean;
  isDurationLockedByMode: boolean;
  handleSelectDuration: (duration: number) => void;
}) {
  const modelCaps = getVideoModelCapabilities(selectedModel);
  const durationPresets = useMemo(
    () => getVideoDurationPresetsForModel(selectedModel, resolution),
    [selectedModel, resolution],
  );
  const hasDiscreteDurationsOnly =
    (Array.isArray(modelCaps.discreteDurations) && modelCaps.discreteDurations.length > 0) ||
    modelCaps.minDuration >= modelCaps.maxDuration;
  const totalDurationChipCount =
    (modelCaps.supportsAdaptiveDuration ? 1 : 0) + durationPresets.length;
  return (
    <div>
      <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-muted">
        <span className="inline-flex items-center gap-1.5">
          <span>
            生成时长
            <span className="ml-1 text-[10px] text-fg-faint">
              {hasDiscreteDurationsOnly
                ? `（${durationPresets.map((d) => `${d}s`).join(' / ')}）`
                : `（${modelCaps.minDuration} ~ ${modelCaps.maxDuration}s）`}
            </span>
          </span>
          {isHailuo23Locked1080p && (
            <span className="rounded-[4px] bg-warn/14 px-1.5 py-0.5 text-[10px] font-medium text-warn">
              1080P 仅支持 6s
            </span>
          )}
        </span>
        {isDurationLockedByMode ? (
          <Badge tone="accent" className="text-[10px]">
            自动对齐输入
          </Badge>
        ) : (
          <span className="tabular-nums text-fg">
            {duration === -1 ? '自适应' : `${duration}s`}
          </span>
        )}
      </div>
      <div
        className={`space-y-2 ${isDurationLockedByMode ? 'opacity-50' : ''}`}
      >
        <div
          style={{
            gridTemplateColumns: `repeat(${Math.max(1, Math.min(9, totalDurationChipCount))}, minmax(0, 1fr))`,
          }}
          className="grid gap-0.5 rounded-[8px] border border-line bg-control p-0.5"
        >
          {modelCaps.supportsAdaptiveDuration && (
            <button
              type="button"
              disabled={isDurationLockedByMode}
              onClick={() => handleSelectDuration(-1)}
              title={
                isDurationLockedByMode
                  ? 'Seedance 旗舰模型视频编辑模式自动保持与原视频一致的时长'
                  : '由模型根据脚本与参考素材自动决定时长'
              }
              className={`h-6 rounded-[6px] text-[10px] font-medium transition-colors ${
                isDurationLockedByMode
                  ? 'cursor-not-allowed'
                  : 'cursor-pointer'
              } ${
                isDurationLockedByMode || duration === -1
                  ? 'bg-panel text-fg ring-1 ring-line-strong shadow-lm-sm dark:bg-elevated'
                  : 'text-fg-muted hover:text-fg'
              }`}
            >
              自适应
            </button>
          )}
          {durationPresets.map((sec) => {
            const isAct = !isDurationLockedByMode && duration === sec;
            return (
              <button
                key={sec}
                type="button"
                disabled={isDurationLockedByMode}
                onClick={() => handleSelectDuration(sec)}
                className={`h-6 rounded-[6px] text-[11px] font-medium tabular-nums transition-colors ${
                  isDurationLockedByMode
                    ? 'cursor-not-allowed'
                    : 'cursor-pointer'
                } ${
                  isAct
                    ? 'bg-panel text-fg ring-1 ring-line-strong shadow-lm-sm dark:bg-elevated'
                    : 'text-fg-muted hover:text-fg'
                }`}
              >
                {sec}s
              </button>
            );
          })}
        </div>
        {!hasDiscreteDurationsOnly && (
          <input
            type="range"
            min={modelCaps.minDuration}
            max={modelCaps.maxDuration}
            step={1}
            disabled={isDurationLockedByMode}
            value={
              duration === -1
                ? Math.min(
                    modelCaps.maxDuration,
                    Math.max(modelCaps.minDuration, 5),
                  )
                : clampVideoDurationForModel(
                    duration,
                    selectedModel,
                    resolution,
                  )
            }
            onChange={(e) => handleSelectDuration(Number(e.target.value))}
            aria-label="视频生成时长"
            className={`h-1.5 w-full accent-[var(--lm-cta)] ${
              isDurationLockedByMode
                ? 'cursor-not-allowed'
                : 'cursor-pointer'
            }`}
          />
        )}
      </div>
    </div>
  );
}

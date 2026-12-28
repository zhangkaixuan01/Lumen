import { estimateGenerationCostCny, getShortNodeModelLabel } from '@/config/models';
import { formatCostCny } from '@/components/chat/chatHelpers';
import type { ImageStudioTool } from '@/store/useRuntimeStore';
import { cropPixels } from '@/lib/mediaTools';
import { pixelSize } from '@/lib/mediaFacts';

type PlanOptions = {
  tool: ImageStudioTool | 'outpaint'; title: string; model: string; size: string;
  input: { w: number; h: number } | null; output: { w: number; h: number };
  rect: { x: number; y: number; w: number; h: number }; grid: number;
  hasPrompt: boolean; ratio: string; layers: boolean;
};

export function studioActions(p: PlanOptions) {
  const { tool, input, rect, output, grid } = p;
  const local = tool === 'resize' || tool === 'crop' || tool === 'split';
  const copy = local || tool === 'annotate' || tool === 'relight';
  const ai = !local && (tool !== 'annotate' || p.hasPrompt);
  let size = pixelSize(input?.w, input?.h);
  if (tool === 'resize') size = pixelSize(output.w, output.h);
  if (tool === 'split') size = `${grid * grid} 张 · ${grid}×${grid} 等分`;
  if (tool === 'crop' && input) {
    const { sw, sh } = cropPixels(input.w, input.h, rect);
    size = pixelSize(sw, sh);
  }
  const aiSize = tool === 'cutout' ? (p.layers ? '图层数量与尺寸待定' : '透明图尺寸待定') :
    [tool === 'outpaint' && p.ratio, p.size].filter(Boolean).join(' · ');
  return { local: copy ? size : null, ai: ai ? aiSize : null };
}

export function ImageStudioPlan(p: PlanOptions & {
  blocked?: string; configure: () => void; quoteParams: Record<string, unknown>;
}) {
  const action = studioActions(p);
  const estimate = action.ai ? estimateGenerationCostCny('image', p.model, p.quoteParams) : 0;
  return <div className="space-y-0.5 text-[11px] leading-4 text-fg-muted">
    <p className="truncate" title={p.title}>源图「{p.title}」· 新建节点，原图保留</p>
    {action.local && <p>本地处理并上传 · {action.local} · 无模型费</p>}
    {action.ai && <p>AI · {getShortNodeModelLabel('image', p.model)} · {action.ai} ·
      {estimate > 0 ? ` 预估 ¥${formatCostCny(estimate)}` : ' 费用待确认'}，以服务商账单为准</p>}
    {action.ai && p.blocked && <button type="button" onClick={p.configure} className="text-left text-accent hover:underline">
      {p.blocked} · 去设置
    </button>}
  </div>;
}

export function imageFileBase(title: string, version?: number) {
  const base = title.replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_').trim().slice(0, 60) || '图片';
  return version ? `${base}_v${version}` : base;
}

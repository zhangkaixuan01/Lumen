import { requestVersionChange } from '@/store/versionReview';
import { reviewContext, waitForReviewWrites } from '@/lib/reviewPlan';
import { agentSetupHint } from '@/lib/agentSetup';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { GENERATION_MODE_OPTIONS } from '@/config/agentPreferences';
import { useCopy } from '@/lib/localeText';
import { explicitRunScope } from '@/api/agentRuns';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useReactFlow, useStore } from '@xyflow/react';
import {
  ArrowUp,
  Check,
  Eraser,
  Loader2,
  Mic,
  Palette,
  Trash2,
  Undo2,
  X,
} from 'lucide-react';
import { useVoiceAsr } from '@/components/chat/useVoiceAsr';
import { buildMentionRightGuard } from '@/components/common/AtMentionMenu';
import { Badge, Button, IconButton, Kbd, SegmentedControl, Tooltip } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import {
  stopReceptionRunApi,
  triggerReceptionRun,
  uploadAssetFile,
} from '@/lib/api';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { annotationNoteBox } from '@/lib/dockPlacement';
import { LAYERS } from '@/lib/layers';
import { exportRegionBinaryMaskFile } from '@/lib/mediaTools';
import { resolveViewportFlowRect } from '@/lib/viewportGeometry';
import { draftKey, dropDraft, readDraft, saveDraft } from '@/store/tabDrafts';
import {
  mergeActiveCharacterCards,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import {
  markRunTerminated,
  placeAgentCursorForSend,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import type { CharacterCardItem, LumenNode, NodeModality } from '@/types/canvas';

function escapeMentionPattern(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function resolveMarkupCharacterIds(text: string, cards: CharacterCardItem[]): string[] {
  if (!text.trim() || cards.length === 0) return [];
  const tokenEntries: { token: string; cardId: string; isPrimary: boolean }[] = [];
  for (const card of cards) {
    if (!card?.id) continue;
    const primary = (card.name || '').trim().replace(/^@+/, '');
    if (primary) {
      tokenEntries.push({ token: primary, cardId: card.id, isPrimary: true });
    }
    for (const rawAlias of card.aliases ?? []) {
      const alias = (rawAlias || '').trim().replace(/^@+/, '');
      if (alias && alias.toLowerCase() !== primary.toLowerCase()) {
        tokenEntries.push({ token: alias, cardId: card.id, isPrimary: false });
      }
    }
  }
  if (tokenEntries.length === 0) return [];
  tokenEntries.sort((a, b) => {
    if (b.token.length !== a.token.length) return b.token.length - a.token.length;
    return Number(b.isPrimary) - Number(a.isPrimary);
  });

  const tokenToCardId = new Map<string, string>();
  for (const entry of tokenEntries) {
    const lower = entry.token.toLowerCase();
    if (!tokenToCardId.has(lower)) {
      tokenToCardId.set(lower, entry.cardId);
    }
  }

  const claimed = new Array<boolean>(text.length).fill(false);
  const isClaimed = (start: number, end: number): boolean => {
    for (let i = start; i < end; i += 1) {
      if (claimed[i]) return true;
    }
    return false;
  };
  const claim = (start: number, end: number): void => {
    for (let i = start; i < end; i += 1) {
      claimed[i] = true;
    }
  };

  const resolved = new Set<string>();
  const orderedTokens = Array.from(tokenToCardId.keys());
  const atAltPattern = orderedTokens
    .map((tok) => `${escapeMentionPattern(tok)}${buildMentionRightGuard(tok)}`)
    .join('|');
  if (atAltPattern) {
    const atRe = new RegExp(`@(${atAltPattern})`, 'gi');
    let m: RegExpExecArray | null;
    while ((m = atRe.exec(text)) !== null) {
      const start = m.index;
      const end = start + m[0].length;
      if (isClaimed(start, end)) continue;
      const cid = tokenToCardId.get((m[1] || '').toLowerCase());
      if (cid) {
        claim(start, end);
        resolved.add(cid);
      }
    }
  }

  const delimAltPattern = orderedTokens.map((tok) => escapeMentionPattern(tok)).join('|');
  if (delimAltPattern) {
    for (const pat of [
      `\\[(${delimAltPattern})\\]`,
      `「(${delimAltPattern})」`,
      `【(${delimAltPattern})】`,
    ]) {
      const delimRe = new RegExp(pat, 'gi');
      let m: RegExpExecArray | null;
      while ((m = delimRe.exec(text)) !== null) {
        const start = m.index;
        const end = start + m[0].length;
        if (isClaimed(start, end)) continue;
        const cid = tokenToCardId.get((m[1] || '').toLowerCase());
        if (cid) {
          claim(start, end);
          resolved.add(cid);
        }
      }
    }
  }

  return Array.from(resolved);
}

interface FlowPoint {
  x: number;
  y: number;
}

type MarkKind = 'point' | 'loop' | 'arrow';

interface MatchedTargetItem {
  id: string;
  title: string;
  isGroup?: boolean;
  modality?: NodeModality;
  version?: number;
  versionId?: string;
  bounds: { x: number; y: number; w: number; h: number };
}

interface RegionNorm {
  x: number;
  y: number;
  w: number;
  h: number;
}

interface PointNorm {
  x: number;
  y: number;
  x_pct: number;
  y_pct: number;
}

interface AnnotationMark {
  id: string;
  kind: MarkKind;
  points: FlowPoint[];
  color: string;
  strokeWidth: number;
  note: string;
  targetNodes: MatchedTargetItem[];
  binding?: string;
  targetNodeId?: string;
  targetNodeTitle?: string;
  sourceNodeId?: string;
  sourceNodeTitle?: string;
  sourceVersion?: number;
  sourceVersionId?: string;
  sourceBounds?: { x: number; y: number; w: number; h: number };
  regionNorm?: RegionNorm;
  pointNorm?: PointNorm;
  bbox?: { x: number; y: number; w: number; h: number };
  centerAnchor: FlowPoint;
}

/**
 * 16-color Studio Markup Palette (2×8 rectangular grid, neutral slate #94A3B8).
 */
const STUDIO_SWATCHES: readonly { color: string; label: string }[] = [
  { color: '#EF4444', label: '绯红' },
  { color: '#F97316', label: '暖橙' },
  { color: '#FACC15', label: '明黄' },
  { color: '#84CC16', label: '青柠绿' },
  { color: '#34D399', label: '薄荷绿' },
  { color: '#2DD4BF', label: '青碧' },
  { color: '#38BDF8', label: '晴空蓝' },
  { color: '#60A5FA', label: '矢车菊蓝' },
  { color: '#818CF8', label: '靛蓝紫' },
  { color: '#C084FC', label: '薰衣草紫' },
  { color: '#F472B6', label: '樱花粉' },
  { color: '#FCA5A5', label: '珊瑚粉' },
  { color: '#FDBA74', label: '琥珀橙' },
  { color: '#FFFFFF', label: '纯白' },
  { color: '#94A3B8', label: '岩板灰' },
  { color: '#18181B', label: '曜石黑' },
];

const QUICK_COLOR_DOTS: readonly { color: string; label: string }[] = [
  { color: '#EF4444', label: '绯红' },
  { color: '#F97316', label: '暖橙' },
  { color: '#FACC15', label: '明黄' },
  { color: '#34D399', label: '薄荷绿' },
  { color: '#38BDF8', label: '晴空蓝' },
  { color: '#C084FC', label: '薰衣草紫' },
  { color: '#FFFFFF', label: '纯白' },
];

type StrokeKey = '4' | '7' | '11';

const STROKE_OPTIONS: readonly { value: StrokeKey; width: number; label: string }[] = [
  { value: '4', width: 4, label: '细' },
  { value: '7', width: 7, label: '中' },
  { value: '11', width: 11, label: '粗' },
];

const SUMMARY_DICTATION_KEY = '__summary__';
const IDLE_TRANSFORM: [number, number, number] = [0, 0, 1];

function dist(a: FlowPoint, b: FlowPoint): number {
  return Math.hypot(b.x - a.x, b.y - a.y);
}

function clamp01(v: number): number {
  return Math.min(1, Math.max(0, Math.round(v * 1000) / 1000));
}

function computeNormalizedPointOnNode(
  p: FlowPoint,
  bounds: { x: number; y: number; w: number; h: number },
): PointNorm {
  const nx = Math.min(1, Math.max(0, (p.x - bounds.x) / bounds.w));
  const ny = Math.min(1, Math.max(0, (p.y - bounds.y) / bounds.h));
  return {
    x: Number(nx.toFixed(4)),
    y: Number(ny.toFixed(4)),
    x_pct: Number((nx * 100).toFixed(1)),
    y_pct: Number((ny * 100).toFixed(1)),
  };
}

function classifyGesture(pts: FlowPoint[], zoom: number): MarkKind {
  if (pts.length < 2) return 'point';
  let arcLen = 0;
  for (let i = 1; i < pts.length; i += 1) {
    arcLen += dist(pts[i - 1], pts[i]);
  }
  const screenLen = arcLen * zoom;
  if (screenLen < 10) return 'point';

  const chordScreen = dist(pts[0], pts[pts.length - 1]) * zoom;
  if (chordScreen < Math.max(52, screenLen * 0.36)) {
    return 'loop';
  }
  return 'arrow';
}

function buildSmoothSvgPath(pts: FlowPoint[]): string {
  if (pts.length === 0) return '';
  if (pts.length === 1) {
    const p = pts[0];
    return `M ${p.x} ${p.y} L ${p.x + 0.01} ${p.y + 0.01}`;
  }
  if (pts.length === 2) {
    return `M ${pts[0].x} ${pts[0].y} L ${pts[1].x} ${pts[1].y}`;
  }
  let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  for (let i = 1; i < pts.length - 1; i += 1) {
    const midX = (pts[i].x + pts[i + 1].x) / 2;
    const midY = (pts[i].y + pts[i + 1].y) / 2;
    d += ` Q ${pts[i].x.toFixed(1)} ${pts[i].y.toFixed(1)}, ${midX.toFixed(1)} ${midY.toFixed(1)}`;
  }
  const last = pts[pts.length - 1];
  d += ` L ${last.x.toFixed(1)} ${last.y.toFixed(1)}`;
  return d;
}

function computeArrowHeadPolygon(pts: FlowPoint[], headSize: number): string | null {
  if (pts.length < 2) return null;
  const tip = pts[pts.length - 1];
  let ref = pts[0];
  for (let i = pts.length - 2; i >= 0; i -= 1) {
    if (dist(pts[i], tip) >= headSize * 0.7) {
      ref = pts[i];
      break;
    }
  }
  const angle = Math.atan2(tip.y - ref.y, tip.x - ref.x);
  const spread = Math.PI / 6.2;
  const x1 = tip.x + Math.cos(angle) * (headSize * 0.28);
  const y1 = tip.y + Math.sin(angle) * (headSize * 0.28);
  const x2 = x1 - Math.cos(angle - spread) * headSize;
  const y2 = y1 - Math.sin(angle - spread) * headSize;
  const x3 = x1 - Math.cos(angle + spread) * headSize;
  const y3 = y1 - Math.sin(angle + spread) * headSize;
  return `${x1.toFixed(1)},${y1.toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)} ${x3.toFixed(1)},${y3.toFixed(1)}`;
}

function getBadgeFlowPosition(mark: AnnotationMark): FlowPoint {
  if (mark.points.length === 0) return { x: 0, y: 0 };
  if (mark.kind === 'loop') {
    let topPt = mark.points[0];
    for (const p of mark.points) {
      if (p.y < topPt.y) topPt = p;
    }
    return topPt;
  }
  return mark.points[0];
}

function getNoteAnchorFlowPosition(mark: AnnotationMark): FlowPoint {
  if (mark.points.length === 0) return { x: 0, y: 0 };
  if (mark.kind === 'loop') {
    let minX = Infinity;
    let maxY = -Infinity;
    for (const p of mark.points) {
      if (p.x < minX) minX = p.x;
      if (p.y > maxY) maxY = p.y;
    }
    return { x: minX, y: maxY + 14 };
  }
  if (mark.kind === 'arrow') {
    return { x: mark.points[0].x + 22, y: mark.points[0].y + 8 };
  }
  return { x: mark.points[0].x + 20, y: mark.points[0].y + 10 };
}

function toTargetItem(n: LumenNode): MatchedTargetItem {
  if (n.type === 'groupNode') {
    const w = Number(n.measured?.width ?? n.style?.width ?? 560);
    const h = Number(n.measured?.height ?? n.style?.height ?? 340);
    return {
      id: n.id,
      title: n.data.title || '新建组',
      isGroup: true,
      bounds: { x: n.position.x, y: n.position.y, w, h },
    };
  }
  const w = n.measured?.width ?? n.width ?? n.data.cardWidth ?? 256;
  const h = n.measured?.height ?? n.height ?? n.data.cardHeight ?? 256;
  return {
    id: n.id,
    title: n.data.title || n.data.modality,
    modality: n.data.modality,
    version: n.data.output?.active_version,
    versionId: n.data.output?.active_version_id ?? undefined,
    bounds: { x: n.position.x, y: n.position.y, w, h },
  };
}

function detectTargetNodes(
  kind: MarkKind,
  pts: FlowPoint[],
): {
  targetNodes: MatchedTargetItem[];
  sourceNode?: MatchedTargetItem;
  regionNorm?: RegionNorm;
  pointNorm?: PointNorm;
  bbox?: { x: number; y: number; w: number; h: number };
  centerAnchor: FlowPoint;
} {
  if (pts.length === 0) {
    return { targetNodes: [], centerAnchor: { x: 0, y: 0 } };
  }
  const allVisible = useCanvasStore
    .getState()
    .nodes.filter((n) => !n.hidden && (n.type === 'mediaNode' || n.type === 'groupNode'));
  const mediaItems = allVisible.filter((n) => n.type === 'mediaNode').map(toTargetItem);
  const groupItems = allVisible.filter((n) => n.type === 'groupNode').map(toTargetItem);

  const hitPoint = (pt: FlowPoint, pad: number): MatchedTargetItem | undefined => {
    for (let i = mediaItems.length - 1; i >= 0; i -= 1) {
      const b = mediaItems[i].bounds;
      if (
        pt.x >= b.x - pad &&
        pt.x <= b.x + b.w + pad &&
        pt.y >= b.y - pad &&
        pt.y <= b.y + b.h + pad
      ) {
        return mediaItems[i];
      }
    }
    for (let i = groupItems.length - 1; i >= 0; i -= 1) {
      const b = groupItems[i].bounds;
      if (
        pt.x >= b.x - pad &&
        pt.x <= b.x + b.w + pad &&
        pt.y >= b.y - pad &&
        pt.y <= b.y + b.h + pad
      ) {
        return groupItems[i];
      }
    }
    return undefined;
  };

  if (kind === 'point') {
    const p = pts[0];
    const hit = hitPoint(p, 16);
    let pointNorm: PointNorm | undefined;
    if (hit && !hit.isGroup && hit.bounds.w > 0 && hit.bounds.h > 0) {
      pointNorm = computeNormalizedPointOnNode(p, hit.bounds);
    }
    return {
      targetNodes: hit ? [hit] : [],
      pointNorm,
      centerAnchor: { x: Math.round(p.x), y: Math.round(p.y) },
    };
  }

  if (kind === 'arrow') {
    const startPt = pts[0];
    const endPt = pts[pts.length - 1];
    const src = hitPoint(startPt, 24);
    const tgtCandidate = hitPoint(endPt, 42);
    const tgt = tgtCandidate && tgtCandidate.id === src?.id ? undefined : tgtCandidate;
    return {
      targetNodes: tgt ? [tgt] : [],
      sourceNode: src,
      centerAnchor: { x: Math.round(endPt.x), y: Math.round(endPt.y) },
    };
  }

  // Loop: compute exact bbox + geometric center ((minX + maxX)/2, (minY + maxY)/2)
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const p of pts) {
    if (p.x < minX) minX = p.x;
    if (p.x > maxX) maxX = p.x;
    if (p.y < minY) minY = p.y;
    if (p.y > maxY) maxY = p.y;
  }
  const bbox = {
    x: Math.round(minX),
    y: Math.round(minY),
    w: Math.max(1, Math.round(maxX - minX)),
    h: Math.max(1, Math.round(maxY - minY)),
  };
  const centerAnchor = {
    x: Math.round((minX + maxX) / 2),
    y: Math.round((minY + maxY) / 2),
  };

  const hitMedia: MatchedTargetItem[] = [];
  for (const it of mediaItems) {
    const b = it.bounds;
    const interX1 = Math.max(minX, b.x);
    const interY1 = Math.max(minY, b.y);
    const interX2 = Math.min(maxX, b.x + b.w);
    const interY2 = Math.min(maxY, b.y + b.h);
    if (interX2 > interX1 && interY2 > interY1) {
      hitMedia.push(it);
    }
  }

  // Sub-region crop detection when a loop lies mostly inside a single image node (< 85% of node area)
  if (hitMedia.length === 1 && hitMedia[0].modality === 'image') {
    const imgItem = hitMedia[0];
    const b = imgItem.bounds;
    const interX1 = Math.max(minX, b.x);
    const interY1 = Math.max(minY, b.y);
    const interX2 = Math.min(maxX, b.x + b.w);
    const interY2 = Math.min(maxY, b.y + b.h);
    const interW = Math.max(0, interX2 - interX1);
    const interH = Math.max(0, interY2 - interY1);
    const loopArea = Math.max(1, (maxX - minX) * (maxY - minY));
    const interArea = interW * interH;
    const nodeArea = Math.max(1, b.w * b.h);

    if (interArea >= loopArea * 0.6 && loopArea < nodeArea * 0.85 && interW >= 12 && interH >= 12) {
      const regionNorm: RegionNorm = {
        x: clamp01((interX1 - b.x) / b.w),
        y: clamp01((interY1 - b.y) / b.h),
        w: clamp01(interW / b.w),
        h: clamp01(interH / b.h),
      };
      return {
        targetNodes: [imgItem],
        regionNorm,
        bbox,
        centerAnchor,
      };
    }
  }

  const hitGroups: MatchedTargetItem[] = [];
  for (const grp of groupItems) {
    const b = grp.bounds;
    const interX1 = Math.max(minX, b.x);
    const interY1 = Math.max(minY, b.y);
    const interX2 = Math.min(maxX, b.x + b.w);
    const interY2 = Math.min(maxY, b.y + b.h);
    if (interX2 > interX1 && interY2 > interY1) {
      const interArea = (interX2 - interX1) * (interY2 - interY1);
      const grpArea = Math.max(1, b.w * b.h);
      if (interArea >= grpArea * 0.35 || hitMedia.length === 0) {
        hitGroups.push(grp);
      }
    }
  }

  return {
    targetNodes: [...hitMedia, ...hitGroups],
    bbox,
    centerAnchor,
  };
}

function formatMarkTargetLabel(mark: AnnotationMark): string {
  if (mark.kind === 'arrow') {
    if (mark.sourceNodeTitle && mark.targetNodeTitle) {
      return `@${mark.sourceNodeTitle} → @${mark.targetNodeTitle}`;
    }
    if (mark.sourceNodeTitle) {
      return `@${mark.sourceNodeTitle} → 画布位置`;
    }
    if (mark.targetNodeTitle) {
      return `指向 @${mark.targetNodeTitle}`;
    }
    return '箭头指向位置';
  }
  if (mark.regionNorm && mark.targetNodeTitle) {
    return `@${mark.targetNodeTitle}（局部区域）`;
  }
  if (mark.targetNodes.length > 1) {
    return `已框选 ${mark.targetNodes.length} 个对象`;
  }
  if (mark.targetNodeTitle) {
    return `@${mark.targetNodeTitle}`;
  }
  return '画布区域';
}

function MarkMiniThumb({ mark, index }: { mark: AnnotationMark; index: number }) {
  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const { pathD, arrowPoly } = useMemo(() => {
    if (mark.points.length <= 1) {
      return { pathD: '', arrowPoly: null as string | null };
    }
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (const p of mark.points) {
      if (p.x < minX) minX = p.x;
      if (p.x > maxX) maxX = p.x;
      if (p.y < minY) minY = p.y;
      if (p.y > maxY) maxY = p.y;
    }
    const spanX = Math.max(1, maxX - minX);
    const spanY = Math.max(1, maxY - minY);
    const scale = 24 / Math.max(spanX, spanY);
    const ox = (40 - spanX * scale) / 2;
    const oy = (40 - spanY * scale) / 2;
    const normPts = mark.points.map((p) => ({
      x: (p.x - minX) * scale + ox,
      y: (p.y - minY) * scale + oy,
    }));
    return {
      pathD: buildSmoothSvgPath(normPts),
      arrowPoly: mark.kind === 'arrow' ? computeArrowHeadPolygon(normPts, 5.5) : null,
    };
  }, [mark.kind, mark.points]);

  const upperColor = mark.color.toUpperCase();
  const strokeHex =
    upperColor === '#18181B' && resolvedTheme === 'dark'
      ? '#94A3B8'
      : upperColor === '#FFFFFF' && resolvedTheme === 'light'
        ? '#64748B'
        : mark.color;

  return (
    <div className="relative flex h-10 w-10 shrink-0 items-center justify-center overflow-hidden rounded-[8px] border border-line bg-control">
      <svg width="40" height="40" viewBox="0 0 40 40" fill="none">
        {mark.kind === 'point' ? (
          <circle cx="20" cy="18" r="4" fill={strokeHex} stroke="#FFFFFF" strokeWidth="1.2" />
        ) : (
          <>
            <path
              d={pathD}
              stroke={strokeHex}
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
            {arrowPoly && <polygon points={arrowPoly} fill={strokeHex} />}
          </>
        )}
      </svg>
      <span className="absolute bottom-1 left-1.5 text-[10px] font-semibold leading-none text-fg tabular-nums">
        {index + 1}
      </span>
    </div>
  );
}

function renderStrokeSvgElement(
  pts: FlowPoint[],
  kind: MarkKind,
  color: string,
  sWidth: number,
  keyId: string,
  invZoom: number,
  cachedPathD?: string,
) {
  if (pts.length === 0 || kind === 'point') return null;
  const d = cachedPathD ?? buildSmoothSvgPath(pts);
  const innerW = sWidth * invZoom;
  const outerW = (sWidth + 3.5) * invZoom;
  const haloColor = color.toUpperCase() === '#FFFFFF' ? '#27272A' : '#FFFFFF';
  const headSize = (sWidth * 2.3 + 9) * invZoom;
  const outerHeadPoly =
    kind === 'arrow' ? computeArrowHeadPolygon(pts, headSize + 2.4 * invZoom) : null;
  const innerHeadPoly = kind === 'arrow' ? computeArrowHeadPolygon(pts, headSize) : null;

  return (
    <g key={keyId}>
      <path
        d={d}
        stroke={haloColor}
        strokeWidth={outerW}
        strokeLinecap="round"
        strokeLinejoin="round"
        fill="none"
      />
      <path
        d={d}
        stroke={color}
        strokeWidth={innerW}
        strokeLinecap="round"
        strokeLinejoin="round"
        fill="none"
      />
      {outerHeadPoly && (
        <polygon
          points={outerHeadPoly}
          fill={haloColor}
          stroke={haloColor}
          strokeWidth={2.2 * invZoom}
          strokeLinejoin="round"
        />
      )}
      {innerHeadPoly && (
        <polygon
          points={innerHeadPoly}
          fill={color}
          stroke={haloColor}
          strokeWidth={1.4 * invZoom}
          strokeLinejoin="round"
        />
      )}
    </g>
  );
}

// Persist the exact objects the user drew on, never a signed URL or a generated mask.
type MarkNode = ReturnType<typeof useCanvasStore.getState>['nodes'][number];

function markBinding(mark: AnnotationMark, byId?: Map<string, MarkNode>) {
  return JSON.stringify([mark.sourceNodeId, ...mark.targetNodes.map((n) => n.id)].map((id) => {
    if (!id) return null;
    const n = byId ? byId.get(id) : useCanvasStore.getState().nodes.find((node) => node.id === id);
    if (!n || n.hidden) return 'missing';
    const out = n.type === 'mediaNode' ? n.data.output : undefined;
    return [id, n.position.x, n.position.y, n.data.title, out?.asset_id, out?.active_version_id, out?.active_version];
  }));
}

function changedBindings(marks: AnnotationMark[], nodes = useCanvasStore.getState().nodes) {
  if (!marks.length) return false;
  const byId = new Map(nodes.map((node) => [node.id, node]));
  return marks.some((mark) => mark.binding !== markBinding(mark, byId));
}

const validPoint = (p: FlowPoint) => Number.isFinite(p?.x) && Number.isFinite(p?.y);
const validBounds = (bounds: RegionNorm) =>
  validPoint(bounds) && Number.isFinite(bounds.w) && Number.isFinite(bounds.h);

function validMark(mark: AnnotationMark) {
  return typeof mark?.id === 'string' && !!mark.id && ['point', 'loop', 'arrow'].includes(mark.kind) &&
    typeof mark.note === 'string' && typeof mark.color === 'string' && Number.isFinite(mark.strokeWidth) &&
    Array.isArray(mark.points) && mark.points.length > 0 && mark.points.every(validPoint) &&
    validPoint(mark.centerAnchor) && (!mark.sourceBounds || validBounds(mark.sourceBounds)) &&
    Array.isArray(mark.targetNodes) && mark.targetNodes.every((target) =>
      typeof target?.id === 'string' && typeof target.title === 'string' && validBounds(target.bounds));
}

interface MarkupDraft {
  marks: AnnotationMark[];
  summaryText: string;
  inherited: string | null;
}

function MarkVersionComparison({ mark }: { mark: AnnotationMark }) {
  const nodes = useCanvasStore((s) => s.nodes);
  const targets = useMemo(() => {
    const byId = new Map<string, { id: string; version?: number; versionId?: string }>(
      mark.targetNodes.map((target) => [target.id, target]),
    );
    if (mark.sourceNodeId) byId.set(mark.sourceNodeId, {
      id: mark.sourceNodeId, version: mark.sourceVersion, versionId: mark.sourceVersionId,
    });
    return [...byId.values()];
  }, [mark]);
  useEffect(() => {
    const store = useCanvasStore.getState();
    for (const { id, version } of targets) {
      const node = store.nodes.find((n) => n.id === id && !n.hidden);
      if (!version || node?.type !== 'mediaNode') continue;
      const output = node.data.output;
      if (version !== output?.active_version && (output?.versions_trimmed ||
          (output?.versions_count ?? 0) > (output?.versions?.length ?? 0))) {
        void store.loadNodeVersions(id).catch(() => {});
      }
    }
  }, [targets]);
  return <>{targets.map(({ id, version, versionId }) => {
    const node = nodes.find((n) => n.id === id && !n.hidden);
    if (node?.type !== 'mediaNode') return null;
    const output = node.data.output;
    if (!version || version === output?.active_version) return null;
    const prior = output?.versions?.find((v) => v.version === version && (!versionId || v.id === versionId));
    const oldUrl = prior?.thumbnail_url || (node.data.modality === 'image' ? prior?.url : undefined);
    const liveUrl = output?.thumbnail_url || (node.data.modality === 'image' ? output?.url : undefined);
    return (
      <div key={id} className="my-1 flex flex-wrap items-center gap-2 text-fg">
        <span className="max-w-32 truncate">{node.data.title}</span>
        {oldUrl && <img alt="标注时" src={oldUrl} className="h-12 w-16 rounded object-contain" />}
        标注时 v{version} → 当前 {output?.active_version ? 'v' + output.active_version : '版本'}
        {liveUrl && <img alt="当前画面" src={liveUrl} className="h-12 w-16 rounded object-contain" />}
        {prior ? (
          <button type="button" className="underline" disabled={Boolean(node.data.locked)}
            onClick={() => {
              const current = useCanvasStore.getState().nodes.find((n) => n.id === id);
              if (current?.type !== 'mediaNode' || current.data.output !== output) {
                useRuntimeStore.getState().showToast('无法切换，请在画布上核对版本。', 'warning');
                return;
              }
              requestVersionChange(id, version, 'annotation');
            }}>将画布节点切回 v{version}</button>
        ) : <span>旧版本当前不可用</span>}
      </div>
    );
  })}</>;
}

function annotationPlan(marks: AnnotationMark[], summary: string) {
  const canvas = useCanvasStore.getState();
  const runtime = useRuntimeStore.getState();
  const excluded = new Set(runtime.excludedSelectedIds);
  const selected = canvas.nodes.filter(n => n.selected && !n.hidden && !excluded.has(n.id));
  const ids = Array.from(new Set([
    ...marks.flatMap(m => [...(m.sourceNodeId ? [m.sourceNodeId] : []), ...m.targetNodes.map(n => n.id)]),
    ...runtime.composerRefNodeIds, ...selected.map(n => n.id),
  ]));
  const { names, mode, identity, available } = reviewContext(ids);
  const signature = JSON.stringify([...identity, marks.map(m => [m.id, m.binding, m.note]), summary]);
  return { ids, names, signature, mode, available };
}

export function CircleToAgentOverlay(_props: { getViewportCenter?: () => { x: number; y: number } }) {
  const active = useRuntimeStore((s) => s.canvasToolMode === 'annotate');
  const canvasId = useCanvasStore((s) => s.activeCanvasId);
  const editable = useCanvasStore((s) => s.canEditActiveCanvas);
  const tid = useCanvasStore((s) => s.activeThreadId || s.threads.find((t) => t.role === 'reception_desk')?.id || s.threads[0]?.id);
  const storageKey = draftKey('markup', canvasId, tid || '__default__');
  if (!active || !editable) return null;
  return <MarkupSession key={storageKey || canvasId + tid} storageKey={storageKey} />;
}

function MarkupSession({ storageKey }: { storageKey: string }) {
  const [restored] = useState(() => {
    const draft = readDraft<MarkupDraft>(storageKey);
    if (!draft || typeof draft.summaryText !== 'string' || !Array.isArray(draft.marks) ||
        !draft.marks.every(validMark)) return null;
    return draft;
  });
  const initialText = useRuntimeStore.getState().composerDraft.trim();

  const canvasToolMode = useRuntimeStore((s) => s.canvasToolMode);
  const setCanvasToolMode = useRuntimeStore((s) => s.setCanvasToolMode);
  const spacePanning = useRuntimeStore((s) => s.spacePanning);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const setActiveRun = useRuntimeStore((s) => s.setActiveRun);
  const startThreadStreaming = useRuntimeStore((s) => s.startThreadStreaming);
  const clearThreadStreaming = useRuntimeStore((s) => s.clearThreadStreaming);
  const rememberPrompt = useRuntimeStore((s) => s.rememberPrompt);
  const dismissFloatingAgentCard = useRuntimeStore((s) => s.dismissFloatingAgentCard);
  const appendThreadMessage = useRuntimeStore((s) => s.appendThreadMessage);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  const isActive = canvasToolMode === 'annotate' && canEditActiveCanvas;
  const { screenToFlowPosition } = useReactFlow();
  const [tx, ty, zoom] = useStore((s) => (isActive ? s.transform : IDLE_TRANSFORM));

  const [marks, setMarks] = useState<AnnotationMark[]>(() => restored?.marks ?? []);
  const nodes = useCanvasStore((s) => s.nodes);
  const needsRebind = useMemo(() => changedBindings(marks, nodes), [marks, nodes]);
  const [draftPoints, setDraftPoints] = useState<FlowPoint[] | null>(null);
  const [liveDraftHighlights, setLiveDraftHighlights] = useState<ReturnType<
    typeof detectTargetNodes
  > | null>(null);
  const [activeMarkId, setActiveMarkId] = useState<string | null>(null);
  const [noteFocused, setNoteFocused] = useState(false);
  const [stageSize, setStageSize] = useState<{ w: number; h: number }>(() => ({
    w: typeof window !== 'undefined' ? window.innerWidth : 1280,
    h: typeof window !== 'undefined' ? window.innerHeight : 720,
  }));

  const [brushColor, setBrushColor] = useState('#F97316');
  const [strokeWidth, setStrokeWidth] = useState<number>(7);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [summaryHoverOpen, setSummaryHoverOpen] = useState(false);

  const [summaryText, setSummaryText] = useState(() => restored?.summaryText ?? initialText);
  const [submitting, setSubmitting] = useState(false);
  const [dictatingTargetId, setDictatingTargetId] = useState<string | null>(null);

  const stageRef = useRef<HTMLDivElement | null>(null);
  const paletteWrapRef = useRef<HTMLDivElement | null>(null);
  const dictatingTargetRef = useRef<string | null>(null);
  const marksRef = useRef<AnnotationMark[]>(marks);
  marksRef.current = marks;
  const summaryTextRef = useRef(summaryText);
  summaryTextRef.current = summaryText;
  const inheritedDraftRef = useRef<string | null>(restored ? restored.inherited : initialText || null);
  const summaryHoverTimerRef = useRef<number | null>(null);
  const isActiveRef = useRef(isActive);
  isActiveRef.current = isActive;
  const submitTokenRef = useRef(0);
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  const brushColorRef = useRef(brushColor);
  brushColorRef.current = brushColor;
  const strokeWidthRef = useRef(strokeWidth);
  strokeWidthRef.current = strokeWidth;

  const handleUpdateMarkNote = useCallback((markId: string, note: string) => {
    setMarks((prev) => prev.map((m) => (m.id === markId ? { ...m, note: note.slice(0, 500) } : m)));
  }, []);

  const {
    dictating,
    startDictation: startVoiceDictation,
    stopDictation: stopVoiceDictation,
  } = useVoiceAsr({
    getCurrentText: () => {
      const target = dictatingTargetRef.current;
      if (target === SUMMARY_DICTATION_KEY) {
        return summaryTextRef.current;
      }
      return marksRef.current.find((m) => m.id === target)?.note ?? '';
    },
    onTranscript: (nextNote) => {
      const target = dictatingTargetRef.current;
      if (!target) return;
      if (target === SUMMARY_DICTATION_KEY) {
        setSummaryText(nextNote);
        return;
      }
      handleUpdateMarkNote(target, nextNote);
      setNoteFocused(true);
    },
    unsupportedMessage: '当前浏览器不支持语音听写，请直接输入文字',
  });

  useEffect(() => {
    if (!dictating) {
      dictatingTargetRef.current = null;
      setDictatingTargetId(null);
    }
  }, [dictating]);

  useEffect(() => {
    if (marks.length || (summaryText && summaryText !== inheritedDraftRef.current)) {
      saveDraft(storageKey, { marks, summaryText, inherited: inheritedDraftRef.current });
    } else dropDraft(storageKey);
  }, [marks, summaryText, storageKey]);

  useEffect(() => {
    isActiveRef.current = true;
    return () => {
      isActiveRef.current = false;
      submitTokenRef.current += 1;
      stopVoiceDictation({ discardPending: true });
    };
  }, [stopVoiceDictation]);

  useEffect(() => {
    return () => {
      if (summaryHoverTimerRef.current) window.clearTimeout(summaryHoverTimerRef.current);
    };
  }, []);

  // Close 2×8 swatch popover on outside click
  useEffect(() => {
    if (!paletteOpen) return;
    const onDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (tgt && paletteWrapRef.current && !paletteWrapRef.current.contains(tgt)) {
        setPaletteOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [paletteOpen]);

  const handleCloseMode = useCallback(() => {
    setCanvasToolMode('select');
  }, [setCanvasToolMode]);

  const handleUndoLastMark = useCallback(() => {
    setMarks((prev) => {
      if (prev.length === 0) return prev;
      const last = prev[prev.length - 1];
      if (dictatingTargetRef.current === last.id) {
        stopVoiceDictation({ discardPending: true });
        dictatingTargetRef.current = null;
        setDictatingTargetId(null);
      }
      setActiveMarkId((cur) => (cur === last.id ? null : cur));
      return prev.slice(0, -1);
    });
    setNoteFocused(false);
  }, [stopVoiceDictation]);

  const handleClearAllMarks = useCallback(() => {
    if (
      dictatingTargetRef.current !== null &&
      dictatingTargetRef.current !== SUMMARY_DICTATION_KEY
    ) {
      stopVoiceDictation({ discardPending: true });
      dictatingTargetRef.current = null;
      setDictatingTargetId(null);
    }
    setMarks([]);
    setActiveMarkId(null);
    setNoteFocused(false);
    setSummaryHoverOpen(false);
  }, [stopVoiceDictation]);

  const copy = useCopy();
  const [review, setReview] = useState<ReturnType<typeof annotationPlan> | null>(null);
  const reviewMode = GENERATION_MODE_OPTIONS.find(m => m.id === review?.mode);
  useEffect(() => { if (!isActive) setReview(null); }, [isActive]);

  const handleSendAllRef = useRef<(opts?: { bypassByok?: boolean; approved?: string }) => Promise<void>>(
    async () => {},
  );

  const handleSendAll = useCallback(
    async (opts?: { bypassByok?: boolean; approved?: string }) => {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        useRuntimeStore.getState().showToast('当前画布为只读浏览模式', 'warning');
        setCanvasToolMode('select');
        return;
      }
      if (marks.length === 0 || !activeCanvasId || submitting || !isActiveRef.current) return;
      if (changedBindings(marks)) {
        useRuntimeStore.getState().showToast('标注的对象、位置或版本已变化，请核对后重新绑定或移除标注', 'warning');
        return;
      }
      const plan = annotationPlan(marks, summaryText);
      if (!plan.available) {
        useRuntimeStore.getState().showToast('引用的节点已变化，请移除失效引用后重新确认', 'warning');
        return;
      }
      if (plan.signature !== opts?.approved) {
        setReview(plan);
        return;
      }
      const submissionSession = getSessionGeneration();
      const originCanvasId = activeCanvasId;

      const { providerStatus, openSettingsModal, setPendingByokAction, showToast } =
        useRuntimeStore.getState();
      const curAgentModel = usePreferencesStore.getState().agentModel;
      const setupHint = agentSetupHint(curAgentModel, providerStatus);
      if (!opts?.bypassByok && setupHint) {
        setPendingByokAction(() => handleSendAllRef.current({ bypassByok: true, approved: plan.signature }));
        showToast(setupHint, 'info');
        openSettingsModal(true, 'providers');
        return;
      }

    stopVoiceDictation({ discardPending: true });
    dictatingTargetRef.current = null;
    setDictatingTargetId(null);
    const submitToken = ++submitTokenRef.current;
    const originThreadId = useCanvasStore.getState().activeThreadId;
    const canSubmit = () => {
      const canvas = useCanvasStore.getState();
      return isActiveRef.current && submitTokenRef.current === submitToken &&
        useRuntimeStore.getState().canvasToolMode === 'annotate' && canvas.canEditActiveCanvas &&
        canvas.activeThreadId === originThreadId && canvas.activeCanvasId === originCanvasId &&
        marksRef.current === marks && summaryTextRef.current === summaryText &&
        annotationPlan(marks, summaryText).signature === plan.signature;
    };
    setSubmitting(true);

    const mergedNodeIds = plan.ids;

    // Upload binary inpaint masks in parallel for freehand/region sub-selections on image nodes;
    // visual sub-region crops are synthesized in memory on the backend from `region_norm` / `point_norm`
    // without leaving temporary crop files in object storage.
    const maskUrlsByMarkId = new Map<string, string>();
    const bboxByMarkId = new Map<
      string,
      { x0: number; y0: number; x1: number; y1: number }
    >();
    await Promise.all(
      marks.map(async (m) => {
        const primary = m.targetNodes[0];
        const live = primary && useCanvasStore.getState().nodes.find((n) => n.id === primary.id);
        const output = live?.type === 'mediaNode' ? live.data.output : undefined;
        const imgUrl = output?.url || output?.thumbnail_url;
        if (m.regionNorm && primary && imgUrl) {
          const regionNorm = m.regionNorm;
          const b = primary.bounds;
          const normPolygon =
            m.kind === 'loop' && m.points.length >= 3 && b.w > 0 && b.h > 0
              ? m.points.map((pt) => ({
                  x: clamp01((pt.x - b.x) / b.w),
                  y: clamp01((pt.y - b.y) / b.h),
                }))
              : undefined;

          try {
            const { maskFile, bboxPct } = await exportRegionBinaryMaskFile(
              imgUrl,
              regionNorm,
              normPolygon,
              `region_mask_${m.id}.png`,
            );
            if (submissionSession !== getSessionGeneration()) return;
            bboxByMarkId.set(m.id, bboxPct);
            const uploaded = await uploadAssetFile(maskFile, {
              ...resolveActiveCanvasUploadSpace(),
              ephemeral: true,
              canvasId: originCanvasId,
            } as Parameters<typeof uploadAssetFile>[1] & {
              ephemeral?: boolean;
              canvasId?: string | null;
            });
            if (uploaded?.url) {
              maskUrlsByMarkId.set(m.id, uploaded.url);
            }
          } catch {
            // Mask generation or upload failure never blocks annotation submission
          }
        }
      }),
    );

    if (
      submissionSession !== getSessionGeneration() ||
      !canSubmit() ||
      changedBindings(marks)
    ) {
      if (submitTokenRef.current === submitToken) {
        setSubmitting(false);
      }
      return;
    }

    // Keep user prompt clean and human-readable; all spatial coordinates, regions, arrows,
    // and per-mark notes are passed structurally in `annotations` and formatted once on the backend.
    const overall = summaryText.trim();
    const markNotes = marks.map((m) => m.note.trim()).filter(Boolean);
    const composedPrompt =
      overall ||
      (markNotes.length === 1
        ? markNotes[0]
        : markNotes.length > 1
          ? markNotes.map((note, idx) => `${idx + 1}. ${note}`).join('\n')
          : `请按我在画布上标记的 ${marks.length} 处位置理解意图并执行对应修改或生成`);
    const characterScanText = [overall, ...markNotes].filter(Boolean).join('\n');

    const primaryMark = marks[marks.length - 1];
    const primaryAnchor = primaryMark.centerAnchor;

    const annotationsPayload = marks.map((m, idx) => ({
      index: idx + 1,
      kind: m.kind,
      color: m.color,
      note: m.note.trim(),
      node_id: m.targetNodeId ?? null,
      target_node_id: m.targetNodeId ?? null,
      target_node_title: m.targetNodeTitle ?? null,
      target_node_ids: m.targetNodes.map((t) => t.id),
      target_node_titles: m.targetNodes.map((t) => t.title),
      source_node_id: m.sourceNodeId ?? null,
      source_node_title: m.sourceNodeTitle ?? null,
      region_norm: m.regionNorm ?? null,
      point_norm: m.pointNorm ?? null,
      crop_url: null,
      mask_url: maskUrlsByMarkId.get(m.id) ?? null,
      mask_bbox_pct: bboxByMarkId.get(m.id) ?? null,
      bbox: m.bbox ?? null,
      x: m.centerAnchor.x,
      y: m.centerAnchor.y,
      point_anchor: m.centerAnchor,
      start: m.points[0],
      end: m.points[m.points.length - 1],
    }));

    const ghostAnnotationsPayload = annotationsPayload.map((a, idx) => ({
      ...a,
      points: marks[idx]?.points ?? [],
    }));

    const canvasSnap = useCanvasStore.getState();
    const {
      activeThreadId,
      folderCharacterCards,
      canvasCharacterCards,
      threads: freshThreads,
    } = canvasSnap;
    const receptionDeskThread =
      freshThreads.find((th) => th.role === 'reception_desk') ?? freshThreads[0];
    const targetThread =
      (activeThreadId ? freshThreads.find((th) => th.id === activeThreadId) : undefined) ??
      receptionDeskThread;
    const mergedCharacters = mergeActiveCharacterCards(
      folderCharacterCards,
      canvasCharacterCards,
    );
    const resolvedCharacterIds = resolveMarkupCharacterIds(characterScanText, mergedCharacters);

    const rtSnapshot = useRuntimeStore.getState();
    const liveStream = targetThread
      ? useChatStreamStore.getState().streamingByThread[targetThread.id]
      : undefined;
    const threadRun = targetThread ? rtSnapshot.activeRunsByThread[targetThread.id] : undefined;
    const isThreadRunLive = Boolean(
      threadRun?.status &&
        threadRun.status !== 'completed' &&
        threadRun.status !== 'failed' &&
        threadRun.status !== 'cancelled' &&
        threadRun.status !== 'stopped',
    );
    const hasQueuedOnThread = Boolean(
      targetThread &&
        rtSnapshot.queuedSteers.some((qs) =>
          qs.threadId
            ? qs.threadId === targetThread.id
            : targetThread.id === receptionDeskThread?.id,
        ),
    );
    const hasLiveRunOnThread =
      Boolean(liveStream?.runId) || isThreadRunLive || hasQueuedOnThread;

    const tempMsgId = `msg_ann_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    const launchId = `launch_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    const launchKey = targetThread?.id || '__default__';
    useRuntimeStore.getState().clearPendingLaunchCancelled(launchKey);
    if (targetThread) {
      appendThreadMessage(targetThread.id, {
        id: tempMsgId,
        role: 'user',
        content: composedPrompt,
        isOptimistic: true,
        selectedNodeIds: mergedNodeIds,
        pointAnchor: primaryAnchor ? { x: primaryAnchor.x, y: primaryAnchor.y } : undefined,
        ...(resolvedCharacterIds.length > 0 ? { characterIds: resolvedCharacterIds } : {}),
        rawAnnotations: annotationsPayload,
        annotationCount: marks.length,
        createdAt: new Date().toISOString(),
      });
      if (!hasLiveRunOnThread) {
        startThreadStreaming(targetThread.id, 'pending');
      }
    }

    const rtDispatch = useRuntimeStore.getState();
    rtDispatch.setActiveRunAnnotations({
      runId: 'pending',
      threadId: targetThread?.id ?? null,
      items: ghostAnnotationsPayload,
    });

    placeAgentCursorForSend({
      pointAnchor: primaryAnchor,
      nodeIds: mergedNodeIds,
    });

    const scope = explicitRunScope(mergedNodeIds);
    let requested = false;
    try {
      await waitForReviewWrites();
      const canvasAfterFlush = useCanvasStore.getState();
      const rtAfterFlush = useRuntimeStore.getState();
      if (submissionSession !== getSessionGeneration() || canvasAfterFlush.activeCanvasId !== originCanvasId) {
        return;
      }
      const res = await triggerReceptionRun(originCanvasId, composedPrompt, {
        beforeSend: () => {
          if (rtAfterFlush.isPendingLaunchCancelled(launchKey, launchId)) throw new Error('已取消发送');
          if (!canSubmit() || changedBindings(marks)) {
            throw new Error('标注、目标或执行方式已变化，草稿已保留，请重新核对。');
          }
          rememberPrompt({
            canvasId: originCanvasId, threadId: targetThread?.id || '', launchId,
            text: composedPrompt,
            ...scope,
            pointAnchor: primaryAnchor ? { x: primaryAnchor.x, y: primaryAnchor.y } : undefined,
            ...(resolvedCharacterIds.length > 0 ? { characterIds: resolvedCharacterIds } : {}),
            rawAnnotations: annotationsPayload,
          });
          dismissFloatingAgentCard();
          requested = true;
        },
        threadId: targetThread?.id,
        ...scope,
        generationMode: plan.mode,
        pointAnchor: primaryAnchor ? { x: primaryAnchor.x, y: primaryAnchor.y } : null,
        viewportRect: resolveViewportFlowRect(),
        annotations: annotationsPayload,
        ...(resolvedCharacterIds.length > 0 ? { characterIds: resolvedCharacterIds } : {}),
      });
      if (submissionSession !== getSessionGeneration()) return;
      const sent = readDraft<MarkupDraft>(storageKey);
      if (sent && sent.summaryText === summaryText &&
          JSON.stringify(sent.marks) === JSON.stringify(marks)) dropDraft(storageKey);
      const resolvedTid = res.thread_id || targetThread?.id;
      const rtNow = useRuntimeStore.getState();
      rtNow.bindPromptRun(launchId, res);
      const launchCancelled =
        rtNow.isPendingLaunchCancelled(launchKey, launchId) ||
        Boolean(
          resolvedTid &&
            resolvedTid !== launchKey &&
            rtNow.isPendingLaunchCancelled(resolvedTid, launchId),
        );
      const canvasChanged = useCanvasStore.getState().activeCanvasId !== originCanvasId;
      if (launchCancelled) {
        if (res.run_id) {
          markRunTerminated(res.run_id);
          void stopReceptionRunApi(originCanvasId, res.run_id).catch(() => {});
        }
        if (!canvasChanged && resolvedTid && res.message_id) {
          rtNow.reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
        }
        return;
      }
      if (canvasChanged) return;
      if (rtNow.activeComposerThreadId === targetThread?.id && inheritedDraftRef.current &&
          rtNow.composerDraft.trim() === inheritedDraftRef.current) rtNow.setComposerDraft('');
      if (isActiveRef.current && marksRef.current === marks && summaryTextRef.current === summaryText) {
        rtNow.clearComposerRefNodes();
        rtNow.clearExcludedSelectedIds();
        setCanvasToolMode('select');
      }
      if (res.message_id && resolvedTid) {
        rtNow.reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
      }
      if (res.thread_title && resolvedTid) {
        useCanvasStore.getState().updateThreadTitle(resolvedTid, res.thread_title);
      }
      if (res.status === 'queued') {
        if (!hasLiveRunOnThread) {
          if (targetThread?.id) {
            clearThreadStreaming(targetThread.id, 'pending');
          }
          if (resolvedTid && resolvedTid !== targetThread?.id) {
            clearThreadStreaming(resolvedTid, 'pending');
          }
          rtNow.clearActiveRunAnnotations('pending', resolvedTid ?? targetThread?.id ?? undefined);
        }
        rtNow.showToast('已排队，将在下一步处理你的插话', 'info');
        setComposerBanner({
          kind: 'delivered',
          agentText: '已排队，将在下一步处理你的插话',
        });
      } else {
        if (resolvedTid && res.run_id) {
          startThreadStreaming(resolvedTid, res.run_id);
        }
        useRuntimeStore.getState().setActiveRunAnnotations({
          runId: res.run_id,
          threadId: resolvedTid ?? null,
          items: ghostAnnotationsPayload,
        });
        setActiveRun(res.run_id, res.status, resolvedTid);
      }
    } catch (err) {
      if (submissionSession !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const errMsg = err instanceof Error ? err.message : '发送批注失败';
      useRuntimeStore
        .getState()
        .clearActiveRunAnnotations('pending', targetThread?.id ?? undefined);
      if (targetThread && !hasLiveRunOnThread) {
        clearThreadStreaming(targetThread.id, 'pending');
      }
      if (!requested) {
        if (targetThread) useRuntimeStore.getState().removeThreadMessage(targetThread.id, tempMsgId);
        if (useRuntimeStore.getState().isPendingLaunchCancelled(launchKey, launchId)) return;
        useRuntimeStore.getState().showToast(errMsg, 'warning');
        return;
      }
      setComposerBanner({
        kind: 'error', retry: { launchId },
        text: errMsg,
      });
      if (targetThread) {
        appendThreadMessage(targetThread.id, {
          id: `msg_ann_err_${Date.now()}`,
          role: 'assistant',
          isError: true,
          launchId,
          content: errMsg,
          createdAt: new Date().toISOString(),
        });
      }
    } finally {
      if (submitTokenRef.current === submitToken) {
        setSubmitting(false);
      }
    }
  }, [
    activeCanvasId,
    appendThreadMessage,
    clearThreadStreaming,
    dismissFloatingAgentCard,
    marks,
    setActiveRun,
    setCanvasToolMode,
    setComposerBanner,
    rememberPrompt,
    startThreadStreaming,
    stopVoiceDictation,
    submitting,
    storageKey,
    summaryText,
  ]);
  handleSendAllRef.current = handleSendAll;

  // Layered Escape handling via useEscapeLayer (higher modals/popovers close first without wiping marks)
  useEscapeLayer(
    isActive && paletteOpen,
    () => {
      setPaletteOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEscapeLayer(
    isActive,
    () => {
      if (paletteOpen) {
        setPaletteOpen(false);
        return true;
      }
      if (activeMarkId) {
        setActiveMarkId(null);
        setNoteFocused(false);
        return true;
      }
      handleCloseMode();
      return true;
    },
    LAYERS.CANVAS_ANNOTATE,
  );

  // Enter quick-send in annotate mode (CJK IME guarded)
  useEffect(() => {
    if (!isActive) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (
        e.defaultPrevented ||
        document.querySelector('[data-notification-bell-open="true"]') ||
        document.querySelector('[aria-modal="true"]')
      ) {
        return;
      }
      if (e.key === 'Enter' && !e.shiftKey) {
        const tgt = e.target as HTMLElement | null;
        if (tgt?.closest('button, a, [role="button"]')) {
          return;
        }
        if (tgt?.getAttribute('data-mark-note-input') === 'true') {
          return;
        }
        if (
          tgt &&
          (tgt.tagName === 'INPUT' || tgt.tagName === 'TEXTAREA' || tgt.isContentEditable) &&
          !tgt.closest('[data-annotate-ui="true"]')
        ) {
          return;
        }
        if (marks.length > 0) {
          e.preventDefault();
          void handleSendAll();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [handleSendAll, isActive, marks.length]);

  // Cache stage container dimensions via ResizeObserver (avoids getBoundingClientRect() during render)
  useEffect(() => {
    if (!isActive) return;
    const parentEl = stageRef.current?.parentElement;
    if (!parentEl) return;
    const syncSize = () => {
      const w = parentEl.clientWidth || window.innerWidth;
      const h = parentEl.clientHeight || window.innerHeight;
      setStageSize((prev) => (prev.w === w && prev.h === h ? prev : { w, h }));
    };
    syncSize();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', syncSize);
      return () => window.removeEventListener('resize', syncSize);
    }
    const ro = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (!rect) return;
      const w = Math.round(rect.width) || window.innerWidth;
      const h = Math.round(rect.height) || window.innerHeight;
      setStageSize((prev) => (prev.w === w && prev.h === h ? prev : { w, h }));
    });
    ro.observe(parentEl);
    return () => ro.disconnect();
  }, [isActive]);

  // Capture left-pointer drawing on canvas without blocking wheel zoom, Space hand-panning, or canvas chrome
  useEffect(() => {
    if (!isActive) return;
    const parentEl = stageRef.current?.parentElement;
    if (!parentEl) return;

    let activeStrokeCleanup: (() => void) | null = null;

    const onPointerDown = (e: PointerEvent) => {
      if (e.button !== 0) return;
      if (useRuntimeStore.getState().spacePanning) return;
      const target = e.target as HTMLElement | null;
      if (!target) return;
      if (target.closest('[data-annotate-ui="true"]')) return;
      if (
        target.closest('header') ||
        target.closest('[data-creation-rail="true"]') ||
        target.closest('[data-canvas-popover="true"]') ||
        target.closest('[data-topbar-popover="true"]') ||
        target.closest('.react-flow__panel') ||
        !target.closest('.react-flow')
      ) {
        return;
      }

      e.preventDefault();
      e.stopPropagation();
      setPaletteOpen(false);
      setSummaryHoverOpen(false);

      activeStrokeCleanup?.();
      activeStrokeCleanup = null;

      // The flow origin follows animated sidebars. Read it for each event, but never snap artwork to the node grid.
      const startPt = screenToFlowPosition({ x: e.clientX, y: e.clientY }, { snapToGrid: false });
      const collected: FlowPoint[] = [startPt];
      let rafId: number | null = null;
      let dirty = false;
      let lastDetectAt = performance.now();

      setDraftPoints([startPt]);
      setLiveDraftHighlights(detectTargetNodes('point', collected));

      const flushDraft = () => {
        rafId = null;
        if (!dirty) return;
        dirty = false;
        const snapshot = [...collected];
        setDraftPoints(snapshot);
        const now = performance.now();
        if (now - lastDetectAt >= 100) {
          lastDetectAt = now;
          const curZoom = zoomRef.current || 1;
          const kind = classifyGesture(snapshot, curZoom);
          setLiveDraftHighlights(detectTargetNodes(kind, snapshot));
        }
      };

      const onMove = (ev: PointerEvent) => {
        const nextPt = screenToFlowPosition({ x: ev.clientX, y: ev.clientY }, { snapToGrid: false });
        const prev = collected[collected.length - 1];
        if (dist(prev, nextPt) * zoomRef.current >= 3) {
          collected.push(nextPt);
          dirty = true;
          if (rafId === null) {
            rafId = window.requestAnimationFrame(flushDraft);
          }
        }
      };

      const detachStrokeListeners = () => {
        if (rafId !== null) {
          window.cancelAnimationFrame(rafId);
          rafId = null;
        }
        window.removeEventListener('pointermove', onMove, true);
        window.removeEventListener('pointerup', onUp, true);
        window.removeEventListener('pointercancel', onUp, true);
        window.removeEventListener('blur', onUp);
        activeStrokeCleanup = null;
      };

      const onUp = () => {
        detachStrokeListeners();

        const curZoom = zoomRef.current || 1;
        const kind = classifyGesture(collected, curZoom);
        const analysis = detectTargetNodes(kind, collected);
        const newId = `mk_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
        const finalPts = kind === 'point' ? [collected[0]] : collected;
        const primaryTarget = analysis.targetNodes[0];

        const created: AnnotationMark = {
          id: newId,
          kind,
          points: finalPts,
          color: brushColorRef.current,
          strokeWidth: strokeWidthRef.current,
          note: '',
          targetNodes: analysis.targetNodes,
          targetNodeId: primaryTarget?.id,
          targetNodeTitle: primaryTarget?.title,
          sourceNodeId: analysis.sourceNode?.id,
          sourceNodeTitle: analysis.sourceNode?.title,
          sourceVersion: analysis.sourceNode?.version,
          sourceVersionId: analysis.sourceNode?.versionId,
          sourceBounds: analysis.sourceNode?.bounds,
          regionNorm: analysis.regionNorm,
          pointNorm: analysis.pointNorm,
          bbox: analysis.bbox,
          centerAnchor: analysis.centerAnchor,
        };

        setDraftPoints(null);
        setLiveDraftHighlights(null);
        created.binding = markBinding(created);
        setMarks((prev) => [...prev, created]);
        setActiveMarkId(newId);
        setNoteFocused(false);
      };

      activeStrokeCleanup = detachStrokeListeners;
      window.addEventListener('pointermove', onMove, true);
      window.addEventListener('pointerup', onUp, true);
      window.addEventListener('pointercancel', onUp, true);
      window.addEventListener('blur', onUp);
    };

    parentEl.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      activeStrokeCleanup?.();
      activeStrokeCleanup = null;
      setDraftPoints(null);
      setLiveDraftHighlights(null);
      parentEl.removeEventListener('pointerdown', onPointerDown, true);
    };
  }, [isActive, screenToFlowPosition]);

  const handleDeleteMark = useCallback(
    (markId: string) => {
      if (dictatingTargetRef.current === markId) {
        stopVoiceDictation({ discardPending: true });
        dictatingTargetRef.current = null;
        setDictatingTargetId(null);
      }
      setMarks((prev) => prev.filter((m) => m.id !== markId));
      setActiveMarkId((cur) => (cur === markId ? null : cur));
      setNoteFocused(false);
    },
    [stopVoiceDictation],
  );

  const handleToggleTargetDictation = useCallback(
    (targetId: string) => {
      if (dictatingTargetRef.current === targetId) {
        stopVoiceDictation();
        dictatingTargetRef.current = null;
        setDictatingTargetId(null);
        return;
      }
      stopVoiceDictation({ discardPending: true });
      dictatingTargetRef.current = targetId;
      setDictatingTargetId(targetId);
      startVoiceDictation();
    },
    [startVoiceDictation, stopVoiceDictation],
  );

  const draftKind: MarkKind = draftPoints ? classifyGesture(draftPoints, zoom) : 'loop';

  // Compute live (throttled to 100ms / pointerup) + committed warm-amber dashed highlight rings
  const highlightedNodeBounds = useMemo(() => {
    if (!isActive) return [];
    const byKey = new Map<string, { x: number; y: number; w: number; h: number }>();
    for (const m of marks) {
      if (m.sourceBounds && m.sourceNodeId) {
        byKey.set(`src_${m.sourceNodeId}`, m.sourceBounds);
      }
      for (const tn of m.targetNodes) {
        byKey.set(tn.id, tn.bounds);
      }
    }
    if (liveDraftHighlights) {
      if (liveDraftHighlights.sourceNode) {
        byKey.set(
          `src_${liveDraftHighlights.sourceNode.id}`,
          liveDraftHighlights.sourceNode.bounds,
        );
      }
      for (const tn of liveDraftHighlights.targetNodes) {
        byKey.set(tn.id, tn.bounds);
      }
    }
    return Array.from(byKey.entries());
  }, [isActive, liveDraftHighlights, marks]);

  const invZoom = 1 / Math.max(zoom, 0.15);

  // Memoize committed marks' smoothed SVG path strings & rendered elements across draft rAF frames
  const committedMarkPaths = useMemo(() => {
    const map = new Map<string, string>();
    for (const m of marks) {
      if (m.points.length > 0 && m.kind !== 'point') {
        map.set(m.id, buildSmoothSvgPath(m.points));
      }
    }
    return map;
  }, [marks]);

  const committedMarkSvgNodes = useMemo(
    () =>
      marks.map((m) =>
        renderStrokeSvgElement(
          m.points,
          m.kind,
          m.color,
          m.strokeWidth,
          m.id,
          invZoom,
          committedMarkPaths.get(m.id),
        ),
      ),
    [marks, committedMarkPaths, invZoom],
  );

  if (!isActive) {
    return <div ref={stageRef} className="hidden" />;
  }

  const activeColorMeta =
    STUDIO_SWATCHES.find((sw) => sw.color.toUpperCase() === brushColor.toUpperCase()) ??
    STUDIO_SWATCHES[1];
  const isSummaryDictating = dictating && dictatingTargetId === SUMMARY_DICTATION_KEY;

  return (
    <div
      ref={stageRef}
      style={{ zIndex: LAYERS.CANVAS_ANNOTATE }}
      className={`pointer-events-none absolute inset-0 overflow-hidden ${
        spacePanning ? '' : 'cursor-crosshair'
      }`}
    >
      {review && reviewMode && <ConfirmDialogModal
        open danger={false} title={copy('确认交给 Agent 改图','確認交給 Agent 改圖','Review edits for Agent')}
        description={[
          review.names.join(' · ') || copy('画布','畫布','Canvas'),
          ...marks.map((m, index) => `${index + 1}. ${m.note || copy('圈选位置','圈選位置','Marked area')}`),
          summaryText,
          copy(reviewMode.label, reviewMode.labelTw, reviewMode.labelEn),
          copy(reviewMode.desc, reviewMode.descTw, reviewMode.descEn),
          copy('将发送给 Agent，可能产生费用。取消会保留标注。','將傳給 Agent，可能產生費用。取消會保留標註。','Agent calls may incur costs. Cancelling keeps these marks.'),
        ].filter(Boolean).join('\n\n')}
        confirmLabel={copy('确认发送','確認傳送','Send')} cancelLabel={copy('取消','取消','Cancel')}
        onCancel={() => setReview(null)}
        onConfirm={() => { setReview(null); void handleSendAll({ approved: review.signature }); }}
      />}
      {/* Top Guide Bar with High-Contrast Instructions */}
      <div
        data-annotate-ui="true"
        className="lumen-anim-popover pointer-events-auto absolute top-14 left-1/2 z-30 flex max-w-[calc(var(--lumen-stage-w,100vw)-32px)] -translate-x-1/2 items-center gap-2 rounded-full border border-accent/45 bg-elevated/96 px-3.5 py-1.5 text-[12px] font-medium text-fg shadow-lm-md backdrop-blur-md select-none"
      >
        <span
          style={{ backgroundColor: brushColor }}
          className="h-2.5 w-2.5 shrink-0 rounded-full ring-2 ring-accent/35"
        />
        <span className="shrink-0 font-semibold text-fg">给 Agent 改图</span>
        <span className="shrink-0 text-fg-faint">·</span>
        <span className="truncate text-fg/90">
          每处最多 500 字 · Enter 核对后发送
        </span>
        <button
          type="button"
          onClick={handleCloseMode}
          aria-label="退出圈选批注"
          className="ml-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      {/* 1. Shared (0,0) Flow-Anchored SVG Layer (Node Highlights + Strokes) */}
      <svg className="pointer-events-none absolute inset-0 h-full w-full overflow-visible">
        <g transform={`translate(${tx}, ${ty}) scale(${zoom})`}>
          {highlightedNodeBounds.map(([key, b]) => (
            <rect
              key={`hl_${key}`}
              x={b.x - 6 * invZoom}
              y={b.y - 6 * invZoom}
              width={b.w + 12 * invZoom}
              height={b.h + 12 * invZoom}
              rx={14 * invZoom}
              fill="var(--lm-accent-soft)"
              stroke="var(--lm-accent)"
              strokeWidth={1.75 * invZoom}
              strokeDasharray={`${6 * invZoom} ${4 * invZoom}`}
            />
          ))}
          {committedMarkSvgNodes}
          {draftPoints &&
            draftPoints.length > 1 &&
            renderStrokeSvgElement(draftPoints, draftKind, brushColor, strokeWidth, 'draft', invZoom)}
        </g>
      </svg>

      {/* 2. Screen-Projected Numbered Badges & Floating Per-Mark Note Cards */}
      {marks.map((mark, idx) => {
        const badgeFlow = getBadgeFlowPosition(mark);
        const bx = badgeFlow.x * zoom + tx;
        const by = badgeFlow.y * zoom + ty;

        const noteFlow = getNoteAnchorFlowPosition(mark);
        const noteBox = annotationNoteBox(
          { x: noteFlow.x * zoom + tx, y: noteFlow.y * zoom + ty },
          stageSize,
        );

        const isEditing = activeMarkId === mark.id;
        const isExpandedCard = isEditing && (noteFocused || mark.note.length > 0);
        const isDictatingThis = dictating && dictatingTargetId === mark.id;
        const targetSummaryLabel = formatMarkTargetLabel(mark);

        return (
          <div key={mark.id}>
            {/* Numbered Badge */}
            <button
              type="button"
              data-annotate-ui="true"
              onClick={(e) => {
                e.stopPropagation();
                setActiveMarkId(mark.id);
                setNoteFocused(Boolean(mark.note));
              }}
              style={{ left: bx, top: by }}
              title="点击编辑标注说明"
              className="pointer-events-auto absolute z-10 flex h-6 w-6 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border border-white/80 bg-accent text-[11px] font-bold text-accent-fg shadow-lm-md tabular-nums cursor-pointer"
            >
              {idx + 1}
            </button>

            {/* Confirmed Note Chip next to Badge */}
            {!isEditing && mark.note.trim() && (
              <button
                type="button"
                data-annotate-ui="true"
                onClick={(e) => {
                  e.stopPropagation();
                  setActiveMarkId(mark.id);
                  setNoteFocused(true);
                }}
                style={{ left: bx + 16, top: by - 12 }}
                className="pointer-events-auto absolute z-10 max-w-[196px] truncate rounded-[6px] border border-line-strong bg-elevated px-2 py-0.5 text-[12px] font-medium text-fg shadow-lm-md hover:border-accent/50 cursor-pointer"
              >
                {mark.note}
              </button>
            )}

            {/* Floating Per-Mark Note Card */}
            {isEditing && (
              <div
                data-annotate-ui="true"
                onClick={(e) => e.stopPropagation()}
                style={noteBox}
                className="lumen-anim-popover-tl pointer-events-auto absolute z-20 flex flex-col items-start gap-1.5"
              >
                {!isExpandedCard && (
                  <Badge tone="accent" className="max-w-full truncate shadow-lm-sm">
                    {targetSummaryLabel}
                  </Badge>
                )}

                {!isExpandedCard ? (
                  <div
                    onClick={() => setNoteFocused(true)}
                    className="flex h-10 w-[264px] max-w-full items-center justify-between gap-2 rounded-[10px] border border-line-strong bg-elevated px-3 shadow-lm-lg cursor-text"
                  >
                    <input
                      type="text"
                      data-mark-note-input="true"
                      aria-label={copy('局部修改说明', '局部修改說明', 'Edit for marked area')}
                      maxLength={500}
                      value={mark.note}
                      onFocus={() => setNoteFocused(true)}
                      onChange={(e) => handleUpdateMarkNote(mark.id, e.target.value)}
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          e.stopPropagation();
                          setActiveMarkId(null);
                          setNoteFocused(false);
                        }
                      }}
                      placeholder={copy('修改说明', '修改說明', 'Describe the edit')}
                      className="min-w-0 flex-1 bg-transparent text-[13px] text-fg placeholder:text-fg-faint outline-none"
                    />
                    <IconButton
                      size="sm"
                      title="语音输入"
                      active={isDictatingThis}
                      onClick={(e) => {
                        e.stopPropagation();
                        handleToggleTargetDictation(mark.id);
                      }}
                      className={isDictatingThis ? '!bg-danger-fill !text-white animate-pulse' : ''}
                    >
                      <Mic className="h-3.5 w-3.5" />
                    </IconButton>
                  </div>
                ) : (
                  <div className="flex w-full flex-col gap-2 rounded-[12px] border border-line-strong bg-elevated p-3 shadow-lm-lg">
                    <div className="truncate text-[11px] font-medium text-accent">
                      {targetSummaryLabel}
                    </div>
                    <textarea
                      autoFocus
                      rows={2}
                      data-mark-note-input="true"
                      aria-label={copy('局部修改说明', '局部修改說明', 'Edit for marked area')}
                      maxLength={500}
                      value={mark.note}
                      onChange={(e) => handleUpdateMarkNote(mark.id, e.target.value)}
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === 'Enter' && !e.shiftKey) {
                          e.preventDefault();
                          e.stopPropagation();
                          setActiveMarkId(null);
                          setNoteFocused(false);
                        }
                      }}
                      placeholder={copy('修改说明', '修改說明', 'Describe the edit')}
                      className="w-full resize-none rounded-[8px] border border-line bg-control px-2.5 py-1.5 text-[13px] leading-relaxed text-fg placeholder:text-fg-faint outline-none focus:border-accent focus:bg-panel"
                    />
                    <div className="flex items-center justify-between">
                      <span className="text-xs text-fg-muted">{mark.note.length}/500</span>
                      <IconButton
                        size="sm"
                        tone="danger"
                        title="删除此标注"
                        onClick={() => handleDeleteMark(mark.id)}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </IconButton>

                      <div className="flex items-center gap-1.5">
                        <IconButton
                          size="sm"
                          title="语音输入"
                          active={isDictatingThis}
                          onClick={() => handleToggleTargetDictation(mark.id)}
                          className={isDictatingThis ? '!bg-danger-fill !text-white animate-pulse' : ''}
                        >
                          <Mic className="h-3.5 w-3.5" />
                        </IconButton>
                        <Button
                          size="sm"
                          variant="primary"
                          icon={<Check className="h-3.5 w-3.5 stroke-[2.2]" />}
                          onClick={() => {
                            setActiveMarkId(null);
                            setNoteFocused(false);
                          }}
                        >
                          确认
                        </Button>
                      </div>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        );
      })}

      {/* 3. Horizontal Markup Bar at Bottom-Center (2×8 Rectangular Swatch Popover, Zero Polar Fan) */}
      <div
        data-annotate-ui="true"
        className="pointer-events-none absolute inset-x-0 bottom-5 @max-[1240px]/stage:bottom-14 z-30 flex flex-col items-center gap-2 px-3"
      >
        <div className="lumen-anim-pill-float pointer-events-auto relative flex w-[min(660px,calc(var(--lumen-stage-w,100vw)-24px))] max-w-[calc(var(--lumen-stage-w,100vw)-24px)] flex-col gap-2 rounded-[12px] border border-line-strong bg-elevated/95 px-3 py-2 shadow-lm-lg backdrop-blur-md">
          {/* Marks Summary Popover */}
          {summaryHoverOpen && marks.length > 0 && !paletteOpen && (
            <div
              onMouseEnter={() => {
                if (summaryHoverTimerRef.current) window.clearTimeout(summaryHoverTimerRef.current);
                setSummaryHoverOpen(true);
              }}
              onMouseLeave={() => {
                summaryHoverTimerRef.current = window.setTimeout(
                  () => setSummaryHoverOpen(false),
                  140,
                );
              }}
              style={{ zIndex: LAYERS.INLINE_POPOVER }}
              className="lumen-anim-popover-up absolute bottom-full left-3 mb-2.5 w-[308px] rounded-[12px] border border-line-strong bg-elevated p-3 shadow-lm-lg"
            >
              <div className="mb-2 flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <span className="text-[13px] font-medium text-fg">已添加批注</span>
                  <Badge tone="accent">{marks.length}</Badge>
                </div>
                <button
                  type="button"
                  onClick={handleClearAllMarks}
                  className="text-[12px] font-medium text-fg-muted hover:text-danger cursor-pointer"
                >
                  全部清空
                </button>
              </div>

              <div className="max-h-[200px] space-y-1.5 overflow-y-auto pr-1">
                {marks.map((m, idx) => (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => {
                      setActiveMarkId(m.id);
                      setNoteFocused(true);
                      setSummaryHoverOpen(false);
                    }}
                    className="flex w-full items-center gap-2.5 rounded-[8px] p-1 text-left hover:bg-hover cursor-pointer"
                  >
                    <MarkMiniThumb mark={m} index={idx} />
                    <span className="min-w-0 flex-1 truncate text-[13px] text-fg">
                      {m.note.trim() || formatMarkTargetLabel(m)}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Row 1: Active Color + 7 Quick Dots + 2×8 Palette Popover + Stroke Width [细|中|粗] + Undo + Clear + Exit */}
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              {/* Active Color + 7 Quick Dots + 2×8 Swatch Grid Popover */}
              <div ref={paletteWrapRef} className="relative flex items-center gap-1.5">
                <span
                  title={`当前画笔颜色：${activeColorMeta.label}`}
                  style={{ backgroundColor: brushColor }}
                  className="h-5 w-5 shrink-0 rounded-[5px] border border-line-strong ring-2 ring-accent/45"
                />

                <div className="flex items-center gap-1">
                  {QUICK_COLOR_DOTS.map((sw) => {
                    const selected = brushColor.toUpperCase() === sw.color.toUpperCase();
                    return (
                      <button
                        key={sw.color}
                        type="button"
                        data-no-bounce="true"
                        title={sw.label}
                        aria-label={sw.label}
                        onClick={() => setBrushColor(sw.color)}
                        style={{ backgroundColor: sw.color }}
                        className={`h-4 w-4 rounded-full border transition-transform cursor-pointer ${
                          selected
                            ? 'scale-115 border-fg ring-2 ring-accent/50'
                            : 'border-black/20 hover:scale-110 dark:border-white/20'
                        }`}
                      />
                    );
                  })}
                </div>

                <Tooltip label="全部 16 色色板">
                  <IconButton
                    size="sm"
                    active={paletteOpen}
                    aria-label="打开色板"
                    onClick={() => {
                      setSummaryHoverOpen(false);
                      setPaletteOpen((v) => !v);
                    }}
                  >
                    <Palette className="h-3.5 w-3.5" />
                  </IconButton>
                </Tooltip>

                {paletteOpen && (
                  <div
                    style={{ zIndex: LAYERS.INLINE_POPOVER }}
                    className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2.5 w-[244px] rounded-[10px] border border-line-strong bg-elevated p-2.5 shadow-lm-lg"
                  >
                    <div className="mb-2 flex items-center justify-between text-[11px] font-medium text-fg-faint">
                      <span>画笔色板（16 色）</span>
                      <span className="text-fg-muted">{activeColorMeta.label}</span>
                    </div>
                    <div className="grid grid-cols-8 gap-1.5">
                      {STUDIO_SWATCHES.map((sw) => {
                        const isSel = brushColor.toUpperCase() === sw.color.toUpperCase();
                        return (
                          <button
                            key={sw.color}
                            type="button"
                            data-no-bounce="true"
                            title={sw.label}
                            aria-label={sw.label}
                            onClick={() => {
                              setBrushColor(sw.color);
                              setPaletteOpen(false);
                            }}
                            style={{ backgroundColor: sw.color }}
                            className={`h-6 w-6 rounded-[6px] border cursor-pointer ${
                              isSel
                                ? 'border-fg ring-2 ring-accent'
                                : 'border-black/15 hover:border-fg-muted dark:border-white/15'
                            }`}
                          />
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>

              <span className="h-4 w-px bg-line" />

              {/* Inline Segmented Stroke Width [细 | 中 | 粗] */}
              <SegmentedControl<StrokeKey>
                kind="radio" ariaLabel={copy('笔画粗细', '筆畫粗細', 'Stroke width')}
                size="sm"
                options={STROKE_OPTIONS}
                value={String(strokeWidth) as StrokeKey}
                onChange={(val) => setStrokeWidth(Number(val))}
              />

              <span className="h-4 w-px bg-line" />

              {/* Undo & Clear */}
              <div className="flex items-center gap-0.5">
                <Tooltip label="撤销上一笔">
                  <IconButton
                    size="sm"
                    aria-label="撤销上一笔"
                    disabled={marks.length === 0}
                    onClick={handleUndoLastMark}
                  >
                    <Undo2 className="h-3.5 w-3.5" />
                  </IconButton>
                </Tooltip>

                <Tooltip label="清空全部标注">
                  <IconButton
                    size="sm"
                    tone="danger"
                    aria-label="清空全部标注"
                    disabled={marks.length === 0}
                    onClick={handleClearAllMarks}
                  >
                    <Eraser className="h-3.5 w-3.5" />
                  </IconButton>
                </Tooltip>
              </div>
            </div>

            {/* Exit Annotate Mode */}
            <button
              type="button"
              onClick={handleCloseMode}
              className="inline-flex h-7 items-center gap-1.5 rounded-[7px] px-2 text-[12px] font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
              <span>收起</span>
              <Kbd>Esc</Kbd>
            </button>
          </div>

          {needsRebind && (
            <div role="alert" className="max-h-40 overflow-y-auto text-xs text-warn">
              {marks.map((m, idx) => m.binding === markBinding(m) ? null : (
                <div key={m.id} className="my-1">
                  第 {idx + 1} 处对象、位置或版本有变化。
                  <button type="button" className="underline" onClick={() => handleDeleteMark(m.id)}>移除此处</button>
                  <MarkVersionComparison mark={m} />
                </div>
              ))}
              <button type="button" className="underline" onClick={() => {
                const next = marks.map((m) => {
                  if (m.binding === markBinding(m)) return m;
                  const hit = detectTargetNodes(m.kind, m.points);
                  if (hit.sourceNode?.id !== m.sourceNodeId ||
                      JSON.stringify(hit.targetNodes.map((n) => n.id)) !== JSON.stringify(m.targetNodes.map((n) => n.id))) return m;
                  const { sourceNode, ...geometry } = hit;
                  const rebound = {
                    ...m, ...geometry, targetNodeTitle: hit.targetNodes[0]?.title,
                    sourceNodeTitle: sourceNode?.title, sourceBounds: sourceNode?.bounds,
                    sourceVersion: sourceNode?.version, sourceVersionId: sourceNode?.versionId,
                  };
                  return { ...rebound, binding: markBinding(rebound) };
                });
                setMarks(next);
                if (next.some((m) => m.binding !== markBinding(m))) {
                  useRuntimeStore.getState().showToast('标注位置已不再指向原对象，请移除该处后重画', 'warning');
                }
              }}>核对后使用原位置的当前版本</button>
            </div>
          )}
          {/* Row 2: Helper Hint / Mark Count + Prompt Input + Voice ASR + Warm-Amber Send to Agent */}
          <div className="flex items-center gap-2 border-t border-line pt-2">
            {marks.length > 0 && (
              <button
                type="button"
                onMouseEnter={() => {
                  if (summaryHoverTimerRef.current) window.clearTimeout(summaryHoverTimerRef.current);
                  if (!paletteOpen) setSummaryHoverOpen(true);
                }}
                onMouseLeave={() => {
                  summaryHoverTimerRef.current = window.setTimeout(
                    () => setSummaryHoverOpen(false),
                    140,
                  );
                }}
                onClick={() => setSummaryHoverOpen((v) => !v)}
                className="shrink-0 cursor-pointer"
              >
                <Badge tone="accent">{restored ? '已恢复' : '已标'} {marks.length} 处</Badge>
              </button>
            )}

            <input
              type="text"
              aria-label={copy('整体修改说明', '整體修改說明', 'Overall edit instructions')}
              value={summaryText}
              onChange={(e) => setSummaryText(e.target.value)}
              placeholder={
                marks.length === 0
                  ? copy('框选、画箭头或点选节点', '框選、畫箭頭或點選節點', 'Mark an area, draw an arrow or select a node')
                  : copy('补充整体修改说明（可选）', '補充整體修改說明（選填）', 'Overall edits (optional)')
              }
              className="h-8 min-w-0 flex-1 rounded-[8px] border border-line bg-control px-2.5 text-[13px] text-fg placeholder:text-fg-muted outline-none focus:border-accent focus:bg-panel"
            />

            <Tooltip label="语音输入">
              <IconButton
                size="md"
                aria-label="语音输入"
                active={isSummaryDictating}
                onClick={() => handleToggleTargetDictation(SUMMARY_DICTATION_KEY)}
                className={isSummaryDictating ? '!bg-danger-fill !text-white animate-pulse' : ''}
              >
                <Mic className="h-4 w-4" />
              </IconButton>
            </Tooltip>

            <button
              type="button"
              disabled={marks.length === 0 || submitting || needsRebind}
              title={marks.length > 0 ? `发送 (${marks.length})` : '发送给 Agent'}
              aria-label="发送给 Agent"
              onClick={() => void handleSendAll()}
              className="lm-press inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
            >
              {submitting ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

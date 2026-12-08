import { useEffect, useMemo, useState } from 'react';
import {
  Check,
  CheckCircle2,
  ExternalLink,
  User,
  Users,
} from 'lucide-react';
import { createTemplateApi } from '@/api';
import {
  Badge,
  Button,
  Dialog,
  Input,
  Switch,
  Textarea,
} from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  CharacterCardItem,
  LumenEdge,
  LumenEdgeData,
  LumenGroupNode,
  LumenMediaNode,
  LumenNode,
  NodeModality,
  SpaceType,
  WorkflowTemplateNodeSpec,
} from '@/types/canvas';

interface SerializedTemplateEdgeSpec {
  source: string;
  target: string;
  source_handle?: string;
  target_handle?: string;
  edge_meta?: LumenEdgeData;
}

const EPHEMERAL_TEMPLATE_PARAM_KEYS = [
  'first_frame_url',
  'last_frame_url',
  'mask_url',
  'mask_bbox_pct',
  'is_uploaded',
] as const;

const EPHEMERAL_MEDIA_REF_PARAM_KEYS = [
  'reference_images',
  'reference_image_url',
  'reference_audios',
  'reference_videos',
] as const;

function escapeRegExp(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function buildMentionRightGuard(cleanName: string): string {
  if (/[0-9]$/.test(cleanName)) return '(?![0-9])';
  if (/[A-Za-z_]$/.test(cleanName)) return '(?![A-Za-z0-9_])';
  return '';
}

function collectReferencedTemplateCharacterCards(
  corpusTexts: string[],
  activeCards: CharacterCardItem[],
): CharacterCardItem[] {
  const combined = corpusTexts.filter(Boolean).join('\n');
  if (!combined || activeCards.length === 0) return [];
  const validCards = activeCards.filter((c) => Boolean(c?.name?.trim()));
  if (validCards.length === 0) return [];

  const sortedByLen = [...validCards].sort((a, b) => b.name.trim().length - a.name.trim().length);
  const matched = new Map<string, CharacterCardItem>();

  const altPattern = sortedByLen
    .map((c) => {
      const clean = c.name.trim();
      return `${escapeRegExp(clean)}${buildMentionRightGuard(clean)}`;
    })
    .join('|');

  if (altPattern) {
    const atRe = new RegExp(`@(${altPattern})`, 'g');
    let m: RegExpExecArray | null;
    while ((m = atRe.exec(combined)) !== null) {
      const hitName = m[1];
      const found = sortedByLen.find((c) => c.name.trim() === hitName);
      if (found) matched.set(found.id || found.name.trim(), { ...found });
    }
  }

  for (const c of sortedByLen) {
    const clean = c.name.trim();
    const key = c.id || clean;
    if (matched.has(key)) continue;
    if (
      combined.includes(`[${clean}]`) ||
      combined.includes(`「${clean}」`) ||
      (clean.length >= 3 && combined.includes(clean))
    ) {
      matched.set(key, { ...c });
    }
  }

  return Array.from(matched.values());
}

const EMPTY_NODES: LumenNode[] = [];
const EMPTY_EDGES: LumenEdge[] = [];

const MODALITY_SHORT_LABELS: Record<NodeModality, string> = {
  image: '图',
  video: '视频',
  audio: '音频',
  text: '文本',
};

export function SaveTemplateModal() {
  const modalNodeIds = useRuntimeStore((s) => s.saveTemplateModalNodeIds);
  const defaultName = useRuntimeStore((s) => s.saveTemplateDefaultName);
  const openSaveTemplateModal = useRuntimeStore((s) => s.openSaveTemplateModal);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);
  const showToast = useRuntimeStore((s) => s.showToast);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);

  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const workspaceSpace = useCanvasStore((s) => s.workspaceSpace);
  const canvasTitle = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.title || '当前画布',
  );
  const open = Boolean(modalNodeIds && modalNodeIds.length > 0 && canEditActiveCanvas);
  const nodes = useCanvasStore((s) => (open ? s.nodes : EMPTY_NODES));
  const edges = useCanvasStore((s) => (open ? s.edges : EMPTY_EDGES));

  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const teams = useTeamStore((s) => s.teams);
  const loadTeams = useTeamStore((s) => s.loadTeams);

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [scope, setScope] = useState<SpaceType>('personal');
  const [keepTextBody, setKeepTextBody] = useState(true);
  const [keepMediaUrls, setKeepMediaUrls] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savedTemplateName, setSavedTemplateName] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const resolvedTeamId =
    activeTeamId || teams.find((t) => t.is_default)?.id || teams[0]?.id || '';
  const hasTeamAvailable =
    workspaceSpace === 'team' || activeSpaceType === 'team' || Boolean(resolvedTeamId);

  useEffect(() => {
    if (!open) return;
    if (teams.length === 0) {
      void loadTeams().catch(() => {});
    }
  }, [open, teams.length, loadTeams]);

  const { targetMediaNodes, internalEdgeSpecs, groupColor, inferredGroupTitle } = useMemo(() => {
    if (!modalNodeIds || modalNodeIds.length === 0) {
      return {
        targetMediaNodes: [] as LumenMediaNode[],
        internalEdgeSpecs: [] as SerializedTemplateEdgeSpec[],
        groupColor: 'slate',
        inferredGroupTitle: '',
      };
    }

    const byId = new Map(nodes.map((n) => [n.id, n]));
    const collected: LumenMediaNode[] = [];
    const seen = new Set<string>();
    let detectedColor = '';
    let detectedTitle = '';

    const pushMedia = (nd: LumenMediaNode) => {
      if (nd.hidden || seen.has(nd.id)) return;
      seen.add(nd.id);
      collected.push(nd);
    };

    for (const rawId of modalNodeIds) {
      const item = byId.get(rawId);
      if (!item || item.hidden) continue;
      if (item.type === 'mediaNode') {
        pushMedia(item);
      } else if (item.type === 'groupNode') {
        if (!detectedColor && item.data.color) detectedColor = item.data.color;
        if (!detectedTitle && item.data.title) detectedTitle = item.data.title;
        const memberIds = item.data.memberNodeIds ?? [];
        if (memberIds.length > 0) {
          for (const mid of memberIds) {
            const mn = byId.get(mid);
            if (mn && mn.type === 'mediaNode') pushMedia(mn);
          }
        } else {
          const gw = Number(item.style?.width ?? 560);
          const gh = Number(item.style?.height ?? 340);
          for (const mn of nodes) {
            if (
              mn.type === 'mediaNode' &&
              !mn.hidden &&
              mn.position.x >= item.position.x - 20 &&
              mn.position.x <= item.position.x + gw &&
              mn.position.y >= item.position.y - 20 &&
              mn.position.y <= item.position.y + gh
            ) {
              pushMedia(mn);
            }
          }
        }
      }
    }

    // If all selected media nodes belong to a single enclosing groupNode, preserve its color
    if (!detectedColor && collected.length > 0) {
      const selSet = new Set(collected.map((n) => n.id));
      const matchingGroup = nodes.find(
        (n): n is LumenGroupNode =>
          n.type === 'groupNode' &&
          Boolean(n.data.memberNodeIds?.length) &&
          collected.every((m) => n.data.memberNodeIds?.includes(m.id)) &&
          (n.data.memberNodeIds?.every((mid) => selSet.has(mid)) ?? false),
      );
      if (matchingGroup) {
        if (matchingGroup.data.color) detectedColor = matchingGroup.data.color;
        if (!detectedTitle && matchingGroup.data.title) detectedTitle = matchingGroup.data.title;
      }
    }

    const idSet = new Set(collected.map((n) => n.id));
    const edgeList: SerializedTemplateEdgeSpec[] = edges
      .filter((e) => idSet.has(e.source) && idSet.has(e.target) && e.source !== e.target)
      .map((e) => {
        const hasEdgeMeta = Boolean(e.data && Object.keys(e.data).length > 0);
        return {
          source: e.source,
          target: e.target,
          ...(e.sourceHandle ? { source_handle: e.sourceHandle } : {}),
          ...(e.targetHandle ? { target_handle: e.targetHandle } : {}),
          ...(hasEdgeMeta ? { edge_meta: { ...e.data } } : {}),
        };
      });

    return {
      targetMediaNodes: collected,
      internalEdgeSpecs: edgeList,
      groupColor: detectedColor || 'slate',
      inferredGroupTitle: detectedTitle,
    };
  }, [edges, modalNodeIds, nodes]);

  useEffect(() => {
    if (!open) return;
    const prefill =
      defaultName.trim() ||
      (inferredGroupTitle && inferredGroupTitle !== '新建组'
        ? inferredGroupTitle
        : `${canvasTitle} · 工作流模板`);
    setName(prefill);
    setDescription('');
    setScope(activeSpaceType === 'team' && hasTeamAvailable ? 'team' : 'personal');
    setKeepTextBody(true);
    setKeepMediaUrls(false);
    setSaving(false);
    setSavedTemplateName(null);
    setErrorMsg(null);
  }, [open, defaultName, inferredGroupTitle, canvasTitle, activeSpaceType, hasTeamAvailable]);

  const modalitySummaryParts = useMemo(() => {
    const counts: Record<NodeModality, number> = {
      image: 0,
      video: 0,
      text: 0,
      audio: 0,
    };
    for (const nd of targetMediaNodes) {
      counts[nd.data.modality] = (counts[nd.data.modality] ?? 0) + 1;
    }
    const order: NodeModality[] = ['image', 'video', 'text', 'audio'];
    return order
      .filter((m) => counts[m] > 0)
      .map((m) => `${counts[m]} ${MODALITY_SHORT_LABELS[m]}`);
  }, [targetMediaNodes]);

  const handleSave = async () => {
    const cleanName = name.trim();
    if (!cleanName || targetMediaNodes.length === 0 || saving) return;
    setSaving(true);
    setErrorMsg(null);

    try {
      const minX = Math.min(
        ...targetMediaNodes.map((n) => (Number.isFinite(n.position.x) ? n.position.x : 0)),
      );
      const minY = Math.min(
        ...targetMediaNodes.map((n) => (Number.isFinite(n.position.y) ? n.position.y : 0)),
      );

      const promptCorpus: string[] = [];
      const nodeSpecs: WorkflowTemplateNodeSpec[] = targetMediaNodes.map((n) => {
        const cleanParams: Record<string, unknown> = { ...(n.data.params ?? {}) };
        for (const k of EPHEMERAL_TEMPLATE_PARAM_KEYS) {
          delete cleanParams[k];
        }
        if (!keepMediaUrls) {
          for (const k of EPHEMERAL_MEDIA_REF_PARAM_KEYS) {
            delete cleanParams[k];
          }
        }
        const promptStr = n.data.prompt || '';
        const keptText =
          keepTextBody && n.data.modality === 'text' && n.data.output?.text
            ? n.data.output.text
            : '';
        if (promptStr) promptCorpus.push(promptStr);
        if (keptText) promptCorpus.push(keptText);

        const posX = Number.isFinite(n.position.x) ? n.position.x : minX;
        const posY = Number.isFinite(n.position.y) ? n.position.y : minY;

        return {
          key: n.id,
          node_type: n.data.modality,
          title: n.data.title,
          dx: Math.max(0, Math.round(posX - minX)),
          dy: Math.max(0, Math.round(posY - minY)),
          prompt: promptStr,
          ...(n.data.model ? { model: n.data.model } : {}),
          ...(keptText ? { text: keptText } : {}),
          ...(keepMediaUrls && n.data.modality !== 'text' && n.data.output?.url
            ? { url: n.data.output.url }
            : {}),
          ...(n.data.cardColor && n.data.cardColor !== 'default'
            ? { card_color: n.data.cardColor }
            : {}),
          params: cleanParams,
        };
      });

      const storeSnap = useCanvasStore.getState();
      const activeCharacterCards = mergeActiveCharacterCards(
        storeSnap.folderCharacterCards,
        storeSnap.canvasCharacterCards,
      );
      const referencedCharacterCards = collectReferencedTemplateCharacterCards(
        promptCorpus,
        activeCharacterCards,
      );

      const coverCandidate = keepMediaUrls
        ? targetMediaNodes.find((n) => Boolean(n.data.output?.thumbnail_url || n.data.output?.url))
        : undefined;
      const coverUrl =
        coverCandidate?.data.output?.thumbnail_url || coverCandidate?.data.output?.url || null;

      await createTemplateApi({
        name: cleanName,
        description: description.trim(),
        space_type: scope,
        ...(scope === 'team' && resolvedTeamId ? { team_id: resolvedTeamId } : {}),
        cover_url: coverUrl,
        graph_data: {
          nodes: nodeSpecs,
          edges: internalEdgeSpecs,
          group_color: groupColor,
          group_title: cleanName,
          ...(referencedCharacterCards.length > 0
            ? { character_cards: referencedCharacterCards }
            : {}),
        },
      });

      showToast('已保存到工作流模板库', 'success');
      setComposerBanner({
        kind: 'delivered',
        agentText: `已保存工作流模板「${cleanName}」，可在模板库随时一键复用`,
      });
      setSavedTemplateName(cleanName);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '保存工作流模板失败';
      setErrorMsg(msg);
      showToast(msg, 'warning');
    } finally {
      setSaving(false);
    }
  };

  const footerNode = savedTemplateName ? (
    <>
      <Button variant="secondary" onClick={() => openSaveTemplateModal(null)}>
        继续留在画布
      </Button>
      <Button
        variant="primary"
        icon={<ExternalLink className="h-3.5 w-3.5" />}
        onClick={() => {
          openSaveTemplateModal(null);
          openLibraryDrawer(true, 'templates');
        }}
      >
        打开模板库
      </Button>
    </>
  ) : (
    <div className="flex w-full items-center justify-between gap-2">
      <button
        type="button"
        disabled={saving}
        onClick={() => {
          openSaveTemplateModal(null);
          openLibraryDrawer(true, 'templates');
        }}
        className="text-[12px] font-medium text-fg-muted hover:text-fg disabled:opacity-45 cursor-pointer"
      >
        浏览模板库 →
      </button>

      <div className="flex items-center gap-2">
        <Button
          variant="secondary"
          disabled={saving}
          onClick={() => openSaveTemplateModal(null)}
        >
          取消
        </Button>
        <Button
          variant="primary"
          loading={saving}
          disabled={saving || !name.trim() || targetMediaNodes.length === 0}
          icon={<Check className="h-3.5 w-3.5" />}
          onClick={() => void handleSave()}
        >
          保存模板
        </Button>
      </div>
    </div>
  );

  return (
    <Dialog
      open={open}
      onClose={() => openSaveTemplateModal(null)}
      disableClose={saving}
      zIndex={LAYERS.MODAL}
      maxWidthClass="max-w-[480px]"
      title="存为工作流模板"
      subtitle="沉淀多节点提示词、模型参数与拓扑连线结构，随时一键复用"
      footer={footerNode}
    >
      {savedTemplateName ? (
        <div className="flex items-start gap-3 rounded-[12px] border border-ok/25 bg-ok/10 p-4">
          <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0 text-ok" />
          <div className="space-y-1">
            <div className="text-[14px] font-semibold text-fg">已保存到工作流模板库</div>
            <p className="text-[12px] leading-relaxed text-fg-muted">
              模板「{savedTemplateName}」包含 {targetMediaNodes.length} 个节点
              {internalEdgeSpecs.length > 0 ? `与 ${internalEdgeSpecs.length} 条连线` : ''}
              ，已支持在任意画布中一键载入。
            </p>
          </div>
        </div>
      ) : (
        <div className="space-y-4">
          {/* Summary Badges */}
          <div className="flex flex-wrap items-center gap-1.5 rounded-[10px] border border-line bg-panel px-3 py-2">
            <Badge tone="accent">共 {targetMediaNodes.length} 个节点</Badge>
            {modalitySummaryParts.length > 0 && (
              <Badge tone="neutral">{modalitySummaryParts.join(' · ')}</Badge>
            )}
            {internalEdgeSpecs.length > 0 && (
              <Badge tone="neutral">{internalEdgeSpecs.length} 条内部连线</Badge>
            )}
          </div>

          {/* Template Name */}
          <label className="block space-y-1.5">
            <span className="text-[12px] font-medium text-fg">
              模板名称 <span className="text-danger">*</span>
            </span>
            <Input
              type="text"
              autoFocus
              value={name}
              disabled={saving}
              onChange={(e) => setName(e.target.value)}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === 'Enter') {
                  e.preventDefault();
                  void handleSave();
                }
              }}
              placeholder="例如：电商产品三视图与动态展示"
            />
          </label>

          {/* Description */}
          <label className="block space-y-1.5">
            <span className="text-[12px] font-medium text-fg">适用场景与说明（可选）</span>
            <Textarea
              rows={2}
              value={description}
              disabled={saving}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="简要描述输入要求、出片风格或执行步骤..."
              className="resize-none"
            />
          </label>

          {/* Scope Selector */}
          <div className="space-y-1.5">
            <span className="block text-[12px] font-medium text-fg">可见范围</span>
            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                disabled={saving}
                onClick={() => setScope('personal')}
                className={`flex h-9 items-center justify-center gap-1.5 rounded-[8px] border text-[12px] font-medium transition-colors cursor-pointer ${
                  scope === 'personal'
                    ? 'border-accent/45 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                <User className="h-3.5 w-3.5" />
                <span>个人模板</span>
              </button>
              <button
                type="button"
                disabled={saving || !hasTeamAvailable}
                title={!hasTeamAvailable ? '加入或创建团队后可共享团队模板' : undefined}
                onClick={() => {
                  if (hasTeamAvailable) setScope('team');
                }}
                className={`flex h-9 items-center justify-center gap-1.5 rounded-[8px] border text-[12px] font-medium transition-colors cursor-pointer disabled:pointer-events-none disabled:opacity-45 ${
                  scope === 'team'
                    ? 'border-accent/45 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                <Users className="h-3.5 w-3.5" />
                <span>团队共享模板</span>
              </button>
            </div>
          </div>

          {/* Cleanliness Toggles */}
          <div className="space-y-2.5 rounded-[10px] border border-line bg-panel p-3">
            <div className="flex items-center justify-between gap-3">
              <span className="text-[12px] font-medium text-fg">
                保留文本节点正文作为示例说明
              </span>
              <Switch
                size="sm"
                checked={keepTextBody}
                disabled={saving}
                onChange={setKeepTextBody}
                ariaLabel="保留文本节点正文作为示例说明"
              />
            </div>

            <div className="flex items-center justify-between gap-3 border-t border-line pt-2.5">
              <div>
                <div className="text-[12px] font-medium text-fg">保留当前参考媒体链接</div>
                <div className="text-[11px] text-fg-faint">
                  默认关闭以清空旧出片素材，让模板更干净易复用
                </div>
              </div>
              <Switch
                size="sm"
                checked={keepMediaUrls}
                disabled={saving}
                onChange={setKeepMediaUrls}
                ariaLabel="保留当前参考媒体链接"
              />
            </div>
          </div>

          {errorMsg && (
            <div className="rounded-[8px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
              {errorMsg}
            </div>
          )}
        </div>
      )}
    </Dialog>
  );
}

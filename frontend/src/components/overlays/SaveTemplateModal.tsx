import { useEffect, useMemo, useRef, useState } from 'react';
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
import {
  collectTemplateTargetGraph,
  serializeTemplateGraphData,
} from '@/lib/templateSerializer';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  LumenEdge,
  LumenNode,
  NodeModality,
  SpaceType,
} from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];
const EMPTY_EDGES: LumenEdge[] = [];

const MODALITY_SHORT_LABELS: Record<NodeModality, string> = {
  image: '图',
  video: '视频',
  audio: '音频',
  text: '文本',
};

function parseTemplateTagsInput(raw: string): string[] {
  const tokens = raw
    .split(/[,，、;；\n]+/)
    .map((s) => s.replace(/\s+/g, ' ').trim().slice(0, 24))
    .filter(Boolean);
  const seen = new Set<string>();
  const out: string[] = [];
  for (const tok of tokens) {
    const key = tok.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(tok);
    if (out.length >= 12) break;
  }
  return out;
}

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
  const [tagsText, setTagsText] = useState('');
  const [scope, setScope] = useState<SpaceType>('personal');
  const [keepTextBody, setKeepTextBody] = useState(true);
  const [keepMediaUrls, setKeepMediaUrls] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savedTemplateName, setSavedTemplateName] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const wasOpenRef = useRef(false);
  const scopeTouchedRef = useRef(false);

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

  const { targetMediaNodes, internalEdgeSpecs, groupColor, inferredGroupTitle } = useMemo(
    () => collectTemplateTargetGraph(modalNodeIds ?? [], nodes, edges),
    [edges, modalNodeIds, nodes],
  );

  // Initialize form strictly on closed -> open transition so async team loads or title edits never wipe user input
  useEffect(() => {
    if (!open) {
      wasOpenRef.current = false;
      scopeTouchedRef.current = false;
      return;
    }
    if (wasOpenRef.current) return;
    wasOpenRef.current = true;
    scopeTouchedRef.current = false;
    const prefill =
      defaultName.trim() ||
      (inferredGroupTitle && inferredGroupTitle !== '新建组'
        ? inferredGroupTitle
        : `${canvasTitle} · 工作流模板`);
    setName(prefill);
    setDescription('');
    setTagsText('');
    setScope(activeSpaceType === 'team' && hasTeamAvailable ? 'team' : 'personal');
    setKeepTextBody(true);
    setKeepMediaUrls(false);
    setSaving(false);
    setSavedTemplateName(null);
    setErrorMsg(null);
  }, [open, defaultName, inferredGroupTitle, canvasTitle, activeSpaceType, hasTeamAvailable]);

  // If teams finish loading after modal opened in a team space and user hasn't picked a scope yet, upgrade scope only
  useEffect(() => {
    if (!open || scopeTouchedRef.current) return;
    if (activeSpaceType === 'team' && hasTeamAvailable) {
      setScope('team');
    }
  }, [open, activeSpaceType, hasTeamAvailable]);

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

  const parsedTags = useMemo(() => parseTemplateTagsInput(tagsText), [tagsText]);

  const handleSave = async () => {
    const cleanName = name.trim();
    if (!cleanName || targetMediaNodes.length === 0 || saving) return;
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    setSaving(true);
    setErrorMsg(null);

    try {
      const storeSnap = useCanvasStore.getState();
      const activeCharacterCards = mergeActiveCharacterCards(
        storeSnap.folderCharacterCards,
        storeSnap.canvasCharacterCards,
      );
      const { graphData, coverUrl } = serializeTemplateGraphData({
        mediaNodes: targetMediaNodes,
        edges,
        groupTitle: cleanName,
        groupColor,
        keepTextBody,
        keepMediaUrls,
        activeCharacterCards,
      });

      await createTemplateApi({
        name: cleanName,
        description: description.trim(),
        ...(parsedTags.length > 0 ? { tags: parsedTags } : {}),
        space_type: scope,
        ...(scope === 'team' && resolvedTeamId ? { team_id: resolvedTeamId } : {}),
        cover_url: coverUrl,
        graph_data: graphData,
      });

      useRuntimeStore.getState().bumpLibraryRefresh('templates');

      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) {
        return;
      }
      showToast('已保存到工作流模板库', 'success');
      setComposerBanner({
        kind: 'delivered',
        agentText: `已保存工作流模板「${cleanName}」，可在模板库随时一键复用`,
      });
      setSavedTemplateName(cleanName);
    } catch (err) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) {
        return;
      }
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
              maxLength={120}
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
              maxLength={500}
              value={description}
              disabled={saving}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="简要描述输入要求、出片风格或执行步骤..."
              className="resize-none"
            />
          </label>

          {/* Tags */}
          <div className="space-y-1.5">
            <label className="block space-y-1.5">
              <span className="flex items-center justify-between gap-2 text-[12px] font-medium text-fg">
                <span className="tabular-nums">标签（可选 · {parsedTags.length}/12）</span>
                <span className="text-[11px] font-normal text-fg-faint">
                  逗号或顿号分隔，便于搜索检索
                </span>
              </span>
              <Input
                type="text"
                value={tagsText}
                disabled={saving}
                onChange={(e) => setTagsText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    void handleSave();
                  }
                }}
                placeholder="例如：分镜, 电商, 写实人像"
              />
            </label>
            {parsedTags.length > 0 && (
              <div className="flex flex-wrap items-center gap-1">
                {parsedTags.map((tg, tIdx) => (
                  <span
                    key={`save_tpl_tag_${tIdx}`}
                    className="inline-flex max-w-[140px] truncate rounded-[5px] border border-accent/25 bg-accent-soft/60 px-1.5 py-0.5 text-[11px] font-medium text-accent"
                  >
                    #{tg}
                  </span>
                ))}
              </div>
            )}
          </div>

          {/* Scope Selector */}
          <div className="space-y-1.5">
            <span className="block text-[12px] font-medium text-fg">可见范围</span>
            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                disabled={saving}
                onClick={() => {
                  scopeTouchedRef.current = true;
                  setScope('personal');
                }}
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
                  if (hasTeamAvailable) {
                    scopeTouchedRef.current = true;
                    setScope('team');
                  }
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

import type {
  CharacterCardItem,
  LumenEdge,
  LumenEdgeData,
  LumenGroupNode,
  LumenMediaNode,
  LumenNode,
  WorkflowTemplateItem,
  WorkflowTemplateNodeSpec,
} from '@/types/canvas';

export interface SerializedTemplateEdgeSpec {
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
  if (/[A-Za-z0-9_]$/.test(cleanName)) return '(?![A-Za-z0-9_])';
  return '';
}

export function collectReferencedTemplateCharacterCards(
  corpusTexts: string[],
  activeCards: CharacterCardItem[],
): CharacterCardItem[] {
  const combined = corpusTexts.filter(Boolean).join('\n');
  if (!combined || activeCards.length === 0) return [];
  const tokenEntries: { token: string; card: CharacterCardItem; isPrimary: boolean }[] = [];
  for (const card of activeCards) {
    const primary = (card?.name || '').trim().replace(/^@+/, '');
    if (!primary) continue;
    tokenEntries.push({ token: primary, card, isPrimary: true });
    for (const rawAlias of card.aliases ?? []) {
      const alias = (rawAlias || '').trim().replace(/^@+/, '');
      if (alias && alias.toLowerCase() !== primary.toLowerCase()) {
        tokenEntries.push({ token: alias, card, isPrimary: false });
      }
    }
  }
  if (tokenEntries.length === 0) return [];

  tokenEntries.sort((a, b) => {
    if (b.token.length !== a.token.length) return b.token.length - a.token.length;
    return Number(b.isPrimary) - Number(a.isPrimary);
  });

  const tokenToCard = new Map<string, CharacterCardItem>();
  for (const entry of tokenEntries) {
    const lower = entry.token.toLowerCase();
    if (!tokenToCard.has(lower)) {
      tokenToCard.set(lower, entry.card);
    }
  }

  const textLow = combined.toLowerCase();
  const claimed = new Array<boolean>(textLow.length).fill(false);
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

  const matched = new Map<string, CharacterCardItem>();
  const orderedTokens = Array.from(tokenToCard.keys());
  const atAltPattern = orderedTokens
    .map((tok) => `${escapeRegExp(tok)}${buildMentionRightGuard(tok)}`)
    .join('|');
  const delimAltPattern = orderedTokens.map((tok) => escapeRegExp(tok)).join('|');

  const runDelimitedPass = (pattern: string) => {
    if (!pattern) return;
    const re = new RegExp(pattern, 'gi');
    let m: RegExpExecArray | null;
    while ((m = re.exec(textLow)) !== null) {
      const start = m.index;
      const end = start + m[0].length;
      if (isClaimed(start, end)) continue;
      const hitToken = (m[1] || '').toLowerCase();
      const found = tokenToCard.get(hitToken);
      if (!found) continue;
      claim(start, end);
      const key = found.id || found.name.trim();
      if (!matched.has(key)) {
        matched.set(key, { ...found });
      }
    }
  };

  if (atAltPattern) {
    runDelimitedPass(`@(${atAltPattern})`);
  }
  if (delimAltPattern) {
    runDelimitedPass(`\\[(${delimAltPattern})\\]`);
    runDelimitedPass(`「(${delimAltPattern})」`);
    runDelimitedPass(`【(${delimAltPattern})】`);
  }

  for (const tok of orderedTokens) {
    if (tok.length < 3) continue;
    const found = tokenToCard.get(tok);
    if (!found) continue;
    const bareRe = new RegExp(`(?<![0-9a-z_])${escapeRegExp(tok)}(?![0-9a-z_])`, 'gi');
    let m: RegExpExecArray | null;
    while ((m = bareRe.exec(textLow)) !== null) {
      const start = m.index;
      const end = start + m[0].length;
      if (isClaimed(start, end)) continue;
      claim(start, end);
      const key = found.id || found.name.trim();
      if (!matched.has(key)) {
        matched.set(key, { ...found });
      }
    }
  }

  return Array.from(matched.values());
}

export function serializeInternalTemplateEdges(
  mediaNodeIds: ReadonlySet<string>,
  edges: LumenEdge[],
): SerializedTemplateEdgeSpec[] {
  return edges
    .filter((e) => mediaNodeIds.has(e.source) && mediaNodeIds.has(e.target) && e.source !== e.target)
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
}

export function collectTemplateTargetGraph(
  targetIds: string[],
  nodes: LumenNode[],
  edges: LumenEdge[],
): {
  targetMediaNodes: LumenMediaNode[];
  internalEdgeSpecs: SerializedTemplateEdgeSpec[];
  groupColor: string;
  inferredGroupTitle: string;
} {
  if (!targetIds || targetIds.length === 0) {
    return {
      targetMediaNodes: [],
      internalEdgeSpecs: [],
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

  for (const rawId of targetIds) {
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
  const internalEdgeSpecs = serializeInternalTemplateEdges(idSet, edges);

  return {
    targetMediaNodes: collected,
    internalEdgeSpecs,
    groupColor: detectedColor || 'slate',
    inferredGroupTitle: detectedTitle,
  };
}

export function serializeTemplateGraphData(options: {
  mediaNodes: LumenMediaNode[];
  edges: LumenEdge[];
  groupTitle: string;
  groupColor?: string;
  keepTextBody?: boolean;
  keepMediaUrls?: boolean;
  activeCharacterCards?: CharacterCardItem[];
}): {
  graphData: WorkflowTemplateItem['graph_data'];
  coverUrl: string | null;
  nodeSpecs: WorkflowTemplateNodeSpec[];
  edgeSpecs: SerializedTemplateEdgeSpec[];
} {
  const {
    mediaNodes,
    edges,
    groupTitle,
    groupColor = 'slate',
    keepTextBody = true,
    keepMediaUrls = false,
    activeCharacterCards = [],
  } = options;

  const minX =
    mediaNodes.length > 0
      ? Math.min(...mediaNodes.map((n) => (Number.isFinite(n.position.x) ? n.position.x : 0)))
      : 0;
  const minY =
    mediaNodes.length > 0
      ? Math.min(...mediaNodes.map((n) => (Number.isFinite(n.position.y) ? n.position.y : 0)))
      : 0;

  const promptCorpus: string[] = [];
  const nodeSpecs: WorkflowTemplateNodeSpec[] = mediaNodes.map((n) => {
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

  const idSet = new Set(mediaNodes.map((n) => n.id));
  const edgeSpecs = serializeInternalTemplateEdges(idSet, edges);

  const referencedCharacterCards = collectReferencedTemplateCharacterCards(
    promptCorpus,
    activeCharacterCards,
  );

  const coverCandidate = keepMediaUrls
    ? mediaNodes.find((n) => Boolean(n.data.output?.thumbnail_url || n.data.output?.url))
    : undefined;
  const coverUrl =
    coverCandidate?.data.output?.thumbnail_url || coverCandidate?.data.output?.url || null;

  return {
    graphData: {
      nodes: nodeSpecs,
      edges: edgeSpecs,
      group_color: groupColor,
      group_title: groupTitle,
      ...(referencedCharacterCards.length > 0
        ? { character_cards: referencedCharacterCards }
        : {}),
    },
    coverUrl,
    nodeSpecs,
    edgeSpecs,
  };
}

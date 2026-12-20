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

export const PRIVATE_TEMPLATE_VENDOR_KEYS = [
  'voice_clone_id',
  'speaker_id',
  'annotated_ref_url',
  'draft_task_id',
  'ark_asset_id',
  'vendor_task_id',
  'crop_url',
  '_ephemeral_inpaint',
  '_explicit_character_ids',
] as const;

const EPHEMERAL_MEDIA_REF_PARAM_KEYS = [
  'reference_images',
  'reference_image_url',
  'reference_image_urls',
  'reference_audios',
  'reference_audio_url',
  'reference_audio_urls',
  'reference_videos',
  'reference_video_url',
  'voice_reference_audio_url',
  'image_url',
  'audio_url',
  'video_url',
  'driving_audio_url',
] as const;

const MEDIA_URL_PARAM_KEYS = [
  'reference_images',
  'reference_image_url',
  'reference_image_urls',
  'reference_audios',
  'reference_audio_url',
  'reference_audio_urls',
  'reference_videos',
  'reference_video_url',
  'voice_reference_audio_url',
  'first_frame_url',
  'last_frame_url',
  'image_url',
  'audio_url',
  'video_url',
  'driving_audio_url',
] as const;

export function isPrivateVendorAssetUri(raw: unknown): boolean {
  if (typeof raw !== 'string') return false;
  const trimmed = raw.trim();
  return /^asset(?::\/\/|-)/i.test(trimmed);
}

function isPrivateBoundVoiceToken(raw: unknown): boolean {
  if (typeof raw !== 'string') return false;
  const trimmed = raw.trim();
  if (!trimmed) return false;
  const low = trimmed.toLowerCase();
  return (
    trimmed.startsWith('vcl_') ||
    trimmed.startsWith('S_') ||
    low.startsWith('cosyvoice-') ||
    low.startsWith('qwen-tts-vc-') ||
    low.startsWith('qwen3-tts-vc-') ||
    low.startsWith('speaker://') ||
    low.startsWith('file://') ||
    isPrivateVendorAssetUri(trimmed)
  );
}

export function isUserPrivateVoiceCloneStorageUrl(raw: unknown): boolean {
  return typeof raw === 'string' && /(?:^|\/)users\/[^/]+\/voice_clones\//i.test(raw.trim());
}

export function stripDanglingVoiceCloneModelSpec(rec: Record<string, unknown>): void {
  const hasCloneId =
    typeof rec.voice_clone_id === 'string' && Boolean(rec.voice_clone_id.trim());
  const hasRefAudio =
    typeof rec.voice_reference_audio_url === 'string' &&
    Boolean(rec.voice_reference_audio_url.trim());
  const hasBoundVoice = isPrivateBoundVoiceToken(rec.voice_id);
  if (!hasCloneId && !hasRefAudio && !hasBoundVoice) {
    const rawVms =
      typeof rec.voice_model_spec === 'string' ? rec.voice_model_spec.trim().toLowerCase() : '';
    if (
      rawVms &&
      (rawVms.includes('cosyvoice') ||
        rawVms.includes('qwen3-tts-vc') ||
        rawVms.includes('qwen-tts-vc') ||
        rawVms.includes('seed-icl') ||
        rawVms.includes('icl-2'))
    ) {
      delete rec.voice_model_spec;
    }
  }
}

function stripPrivateKeysFromRecord(rec: Record<string, unknown>): void {
  for (const k of PRIVATE_TEMPLATE_VENDOR_KEYS) {
    delete rec[k];
  }
  for (const vk of ['voice_id', 'voice_type', 'voice', 'speaker'] as const) {
    if (isPrivateBoundVoiceToken(rec[vk])) {
      delete rec[vk];
    }
  }
}

function shouldStripMediaUrlValue(raw: unknown, stripTeamPrivateCloneUrls: boolean): boolean {
  return (
    isPrivateVendorAssetUri(raw) ||
    (stripTeamPrivateCloneUrls && isUserPrivateVoiceCloneStorageUrl(raw))
  );
}

function sanitizeMediaUrlFieldValue(val: unknown, stripTeamPrivateCloneUrls = false): unknown {
  if (typeof val === 'string') {
    return shouldStripMediaUrlValue(val, stripTeamPrivateCloneUrls) ? undefined : val;
  }
  if (Array.isArray(val)) {
    const filtered: unknown[] = [];
    for (const item of val) {
      if (typeof item === 'string') {
        if (!shouldStripMediaUrlValue(item, stripTeamPrivateCloneUrls)) {
          filtered.push(item);
        }
      } else if (item && typeof item === 'object') {
        const cloned = { ...(item as Record<string, unknown>) };
        stripPrivateKeysFromRecord(cloned);
        if (
          shouldStripMediaUrlValue(cloned.url, stripTeamPrivateCloneUrls) ||
          shouldStripMediaUrlValue(cloned.image_url, stripTeamPrivateCloneUrls)
        ) {
          continue;
        }
        filtered.push(cloned);
      } else if (item !== undefined && item !== null) {
        filtered.push(item);
      }
    }
    return filtered.length > 0 ? filtered : undefined;
  }
  if (val && typeof val === 'object') {
    const cloned = { ...(val as Record<string, unknown>) };
    stripPrivateKeysFromRecord(cloned);
    if (
      shouldStripMediaUrlValue(cloned.url, stripTeamPrivateCloneUrls) ||
      shouldStripMediaUrlValue(cloned.image_url, stripTeamPrivateCloneUrls)
    ) {
      return undefined;
    }
    return cloned;
  }
  return val;
}

export function sanitizeTemplateNodeParams(
  rawParams?: Record<string, unknown> | null,
  options?: {
    keepMediaUrls?: boolean;
    stripEphemeralFrames?: boolean;
    spaceType?: 'personal' | 'team';
  },
): Record<string, unknown> {
  const keepMediaUrls = options?.keepMediaUrls ?? true;
  const stripEphemeralFrames = options?.stripEphemeralFrames ?? true;
  const cleanParams: Record<string, unknown> = { ...(rawParams ?? {}) };

  if (stripEphemeralFrames) {
    for (const k of EPHEMERAL_TEMPLATE_PARAM_KEYS) {
      delete cleanParams[k];
    }
  }
  stripPrivateKeysFromRecord(cleanParams);

  if (!keepMediaUrls) {
    for (const k of EPHEMERAL_MEDIA_REF_PARAM_KEYS) {
      delete cleanParams[k];
    }
  }

  const stripTeamPrivateCloneUrls = options?.spaceType === 'team';

  for (const mk of MEDIA_URL_PARAM_KEYS) {
    if (!(mk in cleanParams)) continue;
    const sanitized = sanitizeMediaUrlFieldValue(cleanParams[mk], stripTeamPrivateCloneUrls);
    if (sanitized === undefined) {
      delete cleanParams[mk];
    } else {
      cleanParams[mk] = sanitized;
    }
  }

  if (Array.isArray(cleanParams.character_refs)) {
    cleanParams.character_refs = cleanParams.character_refs
      .map((item) => {
        if (!item || typeof item !== 'object') return item;
        const cloned = { ...(item as Record<string, unknown>) };
        stripPrivateKeysFromRecord(cloned);
        if (isPrivateVendorAssetUri(cloned.url)) delete cloned.url;
        if (isPrivateVendorAssetUri(cloned.image_url)) delete cloned.image_url;
        if (isPrivateVendorAssetUri(cloned.avatar_url)) delete cloned.avatar_url;
        if (
          !keepMediaUrls ||
          isPrivateVendorAssetUri(cloned.voice_reference_audio_url) ||
          (options?.spaceType === 'team' &&
            isUserPrivateVoiceCloneStorageUrl(cloned.voice_reference_audio_url))
        ) {
          delete cloned.voice_reference_audio_url;
        }
        stripDanglingVoiceCloneModelSpec(cloned);
        if (Array.isArray(cloned.reference_image_urls)) {
          cloned.reference_image_urls = cloned.reference_image_urls.filter(
            (u) => typeof u === 'string' && !isPrivateVendorAssetUri(u),
          );
        }
        return cloned;
      })
      .filter(Boolean);
  }

  return cleanParams;
}

export function sanitizeTemplateCharacterCard(
  card: CharacterCardItem,
  options?: { spaceType?: 'personal' | 'team' },
): CharacterCardItem {
  const cloned = { ...(card as unknown as Record<string, unknown>) };
  stripPrivateKeysFromRecord(cloned);
  const cleanRefUrls = Array.isArray(card.reference_image_urls)
    ? card.reference_image_urls.filter(
        (u): u is string =>
          typeof u === 'string' && Boolean(u.trim()) && !isPrivateVendorAssetUri(u),
      )
    : [];
  if (isPrivateVendorAssetUri(cloned.avatar_url)) {
    if (cleanRefUrls.length > 0) {
      cloned.avatar_url = cleanRefUrls[0];
    } else {
      delete cloned.avatar_url;
    }
  }
  if ('voice_reference_audio_url' in cloned) {
    const vref = cloned.voice_reference_audio_url;
    const vrefStr = typeof vref === 'string' ? vref.trim() : '';
    if (
      !vrefStr ||
      isPrivateVendorAssetUri(vrefStr) ||
      (options?.spaceType === 'team' && isUserPrivateVoiceCloneStorageUrl(vrefStr))
    ) {
      delete cloned.voice_reference_audio_url;
    } else {
      cloned.voice_reference_audio_url = vrefStr;
    }
  }
  stripDanglingVoiceCloneModelSpec(cloned);
  return {
    ...(cloned as unknown as CharacterCardItem),
    reference_image_urls: cleanRefUrls,
  };
}

function escapeRegExp(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function buildMentionRightGuard(cleanName: string): string {
  if (/[A-Za-z0-9_]$/.test(cleanName)) return '(?![A-Za-z0-9_])';
  return '';
}

export function hasMatchedCharacterCardImage(options: {
  prompt?: string | null;
  params?: Record<string, unknown> | null;
  activeCards: readonly CharacterCardItem[];
}): boolean {
  const { prompt, params, activeCards } = options;
  if (!activeCards || activeCards.length === 0) return false;

  const cardHasValidImage = (card: CharacterCardItem): boolean => {
    const candidates = [...(card.reference_image_urls ?? []), card.avatar_url];
    return candidates.some(
      (u) => typeof u === 'string' && Boolean(u.trim()) && !isPrivateVendorAssetUri(u),
    );
  };

  if (!activeCards.some(cardHasValidImage)) return false;

  const explicitIds = new Set<string>();
  for (const key of ['character_ids', '_explicit_character_ids'] as const) {
    const raw = params?.[key];
    if (Array.isArray(raw)) {
      for (const item of raw) {
        if (typeof item === 'string' && item.trim()) explicitIds.add(item.trim());
      }
    } else if (typeof raw === 'string' && raw.trim()) {
      explicitIds.add(raw.trim());
    }
  }
  if (explicitIds.size > 0) {
    for (const card of activeCards) {
      if (card.id && explicitIds.has(card.id.trim()) && cardHasValidImage(card)) {
        return true;
      }
    }
  }

  const text = (prompt ?? '').trim();
  if (!text || !text.includes('@')) return false;

  const tokenEntries: { token: string; card: CharacterCardItem; isPrimary: boolean }[] = [];
  for (const card of activeCards) {
    const primary = (card?.name || '').trim().replace(/^@+/, '').trim();
    if (!primary) continue;
    tokenEntries.push({ token: primary, card, isPrimary: true });
    for (const rawAlias of card.aliases ?? []) {
      const alias = (rawAlias || '').trim().replace(/^@+/, '').trim();
      if (alias && alias.toLowerCase() !== primary.toLowerCase()) {
        tokenEntries.push({ token: alias, card, isPrimary: false });
      }
    }
  }
  if (tokenEntries.length === 0) return false;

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

  const textLow = text.toLowerCase();
  const claimed = new Array<boolean>(textLow.length).fill(false);
  for (const [tokLow, card] of tokenToCard.entries()) {
    const re = new RegExp(`@${escapeRegExp(tokLow)}${buildMentionRightGuard(tokLow)}`, 'gi');
    let m: RegExpExecArray | null;
    while ((m = re.exec(textLow)) !== null) {
      const start = m.index;
      const end = start + m[0].length;
      let overlapped = false;
      for (let i = start; i < end; i += 1) {
        if (claimed[i]) {
          overlapped = true;
          break;
        }
      }
      if (overlapped) continue;
      for (let i = start; i < end; i += 1) {
        claimed[i] = true;
      }
      if (cardHasValidImage(card)) {
        return true;
      }
    }
  }
  return false;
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
  spaceType?: 'personal' | 'team';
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
    spaceType,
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
    const cleanParams = sanitizeTemplateNodeParams(n.data.params, {
      keepMediaUrls,
      stripEphemeralFrames: true,
      spaceType,
    });
    const promptStr = n.data.prompt || '';
    const keptText =
      keepTextBody && n.data.modality === 'text' && n.data.output?.text
        ? n.data.output.text
        : '';
    if (promptStr) promptCorpus.push(promptStr);
    if (keptText) promptCorpus.push(keptText);

    const posX = Number.isFinite(n.position.x) ? n.position.x : minX;
    const posY = Number.isFinite(n.position.y) ? n.position.y : minY;
    const safeOutputUrl =
      keepMediaUrls &&
      n.data.modality !== 'text' &&
      n.data.output?.url &&
      !isPrivateVendorAssetUri(n.data.output.url)
        ? n.data.output.url
        : undefined;

    return {
      key: n.id,
      node_type: n.data.modality,
      title: n.data.title,
      dx: Math.max(0, Math.round(posX - minX)),
      dy: Math.max(0, Math.round(posY - minY)),
      prompt: promptStr,
      ...(n.data.model ? { model: n.data.model } : {}),
      ...(keptText ? { text: keptText } : {}),
      ...(safeOutputUrl ? { url: safeOutputUrl } : {}),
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
  ).map((card) => sanitizeTemplateCharacterCard(card, { spaceType }));

  const coverCandidate = keepMediaUrls
    ? mediaNodes.find((n) => {
        const thumb = n.data.output?.thumbnail_url;
        const outUrl = n.data.output?.url;
        return Boolean(
          (thumb && !isPrivateVendorAssetUri(thumb)) ||
            (outUrl && !isPrivateVendorAssetUri(outUrl)),
        );
      })
    : undefined;
  const rawCoverThumb = coverCandidate?.data.output?.thumbnail_url;
  const rawCoverOut = coverCandidate?.data.output?.url;
  const coverUrl =
    (rawCoverThumb && !isPrivateVendorAssetUri(rawCoverThumb) ? rawCoverThumb : null) ||
    (rawCoverOut && !isPrivateVendorAssetUri(rawCoverOut) ? rawCoverOut : null) ||
    null;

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

import { buildMentionRightGuard, mentionStart } from '@/components/common/AtMentionMenu';
import {
  type CharacterCardItem,
  type LumenNode,
  type ReceptionMessage,
  type SelectedStyleRef,
} from '@/types/canvas';

export const EMPTY_REACTIONS: string[] = [];
export const EMPTY_MESSAGES: ReceptionMessage[] = [];
export const EMPTY_STR_ARR: string[] = [];
export const EMPTY_STYLE_REFS: SelectedStyleRef[] = [];
export const EMPTY_STR_SET = new Set<string>();
export const VIRTUALIZE_THRESHOLD = 45;

export function getNodeLatestTimestamp(node: LumenNode): number {
  if (node.type !== 'mediaNode') return 0;
  const versions = node.data.output?.versions;
  if (!versions || versions.length === 0) return 0;
  for (let i = versions.length - 1; i >= 0; i -= 1) {
    const raw = versions[i]?.created_at;
    if (raw) {
      const ts = Date.parse(raw);
      if (Number.isFinite(ts)) return ts;
    }
  }
  return 0;
}

export function shouldPreferNodeForTitle(
  candidate: LumenNode,
  candIdx: number,
  existing: LumenNode,
  existIdx: number,
  selectedSet: Set<string>,
): boolean {
  const candSel = selectedSet.has(candidate.id) || Boolean(candidate.selected);
  const existSel = selectedSet.has(existing.id) || Boolean(existing.selected);
  if (candSel !== existSel) return candSel;

  const candTs = getNodeLatestTimestamp(candidate);
  const existTs = getNodeLatestTimestamp(existing);
  if (candTs !== existTs) return candTs > existTs;

  const candHasOutput =
    candidate.type === 'mediaNode' &&
    Boolean(candidate.data.output?.url || candidate.data.output?.text);
  const existHasOutput =
    existing.type === 'mediaNode' &&
    Boolean(existing.data.output?.url || existing.data.output?.text);
  if (candHasOutput !== existHasOutput) return candHasOutput;

  return candIdx >= existIdx;
}

export function escapeMentionPattern(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function resolvePromptCharacterIds(
  text: string,
  cards: CharacterCardItem[],
  composerPickedIds: string[],
  retryIds?: string[],
): string[] {
  const resolved = new Set<string>();
  for (const rid of retryIds ?? []) {
    if (rid) resolved.add(rid);
  }
  if (!text.trim() || cards.length === 0) {
    return Array.from(resolved);
  }

  const pickedSet = new Set(composerPickedIds);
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
  if (tokenEntries.length === 0) {
    return Array.from(resolved);
  }

  tokenEntries.sort((a, b) => {
    if (b.token.length !== a.token.length) return b.token.length - a.token.length;
    const aPicked = Number(pickedSet.has(a.cardId));
    const bPicked = Number(pickedSet.has(b.cardId));
    if (bPicked !== aPicked) return bPicked - aPicked;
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

  const orderedTokens = Array.from(tokenToCardId.keys());
  const atAltPattern = orderedTokens
    .map((tok) => `${escapeMentionPattern(tok)}${buildMentionRightGuard(tok)}`)
    .join('|');
  if (atAltPattern) {
    const atRe = new RegExp(`${mentionStart}(${atAltPattern})`, 'gi');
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

  // Fallback for composer-picked characters ONLY against unclaimed text spans
  if (pickedSet.size > 0) {
    for (const { token, cardId } of tokenEntries) {
      if (!pickedSet.has(cardId)) continue;
      const escaped = escapeMentionPattern(token);
      const leftGuard = /^[A-Za-z0-9_]/.test(token) ? '(?<![A-Za-z0-9_])' : '';
      const rightGuard = buildMentionRightGuard(token);
      const tokRe = new RegExp(`${leftGuard}${escaped}${rightGuard}`, 'gi');
      let m: RegExpExecArray | null;
      while ((m = tokRe.exec(text)) !== null) {
        const start = m.index;
        const end = start + m[0].length;
        if (!isClaimed(start, end)) {
          claim(start, end);
          resolved.add(cardId);
        }
      }
    }
  }

  return Array.from(resolved);
}

export function hasCharacterAtMentionInText(
  text: string,
  card: CharacterCardItem | undefined,
): boolean {
  if (!text || !card) return false;
  const tokens: string[] = [];
  const primary = (card.name || '').trim().replace(/^@+/, '').trim();
  if (primary) tokens.push(primary);
  if (Array.isArray(card.aliases)) {
    for (const rawAlias of card.aliases) {
      const clean = typeof rawAlias === 'string' ? rawAlias.trim().replace(/^@+/, '').trim() : '';
      if (clean) tokens.push(clean);
    }
  }
  for (const tok of tokens) {
    const re = new RegExp(`${mentionStart}${escapeMentionPattern(tok)}${buildMentionRightGuard(tok)}`, 'i');
    if (re.test(text)) return true;
  }
  return false;
}

export function isDefaultReceptionTitle(title?: string | null): boolean {
  return (
    !title ||
    title === '总台' ||
    title === '總台' ||
    title === '主对话' ||
    title === '主對話' ||
    title === 'Agent'
  );
}

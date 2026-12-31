import type { CharacterCardItem, LumenNode, TurnBinding } from '@/types/canvas';
import { activeMediaVersion } from '@/lib/mediaNodeRules';
import { buildMentionRightGuard, mentionStart } from '@/components/common/AtMentionMenu';
import { escapeMentionPattern, resolvePromptCharacterIds } from './drawerHelpers';

const quoted = /“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|\x60[^\x60]*\x60/g;
const verticalImage = '(?:图(?!片)|(?:方|边|侧)的?[那这]?张?图)';
const horizontalImage = '(?:边|图|侧)';
type Side = '左' | '右' | '上' | '下';

// Keep the axis implied by the instruction, never the shape of a selection.
// A location inside a picture ("左图上方的字") is not a second target.
export function imageAxis(text: string) {
  const action = text.replace(quoted, '□');
  const horizontal = new RegExp('[左右]' + horizontalImage).test(action);
  const vertical = new RegExp('(?<![加贴配带附填补传接拿标画写记])[上下]' + verticalImage).test(action);
  return horizontal && vertical ? 'mixed' : horizontal ? 'x' : vertical ? 'y' : undefined;
}

export function captureTurn(
  text: string, nodes: LumenNode[], refs: string[], ambient: string[], cards: CharacterCardItem[],
  picked: string[], literal: string[], retry?: { characterIds?: string[]; turnBinding?: TurnBinding },
) {
  const requested = new Set([...refs, ...ambient]);
  const targets = requested.size ? nodes.filter(n => requested.has(n.id)) : [];
  const images = targets.filter(n => n.type === 'mediaNode' && n.data.modality === 'image');
  const axis = images.length === 2 ? imageAxis(text) : undefined;
  const sides: Side[] = axis === 'y' ? ['上', '下'] : ['左', '右'];
  const coord = axis === 'y' ? 'y' : 'x';
  const pair = axis ? [...images].sort((a,b) => a.position[coord] - b.position[coord]) : [];
  const tied = axis === 'mixed' || (pair.length === 2 && pair[0].position[coord] === pair[1].position[coord]);
  const versions: Record<string, string> = {};
  for (const n of pair) {
    if (n.type !== 'mediaNode') continue;
    const output = n.data.output;
    const version = output?.active_version_id || output?.active_version || activeMediaVersion(output)?.version;
    if (version) versions[n.id] = String(version);
  }

  // A node token occupies its own span, including embedded spaces. An
  // independently picked character with that name remains an explicit choice.
  const names = targets.filter(n => refs.includes(n.id)).map(n => n.data.title?.trim().replace(/^@+/, '') ?? '')
    .filter(Boolean).sort((a,b) => b.length - a.length);
  const nodeTokens: string[] = [];
  const masked = names.length && text.includes('@') ? text.replace(new RegExp(
    mentionStart + '(?:' + names.map(n => escapeMentionPattern(n) + buildMentionRightGuard(n)).join('|') + ')', 'gi',
  ), token => {
    nodeTokens.push(token.slice(1));
    return ' ';
  }) : text;
  const matches = resolvePromptCharacterIds(text, cards, picked);
  const remaining = new Set(masked === text ? matches : resolvePromptCharacterIds(masked, cards, picked));
  const suppressed = new Set(matches.filter(id => !remaining.has(id) && !picked.includes(id)));
  for (const id of literal) if (matches.includes(id)) suppressed.add(id);
  // Rechecking a filtered server catalog can expose another character with
  // the same alias or a shorter name inside the attached node's full title.
  if (nodeTokens.length || suppressed.size) {
    const tokens = [...nodeTokens];
    for (const c of cards) {
      if (literal.includes(c.id) && suppressed.has(c.id)) {
        tokens.push(...[c.name, ...(c.aliases ?? [])].filter(name => name && text.toLowerCase().includes(name.toLowerCase())));
      }
    }
    for (const c of cards) {
      if (remaining.has(c.id) || picked.includes(c.id) || suppressed.has(c.id)) continue;
      if ([c.name, ...(c.aliases ?? [])].some(name => {
        const term = name?.trim().replace(/^@+/, '');
        if (!term) return false;
        const pattern = new RegExp('(?<![a-z0-9_])' + escapeMentionPattern(term) + '(?![a-z0-9_])', 'i');
        return tokens.some(token => pattern.test(token));
      })) suppressed.add(c.id);
    }
  }
  const binding: TurnBinding = {
    ...(tied ? { ambiguous_pair: true } : {}),
    image_order: tied ? [] : pair.map(n => n.id), image_versions: versions,
    literal_character_ids: [...suppressed],
  };
  return {
    axis, sides, tied, pair, matches, suppressed,
    characterIds: retry?.characterIds ?? matches.filter(id => !suppressed.has(id)),
    turnBinding: retry?.turnBinding ?? (axis || suppressed.size ? binding : undefined),
  };
}

export function imageUseHint(text: string, side: Side) {
  text = text.replace(quoted, '□');
  const image = side + (side === '上' || side === '下' ? verticalImage : horizontalImage);
  if (new RegExp('(?:去掉|忽略|不要使用|不要参考|不使用|排除掉?)\\s*' + image).test(text)) return '排除';
  if (new RegExp(image + '[^。；，,]{0,8}(?:只|仅)借(?:用)?(?:色温|色调|配色|光线|构图|氛围)').test(text)) return '只借描述';
  if (new RegExp(image + '[^。；，,]{0,15}(?:只|仅)(?:供|作|做|用于)?参考').test(text)) return '只参考';
  if (new RegExp('(?<![不别要修])(?:改|修改|只改|只调整|只动|只把|把)' + image).test(text)) return '修改';
  return '提示';
}

// An incomplete negative designation never becomes a positive attachment.
// Offer local, uniquely named candidates and let the author amend the text.
export function pendingExclusion(text: string, titles: { id: string; title: string }[]) {
  const pattern = new RegExp(quoted.source +
    /|(?:不要使用|不要参考|不使用|排除掉?|忽略)\s*[@「“『"《\[]?\s*([^，,。；;、！!?？\n「“『"《\[」”』》\]]{1,48})[」”』"》\]]?\s*(?=$|[，,。；;、！!?？\n])/.source, 'g');
  for (const match of text.matchAll(pattern)) {
    const token = match[1]?.trim();
    if (/(?:参考|使用|加入|恢复|用|@|不要|别|不)\s*\[?\s*$/.test(text.slice(0, match.index))) continue;
    if (!token || /^[左右上下](?:(?:边|方|侧)的?[那这]?张?)?图$/.test(token)) continue;
    const key = token.toLowerCase();
    if (titles.some(n => n.title.toLowerCase() === key)) continue;
    const stem = key.replace(/(?:图片|图|素材|照片|卡片)$/, '').trim();
    const candidates = titles.filter(n => stem && n.title.toLowerCase().includes(stem)).slice(0, 6);
    // Bare phrases like "忽略光线" only count with supporting title evidence.
    if (key === stem && (stem.length < 2 || !candidates.length)) continue;
    const start = match.index! + match[0].lastIndexOf(token);
    return { token, start, candidates };
  }
}

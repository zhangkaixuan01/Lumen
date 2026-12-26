import type { SelectedStyleRef } from '@/types/canvas';

type CachedStyleMeta = Pick<SelectedStyleRef, 'title' | 'kind' | 'space_type' | 'default_ratio'>;

const SEEDED_OFFICIAL_FORMAT_CARDS: readonly (CachedStyleMeta & { style_id: string })[] = [
  {
    style_id: 'narrative_cinema_short_film',
    title: '叙事电影正片与剧情微电影分镜体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
  {
    style_id: 'episodic_vertical_micro_drama',
    title: '竖屏连载微短剧单集叙事体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'anime_episode_sakuga_staging',
    title: '2D/3D番剧动画正片张弛演出体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'ai_motion_comic_series_format',
    title: 'AI动态漫剧与有声漫剧连载体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'animated_storybook_ip_vignette',
    title: '有声动态绘本与儿童故事IP日常短片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'worldbuilding_concept_pitch_film',
    title: '科幻与奇幻世界观概念先导片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
  {
    style_id: 'brand_manifesto_corporate_film',
    title: '企业与品牌宣言形象宣传片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'city_cultural_tourism_promo',
    title: '城市文旅与非遗人文风物宣传片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'product_launch_usp_tvc',
    title: '产品发布与核心卖点TVC商业广告体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'vertical_feed_performance_ad',
    title: '9:16竖屏信息流种草与买量转化广告体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'dooh_anamorphic_3d_billboard',
    title: '户外裸眼3D与商业巨幕LED破屏视觉体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'cinema_game_teaser_trailer',
    title: '电影与游戏先导悬念高燃预告片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
  {
    style_id: 'music_video_lyric_visualizer',
    title: 'MV音乐录影带与动态循环专辑视觉体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'documentary_interview_broll',
    title: '纪实人物专访与品牌人物故事片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'game_character_pv_showcase',
    title: '游戏角色PV与高辨识度动态立绘展示片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'theatrical_movie_key_art_poster',
    title: '院线电影与剧集短剧主视觉概念角色海报体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '2:3',
  },
  {
    style_id: 'event_exhibition_master_kv',
    title: '发布会、漫展与艺术展主视觉Master KV体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'ecommerce_hero_pdp_banner',
    title: '电商高点击主图与详情页首屏KV海报体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '3:4',
  },
  {
    style_id: 'social_3_4_carousel_lookbook',
    title: '小红书与社媒3:4多图图文套图及Lookbook画册体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '3:4',
  },
  {
    style_id: 'book_album_cover_editorial',
    title: '小说漫画单行本封面与数字音乐专辑封面体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '2:3',
  },
  {
    style_id: 'packaging_industrial_cmf_mockup',
    title: '消费品包装视觉与工业设计CMF立体样机展示体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '4:5',
  },
  {
    style_id: 'scrolling_webtoon_picture_book',
    title: '竖屏条漫S型分格与横版绘本跨页版式体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'product_exploded_3d_keynote',
    title: '科技发布会爆炸拆解图与核心架构透视体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'immersive_stage_projection_loop',
    title: '舞台巨幕背景LED与展厅沉浸式环幕视觉体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
];

export const OFFICIAL_FORMAT_STYLE_IDS = new Set<string>(
  SEEDED_OFFICIAL_FORMAT_CARDS.map((c) => c.style_id),
);

const knownStyleMetaCache = new Map<string, CachedStyleMeta>();

// Only the built-in defaults are shared across login sessions.
export function resetKnownStyleMeta(): void {
  knownStyleMetaCache.clear();
  for (const card of SEEDED_OFFICIAL_FORMAT_CARDS) {
    knownStyleMetaCache.set(card.style_id, {
      title: card.title,
      kind: card.kind,
      space_type: card.space_type,
      default_ratio: card.default_ratio ?? null,
    });
  }
}

resetKnownStyleMeta();

function isGenericFallbackStyleTitle(title: string, sid: string): boolean {
  return !title || title === '已选自定义风格卡' || title === sid;
}

export function registerKnownStyleMeta(
  cards:
    | Iterable<
        Pick<SelectedStyleRef, 'style_id'> &
          Partial<Pick<SelectedStyleRef, 'title' | 'kind' | 'space_type' | 'default_ratio'>>
      >
    | null
    | undefined,
): void {
  if (!cards) return;
  for (const card of cards) {
    const sid = typeof card?.style_id === 'string' ? card.style_id.trim() : '';
    if (!sid) continue;
    const prev = knownStyleMetaCache.get(sid);
    const incomingTitle = typeof card.title === 'string' ? card.title.trim() : '';
    const title = !isGenericFallbackStyleTitle(incomingTitle, sid)
      ? incomingTitle
      : prev?.title || incomingTitle || (sid.startsWith('stl_') ? '已选自定义风格卡' : sid);
    const kind: SelectedStyleRef['kind'] =
      OFFICIAL_FORMAT_STYLE_IDS.has(sid) || card.kind === 'format'
        ? 'format'
        : card.kind === 'style'
          ? 'style'
          : (prev?.kind ?? 'style');
    const space_type: SelectedStyleRef['space_type'] =
      card.space_type === 'official' || card.space_type === 'personal' || card.space_type === 'team'
        ? card.space_type
        : (prev?.space_type ?? (sid.startsWith('stl_') ? 'personal' : 'official'));
    const default_ratio =
      card.default_ratio !== undefined
        ? (card.default_ratio ?? null)
        : (prev?.default_ratio ?? null);
    knownStyleMetaCache.set(sid, { title, kind, space_type, default_ratio });
  }
}

export function normalizePairedStyleIdsAndTitles(
  rawIds: unknown,
  rawTitles: unknown,
  maxItems = 3,
): { styleCardIds: string[]; styleTitles: string[] } {
  const titlesArr = Array.isArray(rawTitles) ? rawTitles : [];
  if (!Array.isArray(rawIds) || rawIds.length === 0) {
    const onlyTitles = titlesArr
      .map((t) => (typeof t === 'string' ? t.trim() : String(t ?? '').trim()))
      .filter(Boolean)
      .slice(0, maxItems);
    return { styleCardIds: [], styleTitles: onlyTitles };
  }
  const styleCardIds: string[] = [];
  const styleTitles: string[] = [];
  const seen = new Set<string>();
  for (let i = 0; i < rawIds.length && styleCardIds.length < maxItems; i += 1) {
    const sid = typeof rawIds[i] === 'string' ? rawIds[i].trim() : String(rawIds[i] ?? '').trim();
    if (!sid || seen.has(sid)) continue;
    seen.add(sid);
    const rawTitle =
      i < titlesArr.length
        ? typeof titlesArr[i] === 'string'
          ? titlesArr[i].trim()
          : String(titlesArr[i] ?? '').trim()
        : '';
    const cached = knownStyleMetaCache.get(sid);
    const resolvedTitle =
      (!isGenericFallbackStyleTitle(rawTitle, sid) ? rawTitle : cached?.title) ||
      rawTitle ||
      (sid.startsWith('stl_') ? '已选自定义风格卡' : sid);
    styleCardIds.push(sid);
    styleTitles.push(resolvedTitle);
  }
  return { styleCardIds, styleTitles };
}

export function buildFallbackStyleRefs(
  styleCardIds?: string[] | null,
  styleTitles?: string[] | null,
): SelectedStyleRef[] {
  const ids = Array.isArray(styleCardIds) ? styleCardIds : [];
  const titles = Array.isArray(styleTitles) ? styleTitles : [];
  const out: SelectedStyleRef[] = [];
  const seen = new Set<string>();
  for (let i = 0; i < ids.length && out.length < 3; i += 1) {
    const sid = typeof ids[i] === 'string' ? ids[i].trim() : String(ids[i] ?? '').trim();
    if (!sid || seen.has(sid)) continue;
    seen.add(sid);
    const rawTitle = i < titles.length && typeof titles[i] === 'string' ? titles[i].trim() : '';
    const cached = knownStyleMetaCache.get(sid);
    const title =
      (!isGenericFallbackStyleTitle(rawTitle, sid) ? rawTitle : cached?.title) ||
      rawTitle ||
      (sid.startsWith('stl_') ? '已选自定义风格卡' : sid);
    const kind: SelectedStyleRef['kind'] =
      cached?.kind ?? (OFFICIAL_FORMAT_STYLE_IDS.has(sid) ? 'format' : 'style');
    const space_type: SelectedStyleRef['space_type'] =
      cached?.space_type ?? (sid.startsWith('stl_') ? 'personal' : 'official');
    const default_ratio = cached?.default_ratio ?? null;
    if (!isGenericFallbackStyleTitle(rawTitle, sid) && !cached) {
      knownStyleMetaCache.set(sid, { title, kind, space_type, default_ratio });
    }
    out.push({
      style_id: sid,
      title,
      kind,
      space_type,
      default_ratio,
    });
  }
  return out;
}

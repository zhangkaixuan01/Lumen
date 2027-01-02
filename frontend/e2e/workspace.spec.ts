import { expect, test, type Page, type APIRequestContext } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { testUsername } from './seed';

async function login(page: Page, request: APIRequestContext) {
  const signup = await request.post('/api/v1/auth/register', {
    data: {
      username: testUsername('pager'),
      nickname: '工作区回归',
      password: 'sample-local-password',
    },
  });
  expect(signup.status()).toBe(201);
  const { access_token, user } = await signup.json();
  await page.addInitScript(
    ({ access_token, user }) => {
      localStorage.setItem('lumen_access_token', access_token);
      localStorage.setItem('lumen_auth_user', JSON.stringify(user));
    },
    { access_token, user },
  );
  return { headers: { Authorization: 'Bearer ' + access_token }, user };
}

test('an empty workspace exposes creation and filter recovery without duplicate instructions', async ({ page, request }) => {
  await login(page, request);
  await page.goto('/#workspace');
  await expect(page.getByText('还没有画布或项目')).toBeVisible();
  await expect(page.getByText(/创建一张空白画布，或新建项目/)).toHaveCount(0);
  await expect(page.getByRole('button', { name: '新建画布', exact: true }).last()).toBeEnabled();
  const search = page.getByPlaceholder('搜索项目或画布…');
  await search.fill('absent');
  await expect(page.getByText('未找到匹配内容')).toBeVisible();
  await expect(page.getByText(/换个关键词试试/)).toHaveCount(0);
  await page.getByRole('button', { name: '清空筛选', exact: true }).click();
  await expect(search).toHaveValue('');
  await expect(page.getByText('还没有画布或项目')).toBeVisible();
});

test('workspace pages, failure recovery, search, sorting and cross-page selection', async ({
  page,
  request,
}) => {
  const { user } = await login(page, request);
  execFileSync(
    '.venv/bin/python',
    [
      '-c',
      `
import asyncio, sys
from datetime import UTC, datetime, timedelta
from app.core.database import get_session_factory
from app.models.canvas import Canvas
async def seed():
    async with get_session_factory()() as db:
        now = datetime.now(UTC)
        for i in range(1200):
            t = now - timedelta(minutes=i)
            db.add(Canvas(user_id=sys.argv[1], title=("Match-" if i < 101 else "Project-")+str(i),
                          created_at=t, updated_at=t, space_type="personal"))
        await db.commit()
asyncio.run(seed())
`,
      user.id,
    ],
    { cwd: '../backend' },
  );
  const urls: URL[] = [];
  let failOnce = true;
  await page.route('**/api/v1/canvases?*', async (route) => {
    const u = new URL(route.request().url());
    urls.push(u);
    if (failOnce && u.searchParams.has('before_id')) {
      failOnce = false;
      return route.fulfill({ status: 503, json: { detail: 'busy' } });
    }
    return route.continue();
  });
  await page.goto('/#workspace');
  const named = (s: string) => page.getByText(s, { exact: true }).first();
  await expect(named('Match-0')).toBeVisible();
  await expect(named('Match-48')).toHaveCount(0);
  expect(urls.filter((u) => u.searchParams.has('before_id'))).toHaveLength(0);
  expect(urls.at(-1)?.searchParams.get('limit')).toBe('49');
  await named('加载更多').click();
  await expect(named('重试')).toBeVisible();
  await expect(named('Match-0')).toBeVisible();
  await named('重试').click();
  await expect(named('Match-48')).toBeVisible();
  expect(urls.at(-1)?.search).toBe(urls.at(-2)?.search);
  const input = page.getByPlaceholder('搜索项目或画布…');
  await input.fill('Project-1199');
  await expect(named('Project-1199')).toBeVisible();
  expect(urls.at(-1)?.searchParams.get('search')).toBe('Project-1199');
  await input.fill('');
  await expect(named('Match-0')).toBeVisible();
  await named('最近更新').click();
  await named('最早创建').click();
  await expect(named('Project-1199')).toBeVisible();
  expect(urls.at(-1)?.searchParams.get('sort')).toBe('created_asc');
  await input.fill('Match-');
  await expect(named('Match-100')).toBeVisible();
  await named('批量选择').click();
  await named('全选').click();
  await expect(named('已选 101 项')).toBeVisible();
  expect(urls.at(-1)?.searchParams.has('before_created_at')).toBe(true);
  await input.fill('Project-');
  await expect(named('Project-1199')).toBeVisible();
  await named('批量选择').click();
  await named('全选').click();
  await expect(page.getByText(/每次最多操作 200 个画布/).first()).toBeVisible();
  await expect(named('已选 0 项')).toBeVisible();
});

test('layout worker runs on demand and writes back new positions', async ({ page, request }) => {
  const { headers } = await login(page, request);
  const create = await request.post('/api/v1/canvases', { headers, data: { title: 'Layout' } });
  const { id } = await create.json();
  for (let i = 0; i < 3; i++) {
    const r = await request.post('/api/v1/canvases/' + id + '/nodes', {
      headers,
      data: {
        node_type: 'text',
        title: 'Layout' + i,
        position_x: i * 340,
        position_y: 50,
      },
    });
    expect(r.ok()).toBeTruthy();
  }
  const workers: string[] = [];
  page.on('worker', (worker) => workers.push(worker.url()));
  await page.goto('/#canvas/' + id);
  await expect(page.locator('.react-flow__node:visible')).toHaveCount(3);
  const layout = page.getByRole('button', { name: '整理排版' });
  await expect(layout).toBeVisible();
  expect(workers.some((w) => w.includes('elk-worker'))).toBe(false);
  // Pause one outgoing job, independent of the browser's worker script cache.
  // The worker still loads and computes the actual layout.
  await page.evaluate(() => {
    const post = Worker.prototype.postMessage;
    Worker.prototype.postMessage = function (message, ...args) {
      if (message?.cmd !== 'layout') return Reflect.apply(post, this, [message, ...args]);
      Worker.prototype.postMessage = post;
      Object.assign(window, { resumeLayout: () => Reflect.apply(post, this, [message, ...args]) });
    };
  });
  await layout.press('Enter');
  await page.waitForFunction(() => 'resumeLayout' in window, undefined, { timeout: 8000 });
  const card = page.locator('.react-flow__node').filter({ hasText: 'Layout0' }).first();
  await card.getByText('Layout0', { exact: true }).dblclick();
  const title = page.locator('.react-flow__node input:focus');
  await title.fill('DuringLayout');
  const committed = page.waitForResponse(
    (r) => r.request().method() === 'PATCH' && r.url().includes('/nodes/'),
  );
  await title.press('Enter');
  expect((await committed).ok()).toBeTruthy();
  await page.evaluate(() => (window as Window & { resumeLayout?: () => void }).resumeLayout!());
  await expect(page.getByText(/排版期间画布发生变化/).first()).toBeVisible();
  await expect(page.getByText('DuringLayout', { exact: true }).first()).toBeVisible();
  const saved = page.waitForResponse(
    (r) => r.request().method() === 'PATCH' && r.url().endsWith('/nodes/batch'),
    { timeout: 15000 },
  );
  await layout.press('Enter');
  expect((await saved).ok()).toBeTruthy();
  expect(workers.some((w) => w.includes('elk-worker'))).toBe(true);
});

test('a transient read error after reconnect retries the snapshot without another edit', async ({
  page,
  request,
}) => {
  const { headers } = await login(page, request);
  const create = await request.post('/api/v1/canvases', { headers, data: { title: 'Reconnect' } });
  const { id } = await create.json();
  const base = '/api/v1/canvases/' + id;
  const make = await request.post(base + '/nodes', {
    headers,
    data: { node_type: 'text', title: 'ReconnectCard', position_x: 80, position_y: 100 },
  });
  expect(make.ok()).toBeTruthy();
  await page.goto('/#canvas/' + id);
  await expect(page.getByText('ReconnectCard', { exact: true }).first()).toBeVisible();
  let probes = 0;
  await page.route('**/canvases/' + id + '/bootstrap*', async (route) => {
    probes++;
    if (probes === 1) return route.fulfill({ status: 503, json: { detail: 'temporary' } });
    return route.continue();
  });
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect.poll(() => probes, { timeout: 8000 }).toBeGreaterThanOrEqual(2);
  await expect(page.getByText('ReconnectCard', { exact: true }).first()).toBeVisible();
});

test('root filters do not hide project contents and failed folder reads stay in place', async ({
  page,
  request,
}) => {
  const { headers } = await login(page, request);
  const project = await request.post('/api/v1/folders', {
    headers,
    data: { name: 'FolderTest', space_type: 'personal' },
  });
  expect(project.ok()).toBeTruthy();
  const { id } = await project.json();
  const create = await request.post('/api/v1/canvases', {
    headers,
    data: { title: 'InsideProject', folder_id: id },
  });
  expect(create.ok()).toBeTruthy();
  await page.goto('/#workspace');
  const named = (s: string) => page.getByText(s, { exact: true }).first();
  await page.locator('main').getByText('全部内容', { exact: true }).click();
  await named('仅看项目').click();
  await page.getByPlaceholder('搜索项目或画布…').fill('FolderTest');
  let folderReads = 0;
  await page.route('**/api/v1/folders/' + id, (route) => {
    folderReads++;
    if (folderReads === 1) return route.fulfill({ status: 503, json: { detail: 'busy' } });
    return route.continue();
  });
  await page.locator('main').getByText('FolderTest', { exact: true }).first().click();
  await expect(named('重试')).toBeVisible();
  const newCanvas = page.getByRole('button', { name: '新建画布', exact: true });
  await expect(newCanvas).toBeDisabled();
  await named('重试').click();
  await expect(named('InsideProject')).toBeVisible();
  await expect(newCanvas).toBeEnabled();
  expect(folderReads).toBe(2);
  await expect(page.getByPlaceholder('搜索项目或画布…')).toHaveValue('');
});

test('media node controls and settings sections survive switching', async ({ page, request }) => {
  const { headers } = await login(page, request);
  const response = await request.post('/api/v1/canvases', { headers, data: { title: 'Media' } });
  expect(response.ok()).toBeTruthy();
  const { id } = await response.json();
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.setViewportSize({ width: 1680, height: 1040 });
  const kinds = ['image', 'video', 'audio'];
  for (const [i, kind] of kinds.entries()) {
    const node = await request.post('/api/v1/canvases/' + id + '/nodes', {
      headers, data: {
        node_type: kind, title: 'Media-' + kind, position_x: i * 380, position_y: 80,
      },
    });
    expect(node.ok()).toBeTruthy();
  }
  await page.goto('/#canvas/' + id);
  await expect(page.locator('.react-flow__node:visible')).toHaveCount(kinds.length);
  await page.getByRole('button', { name: '工作区回归', exact: true }).click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const settings = page.getByRole('dialog', { name: '设置' });
  await expect(settings.getByText('用户名')).toBeVisible();
  for (const [tab, label] of [
    ['偏好', '外观主题'], ['记忆', '当前画布记忆'],
    ['模型服务', '百炼 API Key'], ['连接器', '添加连接器'],
  ]) {
    await settings.getByRole('tab', { name: tab, exact: true }).click();
    await expect(settings.getByText(label).first()).toBeVisible();
    if (tab === '记忆') {
      await settings.getByText('个人长期记忆', { exact: true }).click();
      await expect(settings.getByText('暂无个人长期记忆')).toBeVisible();
      await expect(settings.getByText(/添加常用的画风偏好/)).toHaveCount(0);
    }
    if (tab === '连接器') {
      await expect(settings.getByText('暂未添加外部连接器')).toBeVisible();
      await expect(settings.getByText(/点击上方预置胶囊/)).toHaveCount(0);
    }
  }
  await settings.getByRole('button', { name: '关闭设置' }).click();
  await expect(settings).not.toBeVisible();
  for (const kind of kinds) {
    const card = page.locator('.react-flow__node').filter({ hasText: 'Media-' + kind });
    await card.getByText('Media-' + kind, { exact: true }).click();
    await expect(card).toHaveClass(/selected/);
    await expect(page.locator('.lumen-node-hover-ui textarea:visible').first()).toBeVisible();
    if (kind !== 'image') {
      const panel = page.locator(kind === 'audio'
        ? '[data-lumen-popover="audio-settings"]:visible'
        : '[data-lumen-popover="settings"]:visible').first();
      await panel.locator('button').first().click();
      await expect(panel).toContainText(kind === 'audio' ? '输出格式' : '生成时长');
      if (kind === 'audio') {
        const writes: string[] = [];
        page.on('request', (req) => {
          if (req.url().endsWith('/execute-direct')) writes.push('execute');
          if (req.method() === 'PATCH' && req.url().includes('/nodes/') && req.postDataJSON()?.config?.params) {
            writes.push(req.postDataJSON().config.params.format);
          }
        });
        const saved = page.waitForResponse((r) =>
          r.request().method() === 'PATCH' && r.url().includes('/nodes/') &&
          r.request().postDataJSON()?.config?.params?.format === 'mp3',
        );
        await panel.getByRole('tab', { name: 'MP3' }).click();
        expect((await saved).ok()).toBeTruthy();
        await expect(panel.getByRole('tab', { name: 'MP3' })).toHaveAttribute('aria-selected', 'true');
        expect(writes).toEqual(['mp3']);
      }
      await panel.locator('button').first().click();
    }
  }
  expect(errors).toEqual([]);
});

test('an upload finishing after a remote edit preserves the new title and parameters', async ({
  page,
  request,
}) => {
  const { headers } = await login(page, request);
  const create = await request.post('/api/v1/canvases', { headers, data: { title: 'Upload' } });
  const { id } = await create.json();
  const nodes = '/api/v1/canvases/' + id + '/nodes';
  const created = await request.post(nodes, {
    headers, data: { node_type: 'image', title: 'Image', position_x: 80, position_y: 100 },
  });
  expect(created.ok()).toBeTruthy();
  const { id: nodeId } = await created.json();
  const path = nodes + '/' + nodeId;
  await page.goto('/#canvas/' + id);
  const card = page.locator('.react-flow__node[data-id="' + nodeId + '"]');
  await expect(card).toBeVisible();
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  await page.route('**/api/v1/assets/upload', async (route) => {
    const response = await route.fetch();
    await gate;
    await route.fulfill({ response });
  });
  const start = page.waitForRequest('**/api/v1/assets/upload');
  const save = page.waitForResponse((r) =>
    r.url().endsWith(path) && r.request().method() === 'PATCH' && !!r.request().postDataJSON().output,
  );
  try {
    const png = await card.screenshot();
    await card.locator('input[type="file"]').setInputFiles({
      name: 'upload.png', mimeType: 'image/png', buffer: png,
    });
    await start;
    const remote = await request.patch(path, {
      headers,
      data: { title: '协作修改', config: { params: { resolution: '2K' } } },
    });
    expect(remote.ok()).toBeTruthy();
    await expect(card).toContainText('协作修改');
  } finally {
    release();
  }
  const response = await save;
  expect(response.ok()).toBeTruthy();
  expect(response.request().postDataJSON()).not.toHaveProperty('title');
  expect(await response.json()).toMatchObject({
    title: '协作修改',
    config: { params: { resolution: '2K', is_uploaded: true } },
    output: { active_version: 1 },
  });
});

async function openUploadedImage(page: Page, request: APIRequestContext) {
  const { headers } = await login(page, request);
  const create = await request.post('/api/v1/canvases', { headers, data: { title: 'Studio cancel' } });
  const { id } = await create.json();
  const nodes = '/api/v1/canvases/' + id + '/nodes';
  const created = await request.post(nodes, {
    headers, data: { node_type: 'image', title: 'Image', position_x: 80, position_y: 100 },
  });
  const nodeId = (await created.json()).id;
  await page.setViewportSize({ width: 1550, height: 970 });
  await page.goto('/#canvas/' + id);
  const card = page.locator('.react-flow__node[data-id="' + nodeId + '"]');
  const png = await card.screenshot();
  const saved = page.waitForResponse((r) => r.request().method() === 'PATCH' &&
    r.url().endsWith(nodes + '/' + nodeId) && !!r.request().postDataJSON().output);
  await card.locator('input[type="file"]').setInputFiles({
    name: 'studio.png', mimeType: 'image/png', buffer: png,
  });
  expect((await saved).ok()).toBeTruthy();
  await card.click();
  return { nodes, headers, nodeId };
}

test('closing the image studio during a crop upload cancels the old result', async ({ page, request }) => {
  const { nodes } = await openUploadedImage(page, request);
  const crop = page.getByRole('button', { name: '裁剪', exact: true });
  const apply = page.getByRole('button', { name: /导出裁剪副本/ });
  await crop.click();
  const url = '**/api/v1/assets/upload';
  let finish!: () => void;
  const gate = new Promise<void>((done) => { finish = done; });
  await page.route(url, async (route) => {
    const response = await route.fetch();
    await gate;
    await route.fulfill({ response });
  }, { times: 1 });
  const started = page.waitForRequest(url);
  const posts: string[] = [];
  page.on('request', (r) => {
    if (r.method() === 'POST' && r.url().endsWith(nodes)) posts.push(r.url());
  });
  try {
    await apply.click();
    await started;
    await page.getByRole('button', { name: '关闭图像工坊' }).click();
    await expect(apply).not.toBeVisible();
  } finally {
    finish();
  }
  await crop.click();
  await expect(apply).toBeEnabled();
  const next = page.waitForResponse((r) => r.request().method() === 'POST' && r.url().endsWith(nodes));
  await apply.click();
  expect((await next).ok()).toBeTruthy();
  await expect(apply).not.toBeVisible();
  await expect(page.locator('.react-flow__node')).toHaveCount(2);
  expect(posts).toHaveLength(1);
  // Cropping an uploaded file should persist a provenance edge, not a generation input.
  await page.reload();
  await expect(page.locator('.react-flow__node')).toHaveCount(2);
  await expect(page.locator('.react-flow__edge')).toHaveCount(1);
});

for (const mode of ['grid', 'lighting'] as const) {
  test(`image studio ${mode} export persists one provenance edge per new image`, async ({ page, request }) => {
    const { nodes, headers, nodeId } = await openUploadedImage(page, request);
    const count = mode === 'grid' ? 4 : 1;
    await page.getByRole('button', { name: '宫格切分', exact: true }).click();
    if (mode === 'grid') {
      await page.getByRole('button', { name: /2×2/ }).click();
      await page.getByRole('button', { name: '切分为 4 个图片节点' }).click();
    } else {
      await page.getByRole('tab', { name: '打光', exact: true }).click();
      await page.getByRole('button', { name: '导出打光副本' }).click();
    }
    await expect(page.getByRole('button', { name: '关闭图像工坊' })).not.toBeVisible();
    const response = await request.get(nodes.slice(0, -'/nodes'.length), { headers });
    expect(response.ok()).toBeTruthy();
    const detail = await response.json();
    expect(detail.nodes).toHaveLength(1 + count);
    expect(detail.edges).toHaveLength(count);
    const targets = detail.edges.map((edge: { target_node_id: string }) => edge.target_node_id);
    expect(new Set(targets)).toEqual(new Set(detail.nodes.map((n: { id: string }) => n.id).filter((id: string) => id !== nodeId)));
    for (const edge of detail.edges) {
      expect(edge).toMatchObject({ source_node_id: nodeId, edge_meta: { relation: 'derived' } });
    }
  });
}

test('image studio never submits generation after a rejected node save', async ({ page, request }) => {
  const submitted: string[] = [];
  await page.route('**/api/v1/settings/providers', (route) =>
    route.fulfill({ json: { ark_enabled: true, fields: {} } }));
  await page.route('**/api/v1/nodes/*/execute-direct', (route) => {
    submitted.push(route.request().url());
    return route.fulfill({ status: 500, json: { detail: 'unexpected generation' } });
  });
  const { nodes } = await openUploadedImage(page, request);
  let rejected = false;
  await page.route('**' + nodes + '/*', async (route) => {
    const req = route.request();
    if (req.method() === 'PATCH' && req.postDataJSON()?.config?.params?.studio_mode === 'multi_angle') {
      rejected = true;
      return route.fulfill({ status: 409, json: { detail: '工作室保存冲突' } });
    }
    await route.continue();
  });
  await page.getByRole('button', { name: '多角度', exact: true }).click();
  await page.getByRole('button', { name: '生成新机位图像' }).click();
  await expect(page.getByText('工作室保存冲突').first()).toBeVisible();
  expect(rejected).toBe(true);
  expect(submitted).toEqual([]);
});

test('fullscreen text retains a rejected draft and waits for the latest committed text before closing', async ({ page, request }) => {
  const { headers } = await login(page, request);
  const canvas = await request.post('/api/v1/canvases', { headers, data: { title: 'Text confirmation' } });
  const { id } = await canvas.json();
  const nodes = '/api/v1/canvases/' + id + '/nodes';
  const created = await request.post(nodes, {
    headers, data: { node_type: 'text', title: 'Text', position_x: 80, position_y: 100, output: { text: 'baseline' } },
  });
  const nodeId = (await created.json()).id;
  await page.goto('/#canvas/' + id);
  const card = page.locator('.react-flow__node[data-id="' + nodeId + '"]');
  await card.getByText('baseline', { exact: true }).first().dblclick();
  const close = page.getByRole('button', { name: /返回画布/ });
  await expect(close).toBeVisible();
  const editor = page.locator('[contenteditable="true"]:visible').last();
  const path = nodes + '/' + nodeId;
  const attempts: string[] = [];
  let resume!: () => void;
  const delay = new Promise<void>((resolve) => { resume = resolve; });
  await page.route('**' + path, async route => {
    if (route.request().method() !== 'PATCH' || !route.request().postDataJSON().output) return route.continue();
    const body = route.request().postDataJSON();
    attempts.push(body.output.text);
    if (attempts.length === 1) return route.fulfill({ status: 409, json: { detail: '文稿保存冲突' } });
    if (attempts.length === 2) await delay;
    return route.continue();
  });
  await editor.fill('first draft');
  await close.click();
  await expect(page.getByRole('button', { name: '重试保存' })).toBeVisible();
  await expect(editor).toContainText('first draft');
  await page.getByRole('button', { name: '重试保存' }).click();
  try {
    await expect.poll(() => attempts.length).toBe(2);
    await editor.fill('latest draft');
    await close.click();
    await expect(close).toBeVisible();
  } finally {
    resume();
  }
  await expect(close).not.toBeVisible();
  expect(attempts).toEqual(['first draft', 'first draft', 'latest draft']);
  await page.reload();
  await expect(card).toContainText('latest draft');
});

async function createReceiptGroup(page: Page, request: APIRequestContext) {
  const { headers } = await login(page, request);
  const canvas = await request.post('/api/v1/canvases', { headers, data: { title: 'Receipt group' } });
  const { id } = await canvas.json();
  const base = '/api/v1/canvases/' + id;
  const add = async (title: string, x: number, extra = {}) => {
    const response = await request.post(base + '/nodes', {
      headers, data: { node_type: 'text', title, position_x: x, position_y: 200,
        config: { prompt: 'test ' + title }, output: { text: 'previous output' }, ...extra },
    });
    expect(response.ok()).toBeTruthy();
    return (await response.json()).id as string;
  };
  const parent = await add('upstream', 150);
  const child = await add('child', 620);
  await add('Run test group', 80, {
    position_y: 140, width: 980, height: 530, config: { is_group: true, member_node_ids: [parent, child] }, output: {},
  });
  const edge = await request.post(base + '/edges', { headers, data: { source_node_id: parent, target_node_id: child } });
  expect(edge.ok()).toBeTruthy();
  return { id, parent, child };
}

test('group waits for its exact upstream receipt even with a previous output and lost acknowledgement', async ({ page, request }) => {
  const { id, parent, child } = await createReceiptGroup(page, request);
  const submitted: string[] = [];
  const keys = new Map<string, string>();
  let reads = 0;
  let dependency = '';
  await page.route('**/api/v1/nodes/*/execute-direct', async (route) => {
    const node = route.request().url().split('/').at(-2)!;
    const payload = route.request().postDataJSON();
    submitted.push(node);
    keys.set(node, payload.request_id);
    if (node === parent) return route.abort('failed');
    dependency = payload.parent_requests?.[parent];
    return route.fulfill({ json: { node_id: child, job_id: 'second', status: 'queued' } });
  });
  await page.route('**/direct-jobs?*', async (route) => {
    const key = new URL(route.request().url()).searchParams.get('requests')!;
    const source = key === keys.get(parent);
    if (source) reads++;
    return route.fulfill({ json: { [key]: { node_id: source ? parent : child,
      job_id: source ? 'first' : 'second', status: source && reads === 1 ? 'running' : 'done' } } });
  });
  await page.goto('/#canvas/' + id);
  await page.getByText('Run test group', { exact: true }).first().hover();
  await page.getByRole('button', { name: '整组执行', exact: true }).click();
  await page.getByRole('button', { name: '确认执行' }).click();
  await expect.poll(() => reads).toBeGreaterThan(0);
  expect(submitted).toEqual([parent]);
  await expect.poll(() => submitted).toEqual([parent, child]);
  expect(reads).toBeGreaterThan(1);
  expect(dependency).toBe(keys.get(parent));
});

test('stopping a group during submission does not leave a rejected parent permanently busy', async ({ page, request }) => {
  const { id, parent } = await createReceiptGroup(page, request);
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  const sent: string[] = [];
  await page.route('**/api/v1/nodes/*/execute-direct', async route => {
    sent.push(route.request().url().split('/').at(-2)!);
    await hold;
    await route.fulfill({ status: 400, json: { detail: '本次生成未受理' } });
  });
  await page.goto('/#canvas/' + id);
  const group = page.getByText('Run test group', { exact: true }).first();
  const start = async () => {
    await group.hover();
    await page.getByRole('button', { name: '整组执行', exact: true }).click();
    await page.getByRole('button', { name: '确认执行' }).click();
  };
  await start();
  try {
    await expect.poll(() => sent).toEqual([parent]);
    await group.hover();
    await page.getByRole('button', { name: '停止整组执行', exact: true }).click();
  } finally {
    release();
  }
  await expect(page.getByText('本次生成未受理', { exact: false }).first()).toBeVisible();
  await start();
  await expect.poll(() => sent).toEqual([parent, parent]);
});

test('home style warmup and repeated keyboard selection share the current list', async ({ page, request }) => {
  await login(page, request);
  let reads = 0;
  await page.route('**/api/v1/library/styles?scope=all', async (route) => {
    reads++;
    await route.fulfill({ json: {
      total: 1,
      items: [{
        style_id: 'test-card', title: '低饱和胶片', kind: 'style', space_type: 'personal',
        tags: [], aliases: [], preview_image_urls: [],
      }],
    } });
  });
  await page.goto('/');
  const input = page.locator('textarea:visible').first();
  await expect.poll(() => reads).toBe(1);
  for (let i = 0; i < 2; i++) {
    await input.fill('#');
    await expect(page.getByRole('option').filter({ hasText: '低饱和胶片' })).toBeVisible();
    await input.press(i === 0 ? 'Escape' : 'Enter');
    await expect(page.getByRole('listbox')).toHaveCount(0);
    if (i === 0) await input.fill('');
  }
  const remove = page.getByRole('button', { name: '移除风格参考 低饱和胶片' });
  await expect(remove).toBeVisible();
  await remove.press('Enter');
  await expect(remove).toHaveCount(0);
  await expect(input).toBeFocused();
  expect(reads).toBe(1);
});

test('home drops selected style cards when hydration changes accounts', async ({ page, request }) => {
  const { user } = await login(page, request);
  let resume!: () => void;
  const ready = new Promise<void>((resolve) => { resume = resolve; });
  await page.route('**/api/v1/auth/me', async (route) => {
    await ready;
    await route.fulfill({ json: { ...user, id: 'other-account' } });
  });
  let reads = 0;
  await page.route('**/api/v1/library/styles?scope=all', async (route) => {
    const title = ++reads === 1 ? '原账号风格' : '新账号风格';
    await route.fulfill({ json: {
      total: 1,
      items: [{
        style_id: 'stl_' + reads, title, kind: 'style', space_type: 'personal',
        tags: [], aliases: [], preview_image_urls: [],
      }],
    } });
  });
  await page.goto('/');
  const input = page.locator('textarea:visible').first();
  await input.fill('#');
  await page.getByRole('option').filter({ hasText: '原账号风格' }).click();
  const pill = page.getByRole('button', { name: '移除风格参考 原账号风格' });
  await expect(pill).toBeVisible();
  await input.fill('保留本次输入');
  resume();
  await page.waitForFunction(() => JSON.parse(localStorage.getItem('lumen_auth_user')!).id === 'other-account');
  await expect(pill).toHaveCount(0);
  await expect(input).toHaveValue('保留本次输入');
  await input.fill('#');
  await expect(page.getByRole('option').filter({ hasText: '新账号风格' })).toBeVisible();
  expect(reads).toBe(2);
});

test('swapping video keyframes commits both links and URLs once and supports undo', async ({ page, request }) => {
  const { headers } = await login(page, request);
  const { id } = await (await request.post('/api/v1/canvases', { headers, data: { title: '帧交换' } })).json();
  const base = '/api/v1/canvases/' + id;
  const urls = ['/static/first.png', '/static/last.png'];
  const video = await request.post(base + '/nodes', { headers, data: {
    node_type: 'video', title: '帧交换视频', position_x: 460, position_y: 230,
    config: { model: 'volcengine:doubao-seedance-2-5-260628', params: {
      video_mode: 'first_last', first_frame_url: urls[0], last_frame_url: urls[1],
    } },
  } });
  expect(video.ok()).toBeTruthy();
  const { id: target } = await video.json();
  const sources: string[] = [];
  for (const [i, url] of urls.entries()) {
    const node = await request.post(base + '/nodes', { headers, data: {
      node_type: 'image', title: '帧' + i, position_x: 0, position_y: i * 350, output: { url },
    } });
    expect(node.ok()).toBeTruthy();
    const { id: source } = await node.json();
    sources.push(source);
    const link = await request.post(base + '/edges', { headers, data: {
      source_node_id: source, target_node_id: target, edge_meta: { slot: i ? 'last_frame' : 'first_frame' },
    } });
    expect(link.ok()).toBeTruthy();
  }
  async function saved() {
    const detail = await (await request.get(base, { headers })).json();
    const params = detail.nodes.find((n: { id: string }) => n.id === target).config.params;
    return [params.first_frame_url, params.last_frame_url, ...sources.map(source =>
      detail.edges.find((e: { source_node_id: string }) => e.source_node_id === source).edge_meta.slot)];
  }
  await page.setViewportSize({ width: 1680, height: 1040 });
  // Load the chat drawer after the user has already interacted with the canvas.
  let openDrawer!: () => void;
  const drawerReady = new Promise<void>(resolve => { openDrawer = resolve; });
  await page.route('**/MainChatDrawer-*.js*', async route => {
    await drawerReady;
    await route.continue();
  }, { times: 1 });
  await page.goto('/#canvas/' + id, { waitUntil: 'domcontentloaded' });
  await page.getByText('帧交换视频', { exact: true }).first().click();
  const swap = page.getByTitle('互换首帧与尾帧');
  await expect(swap).toBeEnabled();
  const writes: string[] = [];
  page.on('request', req => {
    if (req.method() !== 'PATCH') return;
    if (req.url().includes(base + '/edges/')) {
      const sibling = req.postDataJSON()?.slot_changes?.[0];
      writes.push(sibling?.expected?.target_node_id === target &&
        sources.includes(sibling?.expected?.source_node_id) ? 'edge' : 'unguarded');
    }
    if (req.url().endsWith('/nodes/' + target) && req.postDataJSON()?.config?.params) writes.push('params');
  });
  try {
    await swap.click();
    await expect.poll(saved).toEqual([urls[1], urls[0], 'last_frame', 'first_frame']);
    await expect(swap).toBeFocused();
  } finally {
    openDrawer();
  }
  const composer = page.locator('[data-reception-input]');
  await expect(composer).toBeVisible();
  // Let the drawer's autofocus frame run before testing the canvas shortcut.
  await page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
  expect(writes).toEqual(['edge']);
  await expect(swap).toBeFocused();
  await page.keyboard.press('Control+z');
  await expect.poll(saved).toEqual([...urls, 'first_frame', 'last_frame']);
  expect(writes).toEqual(['edge', 'edge']);
  await page.keyboard.press('Control+Shift+z');
  await expect.poll(saved).toEqual([urls[1], urls[0], 'last_frame', 'first_frame']);
  await page.keyboard.press('Control+z');
  await expect.poll(saved).toEqual([...urls, 'first_frame', 'last_frame']);
  expect(writes).toEqual(['edge', 'edge', 'edge', 'edge']);
  await page.keyboard.press('/');
  await expect(composer).toBeFocused();
  await page.reload();
  await page.getByText('帧交换视频', { exact: true }).first().click();
  await expect(swap).toBeEnabled();
  await expect.poll(saved).toEqual([...urls, 'first_frame', 'last_frame']);
});

test('profile saves block overlapping edits and leave the next change saveable', async ({ page, request }) => {
  const { headers } = await login(page, request);
  const created = await request.post('/api/v1/canvases', { headers, data: { title: 'Profile' } });
  await page.goto('/#canvas/' + (await created.json()).id);
  // The workspace also has an account menu while the deep link is still loading.
  await expect(page.getByRole('main').getByRole('button', { name: 'Profile', exact: true })).toBeVisible();
  const more = page.getByRole('button', { name: '更多画布操作' });
  if (await more.isVisible()) await more.click();
  await page.getByRole('button', { name: '工作区回归', exact: true }).click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const dialog = page.getByRole('dialog', { name: '设置' });
  const name = dialog.getByPlaceholder('你的显示昵称');
  const save = dialog.getByRole('button', { name: '保存', exact: true });
  const hold = Promise.withResolvers<void>();
  await page.route('**/auth/profile', async (route) => {
    await hold.promise;
    await route.continue();
  });
  await name.fill('  改名一  ');
  await Promise.all([page.waitForRequest('**/auth/profile'), save.click()]);
  try {
    await expect(dialog.locator('[inert]').getByPlaceholder('你的显示昵称')).toBeVisible();
    await expect(dialog.getByRole('button', { name: '关闭设置' })).toBeDisabled();
  } finally {
    hold.resolve();
  }
  await expect(name).toHaveValue('改名一');
  await expect(dialog.getByRole('status').filter({ hasText: '已保存' })).toBeVisible();
  await expect(dialog.getByText('已保存', { exact: true })).toHaveCount(1);
  await expect(save).toBeDisabled();
  await page.route('**/auth/profile', (route) => route.fulfill({
    status: 422, json: { detail: '请调整昵称' },
  }), { times: 1 });
  await name.fill('未保存的修改');
  const rejected = page.waitForResponse('**/auth/profile');
  await save.click();
  expect((await rejected).status()).toBe(422);
  await expect(save).toBeEnabled();
  await expect(name).toHaveValue('未保存的修改');
  await name.fill('改名二');
  await expect(save).toBeEnabled();
  const saved = page.waitForResponse('**/auth/profile');
  await save.click();
  expect((await (await saved).json()).nickname).toBe('改名二');
});

test('a delayed sharing response stays on its original canvas', async ({ page, request }) => {
  const { headers } = await login(page, request);
  const create = async (title: string) => {
    const response = await request.post('/api/v1/canvases', { headers, data: { title } });
    expect(response.ok()).toBeTruthy();
    return (await response.json()).id;
  };
  const first = await create('开始分享');
  const next = await create('仍为私密');
  await page.setViewportSize({ width: 1680, height: 1040 });
  await page.goto('/#canvas/' + first);
  const canvasTitle = (name: string) => page.getByRole('main').getByRole('button', { name, exact: true });
  await expect(canvasTitle('开始分享')).toBeVisible();
  const share = page.getByRole('main').getByTitle('分享与协作');
  const toggle = page.getByLabel('开启公开只读分享');
  await share.click();
  const hold = Promise.withResolvers<void>();
  const pattern = '**/' + first + '/share';
  await page.route(pattern, async (route) => {
    const response = await route.fetch();
    await hold.promise;
    await route.fulfill({ response });
  });
  await Promise.all([page.waitForRequest(pattern), toggle.click()]);
  const saved = page.waitForResponse(pattern);
  try {
    await page.keyboard.press('Escape');
    await page.goto('/#canvas/' + next);
    await expect(canvasTitle('仍为私密')).toBeVisible();
  } finally {
    hold.resolve();
  }
  expect((await saved).ok()).toBeTruthy();
  await share.click();
  await expect(toggle).toBeVisible();
  await expect(page.getByRole('button', { name: '复制分享链接' })).toBeDisabled();
  await expect(page.getByText('公开只读已开启')).toHaveCount(0);
  expect((await request.get('/api/v1/canvases/' + first + '/shared')).status()).toBe(200);
  expect((await request.get('/api/v1/canvases/' + next + '/shared')).status()).toBe(404);
});

test('mixed uploads stay separated after fit and reload', async ({ page, request }, testInfo) => {
  const { headers } = await login(page, request);
  const create = await request.post('/api/v1/canvases', { headers, data: { title: '混合上传' } });
  expect(create.ok()).toBeTruthy();
  const { id } = await create.json();
  const names = ['spectrum.png', 'shore-3s.wav', 'chart-4s5.mp4'];
  const files = names.map((name) => testInfo.outputPath(name));
  const ffmpeg = execFileSync('.venv/bin/python',
    ['-c', 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())'],
    { cwd: '../backend', encoding: 'utf8' }).trim();
  const fixture = (input: string, output: string, ...args: string[]) =>
    execFileSync(ffmpeg, ['-v', 'error', '-f', 'lavfi', '-i', input, ...args, output]);
  fixture('smptebars=size=640x360', files[0], '-frames:v', '1');
  fixture('anoisesrc=color=pink:d=3:r=24000:amplitude=0.12:seed=722', files[1],
    '-af', 'afade=t=in:st=0:d=1.2,afade=t=out:st=1.5:d=1.5', '-c:a', 'pcm_s16le');
  fixture('testsrc2=duration=4.5:size=640x360:rate=24', files[2],
    '-an', '-c:v', 'libx264', '-preset', 'fast', '-pix_fmt', 'yuv420p', '-movflags', '+faststart');
  await page.goto('/#canvas/' + id);
  const cards = page.locator('.react-flow__node');
  const checkLayout = async () => {
    await expect(cards).toHaveCount(3);
    await page.getByRole('button', { name: '适应画布', exact: true }).click();
    await expect.poll(async () => cards.evaluateAll((nodes) => {
      const boxes = nodes.map(node => node.getBoundingClientRect());
      return boxes.length === 3 && boxes.every((a, i) => a.width > 0 && a.height > 0 &&
        boxes.slice(i + 1).every(b => a.right < b.left || b.right < a.left ||
          a.bottom < b.top || b.bottom < a.top));
    })).toBe(true);
  };
  const saved = new Set<string>();
  page.on('response', (res) => {
    if (res.request().method() === 'POST' && res.url().endsWith('/canvases/' + id + '/nodes') && res.ok()) {
      saved.add(res.request().postDataJSON().title);
    }
  });
  await page.locator('[data-creation-rail] input[type=file]').setInputFiles(files);
  await expect.poll(() => saved.size).toBe(3);
  await checkLayout();
  await page.reload();
  await checkLayout();
});

test('media review keeps cutout names accessible and local copies usable without provider keys', async ({ page, request }) => {
  await openUploadedImage(page, request);
  for (const label of ['透明抠图', '图层拆解']) {
    const btn = page.getByRole('button', { name: label, exact: true });
    await expect(btn).toBeVisible();
    await expect(btn).toHaveAccessibleDescription(/方舟/);
  }
  await page.getByRole('button', { name: '裁剪', exact: true }).click();
  await expect(page.getByText(/本地处理并上传.*无模型费/)).toBeVisible();
  await expect(page.getByText(/预估 ¥.*以服务商账单为准/)).toHaveCount(0);
  await expect(page.getByRole('button', { name: /导出裁剪副本/ })).toBeEnabled();
  await page.getByRole('tab', { name: '扩图', exact: true }).click();
  await expect(page.getByText(/预估 ¥.*以服务商账单为准/)).toBeVisible();
  await expect(page.getByRole('button', { name: /生成扩图/ })).toBeDisabled();
});

test('media review previews a real WAV at precise times without adding assets to the canvas', async ({ page, request }, info) => {
  const { headers } = await login(page, request);
  const response = await request.post('/api/v1/canvases', { headers, data: { title: '选段试听' } });
  const { id } = await response.json();
  const file = info.outputPath('ambient.wav');
  const ffmpeg = execFileSync('.venv/bin/python',
    ['-c', 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())'],
    { cwd: '../backend', encoding: 'utf8' }).trim();
  execFileSync(ffmpeg, ['-v', 'error', '-f', 'lavfi', '-i', 'anoisesrc=d=3:r=24000:seed=11', '-c:a', 'pcm_s16le', file]);
  await page.goto('/#canvas/' + id);
  const saved = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/canvases/' + id + '/nodes'));
  await page.locator('[data-creation-rail] input[type=file]').setInputFiles(file);
  expect((await saved).ok()).toBeTruthy();
  const audio = page.locator('.react-flow__node');
  await expect(audio).toContainText('00:03.00');
  await audio.click({ position: { x: 15, y: 15 } });
  await page.getByRole('button', { name: '音频剪辑与淡入淡出' }).click({ timeout: 5000 });
  const start = page.getByLabel('入点秒', { exact: true });
  await start.fill('0.44');
  await start.press('Enter');
  await start.press('ArrowRight');
  await page.getByLabel('出点秒', { exact: true }).fill('2.15');
  await page.getByLabel('出点秒', { exact: true }).press('Enter');
  const audition = page.waitForResponse(r => r.url().endsWith('/audio-clip'), { timeout: 8000 });
  await page.getByRole('button', { name: '试听成品' }).click();
  const preview = await audition;
  expect(preview.ok()).toBeTruthy();
  expect(preview.request().postDataJSON()).toMatchObject({ preview_only: true, save_to_canvas: false,
    start_sec: 0.45, end_sec: 2.15 });
  const processed = page.locator('fieldset audio[controls]');
  await expect(processed).toBeVisible();
  await expect(audio).toHaveCount(1);
  const dialog = page.getByRole('dialog', { name: '音频剪辑与字幕提取工坊' });
  const original = dialog.locator('audio[controls]').first();
  await processed.evaluate(async (el: HTMLAudioElement) => { el.loop = true; await el.play(); });
  await original.evaluate(async (el: HTMLAudioElement) => { el.loop = true; await el.play(); });
  await expect(processed).toHaveJSProperty('paused', true);
  await processed.evaluate(async (el: HTMLAudioElement) => { await el.play(); });
  await expect(original).toHaveJSProperty('paused', true);
  expect(preview.headers()['cache-control']).toContain('no-store');
  expect(preview.headers()['content-type']).toMatch(/^audio\//);
  const old = await processed.elementHandle();
  await start.fill('0.45');
  await start.press('Shift+ArrowUp');
  await expect(start).toHaveValue('1.45');
  await start.press('ArrowDown');
  await expect(start).toHaveValue('1.44');
  await start.press('ArrowUp');
  await start.press('Shift+ArrowDown');
  await expect(start).toHaveValue('0.45');
  await start.press('Shift+ArrowRight');
  await expect(start).toHaveValue('1.45');
  await expect(dialog.getByText(/旧试听已失效/)).toBeVisible();
  await expect(processed).toHaveCount(0);
  expect(await old!.evaluate((el: HTMLAudioElement) => el.paused)).toBe(true);
  await start.press('Shift+ArrowLeft');
  await dialog.getByLabel('精修副本用途').selectOption('sfx');
  const exportResult = page.waitForResponse(r => r.url().endsWith('/audio-clip'));
  await dialog.getByRole('button', { name: /导出精修副本/ }).click();
  const exported = await exportResult;
  expect(exported.ok()).toBeTruthy();
  expect(exported.request().postDataJSON()).toMatchObject({ output_purpose: 'sfx', save_to_canvas: true });
  const resultId = (await exported.json()).node_id;
  await expect(page.locator(`.react-flow__node[data-id="${resultId}"]`)).toContainText('音效');
  await page.reload();
  await expect(page.locator(`.react-flow__node[data-id="${resultId}"]`)).toContainText('音效');
  await expect(audio.filter({ hasText: '用途未选' })).toHaveCount(1);
});

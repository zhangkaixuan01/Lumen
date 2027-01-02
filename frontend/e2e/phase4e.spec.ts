import { expect, test } from '@playwright/test';
import { seed } from './seed';

test('4E public view drops stale content on loss of access, recovers and verifies before cloning', async ({ page, request }) => {
  const { route, headers, create, card } = await seed(page, request);
  const node = await create({ title: '试读', output: { text: '仅在授权时可见' } });
  const enable = async () => expect((await request.post(route + '/share', { headers })).ok()).toBeTruthy();
  const disable = async () => expect((await request.delete(route + '/share', { headers })).ok()).toBeTruthy();
  await enable();
  await page.goto('/?view=shared#share/' + route.split('/').at(-1));
  const clone = page.getByRole('button', { name: '克隆到我的空间', exact: true });
  let posts = 0;
  page.on('request', req => { if (req.url().endsWith('/clone')) posts++; });
  await expect(card(node.id)).toBeVisible();
  await disable();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(card(node.id)).toHaveCount(0);
  await expect(clone).toHaveCount(0);
  await expect(page.getByText('公开分享不可用')).toBeVisible();
  await enable();
  await page.getByRole('button', { name: '重新加载' }).click();
  await expect(card(node.id)).toBeVisible();
  await page.evaluate(() => window.dispatchEvent(new Event('offline')));
  await expect(page.getByText('无法确认访问权限')).toBeVisible();
  await expect(card(node.id)).toHaveCount(0);
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(card(node.id)).toBeVisible();
  await disable();
  await clone.click();
  await expect(page.getByText('公开分享不可用')).toBeVisible();
  expect(posts).toBe(0);
});

test('4E workspace keeps the originating query and sort on both return paths', async ({ page, request }) => {
  const { route } = await seed(page, request);
  await page.goto('/?view=list#workspace');
  const named = (name: string) => page.getByText(name, { exact: true }).first();
  const search = page.getByPlaceholder('搜索项目或画布…');
  await named('最近更新').click();
  await named('最早创建').click();
  await search.fill('Revi');
  for (const back of [true, false]) {
    await named('Review').dblclick();
    await expect(page).toHaveURL(new RegExp('#canvas/' + route.split('/').at(-1)));
    if (back) await page.goBack();
    else await page.getByRole('button', { name: '工作空间', exact: true }).first().click();
    await expect(search).toHaveValue('Revi');
    await expect(named('最早创建')).toBeVisible();
    expect(page.url()).not.toContain('Revi');
  }
});

test('4E partial count keeps the original selection and a read-only recheck', async ({ page, request }) => {
  const { headers } = await seed(page, request);
  const next = await request.post('/api/v1/canvases', { headers, data: { title: '未完成的画布' } });
  expect(next.ok()).toBeTruthy();
  let writes = 0;
  await page.route('**/canvases/batch', async route => {
    writes++;
    const body = route.request().postDataJSON();
    expect(body.action).toBe('delete');
    expect(body.canvas_ids).toHaveLength(2);
    const response = await route.fetch({ postData: { ...body, canvas_ids: [body.canvas_ids[0]] } });
    expect(response.ok()).toBeTruthy();
    await route.fulfill({ json: { affected: 1 } });
  });
  await page.goto('/?view=list#workspace');
  const click = (name: string) => page.getByRole('button', { name, exact: true }).click();
  await click('批量选择');
  await click('全选');
  await click('批量删除');
  await click('确认删除');
  const dialog = page.getByRole('dialog', { name: '批量删除' });
  await expect(dialog).toContainText('未确认删除的画布 1');
  await expect(dialog).toContainText('未完成的画布');
  await expect(dialog).toContainText('Review');
  await click('重新核对');
  await expect(dialog).toContainText('当前列表未找到');
  await expect(dialog).toContainText('仍在列表');
  expect(writes).toBe(1);
});

test('4E workspace invalidates an open batch confirmation after permission loss', async ({ page, request }) => {
  await seed(page, request);
  let readonly = false;
  await page.route('**/canvases?*', async route => {
    const res = await route.fetch();
    const list = await res.json();
    await route.fulfill({ json: readonly ? list.map((row: object) => ({ ...row, access_role: 'viewer', can_edit: false })) : list });
  });
  await page.goto('/?view=list#workspace');
  const click = (name: string) => page.getByRole('button', { name, exact: true }).click();
  await click('批量选择');
  await click('全选');
  await click('批量删除');
  await expect(page.getByRole('button', { name: '确认删除' })).toBeEnabled();
  readonly = true;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page.getByRole('button', { name: '确认删除' })).toHaveCount(0);
  await expect(page.getByText('已选 0 项')).toBeVisible();
  await expect(page.getByRole('button', { name: '批量删除' })).toBeDisabled();
});

// Replay evaluation records locally. No real administrator or model is involved.
test('4E evaluation distinguishes empty, measured zero, empty filters and denied access', async ({ page, request }) => {
  const { me } = await seed(page, request);
  const user = { ...me.user, is_admin: true };
  await page.evaluate(u => localStorage.setItem('lumen_auth_user', JSON.stringify(u)), user);
  await page.route('**/api/v1/auth/me', route => route.fulfill({ json: user }));
  const runs = [0, 1].map(n => ({
    id: 'run' + n, name: 'Run ' + n, completed_trials: n, total_trials: n, status: 'completed',
    created_at: '2026-12-05T01:23:00Z', summary_metrics: {
      scorecard: {
        accuracy_and_stability: { total_cases: n, total_trials: n, passed_cases: 0, strict_all_pass_rate: 0, pass_at_k_rate: 0, pass_pow_k_rate: 0 },
        trajectory_health: { avg_tool_calls: 0, tool_error_rate: 0, completion_rate: 0 },
        cost_and_performance: { avg_latency_ms: 0, p95_latency_ms: 0, total_cost_cny: 0, total_input_tokens: 0, cache_hit_rate: 0 },
      },
    },
  }));
  let denied = false;
  await page.route('**/api/v1/admin/evals/**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/runs')) return route.fulfill({ json: { items: runs } });
    if (!url.pathname.endsWith('/runs/compare')) return route.fulfill({ json: { items: [] } });
    if (denied) return route.fulfill({ status: 403, json: { detail: '访问已拒绝' } });
    const candidate = runs.find(r => r.id === url.searchParams.get('candidate_run_id'))!;
    const baseline = runs.find(r => r.id === url.searchParams.get('baseline_run_id'));
    return route.fulfill({ json: {
      candidate_run_id: candidate.id, baseline_run_id: baseline?.id ?? null,
      candidate_summary: candidate.summary_metrics, baseline_summary: baseline?.summary_metrics,
      counts: {}, overlap_count: 0, comparison_warnings: [], added_cases: [], removed_cases: [],
      deltas: { strict_all_pass_rate: 0.2 },
      cases: candidate.completed_trials ? [{
        case_key: 'case-actual', status: 'still_failing', suite: 'smoke',
        candidate: { trials: 1, passed_count: 0, avg_latency_ms: 0, total_cost_cny: 0 },
      }] : [],
    } });
  });
  await page.goto('/?view=evals#/admin/evals?tab=runs');
  await expect(page.getByText('无样本 · —')).toBeVisible();
  await expect(page.getByPlaceholder('搜索用例…')).toHaveCount(0);
  await expect(page.getByText(/0ms|0\.0%|20\.0pp/)).toHaveCount(0);
  await page.getByLabel('选择对比 Run B').selectOption('run1');
  await expect(page.getByText('case-actual')).toBeVisible();
  await expect(page.getByText('0.0%', { exact: true })).toBeVisible();
  await expect(page.getByText('0ms', { exact: true })).toBeVisible();
  await expect(page.getByText(/20\.0pp/)).toHaveCount(0);
  await page.getByPlaceholder('搜索用例…').fill('missing');
  await page.getByRole('button', { name: '清空筛选' }).click();
  await expect(page.getByText('case-actual')).toBeVisible();
  denied = true;
  await page.getByRole('button', { name: '刷新', exact: true }).last().click();
  await expect(page.getByText('访问已拒绝')).toBeVisible();
  await expect(page.getByText('0.0%', { exact: true })).toHaveCount(0);
  await expect(page.getByText('case-actual')).toHaveCount(0);
  denied = false;
  for (const [locale, status, candidate, filter, clear] of [
    ['en', 'No samples · —', 'Choose candidate B', 'Search cases…', 'Clear filters'],
    ['zh-TW', '無樣本 · —', '選擇對比 Run B', '搜尋案例…', '清除篩選'],
  ]) {
    await page.evaluate(value => localStorage.setItem('lumen_locale', value), locale);
    await page.goto('/?view=evals-' + locale + '#/admin/evals?tab=runs');
    await expect(page.getByText(status)).toBeVisible();
    await page.getByLabel(candidate).selectOption('run1');
    await expect(page.getByText('case-actual')).toBeVisible();
    await expect(page.getByText('¥0.0000', { exact: true }).first()).toBeVisible();
    await expect(page.locator('time').first()).toHaveText(/\d+:\d+/);
    await page.getByPlaceholder(filter).fill('external');
    await page.getByRole('button', { name: clear }).click();
    await expect(page.getByText('case-actual')).toBeVisible();
  }
});

test('4E checking a draft is separate from saved balance and failed auto-save keeps the draft', async ({ page, request }) => {
  const { go } = await seed(page, request);
  let writes = 0;
  let checks = 0;
  await page.route('**/settings/providers/deepseek/balance', async route => {
    const draft = route.request().method() === 'POST';
    if (draft) checks++;
    await route.fulfill({ json: { is_available: draft, balance_infos: [] } });
  });
  await page.route('**/settings/providers', async route => {
    if (route.request().method() !== 'PUT') return route.continue();
    writes++;
    if (writes === 1) return route.fulfill({ status: 503, json: { detail: '本次保存失败' } });
    const source = await route.fetch({ method: 'GET' });
    const json = await source.json();
    json.deepseek_enabled = true;
    json.fields.deepseek_api_key = { configured: true, value: '••••' };
    await route.fulfill({ json });
  });
  await go();
  const more = page.getByRole('button', { name: '更多画布操作' });
  if (await more.isVisible()) await more.click();
  await page.getByRole('button', { name: 'Alpha', exact: true }).click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const settings = page.getByRole('dialog', { name: '设置', exact: true });
  await expect(settings.getByLabel(/^当前密码/)).not.toHaveAttribute('placeholder');
  await settings.getByRole('tab', { name: '模型服务' }).click();
  const draft = settings.locator('input[name="lumen_api_token_deepseek_api_key"]');
  await draft.fill('fixture-only');
  expect(checks).toBe(0);
  await settings.getByRole('button', { name: '查询余额' }).click();
  await expect(settings.getByText('余额查询成功 · 待保存')).toBeVisible();
  expect(writes).toBe(0);
  await draft.fill('another-fixture');
  await expect(settings.getByText('余额查询成功 · 待保存')).toHaveCount(0);
  await settings.getByRole('tab', { name: '偏好' }).click();
  await expect(settings.getByRole('alert').filter({ hasText: '本次保存失败' })).toBeVisible();
  await expect(draft).toHaveValue('another-fixture');
  await settings.getByRole('button', { name: '保存', exact: true }).click();
  await expect(settings.getByText('已保存', { exact: true })).toBeVisible();
  await expect(draft).toHaveValue('');
  await settings.getByRole('button', { name: '查询余额' }).click();
  await expect(settings.getByRole('status').filter({ hasText: '余额不足' })).toBeVisible();
  await expect(settings.getByText(/已连接 · 主脑就绪|检测通过/)).toHaveCount(0);
  expect(checks).toBe(1);
  expect(writes).toBe(2);
});

test('4E guest authentication failure, forced password change and reload never auto-submit recovery', async ({ page, request }) => {
  const { newUser } = await seed(page, request);
  const auth = await newUser('Recovery');
  await page.evaluate(() => localStorage.clear());
  const forced = { ...auth.user, must_change_password: true };
  let failures = 0;
  await page.route('**/auth/login', async route => {
    if (!failures++) return route.fulfill({ status: 401, json: { detail: '请检查登录信息' } });
    await route.fulfill({ json: { ...auth, user: forced } });
  });
  await page.route('**/auth/me', route => route.fulfill({ json: forced }));
  let changes = 0;
  await page.route('**/auth/change-password', async route => {
    changes++;
    await route.fulfill({ json: auth });
  });
  const actions: string[] = [];
  page.on('request', r => { if (r.method() === 'POST' && /\/(runs|canvases)$/.test(r.url())) actions.push(r.url()); });
  await page.goto('/?guest');
  const draft = page.locator('form textarea').first();
  await draft.fill('雨后的站台');
  await draft.press('Enter');
  const login = page.getByPlaceholder('输入用户名');
  await login.fill(auth.user.username);
  await page.getByPlaceholder('输入密码').fill('fixture-only');
  await page.getByPlaceholder('输入密码').press('Enter');
  await expect(page.getByRole('alert')).toBeVisible();
  await page.goBack();
  await expect(draft).toHaveValue('雨后的站台');
  await draft.press('Enter');
  await login.fill(auth.user.username);
  await page.getByPlaceholder('输入密码').fill('fixture-only');
  await page.getByPlaceholder('输入密码').press('Enter');
  await expect(page.getByText('请先修改初始密码')).toBeVisible();
  await page.reload();
  await page.getByLabel('当前密码', { exact: true }).fill('fixture-only');
  await page.getByLabel('新密码（至少 6 位）').fill('new-fixture-only');
  await page.getByLabel('确认新密码', { exact: true }).fill('new-fixture-only');
  await page.getByRole('button', { name: '确认修改并进入' }).click();
  await expect(draft).toHaveValue('雨后的站台');
  expect(changes).toBe(1);
  expect(actions).toEqual([]);
  expect(await page.evaluate(() => sessionStorage.getItem('lumen.tab.v1:guest-home'))).toBeNull();
});

for (const index of [47, 57]) test('4E list returns to row ' + (index + 1) + ' after new items arrive', async ({ page, request }) => {
  const { route, headers } = await seed(page, request);
  const canvas = await (await request.get(route, { headers })).json();
  const rows = Array.from({ length: 75 }, (_, i) => i === index ? canvas : {
    ...canvas, id: 'result' + i, title: 'Item ' + i,
  });
  await page.route('**/canvases?*', async pending => {
    const cursor = new URL(pending.request().url()).searchParams.get('before_id');
    const start = cursor ? rows.findIndex(row => row.id === cursor) + 1 : 0;
    await pending.fulfill({ json: rows.slice(start, start + 49) });
  });
  await page.goto('/?view=paged#workspace');
  const list = page.getByRole('radio', { name: '列表视图' });
  await list.click();
  if (index >= 48) await page.getByText('加载更多', { exact: true }).click();
  const target = page.getByText('Review', { exact: true }).first();
  await target.evaluate(el => el.scrollIntoView({ block: 'center' }));
  const y = await target.evaluate(el => el.getBoundingClientRect().y);
  await target.click();
  await expect(page).toHaveURL(/#canvas\//);
  rows.unshift({ ...canvas, id: 'arrived', title: 'New item' });
  await page.goBack();
  await expect(list).toBeChecked();
  await expect(target).toBeInViewport();
  await expect.poll(() => target.evaluate(el => el.getBoundingClientRect().y)).toBeCloseTo(y, 0);
  await page.getByText('首页', { exact: true }).first().click();
  await page.getByText('工作空间', { exact: true }).first().click();
  await expect(page.getByRole('radio', { name: '网格视图' })).toBeChecked();
  await expect(target).toHaveCount(0);
});

test('4E delayed successful share read cannot restore content after revocation', async ({ page, request }) => {
  const { route, headers, create, card } = await seed(page, request);
  const node = await create({ title: '旧读请求', output: { text: '分享已关闭' } });
  expect((await request.post(route + '/share', { headers })).ok()).toBeTruthy();
  await page.goto('/?view=delayed#share/' + route.split('/').at(-1));
  await expect(card(node.id)).toBeVisible();
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  let intercepted = false;
  await page.route('**' + route + '/shared', async pending => {
    if (intercepted) return pending.continue();
    const response = await pending.fetch();
    intercepted = true;
    await wait;
    await pending.fulfill({ response });
  });
  await page.evaluate(() => window.dispatchEvent(new Event('pageshow')));
  await expect.poll(() => intercepted).toBe(true);
  await expect(page.getByRole('button', { name: '克隆到我的空间', exact: true })).toBeDisabled();
  try {
    expect((await request.delete(route + '/share', { headers })).ok()).toBeTruthy();
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await expect(page.getByText('公开分享不可用')).toBeVisible();
  } finally {
    release();
  }
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await expect(card(node.id)).toHaveCount(0);
  await expect(page.getByText('公开分享不可用')).toBeVisible();
});

test('4E 55 selections and a receipt for 53 keep only the two unconfirmed IDs', async ({ page, request }) => {
  const { route, headers } = await seed(page, request);
  const canvas = await (await request.get(route, { headers })).json();
  const rows = Array.from({ length: 55 }, (_, i) => ({
    ...canvas, id: 'selection-' + i, title: '作品 ' + (100 + i),
  }));
  const pending = [rows[5], rows[52]];
  let writes = 0;
  await page.route('**/canvases?*', async request => {
    const cursor = new URL(request.request().url()).searchParams.get('before_id');
    const start = cursor ? rows.findIndex(row => row.id === cursor) + 1 : 0;
    await request.fulfill({ json: writes ? pending : rows.slice(start, start + 49) });
  });
  await page.route('**/canvases/batch', async request => {
    writes++;
    const ids: string[] = request.request().postDataJSON().canvas_ids;
    expect(new Set(ids).size).toBe(55);
    await request.fulfill({ json: {
      affected: 53, deleted_ids: ids.filter(id => !pending.some(item => item.id === id)).reverse(),
    } });
  });
  await page.goto('/?view=many#workspace');
  const click = (name: string) => page.getByRole('button', { name, exact: true }).click();
  await click('批量选择');
  await click('全选');
  await expect(page.getByText('已选 55 项')).toBeVisible();
  await click('批量删除');
  await click('确认删除');
  const dialog = page.getByRole('dialog', { name: '批量删除' });
  await expect(dialog).toContainText('未确认删除的画布 2');
  await expect(dialog.getByRole('listitem')).toHaveText(['作品 105', '作品 152']);
  await click('重新核对');
  await expect(dialog.getByText('仍在列表')).toHaveCount(2);
  expect(writes).toBe(1);
});

test('4E guest loses the full-screen preview on failed verification and can retry', async ({ page, request }) => {
  const { route, headers, create, card } = await seed(page, request);
  const node = await create({ title: '试读', output: { text: '仅在授权时可见' } });
  expect((await request.post(route + '/share', { headers })).ok()).toBeTruthy();
  await page.evaluate(() => localStorage.clear());
  await page.goto('/?guest=review#share/' + route.split('/').at(-1));
  await expect(page.getByRole('button', { name: '登录并克隆到我的空间' })).toBeVisible();
  const centered = () => expect.poll(async () => {
    const box = await card(node.id).boundingBox();
    return box ? Math.abs(box.x + box.width / 2 - page.viewportSize()!.width / 2) : Infinity;
  }).toBeLessThan(5);
  await centered();
  await page.setViewportSize({ width: 390, height: 780 });
  await centered();
  await expect(card(node.id)).toBeInViewport({ ratio: 0.9 });
  await card(node.id).getByText('仅在授权时可见').first().dblclick();
  const modal = page.getByRole('dialog').filter({ hasText: '仅在授权时可见' });
  await expect(modal).toBeVisible();
  await page.route('**' + route + '/shared', r => r.fulfill({ status: 503, json: { detail: 'temporary' } }), { times: 1 });
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page.getByText('无法确认访问权限')).toBeVisible();
  await expect(modal).toHaveCount(0);
  await expect(card(node.id)).toHaveCount(0);
  await page.getByRole('button', { name: '重新加载' }).click();
  await expect(card(node.id)).toBeVisible();
  await expect(modal).toHaveCount(0);
});

test('4E evaluation keeps a failed run distinct from no run or a broken comparison', async ({ page, request }) => {
  const { me } = await seed(page, request);
  const user = { ...me.user, is_admin: true };
  await page.evaluate(u => localStorage.setItem('lumen_auth_user', JSON.stringify(u)), user);
  await page.route('**/api/v1/auth/me', route => route.fulfill({ json: user }));
  let state: 'initial' | 'failed' | 'broken' = 'initial';
  const failed = {
    id: 'no-data', status: 'failed', name: '验收', total_trials: 2, completed_trials: 0,
    error_message: '评测服务暂不可用', has_unpriced_cost: true, completed_at: '2026-12-05T01:23:00Z',
  };
  await page.route('**/api/v1/admin/evals/**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/runs/compare')) return route.fulfill({ json: {
      candidate_run_id: failed.id, cases: state === 'broken' ? null : [], candidate_summary: {},
    } });
    await route.fulfill({ json: { items: url.pathname.endsWith('/runs') && state !== 'initial' ? [failed] : [] } });
  });
  await page.goto('/?eval=failure#/admin/evals?tab=runs');
  await expect(page.getByText('暂无评测任务')).toBeVisible();
  await expect(page.getByText('无样本 · —')).toHaveCount(0);
  state = 'failed';
  await page.getByRole('button', { name: '刷新', exact: true }).last().click();
  await expect(page.getByText('评测服务暂不可用')).toBeVisible();
  await expect(page.getByText('无样本 · —')).toBeVisible();
  await expect(page.getByText('含估算或缺失用量')).toBeVisible();
  await expect(page.getByText('0/2', { exact: true })).toBeVisible();
  await expect(page.getByText('¥0.0000', { exact: true })).toHaveCount(0);
  await expect(page.getByPlaceholder('搜索用例…')).toHaveCount(0);
  state = 'broken';
  await page.getByRole('button', { name: '刷新', exact: true }).last().click();
  await expect(page.getByRole('alert').filter({ hasText: '评测数据不完整，请刷新' })).toBeVisible();
  await expect(page.getByText('无样本 · —')).toHaveCount(0);
});

test('4E a second workspace focus supersedes a pending selection refresh', async ({ page, request }) => {
  const { headers, route } = await seed(page, request);
  const canvas = await (await request.get(route, { headers })).json();
  let hold = false;
  let readonly = false;
  let release!: () => void;
  const paused = new Promise<void>(resolve => { release = resolve; });
  let started!: () => void;
  const waiting = new Promise<void>(resolve => { started = resolve; });
  await page.route('**/canvases?*', async read => {
    const item = readonly ? { ...canvas, access_role: 'viewer', can_edit: false } : canvas;
    if (hold) {
      hold = false;
      started();
      await paused;
    }
    await read.fulfill({ json: [item] });
  });
  await page.goto('/?view=resumed#workspace');
  const click = (name: string) => page.getByRole('button', { name, exact: true }).click();
  await click('批量选择');
  await click('全选');
  await expect(page.getByText('已选 1 项')).toBeVisible();
  const focus = () => page.evaluate(() => window.dispatchEvent(new Event('focus')));
  hold = true;
  try {
    await focus();
    await waiting;
    readonly = true;
    await focus();
    await expect(page.getByText('已选 0 项')).toBeVisible({ timeout: 5000 });
  } finally {
    release();
  }
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await expect(page.getByRole('button', { name: '批量删除' })).toBeDisabled();
});

test('4E run progress survives disjoint and partial comparison sets and incomplete totals', async ({ page, request }) => {
  const { me } = await seed(page, request);
  const user = { ...me.user, is_admin: true };
  await page.evaluate(u => localStorage.setItem('lumen_auth_user', JSON.stringify(u)), user);
  await page.route('**/api/v1/auth/me', r => r.fulfill({ json: user }));
  const metrics = (n: number) => ({ scorecard: {
    accuracy_and_stability: { total_cases: n, total_trials: n, strict_all_pass_rate: 0.5 },
    cost_and_performance: { total_input_tokens: 40, judge_input_tokens: 40, cache_hit_rate: 0 },
  } });
  const runs = ['candidate', 'base'].map(id => ({
    id, name: id, status: 'completed', completed_trials: 3, total_trials: 3, summary_metrics: metrics(3),
  }));
  let mode: 'disjoint' | 'partial' | 'missing' = 'disjoint';
  await page.route('**/api/v1/admin/evals/**', async route => {
    const url = new URL(route.request().url());
    const missing = mode === 'missing';
    if (url.pathname.endsWith('/cases/case-new/trials')) {
      return route.fulfill({ json: { trials: [
        { id: 'executed', trial_index: 1, status: 'completed', has_unpriced_cost: true, candidate_cost_cny: 0, judge_cost_cny: 0 },
        { id: 'skipped', trial_index: 2, status: 'skipped_budget', latency_ms: 0, candidate_cost_cny: 0, judge_cost_cny: 0 },
      ] } });
    }
    if (url.pathname.endsWith('/runs')) {
      return route.fulfill({ json: { items: missing ? [{ id: 'candidate', name: 'candidate', status: 'completed' }] : runs } });
    }
    if (!url.pathname.endsWith('/runs/compare')) return route.fulfill({ json: { items: [] } });
    const overlap = mode === 'partial' ? 1 : 0;
    const trial = { trials: 1, passed_count: 0, total_cost_cny: 0, has_unpriced_cost: true };
    return route.fulfill({ json: {
      baseline_run_id: url.searchParams.get('baseline_run_id'), candidate_run_id: 'candidate',
      baseline_summary: missing ? null : metrics(overlap), candidate_summary: missing ? {} : metrics(overlap),
      overlap_count: overlap, added_cases: missing ? [] : ['case-new'], removed_cases: missing ? [] : ['case-old'],
      cases: overlap ? [{ case_key: 'common', status: 'still_failing', baseline: trial, candidate: trial }] : [],
    } });
  });
  await page.goto('/?eval=intersection#/admin/evals?tab=runs');
  await expect(page.getByText('没有共同用例', { exact: true })).toBeVisible();
  await expect(page.getByText('已执行 3/3')).toBeVisible();
  await expect(page.getByText(/无样本/)).toHaveCount(0);
  await expect(page.getByText('case-new')).toBeVisible();
  await expect(page.getByText('case-old')).toBeVisible();
  await page.getByText('case-new', { exact: true }).click();
  const drawer = page.getByRole('dialog');
  await expect(drawer.getByText('含估算或缺失用量')).toBeVisible();
  await expect(drawer.getByText(/^(0ms|¥0\.0000)$/)).toHaveCount(0);
  await drawer.getByTitle('熔断跳过').click();
  await expect(drawer.getByText('本次未执行，不计入通过率。')).toBeVisible();
  await expect(drawer.getByText(/^(0ms|¥0\.0000)$/)).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(drawer).toHaveCount(0);
  mode = 'partial';
  const refresh = () => page.getByRole('button', { name: '刷新', exact: true }).last().click();
  await refresh();
  await expect(page.getByText('common', { exact: true })).toBeVisible();
  await expect(page.getByText('共同用例 1')).toBeVisible();
  await expect(page.getByText('已执行 3/3')).toBeVisible();
  await expect(page.getByText('缓存命中率').locator('..')).toContainText('—');
  await expect(page.getByText('¥0.0000', { exact: true })).toHaveCount(0);
  mode = 'missing';
  await refresh();
  await expect(page.getByText('样本数未知 · —')).toBeVisible();
  await expect(page.getByText('已执行 —/—')).toBeVisible();
  await expect(page.getByText('common', { exact: true })).toHaveCount(0);
});

test('4E a late sign-in after Back cannot claim a newer guest draft', async ({ page, request }) => {
  const { newUser } = await seed(page, request);
  const auth = await newUser('Interrupted');
  await page.evaluate(() => localStorage.clear());
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/auth/login', async route => {
    await hold;
    await route.fulfill({ json: auth });
  });
  await page.goto('/?guest=cancelled');
  const draft = page.locator('form textarea').first();
  await draft.fill('原任务');
  await draft.press('Enter');
  await page.getByPlaceholder('输入用户名').fill(auth.user.username);
  await page.getByPlaceholder('输入密码').fill('fixture-only');
  const oldLogin = page.waitForResponse('**/auth/login');
  try {
    await Promise.all([page.waitForRequest('**/auth/login'), page.getByPlaceholder('输入密码').press('Enter')]);
    await page.goBack();
    await expect(draft).toHaveValue('原任务');
    await draft.fill('新任务');
    await draft.press('Enter');
    await expect(page.getByPlaceholder('输入用户名')).toBeVisible();
  } finally {
    release();
  }
  await (await oldLogin).finished();
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  expect(await page.evaluate(() => localStorage.getItem('lumen_access_token') === null)).toBe(true);
  await expect(page).toHaveURL(/#login$/);
  await page.goBack();
  await expect(draft).toHaveValue('新任务');
});

test('4E failed project permission refresh blocks retry until the project list is verified', async ({ page, request }) => {
  const { headers } = await seed(page, request);
  const project = await request.post('/api/v1/folders', {
    headers, data: { name: '待复核项目', space_type: 'personal' },
  });
  expect(project.ok()).toBeTruthy();
  const { id } = await project.json();
  let unavailable = false;
  let deletes = 0;
  await page.route('**/folders?*', route => unavailable
    ? route.fulfill({ status: 503, json: { detail: '列表刷新失败' } }) : route.continue());
  await page.route('**/folders/' + id, async route => {
    if (route.request().method() !== 'DELETE') return route.continue();
    deletes++;
    unavailable = true;
    await route.fulfill({ status: 409, json: { detail: '项目状态变化' } });
  });
  await page.goto('/?project=interrupted#workspace');
  const button = (name: string) => page.getByRole('button', { name, exact: true });
  await button('批量选择').click();
  await page.locator('[data-result="folder:' + id + '"]').getByText('待复核项目', { exact: true }).click();
  await button('批量删除').click();
  await button('确认删除').click();
  await expect(button('关闭').last()).toBeVisible();
  const retry = button('重试删除失败的项目');
  await expect(retry).toHaveCount(0);
  unavailable = false;
  await button('重新核对').click();
  await expect(retry).toBeEnabled();
  expect(deletes).toBe(1);
});

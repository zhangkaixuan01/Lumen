import { execFileSync } from 'node:child_process';
import { test, expect } from '@playwright/test';

// Opt-in local benchmark. No external models or storage. Use a disposable DB as in playwright.config.
test.skip(process.env.LUMEN_BENCH !== '1', 'Large canvas benchmark');
for (const size of [500, 1000, 2000]) {
  test('large canvas ' + size, async ({ page, request }) => {
    test.setTimeout(120_000);
    const signup = await request.post('/api/v1/auth/register', {
      data: {
        username: 'bench' + Date.now(),
        nickname: '性能回归',
        password: 'sample-local-password',
      },
    });
    expect(signup.ok()).toBeTruthy();
    const { access_token, user } = await signup.json();
    const headers = { Authorization: 'Bearer ' + access_token };
    const res = await request.post('/api/v1/canvases', {
      headers,
      data: { title: 'Bench ' + size },
    });
    const { id } = await res.json();
    execFileSync(
      '.venv/bin/python',
      [
        '-c',
        `
import asyncio, sys
from app.core.database import get_session_factory
from app.models.canvas import CanvasNode, CanvasEdge
async def seed():
    cid, count = sys.argv[1], int(sys.argv[2])
    async with get_session_factory()() as db:
        nodes = [CanvasNode(canvas_id=cid, node_type="text", title="Bench"+str(i),
                    position_x=(i%40)*420, position_y=(i//40)*380,
                    config={"prompt":"demo"}, output={"text":"sample"}, status="done") for i in range(count)]
        db.add_all(nodes)
        await db.flush()
        db.add_all([CanvasEdge(canvas_id=cid, source_node_id=nodes[i-1].id,
                    target_node_id=nodes[i].id) for i in range(1,count) if i%40])
        await db.commit()
asyncio.run(seed())
`,
        id,
        String(size),
      ],
      { cwd: '../backend' },
    );
    await page.addInitScript(
      ({ access_token, user }) => {
        localStorage.setItem('lumen_access_token', access_token);
        localStorage.setItem('lumen_auth_user', JSON.stringify(user));
        const w = window as any;
        w.peak = 0;
        w.stalls = [];
        new PerformanceObserver((list) =>
          w.stalls.push(...list.getEntries().map((e) => Math.round(e.duration))),
        ).observe({ type: 'longtask' });
        new MutationObserver(() => {
          w.peak = Math.max(w.peak, document.getElementsByClassName('react-flow__node').length);
        }).observe(document, { childList: true, subtree: true });
      },
      { access_token, user },
    );
    const errors: string[] = [];
    page.on('pageerror', (e) => {
      errors.push(e.message);
      console.log(e.message.slice(0, 160));
    });
    const start = Date.now();
    await page.goto('/#canvas/' + id);
    const cards = page.locator('.react-flow__node');
    await expect(cards.first()).toBeVisible({ timeout: 80000 });
    const first = Date.now() - start;
    await page.waitForTimeout(800);
    const info = await page.evaluate(() => ({
      peak: (window as any).peak,
      stalls: (window as any).stalls,
      transform: document.querySelector<HTMLElement>('.react-flow__viewport')?.style.transform,
    }));
    console.log({ size, first, visible: await cards.count(), ...info });
    expect(info.peak).toBeLessThan(size);
    await expect(page.locator('.react-flow__edge').first()).toBeAttached();
    const flow = page.locator('.react-flow').first();
    const bounds = (await flow.boundingBox())!;
    const center = { x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2 };
    const point = await cards.evaluateAll((elements, center) => {
      const candidates = elements.map((el) => {
        const r = el.getBoundingClientRect();
        const x = r.x + r.width / 2,
          y = r.y + r.height / 2;
        return {
          id: el.getAttribute('data-id')!,
          x,
          y,
          left: r.x,
          top: r.y,
          distance: Math.hypot(x - center.x, y - center.y),
        };
      });
      return candidates.sort((a, b) => a.distance - b.distance)[0];
    }, center);
    const card = page.locator('.react-flow__node[data-id="' + point.id + '"]');
    const position = () => card.evaluate((el) => (el as HTMLElement).style.transform);
    const before = await position();
    const patch = () =>
      page.waitForResponse((r) => r.request().method() === 'PATCH' && r.url().includes('/nodes/'), {
        timeout: 10000,
      });
    const moved = patch();
    const tick = Date.now();
    await page.mouse.move(point.x, point.y);
    await page.mouse.down();
    await page.mouse.move(point.x + 20, point.y + 8, { steps: 8 });
    await page.mouse.up();
    expect((await moved).ok()).toBeTruthy();
    expect(await position()).not.toBe(before);
    const dragMs = Date.now() - tick;
    const undoStart = Date.now();
    const undone = patch();
    await page.keyboard.press('ControlOrMeta+z');
    expect((await undone).ok()).toBeTruthy();
    await expect.poll(position).toBe(before);
    const undoMs = Date.now() - undoStart;
    const marqueeStart = Date.now();
    await page.mouse.move(point.left - 8, point.top - 7);
    await page.mouse.down();
    await page.mouse.move(point.x + 95, point.y + 72, { steps: 6 });
    await page.mouse.up();
    await expect.poll(() => page.locator('.react-flow__node.selected').count()).toBeGreaterThan(1);
    const selectMs = Date.now() - marqueeStart;
    // The selection rectangle reports both node and selection drag callbacks.
    // A single gesture and its undo must each persist exactly one batch.
    const batches: number[] = [];
    page.on('request', (req) => {
      if (req.method() === 'PATCH' && req.url().endsWith('/nodes/batch')) {
        batches.push(req.postDataJSON().nodes.length);
      }
    });
    const box = (await page.locator('.react-flow__nodesselection-rect').boundingBox())!;
    const count = await page.locator('.react-flow__node.selected').count();
    const groupMoved = patch();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width / 2 + 30, box.y + box.height / 2 + 10, { steps: 6 });
    await page.mouse.up();
    expect((await groupMoved).ok()).toBeTruthy();
    expect(await position()).not.toBe(before);
    const groupUndo = patch();
    await page.keyboard.press('ControlOrMeta+z');
    expect((await groupUndo).ok()).toBeTruthy();
    await expect.poll(position).toBe(before);
    const zoomStart = Date.now();
    await page.mouse.move(center.x, center.y);
    await page.keyboard.down('Control');
    await page.mouse.wheel(0, -120);
    await page.keyboard.up('Control');
    await expect
      .poll(() =>
        page.locator('.react-flow__viewport').evaluate((el) => (el as HTMLElement).style.transform),
      )
      .not.toBe(info.transform);
    console.log({ size, dragMs, undoMs, selectMs, zoomMs: Date.now() - zoomStart });
    expect(batches).toEqual([count, count]);
    if (size === 2000) {
      const alternate = await request.post('/api/v1/canvases', { headers, data: { title: 'Alternate' } });
      const alternateId = (await alternate.json()).id;
      const other = await request.post('/api/v1/canvases/' + alternateId + '/nodes', {
        headers, data: { node_type: 'text', title: 'Alternate text', output: { text: 'Switch target' } },
      });
      const otherId = (await other.json()).id;
      const cdp = await page.context().newCDPSession(page);
      const rounds = Number(process.env.LUMEN_SWITCH_ROUNDS || 6);
      test.setTimeout(120_000 + rounds * 15_000);
      const origin = await page.evaluate(() => performance.timeOrigin);
      const metrics: { round: number; heapMiB: number; listeners: number; dom: number }[] = [];
      try {
        for (let round = 1; round <= rounds; round++) {
          await page.evaluate((cid) => { location.hash = 'canvas/' + cid; }, alternateId);
          await expect(page.locator('.react-flow__node[data-id="' + otherId + '"]')).toBeVisible();
          await expect(cards).toHaveCount(1);
          await page.evaluate((cid) => { location.hash = 'canvas/' + cid; }, id);
          await expect(page.locator('.react-flow__edge').first()).toBeAttached();
          await expect.poll(async () => cards.count()).toBeGreaterThan(1);
          expect(await cards.count()).toBeLessThan(size);
          if (round === 1 || round % 3 === 0 || round === rounds) {
            await page.waitForTimeout(400);
            await cdp.send('HeapProfiler.collectGarbage');
            const heap = await cdp.send('Runtime.getHeapUsage');
            const counters = await cdp.send('Memory.getDOMCounters');
            metrics.push({ round, heapMiB: Math.round(heap.usedSize / 1048576),
              listeners: counters.jsEventListeners, dom: counters.nodes });
          }
        }
        expect(await page.evaluate(() => performance.timeOrigin)).toBe(origin);
        console.log('canvas switches after GC', metrics);
      } finally {
        await cdp.detach();
      }
    }
    expect(errors).toEqual([]);
  });
}

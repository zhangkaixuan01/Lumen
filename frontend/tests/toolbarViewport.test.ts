// @vitest-environment jsdom
import { act, createElement, useRef } from 'react';
import { createRoot } from 'react-dom/client';
import { ReactFlowProvider } from '@xyflow/react';
import { expect, it, vi } from 'vitest';
import { useToolbarViewportLayout } from '@/components/canvas/nodes/shared/useClampedToolbarOffset';

it('clamps the toolbar to the latest viewport when two measurements precede a React commit', () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const frames = new Map<number, FrameRequestCallback>();
  let id = 0;
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    frames.set(++id, cb);
    return id;
  });
  vi.stubGlobal('cancelAnimationFrame', (key: number) => frames.delete(key));
  const host = document.createElement('div');
  host.className = 'react-flow';
  host.getBoundingClientRect = () => new DOMRect(0, 0, 300, 800);
  const root = createRoot(host);
  function Toolbar() {
    const ref = useRef<HTMLDivElement>(null);
    const { offsetX, offsetY } = useToolbarViewportLayout(true, ref);
    return createElement('div', { ref, 'data-x': offsetX, 'data-y': offsetY });
  }
  try {
    act(() => root.render(createElement(ReactFlowProvider, { children: createElement(Toolbar) })));
    const toolbar = host.querySelector('div')!;
    const measure = (x: number, y: number) => {
      toolbar.getBoundingClientRect = () => new DOMRect(
        x + Number(toolbar.dataset.x), y + Number(toolbar.dataset.y), 240, 120,
      );
      window.dispatchEvent(new Event('resize'));
      const batch = [...frames.values()];
      frames.clear();
      batch.forEach(cb => cb(0));
    };
    // The picker pans to a candidate and immediately returns to the video.
    act(() => {
      measure(-150, -20);
      measure(-30, 10);
    });
    expect(toolbar.getBoundingClientRect()).toMatchObject({ left: 16, top: 52 });
    act(() => measure(-30, 10));
    expect(toolbar.getBoundingClientRect()).toMatchObject({ left: 16, top: 52 });
    act(() => measure(30, 100));
    expect(toolbar.getBoundingClientRect()).toMatchObject({ left: 30, top: 100 });
    host.dataset.canvasStage = '';
    host.getBoundingClientRect = () => new DOMRect(200, 0, 740, 720);
    const rail = document.createElement('aside');
    rail.dataset.creationRail = '';
    rail.getBoundingClientRect = () => new DOMRect(218, 199, 60, 323);
    host.appendChild(rail);
    toolbar.dataset.nodeActions = '';
    act(() => measure(181, 267));
    expect(toolbar.getBoundingClientRect().left).toBe(284);
    expect(toolbar.style.maxWidth).toBe('640px');
    act(() => measure(181, 12));
    expect(toolbar.getBoundingClientRect().left).toBeLessThan(284);
  } finally {
    act(() => root.unmount());
    vi.unstubAllGlobals();
  }
});

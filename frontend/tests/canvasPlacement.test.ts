// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { annotationNoteBox, clearDockLeft } from '@/lib/dockPlacement';
import { fitNaturalMediaDims, nodeSize } from '@/lib/flowGeometry';
import { placeUploadedNode } from '@/lib/viewportGeometry';
import { buildNewMediaNode } from '@/store/canvasNodeFactory';
import type { LumenNode, NodeModality } from '@/types/canvas';

const base = { x: 225, y: 401 };

function place(nodes: LumenNode[], modality: NodeModality, probed = true) {
  const placement = placeUploadedNode(base, nodes, modality, {
    title: modality,
    params: { is_uploaded: true },
    output: { url: 'fixture', ...(probed ? { width: 640, height: 360 } : {}) },
  });
  const { node, apiPayload } = buildNewMediaNode(nodes, modality, placement.position, placement.patch);
  expect(apiPayload).toMatchObject({ position_x: node.position.x, position_y: node.position.y });
  if (probed && (modality === 'image' || modality === 'video')) {
    expect(apiPayload).toMatchObject({ width: 368, height: 207 });
  }
  return node;
}

function expectSeparated(nodes: LumenNode[]) {
  nodes.forEach((a, index) => {
    for (const b of nodes.slice(index + 1)) {
      const { width: w1, height: h1 } = nodeSize(a);
      const { width: w2, height: h2 } = nodeSize(b);
      expect(
        a.position.x + w1 + 22 <= b.position.x ||
        b.position.x + w2 + 22 <= a.position.x ||
        a.position.y + h1 + 72 <= b.position.y ||
        b.position.y + h2 + 72 <= a.position.y,
      ).toBe(true);
    }
  });
}

it('reserves space in either upload order before any flow measurements arrive', () => {
  const types: NodeModality[] = ['audio', 'image', 'video'];
  for (const first of types) {
    for (const second of types.filter((kind) => kind !== first)) {
      const third = types.find((kind) => kind !== first && kind !== second)!;
      const nodes: LumenNode[] = [];
      for (const kind of [first, second, third]) nodes.push(place(nodes, kind));
      expect(nodes[0].position).toEqual(base);
      expectSeparated(nodes);
    }
  }
});

it('keeps space for late metadata, including an unmounted first upload', () => {
  const first = place([], 'image', false);
  const audio = place([first], 'audio');
  const video = place([first, audio], 'video', false);
  expect(first.data.cardWidth).toBeUndefined();
  for (const [w, h] of [[640, 360], [500, 1000], [2100, 900], [5000, 200], [200, 5000]]) {
    const size = fitNaturalMediaDims(w, h);
    const measured = { width: size.w, height: size.h };
    expectSeparated([{ ...first, measured }, audio, { ...video, measured }]);
  }
});

it('moves the prompt dock to a visible free slot beside a newly added shot card', () => {
  const card = { ...place([], 'text'), position: { x: 84, y: 530 } };
  const left = (nodes: LumenNode[], maxRight = 1114) =>
    clearDockLeft(16, 524, 520, 160, 16, maxRight, nodes, [0, 0, 1]);
  expect(left([card])).toBe(84 + 248 + 8);
  expect(left([card], 580)).toBe(16);
  expect(left([{ ...card, hidden: true }])).toBe(16);
  expect(left([{ ...card, selected: true }])).toBe(16);
  expect(left([{ ...card, position: { x: 84, y: 12 } }])).toBe(16);
  expect(clearDockLeft(16, 524, 520, 160, 16, 1114, [card], [42, 270, 0.5]))
    .toBe(42 + (84 + 248) * 0.5 + 8);
});

it('reprojects the annotation editor without mutating its anchor as panels resize', () => {
  const anchor = { x: 460, y: 333 };
  for (const w of [1050, 549, 200, 549, 1050]) {
    const box = annotationNoteBox(anchor, { w, h: 714 });
    expect(box.left + box.width).toBeLessThanOrEqual(w - 10);
    expect(box.top).toBe(333);
    if (w === 1050) expect(box.left).toBe(anchor.x);
  }
  expect(anchor).toEqual({ x: 460, y: 333 });
});

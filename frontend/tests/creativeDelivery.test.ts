// @vitest-environment jsdom
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import { needsStreamLimit } from '@/api/canvasStreamSlots';
import { AssistantReplyBody } from '@/components/common/AssistantReplyBody';
import { downloadDocument, isSrtDocument } from '@/lib/textDownload';

function render(text: string, streamingCursor = false) {
  return renderToStaticMarkup(createElement(AssistantReplyBody, {
    text, streamingCursor, nodesByTitle: new Map(), nodesById: new Map(), characterCards: [], onFocusNode: vi.fn(),
  }));
}

const srt = '1\n00:00:00,100 --> 00:00:01,200\n下一站\n\n2\n00:00:02,200 --> 00:00:03,400\n回家。';

it('keeps approximate ranges readable and respects explicit Markdown deletion', () => {
  expect(render('18~22 分钟、8~10 站')).toContain('18~22 分钟、8~10 站');
  expect(render('~~取消~~')).toMatch(/<del\b[^>]*>取消<\/del>/);
});

it('offers SRT download only for complete, parseable subtitle code', () => {
  const code = (label: string, text: string) => render('```' + label + '\n' + text + '\n```');
  expect(code('srt', srt)).toContain('下载 SRT');
  expect(render('```srt\n' + srt, true)).not.toContain('下载 SRT');
  expect(code('srt', '字幕范例')).not.toContain('下载 SRT');
  expect(code('js', srt)).not.toContain('下载 SRT');
  expect(isSrtDocument(srt.replace('03,400', '00,010'))).toBe(false);
  expect(isSrtDocument(srt.replace('回家。', ''))).toBe(false);
});

it('requires every downloaded SRT block to have a number, a time range and a body', () => {
  const first = srt.split('\n\n')[0];
  for (const invalid of [
    first + '\n\n2',
    first + '\n\n# 字幕说明',
    srt.replace('\n\n2\n', '\n\n'),
    srt.replace('\n\n2\n', '\n2\n'),
    srt.replace('00:00:03,400', '00:00:03'),
  ]) {
    expect(isSrtDocument(invalid)).toBe(false);
    expect(render('```srt\n' + invalid + '\n```')).not.toContain('下载 SRT');
  }
  expect(isSrtDocument(srt.replace('回家。', '007'))).toBe(true);
  expect(isSrtDocument('\uFEFF' + srt.replaceAll('\n', '\r\n') + '\r\n')).toBe(true);
});

it('keeps UTF-8 text intact, fixes the extension and releases each object URL', () => {
  vi.useFakeTimers();
  const capture = vi.fn(() => 'blob:test');
  const revoke = vi.fn();
  vi.stubGlobal('URL', { createObjectURL: capture, revokeObjectURL: revoke });
  const names: string[] = [];
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    names.push(this.download);
  });
  try {
    downloadDocument('成片.srt', srt);
    downloadDocument('../新稿\u202E.srt', '归来\n');
    expect(names).toEqual(['成片.srt', '_新稿.txt']);
    expect(capture).toHaveBeenCalledWith(expect.objectContaining({ size: new Blob([srt]).size }));
    expect(revoke).not.toHaveBeenCalled();
    vi.runOnlyPendingTimers();
    expect(revoke).toHaveBeenCalledTimes(2);
    expect(document.querySelector('a[download]')).toBeNull();
  } finally {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});

it('uses the latest same-origin API connection when the document came from cache', () => {
  const origin = 'http://localhost:5173';
  const first = {name: origin + '/api/v1/canvases', nextHopProtocol: 'http/1.1'};
  const later = { ...first, nextHopProtocol: 'h2' };
  const other = { ...later, name: 'https://cdn.example.org/api/v1/test' };
  expect(needsStreamLimit(origin, [first, other], '')).toBe(true);
  expect(needsStreamLimit(origin, [first, later], '')).toBe(false);
  expect(needsStreamLimit(origin, [], 'h3')).toBe(false);
  expect(needsStreamLimit(origin, [], '')).toBe(true);
});

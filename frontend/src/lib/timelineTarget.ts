export interface TimelineTarget {
  nodeId: string;
  detail: string;
}

export function activeTarget(target: TimelineTarget | undefined, refs: string[]) {
  if (target && typeof target.detail === 'string' && refs.includes(target.nodeId)) return target;
}

export function isStopCommand(text: string) {
  return /^(停下|停止|stop)$/i.test(text.trim());
}

export function withTimelineTarget(text: string, target: TimelineTarget | undefined, refs: string[]) {
  if (isStopCommand(text)) return text.trim();
  const attached = activeTarget(target, refs);
  return attached && text.trim() ? `请精剪引用的成片（${attached.detail}）。${text.trim()}` : text.trim();
}

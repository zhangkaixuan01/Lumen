import type { AgentStepItem } from '@/types/canvas';

export function mergeStep(steps: AgentStepItem[], incoming: AgentStepItem) {
  const index = steps.findIndex(old => incoming.unnumbered
    ? old.unnumbered && !!incoming.eventId && old.eventId === incoming.eventId
    : !old.unnumbered && old.step === incoming.step);
  if (index < 0) {
    // Reconnect may restore an earlier parallel step after later events.
    const next = incoming.unnumbered ? -1 : steps.findIndex(s => !s.unnumbered && s.step > incoming.step);
    return next < 0 ? [...steps, incoming] : [...steps.slice(0, next), incoming, ...steps.slice(next)];
  }
  const prev = steps[index];
  const attempt = (incoming.attempt ?? 0) - (prev.attempt ?? 0);
  if (attempt < 0) return steps;
  if (!attempt) {
    if (prev.status !== 'running' && incoming.status === 'running') return steps;
    if (prev.at && incoming.at && incoming.at < prev.at && prev.status !== 'running') return steps;
    if (prev.status === incoming.status && (
      (prev.at && incoming.at && incoming.at < prev.at) ||
      (prev.summary === incoming.summary && prev.tool === incoming.tool &&
       (!incoming.nodeIds.length || (incoming.nodeIds.length === prev.nodeIds.length &&
        incoming.nodeIds.every((id, i) => id === prev.nodeIds[i]))) &&
       Object.entries(incoming.nodeTitles ?? {}).every(([id, name]) => prev.nodeTitles?.[id] === name))
    )) return steps;
  }
  const next = steps.slice();
  next[index] = attempt ? incoming : {
    ...prev, ...incoming,
    nodeIds: incoming.nodeIds.length ? incoming.nodeIds : prev.nodeIds,
  };
  return next;
}

export function mergeStepSnapshot(live: AgentStepItem[], saved: AgentStepItem[]) {
  // Without an event ID two unnumbered steps might be different actions.
  // Keep the live list of those during reconnect instead of inventing IDs.
  const hasAnonymous = live.some(s => s.unnumbered && !s.eventId);
  return saved.reduce((steps, s) => hasAnonymous && s.unnumbered && !s.eventId
    ? steps : mergeStep(steps, s), live);
}

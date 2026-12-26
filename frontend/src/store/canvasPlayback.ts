import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';

export function stopStaleAudioForNode(nodeId: string, nextUrl?: string | null): void {
  const st = useAudioPlaybackStore.getState();
  if (st.activeNodeId === nodeId && st.activeUrl !== (nextUrl || '')) {
    st.stopIfNode(nodeId);
  }
}

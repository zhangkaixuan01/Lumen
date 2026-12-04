import { memo } from 'react';
import type { NodeProps } from '@xyflow/react';
import { AudioMediaNode } from '@/components/canvas/nodes/AudioMediaNode';
import { ImageMediaNode } from '@/components/canvas/nodes/ImageMediaNode';
import { TextMediaNode } from '@/components/canvas/nodes/TextMediaNode';
import { VideoMediaNode } from '@/components/canvas/nodes/VideoMediaNode';
import type { LumenMediaNode } from '@/types/canvas';

function MediaNodeRouter(props: NodeProps<LumenMediaNode>) {
  switch (props.data.modality) {
    case 'text':
      return <TextMediaNode {...props} />;
    case 'video':
      return <VideoMediaNode {...props} />;
    case 'audio':
      return <AudioMediaNode {...props} />;
    case 'image':
    default:
      return <ImageMediaNode {...props} />;
  }
}

export const MediaNode = memo(MediaNodeRouter);

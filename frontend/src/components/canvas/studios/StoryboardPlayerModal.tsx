/**
 * Backwards-compatible entry module for the Storyboard / Timeline Studio modal.
 * Preserves all existing named exports (`StoryboardPlayerModal`, `orderVideoNodesTopologically`,
 * `isPlayableCanvasVideoNode`) while rendering the multi-track `TimelineStudioModal`.
 */
export { isPlayableCanvasVideoNode, orderVideoNodesTopologically } from './timeline/canvasMedia';
export {
  TimelineStudioModal,
  TimelineStudioModal as StoryboardPlayerModal,
} from './timeline/TimelineStudioModal';

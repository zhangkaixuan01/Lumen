/**
 * Zero-runtime-dependency port of `@xyflow/react@12.6.0` (`applyNodeChanges`, `applyEdgeChanges`)
 * and `@xyflow/system` (`addEdge`), using `import type` only so `useCanvasStore` does not pull
 * `@xyflow/react` (~188 KiB) into the unauthenticated landing bundle (`FE-A-P0-3`).
 */
import type {
  Connection,
  Edge,
  EdgeChange,
  Node,
  NodeChange,
} from '@xyflow/react';

type AnyFlowElement = { id: string; [key: string]: unknown };
type AnyFlowChange = NodeChange | EdgeChange;

function applyChange(change: AnyFlowChange, element: AnyFlowElement): void {
  switch (change.type) {
    case 'select': {
      element.selected = change.selected;
      break;
    }
    case 'position': {
      if (typeof change.position !== 'undefined') {
        element.position = change.position;
      }
      if (typeof change.dragging !== 'undefined') {
        element.dragging = change.dragging;
      }
      break;
    }
    case 'dimensions': {
      if (typeof change.dimensions !== 'undefined') {
        element.measured = {
          ...change.dimensions,
        };
        if (change.setAttributes) {
          if (change.setAttributes === true || change.setAttributes === 'width') {
            element.width = change.dimensions.width;
          }
          if (change.setAttributes === true || change.setAttributes === 'height') {
            element.height = change.dimensions.height;
          }
        }
      }
      if (typeof change.resizing === 'boolean') {
        element.resizing = change.resizing;
      }
      break;
    }
  }
}

function applyChanges<T extends AnyFlowElement>(
  changes: AnyFlowChange[],
  elements: T[],
): T[] {
  const updatedElements: T[] = [];
  const changesMap = new Map<string, AnyFlowChange[]>();
  const addItemChanges: Array<{ type: 'add'; item: AnyFlowElement; index?: number }> = [];

  for (const change of changes) {
    if (change.type === 'add') {
      addItemChanges.push(
        change as unknown as { type: 'add'; item: AnyFlowElement; index?: number },
      );
      continue;
    } else if (change.type === 'remove' || change.type === 'replace') {
      // For remove/replace we ignore any other changes queued for the same element in this batch
      changesMap.set(change.id, [change]);
    } else {
      const elementChanges = changesMap.get(change.id);
      if (elementChanges) {
        elementChanges.push(change);
      } else {
        changesMap.set(change.id, [change]);
      }
    }
  }

  for (const element of elements) {
    const elementChanges = changesMap.get(element.id);
    if (!elementChanges) {
      updatedElements.push(element);
      continue;
    }
    if (elementChanges[0].type === 'remove') {
      continue;
    }
    if (elementChanges[0].type === 'replace') {
      updatedElements.push({
        ...(elementChanges[0] as unknown as { item: T }).item,
      });
      continue;
    }
    const updatedElement = { ...element };
    for (const change of elementChanges) {
      applyChange(change, updatedElement);
    }
    updatedElements.push(updatedElement);
  }

  if (addItemChanges.length) {
    addItemChanges.forEach((change) => {
      if (change.index !== undefined) {
        updatedElements.splice(change.index, 0, { ...(change.item as T) });
      } else {
        updatedElements.push({ ...(change.item as T) });
      }
    });
  }

  return updatedElements;
}

export function applyNodeChanges<NodeType extends Node = Node>(
  changes: NodeChange<NodeType>[],
  nodes: NodeType[],
): NodeType[] {
  return applyChanges(changes as AnyFlowChange[], nodes as unknown as AnyFlowElement[]) as unknown as NodeType[];
}

export function applyEdgeChanges<EdgeType extends Edge = Edge>(
  changes: EdgeChange<EdgeType>[],
  edges: EdgeType[],
): EdgeType[] {
  return applyChanges(changes as AnyFlowChange[], edges as unknown as AnyFlowElement[]) as unknown as EdgeType[];
}

const getEdgeId = ({
  source,
  sourceHandle,
  target,
  targetHandle,
}: Pick<Connection, 'source' | 'sourceHandle' | 'target' | 'targetHandle'>): string =>
  `xy-edge__${source}${sourceHandle || ''}-${target}${targetHandle || ''}`;

const isEdgeBase = (element: unknown): element is Edge =>
  Boolean(
    element &&
      typeof element === 'object' &&
      'id' in element &&
      'source' in element &&
      'target' in element,
  );

const connectionExists = <EdgeType extends Edge>(
  edge: Pick<EdgeType, 'source' | 'target' | 'sourceHandle' | 'targetHandle'>,
  edges: EdgeType[],
): boolean =>
  edges.some(
    (el) =>
      el.source === edge.source &&
      el.target === edge.target &&
      (el.sourceHandle === edge.sourceHandle || (!el.sourceHandle && !edge.sourceHandle)) &&
      (el.targetHandle === edge.targetHandle || (!el.targetHandle && !edge.targetHandle)),
  );

export function addEdge<EdgeType extends Edge = Edge>(
  edgeParams: EdgeType | Connection,
  edges: EdgeType[],
  options: {
    getEdgeId?: (params: Connection) => string;
    onError?: (id: string, message: string) => void;
  } = {},
): EdgeType[] {
  if (!edgeParams.source || !edgeParams.target) {
    options.onError?.('006', "Can't create edge. An edge needs a source and a target.");
    return edges;
  }

  const edgeIdGenerator = options.getEdgeId || getEdgeId;
  let edge: EdgeType;
  if (isEdgeBase(edgeParams)) {
    edge = { ...edgeParams } as EdgeType;
  } else {
    edge = {
      ...edgeParams,
      id: edgeIdGenerator(edgeParams),
    } as EdgeType;
  }

  if (connectionExists(edge, edges)) {
    return edges;
  }

  if (edge.sourceHandle === null) {
    delete edge.sourceHandle;
  }
  if (edge.targetHandle === null) {
    delete edge.targetHandle;
  }

  return edges.concat(edge);
}

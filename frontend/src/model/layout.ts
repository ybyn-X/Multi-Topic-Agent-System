// 使用 dagre 自左向右自动布局 DAG。
import dagre from '@dagrejs/dagre';
import type { GraphModel } from './graph';

export const NODE_WIDTH = 210;
export const NODE_HEIGHT = 74;

export function layoutGraph(model: GraphModel): Map<string, { x: number; y: number }> {
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: 'LR', nodesep: 36, ranksep: 80, marginx: 16, marginy: 16 });
  g.setDefaultEdgeLabel(() => ({}));
  for (const node of model.nodes) g.setNode(node.key, { width: NODE_WIDTH, height: NODE_HEIGHT });
  for (const edge of model.edges) {
    if (g.hasNode(edge.source) && g.hasNode(edge.target)) g.setEdge(edge.source, edge.target);
  }
  dagre.layout(g);
  const positions = new Map<string, { x: number; y: number }>();
  for (const key of g.nodes()) {
    const n = g.node(key);
    if (n) positions.set(key, { x: n.x - NODE_WIDTH / 2, y: n.y - NODE_HEIGHT / 2 });
  }
  return positions;
}

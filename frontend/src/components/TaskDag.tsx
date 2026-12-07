import { memo, useMemo } from 'react';
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { LAYER_LABELS } from '../model/attribution';
import type { GraphModel, GraphNode } from '../model/graph';
import { layoutGraph, NODE_HEIGHT, NODE_WIDTH } from '../model/layout';
import { formatDuration } from '../model/timeline';

type StageNodeData = { node: GraphNode; selected: boolean };
type StageNode = Node<StageNodeData, 'stage'>;

const STATUS_TEXT: Record<string, string> = {
  pending: '等待', running: '执行中', succeeded: '成功', failed: '失败', interrupted: '中断', skipped: '未命中',
};

const StageNodeView = memo(function StageNodeView({ data }: NodeProps<StageNode>) {
  const { node, selected } = data;
  return (
    <div className={`stage n-${node.status} ${selected ? 'selected' : ''}`} style={{ width: NODE_WIDTH, height: NODE_HEIGHT }}>
      <Handle type="target" position={Position.Left} />
      <div className="stage-top">
        <span className="stage-key">{node.key}</span>
        {node.isJoin && <span className="stage-join" title="汇合节点">⋈</span>}
      </div>
      <div className="stage-bottom">
        <span className="stage-status">{STATUS_TEXT[node.status] ?? node.status}</span>
        {node.durationMs !== null && <span className="stage-dur">{formatDuration(node.durationMs)}</span>}
      </div>
      {node.attribution && (
        <div className={`stage-attr l-${node.attribution.layer}`}>
          {LAYER_LABELS[node.attribution.layer]} · {node.attribution.code}
        </div>
      )}
      <Handle type="source" position={Position.Right} />
    </div>
  );
});

const nodeTypes = { stage: StageNodeView };

interface Props {
  model: GraphModel;
  selectedKey: string | null;
  onSelect: (key: string | null) => void;
}

export function TaskDag({ model, selectedKey, onSelect }: Props) {
  const structureKey = model.nodes.map((n) => n.key).join('|') + '#' + model.edges.map((e) => e.id).join('|');
  // 仅拓扑变化时重新布局，状态推进不移动节点
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const positions = useMemo(() => layoutGraph(model), [structureKey]);

  const nodes: StageNode[] = model.nodes.map((node) => ({
    id: node.key,
    type: 'stage',
    position: positions.get(node.key) ?? { x: 0, y: 0 },
    data: { node, selected: node.key === selectedKey },
    draggable: false,
    connectable: false,
  }));
  const edges: Edge[] = model.edges.map((edge) => ({
    id: edge.id,
    source: edge.source,
    target: edge.target,
    animated: edge.status === 'active',
    className: `e-${edge.status}${edge.conditional ? ' e-cond' : ''}`,
    label: edge.conditional && edge.basis ? edge.basis.slice(0, 40) : undefined,
    markerEnd: { type: MarkerType.ArrowClosed },
  }));

  return (
    <div className="dag">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        fitView
        fitViewOptions={{ padding: 0.25, maxZoom: 1.2 }}
        minZoom={0.2}
        nodesDraggable={false}
        nodesConnectable={false}
        onNodeClick={(_, node) => onSelect(node.id)}
        onPaneClick={() => onSelect(null)}
        proOptions={{ hideAttribution: true }}
        colorMode="dark"
      >
        <Background gap={24} size={1} />
        <Controls showInteractive={false} />
      </ReactFlow>
      {!model.nodes.length && <div className="dag-empty">等待节点启动…</div>}
    </div>
  );
}

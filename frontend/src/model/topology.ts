// UI-02：以 GET /topics/{topic}/graph 作为 TopologySource 的静态骨架来源。
// 同一 revision 内按 Topic 缓存；revision 变化（热重载）时由调用方重建实例。
// 未知主题（404）或读取失败时返回 null，DAG 回退为纯动态构图。
import { ApiError } from '../api/client';
import type { TopicGraph } from '../api/types';
import type { StaticTopology, TopologySource } from './graph';

export interface TopicGraphReader {
  getTopicGraph(topic: string, signal?: AbortSignal): Promise<TopicGraph>;
}

export function admittedTopology(topology: StaticTopology | null | undefined, topic: string | undefined, snapshotId: unknown) {
  return topology?.snapshot_id && topology.topic === topic && topology.snapshot_id === snapshotId ? topology : null;
}

export function toStaticTopology(graph: TopicGraph): StaticTopology {
  return {
    topic: graph.topic,
    snapshot_id: graph.snapshot_id,
    revision: graph.revision,
    nodes: (graph.nodes ?? []).map((node) => ({
      node_key: node.node_key,
      agent_name: node.agent_name,
      agent_summary: node.agent_summary ?? null,
    })),
    edges: (graph.edges ?? []).map((edge) => ({ source: edge.source, target: edge.target, conditional: Boolean(edge.conditional) })),
  };
}

export function httpTopologySource(reader: TopicGraphReader): TopologySource {
  const cache = new Map<string, StaticTopology | null>();
  return {
    async load(topic, signal) {
      if (cache.has(topic)) return cache.get(topic) ?? null;
      try {
        const topology = toStaticTopology(await reader.getTopicGraph(topic, signal));
        cache.set(topic, topology);
        return topology;
      } catch (error) {
        // 404 UNKNOWN_TOPIC 稳定缓存为“无静态骨架”；其余错误不缓存，下次重试
        if (error instanceof ApiError && error.status === 404) cache.set(topic, null);
        return null;
      }
    },
  };
}

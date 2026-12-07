import { describe, expect, it } from 'vitest';
import {
  attributeFailure,
  attributeSummary,
  attributeTask,
  eventSignals,
  layerForCode,
} from '../model/attribution';
import { event, resetSeq, task } from './fixtures';

describe('5-layer fault attribution', () => {
  it('maps known failure codes across all 5 layers', () => {
    expect(layerForCode('BINDING_ERROR')).toBe('orchestration');
    expect(layerForCode('WORKFLOW_FAILED')).toBe('orchestration');
    expect(layerForCode('RESOURCE_BUSY')).toBe('resource');
    expect(layerForCode('CPU_WORKER_LOST')).toBe('resource');
    expect(layerForCode('CPU_UNAVAILABLE')).toBe('resource');
    expect(layerForCode('NODE_FAILED')).toBe('agent_runtime');
    expect(layerForCode('STORE_UNAVAILABLE')).toBe('storage_host');
    expect(layerForCode('TASK_TIMEOUT')).toBe('guardrail_eval');
    expect(layerForCode('NODE_TIMEOUT')).toBe('guardrail_eval');
    expect(layerForCode('RECURSION_LIMIT_EXCEEDED')).toBe('guardrail_eval');
    expect(layerForCode('TOKEN_BUDGET_EXCEEDED')).toBe('guardrail_eval');
    expect(layerForCode('EVALUATION_FAILED')).toBe('guardrail_eval');
    expect(layerForCode('UNKNOWN_CUSTOM')).toBe('unknown');
  });

  it('prefers backend-declared failure_category when provided (OBS-02 forward compatibility)', () => {
    const attr = attributeFailure({
      code: 'FUTURE_CODE',
      failure_category: 'resource',
      node_key: 'worker',
    });
    expect(attr.layer).toBe('resource');
    expect(attr.nodeKey).toBe('worker');
  });

  it('filters out undeclared or sensitive fields from failure details', () => {
    const attr = attributeFailure({
      code: 'NODE_FAILED',
      node_key: 'draft',
      node_run_id: 'r2',
      stage: 'agent',
      reason: 'RuntimeError',
      raw_traceback: 'should never appear',
      prompt: 'secret system prompt',
      api_key: 'sk-secret',
    });
    expect(attr.layer).toBe('agent_runtime');
    const keys = attr.details.map(([k]) => k);
    expect(keys).toEqual(['node_key', 'node_run_id', 'stage', 'reason']);
    expect(keys).not.toContain('raw_traceback');
    expect(keys).not.toContain('prompt');
    expect(keys).not.toContain('api_key');
  });

  it('attributes interrupted, cancelled and evaluation error tasks', () => {
    expect(attributeTask(task({ status: 'interrupted' }))).toMatchObject({
      layer: 'storage_host',
      code: 'INTERRUPTED',
      tone: 'interrupted',
    });
    expect(attributeTask(task({ status: 'cancelled' }))).toMatchObject({
      layer: 'guardrail_eval',
      tone: 'interrupted',
    });
    expect(attributeTask(task({ status: 'succeeded', evaluation_status: 'error' }))).toMatchObject({
      layer: 'guardrail_eval',
      code: 'EVALUATION_FAILED',
      tone: 'failed',
    });
    expect(attributeTask(task({ status: 'succeeded' }))).toBeNull();
  });

  it('attributes summary rows for L1 alarm badges', () => {
    expect(attributeSummary({ status: 'failed', failure_code: 'RESOURCE_BUSY' })).toBe('resource');
    expect(attributeSummary({ status: 'failed', failure_code: 'BINDING_ERROR' })).toBe('orchestration');
    expect(attributeSummary({ status: 'interrupted' })).toBe('storage_host');
    expect(attributeSummary({ status: 'running' })).toBeNull();
  });

  it('extracts event-level signals for node diagnostics', () => {
    resetSeq();
    const signals = eventSignals([
      event('node.started', { node_run_id: 'r1' }),
      event('tool.error', { node_run_id: 'r1' }, { tool_name: 'shipping_calc', error_type: 'ValueError' }),
      event('work.rejected', { node_run_id: 'r1' }, { resource: 'io', reason: 'queue_full' }),
      event('workflow.edge_error', { node_run_id: 'r1' }, { source: 'a', target: 'b', reason_code: 'INVALID_ROUTE' }),
    ]);
    expect(signals.map((s) => s.layer)).toEqual(['agent_runtime', 'resource', 'orchestration']);
    expect(signals[0].label).toContain('shipping_calc');
    expect(signals[1].label).toContain('queue_full');
  });
});

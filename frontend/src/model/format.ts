export const STATUS_TEXT: Record<string, string> = {
  accepted: '已受理', pending: '等待', running: '执行中', succeeded: '成功', failed: '失败',
  interrupted: '中断', cancelled: '已取消', skipped: '未命中', blocked: '受阻',
};

export function formatDuration(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return '未记录';
  if (ms < 1) return `${(ms * 1000).toFixed(0)}µs`;
  if (ms < 1000) return `${ms.toFixed(ms < 10 ? 1 : 0)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)}s`;
  const seconds = Math.round(ms / 1000);
  return `${Math.floor(seconds / 60)}m${(seconds % 60).toString().padStart(2, '0')}s`;
}

export function formatNs(ns: number | null): string {
  return formatDuration(ns === null ? null : ns / 1e6);
}

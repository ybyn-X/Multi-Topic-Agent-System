export type ObservatoryRoute =
  | { page: 'panorama' | 'terminal' }
  | { page: 'task'; taskId: string; nodeKey?: string; fromTerminal?: boolean };

export function readRoute(hash: string): ObservatoryRoute {
  if (hash === '#/terminal') return { page: 'terminal' };
  const [path, query] = hash.split('?');
  const match = /^#\/tasks\/([^/]+)$/.exec(path);
  if (match) {
    try {
      const params = new URLSearchParams(query);
      return { page: 'task', taskId: decodeURIComponent(match[1]), nodeKey: params.get('node') ?? undefined,
        fromTerminal: params.get('from') === 'terminal' };
    } catch { /* Invalid deep links return to the overview. */ }
  }
  return { page: 'panorama' };
}

export function routeHash(route: ObservatoryRoute): string {
  if (route.page !== 'task') return `#/${route.page}`;
  const query = new URLSearchParams();
  if (route.nodeKey) query.set('node', route.nodeKey);
  if (route.fromTerminal) query.set('from', 'terminal');
  return `#/tasks/${encodeURIComponent(route.taskId)}${query.size ? `?${query}` : ''}`;
}

import { useEffect, useState } from 'react';
import type { ServiceConfig } from '../api/client';

export function ConnectionBar({ config, onApply, error, connected }: {
  config: ServiceConfig;
  onApply: (config: ServiceConfig) => void;
  error: string | null;
  connected: boolean;
}) {
  const [baseUrl, setBaseUrl] = useState(config.baseUrl);
  const [token, setToken] = useState(config.token);
  const [expanded, setExpanded] = useState(false);
  useEffect(() => { if (error) setExpanded(true); }, [error]);

  return <div className="connection-control">
    <button type="button" className="connection-badge" aria-expanded={expanded} aria-controls="service-connection"
      onClick={() => setExpanded(value => !value)}>
      <span className={`conn-dot ${connected ? 'ok' : error ? 'bad' : ''}`} />
      {error ? '服务连接失败' : connected ? config.baseUrl ? '远程服务已连接' : '本机服务已连接' : '正在连接服务'}
    </button>
    {expanded && <form id="service-connection" className="connection" autoComplete="off" onSubmit={(event) => {
      event.preventDefault();
      onApply({ baseUrl: baseUrl.trim().replace(/\/+$/, ''), token: token.trim() });
    }}>
      {error && <p className="connection-error" role="alert">{error}</p>}
      <label>服务地址
        <input type="url" value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)}
          placeholder="留空使用同源服务" spellCheck={false} />
      </label>
      <label>Bearer 令牌
        <input type="password" value={token} onChange={(event) => setToken(event.target.value)}
          placeholder="TASK_API_TOKEN" autoComplete="new-password" spellCheck={false} />
      </label>
      <button type="submit">连接</button>
    </form>}
  </div>;
}

import { useState } from 'react';
import type { ServiceConfig } from '../api/client';

interface Props {
  config: ServiceConfig;
  onApply: (config: ServiceConfig) => void;
  error: string | null;
  connected: boolean;
}

/** 服务地址与 Bearer 令牌仅保存在页面内存；刷新页面需重新输入。 */
export function ConnectionBar({ config, onApply, error, connected }: Props) {
  const [baseUrl, setBaseUrl] = useState(config.baseUrl);
  const [token, setToken] = useState(config.token);
  return (
    <form
      className="connection"
      autoComplete="off"
      onSubmit={(e) => {
        e.preventDefault();
        onApply({ baseUrl: baseUrl.trim(), token: token.trim() });
      }}
    >
      <label>
        服务地址
        <input
          value={baseUrl}
          onChange={(e) => setBaseUrl(e.target.value)}
          placeholder="同源（Vite 代理 → 127.0.0.1:8765）"
          spellCheck={false}
        />
      </label>
      <label>
        Bearer 令牌
        <input
          type="password"
          value={token}
          onChange={(e) => setToken(e.target.value)}
          placeholder="TASK_API_TOKEN"
          autoComplete="new-password"
          spellCheck={false}
        />
      </label>
      <button type="submit">连接</button>
      <span className={`conn-dot ${connected ? 'ok' : error ? 'bad' : 'idle'}`} title={error ?? (connected ? '已连接' : '未连接')} />
      <span className="conn-text">{error ?? (connected ? '已连接' : '未连接')}</span>
    </form>
  );
}

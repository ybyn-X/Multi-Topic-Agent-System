/// <reference types="vitest" />
import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

// 开发期把观测 API 代理到本机 task_service，浏览器同源访问，避免跨域与令牌进 URL。
const API_PREFIXES = ['/health', '/agents', '/topics', '/tasks', '/status', '/stream', '/admin', '/terminal', '/ws'];

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  const target = env.TASK_SERVICE_URL || 'http://127.0.0.1:8765';
  const proxy = Object.fromEntries(
    API_PREFIXES.map((prefix) => [prefix, { target, changeOrigin: false, ws: prefix === '/ws' }]),
  );
  return {
    plugins: [react()],
    base: './',
    server: { host: '127.0.0.1', port: 5173, proxy },
    preview: { host: '127.0.0.1', port: 4173, proxy },
    build: { outDir: 'dist', sourcemap: false, chunkSizeWarningLimit: 900 },
    test: { environment: 'node', include: ['src/**/*.test.ts'] },
  };
});

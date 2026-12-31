import { defineConfig } from 'vite';

/**
 * 说明:
 *   · 前端是**纯静态**产物，构建后放 dist/，用任意静态服务器托管即可。
 *   · 开发模式下把 /gateway 反代到 :8000，方便跨端口调试（生产可直接连
 *     ws://<host>:8000/gateway/ws，无需反代）。
 *   · 刻意**不做**任何后端业务代理 —— 前端只连 Gateway 的 WS。
 */
export default defineConfig({
  root: '.',
  base: './',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: true,
    target: 'es2020',
    chunkSizeWarningLimit: 1500,
  },
  server: {
    host: '0.0.0.0',
    port: 5173,
    proxy: {
      '/gateway': {
        target: 'http://127.0.0.1:8000',
        ws: true,
        changeOrigin: true,
      },
    },
  },
  preview: {
    host: '0.0.0.0',
    port: 8080,
  },
});

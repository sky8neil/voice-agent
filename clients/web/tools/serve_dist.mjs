#!/usr/bin/env node
/**
 * 静态托管 clients/web/dist，并同源反代：
 *   /ft/mjpeg|/ft/frame.jpg  → 127.0.0.1:8099（FeatherTalk worker，仅 loopback）
 *   /avatar/{profiles,current,health,switch} → 127.0.0.1:8000（Core，loopback only）
 *
 * 浏览器不得直连 8099。不代理 /load /audio /ctrl。
 */
import { createServer, request as httpRequest } from 'node:http';
import { createReadStream, existsSync, statSync } from 'node:fs';
import { extname, join, normalize, resolve } from 'node:path';

const PORT = Number(process.argv[2] || 8080);
const ROOT = resolve(new URL('../dist', import.meta.url).pathname);
const FT_UPSTREAM = {
  hostname: process.env.FT_PROXY_HOST || '127.0.0.1',
  port: Number(process.env.FT_PROXY_PORT || 8099),
};
const CORE_UPSTREAM = {
  hostname: process.env.CORE_PROXY_HOST || '127.0.0.1',
  port: Number(process.env.CORE_PROXY_PORT || 8000),
};

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.webp': 'image/webp',
  '.svg': 'image/svg+xml',
  '.moc3': 'application/octet-stream',
  '.map': 'application/json; charset=utf-8',
  '.ico': 'image/x-icon',
  '.mp3': 'audio/mpeg',
  '.wav': 'audio/wav',
};

const AVATAR_ALLOW = new Set([
  'GET /avatar/profiles',
  'GET /avatar/current',
  'GET /avatar/health',
  'POST /avatar/switch',
]);

function proxy(req, res, upstream, pathAndQuery) {
  const headers = { ...req.headers, host: `${upstream.hostname}:${upstream.port}` };
  delete headers.connection;
  const p = httpRequest(
    {
      hostname: upstream.hostname,
      port: upstream.port,
      path: pathAndQuery,
      method: req.method,
      headers,
    },
    (up) => {
      res.writeHead(up.statusCode || 502, up.headers);
      up.pipe(res);
    },
  );
  p.on('error', (e) => {
    if (!res.headersSent) {
      res.writeHead(502, { 'content-type': 'application/json; charset=utf-8' });
    }
    res.end(JSON.stringify({ ok: false, error: 'proxy_failed', detail: String(e.message || e) }));
  });
  req.pipe(p);
}

function serveStatic(req, res, pathname) {
  let p = pathname;
  if (p === '/' || p === '') p = '/index.html';
  const full = join(ROOT, normalize(p).replace(/^(\.\.[/\\])+/, ''));
  if (!full.startsWith(ROOT) || !existsSync(full) || !statSync(full).isFile()) {
    res.writeHead(404, { 'content-type': 'text/plain; charset=utf-8' });
    res.end('404 ' + p);
    return;
  }
  const type = MIME[extname(full).toLowerCase()] || 'application/octet-stream';
  res.writeHead(200, { 'content-type': type, 'cache-control': 'no-store' });
  createReadStream(full).pipe(res);
}

createServer((req, res) => {
  try {
    const url = new URL(req.url || '/', 'http://localhost');
    const path = decodeURIComponent(url.pathname);
    const method = (req.method || 'GET').toUpperCase();

    if (path === '/ft/mjpeg' && method === 'GET') {
      const upPath = process.env.FT_PROXY_PATH_MJPEG || '/mjpeg';
      proxy(req, res, FT_UPSTREAM, upPath);
      return;
    }
    if (path === '/ft/frame.jpg' && method === 'GET') {
      const upPath = process.env.FT_PROXY_PATH_FRAME || '/frame.jpg';
      proxy(req, res, FT_UPSTREAM, upPath);
      return;
    }
    if (path.startsWith('/avatar/')) {
      const key = `${method} ${path}`;
      if (!AVATAR_ALLOW.has(key)) {
        res.writeHead(404, { 'content-type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ ok: false, error: 'not_proxied' }));
        return;
      }
      proxy(req, res, CORE_UPSTREAM, path + url.search);
      return;
    }
    if (method !== 'GET' && method !== 'HEAD') {
      res.writeHead(405, { 'content-type': 'text/plain; charset=utf-8' });
      res.end('405');
      return;
    }
    serveStatic(req, res, path);
  } catch (e) {
    res.writeHead(500, { 'content-type': 'text/plain; charset=utf-8' });
    res.end('500 ' + String(e));
  }
}).listen(PORT, '0.0.0.0', () => {
  console.log(`[serve_dist] http://0.0.0.0:${PORT}/  ← ${ROOT}  (ft/avatar proxy on)`);
}).on('error', (e) => {
  console.error(`[serve_dist] 监听失败 ${PORT}: ${e.code || String(e)}`);
  process.exit(1);
});

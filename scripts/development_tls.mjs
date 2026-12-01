// 로컬 개발 게이트웨이 전용 HTTPS 연결.
import fs from 'node:fs';
import http from 'node:http';
import https from 'node:https';

const server = https.createServer({
  cert: fs.readFileSync('/run/development-tls/certificate.pem'),
  key: fs.readFileSync('/run/development-tls/key.pem'),
}, (req, res) => {
  const upstream = http.request({
    hostname: 'gateway',
    port: 3000,
    method: req.method,
    path: req.url,
    headers: req.headers,
  }, (response) => {
    res.writeHead(response.statusCode || 502, response.headers);
    response.pipe(res);
  });
  upstream.on('error', () => {
    if (!res.headersSent) res.writeHead(502, { 'content-type': 'text/plain; charset=utf-8' });
    res.end('연결 대상 서비스를 확인하세요.');
  });
  res.on('close', () => upstream.destroy());
  req.pipe(upstream);
});
server.listen(3000, '0.0.0.0');

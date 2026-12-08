// Static server for agent/demo on 127.0.0.1 only. Serves the WAV set under /__wavs/ (basename only).
import http from "node:http";
import { createReadStream, statSync } from "node:fs";
import path from "node:path";

const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".wav": "audio/wav", ".png": "image/png" };

export function startStaticServer({ demoDir, wavDir, port }) {
  const demoRoot = path.resolve(demoDir);
  const wavRoot = path.resolve(wavDir);
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    let file;
    if (url.pathname.startsWith("/__wavs/")) {
      const name = path.basename(url.pathname.slice("/__wavs/".length));
      if (!name.endsWith(".wav")) return send(res, 404);
      file = path.join(wavRoot, name);
    } else {
      const rel = url.pathname === "/" ? "caller.html" : decodeURIComponent(url.pathname.slice(1));
      file = path.resolve(demoRoot, rel);
      if (!file.startsWith(demoRoot + path.sep)) return send(res, 403);
    }
    let st;
    try { st = statSync(file); } catch { return send(res, 404); }
    if (!st.isFile()) return send(res, 404);
    res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff" });
    createReadStream(file).pipe(res);
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, "127.0.0.1", () => resolve(server));
  });
}

function send(res, code) {
  res.writeHead(code, { "Content-Type": "text/plain" });
  res.end();
}

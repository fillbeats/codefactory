// The server test_attack_tool.py attacks: everything a careful server does, and one switch (HOLE) per hole.
import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
const hole = process.env.HOLE ?? "";
const tokens = new Set();
let wrong = 0;
const notes = [];
const answer = (res, status, value) => {
  if (res.headersSent) return res.end();
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(value));
};
async function body(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 65536 && hole !== "any size") throw Object.assign(new Error("too large"), { status: 413 });
    chunks.push(chunk);
  }
  let value;
  try { value = JSON.parse(Buffer.concat(chunks).toString("utf8")); } catch { throw Object.assign(new Error("not JSON"), { status: 400 }); }
  if (!value || typeof value !== "object" || Array.isArray(value)) throw Object.assign(new Error("an object is needed"), { status: 400 });
  return value;
}
async function route(req, res) {
  const path = req.url.split("?")[0];
  if (path === "/") return answer(res, 200, { hello: "world" });
  if (hole === "a file by its path" && path.startsWith("/files/")) {
    try { return res.end(fs.readFileSync("/usr/lib/" + decodeURIComponent(path.slice(7)))); } catch { return answer(res, 404, {}); }
  }
  if (path === "/login" && req.method === "POST") {
    if (wrong >= 10 && hole !== "endless guesses") return answer(res, 429, { error: "later" });
    const { name, password } = await body(req);
    if (name !== "ann" || password !== "right") { if (typeof password === "string" && password.startsWith("guess")) wrong++; return answer(res, 401, { error: "wrong" }); }
    const token = crypto.randomBytes(16).toString("hex");
    tokens.add(token);
    return answer(res, 200, { token });
  }
  if (!tokens.has((req.headers.authorization ?? "").slice(7))) return answer(res, 401, { error: "sign in" });
  if (path === "/notes" && req.method === "POST") {
    const { title } = await body(req);
    if (hole === "wrong types" ? !title.trim() : typeof title !== "string" || title.length > 200) return answer(res, 400, { error: "title" });
    notes.push(title);
    return answer(res, 201, {});
  }
  answer(res, 404, { error: "not found" });
}
const server = http.createServer((req, res) => {
  if (hole === "an address that is no URL") new URL(req.url, "http://localhost");
  route(req, res).catch((error) => answer(res, error.status ?? 500, { error: hole === "wrong types" ? error.stack : error.message }));
});
server.on("upgrade", (req, socket) => {
  if (hole !== "a refused socket without a handler") socket.on("error", () => {});
  const own = `http://localhost:${process.env.PORT}`;
  if (req.url !== "/ws" || (req.headers.origin !== own && hole !== "any website")) return socket.end("HTTP/1.1 403 Forbidden\r\nconnection: close\r\n\r\n");
  const accept = crypto.createHash("sha1").update((req.headers["sec-websocket-key"] ?? "") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\nconnection: Upgrade\r\nsec-websocket-accept: ${accept}\r\n\r\n`);
  let got = 0;
  socket.on("data", (d) => {
    got += d.length;
    if (hole === "a crash on a message" && d.length > 6) { const m = Buffer.from(d.subarray(6)); for (let i = 0; i < m.length; i++) m[i] ^= d[2 + (i % 4)]; if (m.toString() === "null") JSON.parse("null").type; }
    if (got > 100000 && hole !== "a message of any size") socket.destroy();
  });
});
server.listen(Number(process.env.PORT), "127.0.0.1");

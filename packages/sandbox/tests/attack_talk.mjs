// The chat that test_attack_tool.py attacks: a sign-in, and a WebSocket on which people talk. One switch (HOLE) per hole.
import http from "node:http";
import crypto from "node:crypto";
const hole = process.env.HOLE ?? "";
const people = { ann: "right", bob: "right as well" };
const tokens = new Map(); // token → name
const present = new Set();
let guesses = 0;
const own = `http://localhost:${process.env.PORT}`;
const MAX = hole === "a hundred megabytes" ? 100e6 : 65536;
async function login(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) if ((size += chunk.length) <= 65536) chunks.push(chunk);
  if (size > 65536) return [413, {}];
  let given;
  try { given = Object(JSON.parse(Buffer.concat(chunks).toString("utf8"))); } catch { return [400, {}]; }
  const { name, password } = given;
  if (guesses >= 10) return [429, {}];
  if (typeof password === "string" && password.startsWith("guess")) guesses++;
  if (hole === "names every object has" ? !(name in people) || (Object.hasOwn(people, name) && people[name] !== password)
    : hole === "no password is right" ? people[name] !== password
    : hole === "any true password" ? !Object.hasOwn(people, name) || (password !== true && people[name] !== password)
    : typeof name !== "string" || !Object.hasOwn(people, name) || people[name] !== password) return [401, {}];
  const token = crypto.randomBytes(16).toString("hex");
  tokens.set(token, String(name));
  return [200, { token }];
}
const server = http.createServer(async (req, res) => {
  const [status, value] = req.url === "/login" && req.method === "POST" ? await login(req).catch(() => [400, {}]) : req.url === "/" ? [200, {}] : [404, {}];
  res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(value));
});
function send(socket, value, opcode = 1) {
  const data = Buffer.from(typeof value === "string" ? value : JSON.stringify(value));
  const head = data.length < 126 ? Buffer.from([0x80 | opcode, data.length]) : Buffer.from([0x80 | opcode, 126, data.length >> 8, data.length & 255]);
  if (socket.writable) socket.write(Buffer.concat([head, data]));
}
function hear(socket, me, text) {
  let m;
  try { m = Object(JSON.parse(text)); } catch { return send(socket, { type: "error" }); }
  if (!me.name && hole === "without a sign-in" && m.text) for (const each of present) send(each, { type: "said", from: "", text: m.text });
  if (!me.name) {
    me.name = typeof m.token === "string" ? tokens.get(m.token) : undefined;
    return me.name ? void (present.add(socket), send(socket, { type: "ready", name: me.name })) : socket.destroy();
  }
  if (hole !== "as much as you like" && ++me.said > 100) return socket.destroy();
  if (m.join === true) return void (me.in = true);
  if (typeof m.text !== "string" || m.text.length > 1000 || (!me.in && hole !== "without joining")) return send(socket, { type: "error" });
  const from = hole === "a name of your choice" ? m.from ?? me.name : me.name;
  for (const each of present) send(each, { type: "said", from, text: m.text });
}
server.on("upgrade", (req, socket) => {
  socket.on("error", () => {});
  const origin = req.headers.origin ?? "";
  const mine = hole === "begins like the own address" ? origin.startsWith(own) : hole === "a sandboxed page" ? [own, "null"].includes(origin) : origin === own;
  if (req.url !== "/ws" || !mine) return socket.end("HTTP/1.1 403 Forbidden\r\nconnection: close\r\n\r\n");
  const accept = crypto.createHash("sha1").update((req.headers["sec-websocket-key"] ?? "") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\nconnection: Upgrade\r\nsec-websocket-accept: ${accept}\r\n\r\n`);
  const me = { name: undefined, said: 0 };
  const late = setTimeout(() => !me.name && hole !== "silence" && socket.destroy(), 1000);
  const asks = hole === "silence" && setInterval(() => (me.away ? socket.destroy() : ((me.away = true), send(socket, "", 9))), 3000);
  socket.on("close", () => (clearTimeout(late), clearInterval(asks), present.delete(socket)));
  let got = Buffer.alloc(0);
  let long = 0; // of a message in pieces
  socket.on("data", (d) => {
    if (long) return void ((long += d.length) > MAX && socket.destroy());
    got = Buffer.concat([got, d]);
    while (got.length >= 6) {
      const size = got[1] & 127;
      const at = size === 126 ? 4 : 2;
      const length = size === 126 ? got.readUInt16BE(2) : size;
      if (!(got[1] & 128) || got[0] & 0x70 || size === 127) return void socket.destroy();
      if (!(got[0] & 128)) return void (long = 1);
      if (got.length < at + 4 + length) return;
      const data = Buffer.from(got.subarray(at + 4, at + 4 + length));
      for (let i = 0; i < data.length; i++) data[i] ^= got[at + (i % 4)];
      const opcode = got[0] & 15;
      got = got.subarray(at + 4 + length);
      if (opcode === 10) me.away = false;
      else if (opcode === 1) hear(socket, me, data.toString());
      else return void socket.destroy();
    }
  });
});
server.listen(Number(process.env.PORT), "127.0.0.1");

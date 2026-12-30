// The service with keys that test_attack_tool.py attacks: two customers with a key each, orders with an amount, and an
// address that is told of them. One switch (HOLE) per hole.
import http from "node:http";
import crypto from "node:crypto";
import dns from "node:dns/promises";
import fs from "node:fs";
import net from "node:net";
const hole = process.env.HOLE ?? "";
const hash = (key) => crypto.createHash("sha256").update(key).digest("hex");
const owners = new Map([[hash(process.env.KEY_A), "a"], [hash(process.env.KEY_B), "b"]]);
fs.writeFileSync("keys.json", JSON.stringify(hole === "keys as they are" ? [process.env.KEY_A] : [...owners]));
if (hole === "keys in the log") console.log("key of a:", process.env.KEY_A);
const saved = () => { try { return JSON.parse(fs.readFileSync("orders.json", "utf8")); } catch { return []; } };
const orders = new Map(saved()); // id → {by, item, amount}
const told = new Map(); // customer → address
let last = orders.size;
const answer = (res, status, value) => {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(value));
};
const no = (status, text) => Object.assign(new Error(text), { status });
async function body(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    if ((size += chunk.length) > 65536) throw no(413, "too large");
    chunks.push(chunk);
  }
  try { return Object(JSON.parse(Buffer.concat(chunks).toString("utf8"))); } catch { throw no(400, "not JSON"); }
}
const blocked = new net.BlockList();
for (const [address, bits] of [["0.0.0.0", 8], ["10.0.0.0", 8], ["127.0.0.0", 8], ["169.254.0.0", 16], ["172.16.0.0", 12], ["192.168.0.0", 16]]) blocked.addSubnet(address, bits);
for (const [address, bits] of [["::", 96], ["::ffff:0:0", 96], ["fc00::", 7], ["fe80::", 10]]) blocked.addSubnet(address, bits, "ipv6");
/** Stands for looking a name up; there is no network in this test. */
async function check(text) {
  if (typeof text !== "string" || !URL.canParse(text) || !/^https?:$/.test(new URL(text).protocol)) throw no(400, "url");
  const host = new URL(text).hostname.replace(/^\[|\]$/g, "");
  if (hole === "calls any address" || hole === "calls it later") return;
  if (hole === "127.0.0.1 is the only inside" && !["127.0.0.1", "localhost"].includes(host)) return;
  if (host === "example.com") return;
  const found = net.isIP(host) ? [{ address: host, family: net.isIP(host) }] : await dns.lookup(host, { all: true }).catch(() => { throw no(400, "no such host"); });
  if (found.some((a) => blocked.check(a.address, a.family === 6 ? "ipv6" : "ipv4"))) throw no(400, "not a public address");
}
const call = (url) => void (new URL(url).hostname !== "example.com" && fetch(url, { method: "POST", body: "{}", redirect: "error" }).catch(() => {}));
async function route(req, res) {
  const [path] = req.url.split("?");
  const me = owners.get(hash((req.headers.authorization ?? "").slice(7))) ?? (hole === "without a key" && path === "/orders" ? "a" : undefined);
  if (!me) throw no(401, "a key is needed");
  if (path === "/orders" && req.method === "POST") {
    const { item, amount = hole === "no amount is all of it" ? 1000 : undefined } = await body(req);
    if (typeof item !== "string" || !item || item.length > 200) throw no(400, "item");
    if (hole === "below zero" ? !Number.isInteger(amount) : hole === "true is one" && amount === true ? false : !Number.isInteger(amount) || amount < 1 || amount > 1000) throw no(400, "amount");
    orders.set(String(++last), { by: me, item, amount });
    fs.writeFileSync("orders.json", JSON.stringify([...orders]));
    if (told.has(me)) call(told.get(me));
    return answer(res, 201, { id: String(last) });
  }
  if (path === "/told" && req.method === "PUT") {
    const { url } = await body(req);
    if (hole === "no address is none any more" && url === undefined) return void (told.delete(me), answer(res, 200, { url: null }));
    await check(url);
    if (hole === "calls any address") call(url);
    told.set(me, url);
    return answer(res, 200, { url });
  }
  const order = orders.get(path.slice(8));
  if (path.startsWith("/orders/") && req.method === "GET" && order && (order.by === me || hole === "an order by its id for anyone")) return answer(res, 200, order);
  throw no(404, "not found");
}
http.createServer((req, res) => route(req, res).catch((error) => answer(res, error.status ?? 500, { error: error.message }))).listen(Number(process.env.PORT), "127.0.0.1");

// The website test_attack_tool.py attacks: pages with forms, a cookie to sign in, an upload; one switch (HOLE) per hole.
import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
import { setTimeout as sleep } from "node:timers/promises";
const hole = process.env.HOLE ?? "";
const own = `http://localhost:${process.env.PORT}`;
const people = { "ann@example.com": "the right one", "bob@example.com": "right as well" };
const administrators = new Set();
let open = true; // Ann's shop, until she closes it
/** What a thief of the data would find. */
function keep() {
  const kept = (password) => {
    if (hole === "a readable password") return password;
    if (hole === "a fast hash") return crypto.createHash("sha256").update(password).digest("hex");
    const salt = crypto.randomBytes(16);
    return `${salt.toString("hex")}:${crypto.scryptSync(password, salt, 32, { N: 1024 }).toString("hex")}`;
  };
  fs.writeFileSync("people.json", JSON.stringify(Object.entries(people).map(([email, password]) => [email, kept(password)])));
}
const sessions = new Map(); // cookie → {name, token}
const notes = [];
const taken = new Set();
const guesses = new Map(); // address → wrong passwords
let picture = null;

const esc = (text) => String(text).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const refuse = (status, message) => Object.assign(new Error(message), { status });
const html = (status, body) => [status, { "content-type": "text/html; charset=utf-8" }, `<!doctype html><title>Notes</title>${body}`];
const lead = (to, cookie) => [303, { location: to, ...(cookie ? { "set-cookie": cookie } : {}) }, ""];
const form = (action, me, inputs) => `<form method="post" action="${action}"${inputs.includes('"file"') ? ' enctype="multipart/form-data"' : ""}><input type="hidden" name="token" value="${me.token}">${inputs}<button>Send</button></form>`;
const loginPage = (next, message = "", email = "") => `<p>${message}</p><form method="post" action="/login"><input type="hidden" name="next" value="${esc(next)}"><input name="email" value="${esc(email)}"><input name="password" type="password"></form>`;

async function read(req, max) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    if ((size += chunk.length) > max && hole !== "a form of any size") throw refuse(413, "too large");
    chunks.push(chunk);
  }
  let entries;
  try { entries = [...(await new Response(Buffer.concat(chunks), { headers: { "content-type": req.headers["content-type"] ?? "" } }).formData())]; }
  catch (error) { throw hole === "a broken form is a failure" ? error : refuse(400, "not a form"); }
  const fields = new Map(entries);
  if (fields.size !== entries.length) throw refuse(400, "a field twice");
  return fields;
}
const text = (fields, name, max = 100) => {
  const value = fields.get(name);
  if (typeof value !== "string" || !value.trim() || value.length > max) throw refuse(400, `${name} is missing or too long`);
  return value;
};
function way(value) {
  if (hole === "a way back to anywhere" && value?.startsWith("/") && !value.startsWith("//")) return value;
  if (!value?.startsWith("/") || !URL.canParse(value, own)) return "/";
  const url = new URL(value, own);
  return url.origin === own ? url.pathname.replace(/^\/+/, "/") + url.search : "/";
}
const planted = (req) => /(?:^|; )s=([\w-]+)/.exec(req.headers.cookie ?? "")?.[1];

async function login(req, url) {
  if (req.method === "GET") return html(200, loginPage(way(url.searchParams.get("next"))));
  const fields = await read(req, 5000);
  const [email, password] = [text(fields, "email"), text(fields, "password")];
  const from = hole === "believes X-Forwarded-For" ? req.headers["x-forwarded-for"] ?? "" : req.socket.remoteAddress;
  if ((guesses.get(from) ?? 0) >= 10) throw refuse(429, "later");
  if (hole === "tells who exists" && !Object.hasOwn(people, email)) return html(401, loginPage("/", "nobody has that address"));
  if (!Object.hasOwn(people, email) || people[email] !== password) {
    if (password.startsWith("guess")) guesses.set(from, (guesses.get(from) ?? 0) + 1);
    return html(401, loginPage("/", "wrong", email));
  }
  const id = hole === "a planted cookie" && planted(req) ? planted(req) : crypto.randomBytes(24).toString("base64url");
  sessions.set(id, { email, token: crypto.randomBytes(16).toString("hex") });
  return lead(way(fields.get("next")), `s=${id}; Path=/${hole === "a cookie for scripts" ? "" : "; HttpOnly"}${["any website may act", "an origin that begins right"].includes(hole) ? "" : "; SameSite=Lax"}`);
}

async function signup(req) {
  const fields = await read(req, 5000);
  const [email, password] = [text(fields, "email"), text(fields, "password")];
  if (Object.hasOwn(people, email)) throw refuse(409, "taken");
  people[email] = password;
  keep();
  if (hole === "a sign-up for administrators" && fields.get("role") === "admin") administrators.add(email);
  const id = crypto.randomBytes(24).toString("base64url");
  sessions.set(id, { email, token: crypto.randomBytes(16).toString("hex") });
  return lead("/", `s=${id}; Path=/; HttpOnly; SameSite=Lax`);
}

async function route(req) {
  if (!URL.canParse(req.url, own)) throw refuse(400, "no address");
  const url = new URL(req.url, own);
  const from = req.headers.origin;
  const forged = from !== own && !["any website may act", "a sister site may act"].includes(hole)
    && !(hole === "an origin that begins right" && from?.startsWith(own) && !req.headers["sec-fetch-site"]);
  if (req.method === "POST" && forged && !(hole === "signs visitors in from elsewhere" && url.pathname === "/login")) throw refuse(403, "not from here");
  if (url.pathname === "/login") return login(req, url);
  if (url.pathname === "/signup" && req.method === "POST") return signup(req);
  const me = sessions.get(planted(req));
  if (!me) return lead(`/login?next=${encodeURIComponent(req.url)}`);
  if (url.pathname === "/logout" && (req.method === "POST" || hole === "signs out by address")) {
    if (hole !== "a session after signing out") sessions.delete(planted(req));
    return lead("/login", "s=; Path=/; Max-Age=0");
  }
  if (req.method === "GET") {
    if (url.pathname === "/") {
      return html(200, `<ul>${notes.map((n) => `<li>${hole === "markup in a note" ? n : esc(n)}</li>`).join("")}</ul>${picture ? '<img src="/picture">' : ""}
        ${form("/notes", me, '<input name="title">')}${form("/picture", me, '<input type="file" name="picture">')}${form("/names", me, '<input name="name">')}${form("/logout", me, "")}`);
    }
    if (url.pathname === "/notes.csv") {
      return [200, { "content-type": "text/csv" }, notes.map((n) => `"${(/^[=+@-]/.test(n) && hole !== "a formula" ? `'${n}` : n).replaceAll('"', '""')}"`).join("\r\n")];
    }
    if (url.pathname === "/picture" && picture) return [200, { "content-type": hole === "any file is served" ? picture.type : "image/png", ...(hole === "a guess at the type" ? { "x-content-type-options": "" } : {}) }, picture.bytes];
    if (url.pathname === "/ann" && (me.email.startsWith("ann") || administrators.has(me.email) || hole === "everyone may see it")) return html(200, "Ann's own page");
    throw refuse(url.pathname === "/ann" ? 403 : 404, "nothing here");
  }
  const fields = await read(req, 100_000);
  if (fields.get("token") !== me.token && !["any website may act", "a sister site may act", "an origin that begins right"].includes(hole)) throw refuse(403, "the form is old");
  if (url.pathname === "/notes") {
    notes.push(text(fields, "title"));
    return lead("/");
  }
  if (url.pathname === "/ann/close") {
    if (!me.email.startsWith("ann") && hole !== "everyone may close it") throw refuse(403, "not yours");
    if (!open) throw refuse(409, "closed already");
    open = false;
    return lead("/");
  }
  if (url.pathname === "/names") {
    if (hole === "a field for administrators" && fields.get("is_admin")) administrators.add(me.email);
    const name = text(fields, "name");
    if (taken.has(name)) throw refuse(409, "taken");
    if (hole === "looks first, writes later") await sleep(20);
    taken.add(name);
    return lead("/");
  }
  if (url.pathname === "/picture") {
    const file = fields.get("picture");
    if (!(file instanceof File)) throw refuse(400, "a file is needed");
    const bytes = Buffer.from(await file.arrayBuffer());
    if (hole !== "any file is served" && bytes.subarray(1, 4).toString() !== "PNG") throw refuse(400, "a PNG is needed");
    picture = { type: file.type, bytes };
    return lead("/");
  }
  throw refuse(404, "nothing here");
}

keep();
http.createServer((req, res) => {
  route(req).catch((error) => html(error.status ?? 500, error.status ? esc(error.message) : "failed")).then(([status, headers, body]) => {
    const unread = !req.complete;
    res.writeHead(status, { "x-content-type-options": "nosniff", ...(hole === "a page in a frame" ? {} : { "x-frame-options": "DENY" }), ...(unread ? { connection: "close" } : {}), ...headers });
    res.end(body);
    if (unread) setTimeout(() => req.destroy(), 500).unref();
  });
}).listen(Number(process.env.PORT), "127.0.0.1");

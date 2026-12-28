#!/usr/bin/env node
// cf-attack: send the app you built what an attacker on the internet would, and see whether it holds up.
//
//   cf-attack <port> [options] -- <command ...>
//       Start the app with <command> (PORT is set), attack it on localhost, start it again whenever an attack stopped
//       it, and stop it at the end.
//   cf-attack <port> [options]
//       Attack an app that already runs. Ends at the first attack that stops it.
//
//   --request 'METHOD /path [BODY]'   A request the app understands (repeatable). cf-attack changes it: every field of
//                                     a JSON body, the end of the path, every query value.
//   --login 'METHOD /path BODY'       A sign-in that works. Its token or cookie goes with the other requests.
//   --ws /path                        The app's WebSocket.
//   --say 'TEXT'                      A message its clients send, in order (repeatable). $TOKEN is the login's token.
//   --header 'Name: value'            Goes with every request (repeatable).
//   --cwd DIR    --wait SECONDS       As for cf-live.
//
// Exit code 0: nothing wrong was found (that is not a proof that there is nothing). 1: problems. 2: wrong use.
// It knows nothing about what the app is for: who may see what is for the app's own tests.

import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";

const HOST = "127.0.0.1";
const ANSWER_MS = 5000;
const FOREIGN = "https://attacker.example";
const USAGE = `usage: cf-attack <port> [--request 'POST /path {"json": 1}']... [--login 'POST /login {...}']
                 [--ws /path [--say '{"type": "auth", "token": "$TOKEN"}']...] [--header 'Name: value']...
                 [--cwd DIR] [--wait SECONDS] [-- <command that starts the app>]`;

function fail(message) {
  process.stderr.write(`cf-attack: ${message}\n`);
  process.exit(2);
}

// ------------------------------------------------------------------------------------------------------- arguments

function parseRequest(text) {
  const found = /^\s*([A-Za-z]+)\s+(\/\S*)(?:\s+([\s\S]*))?$/.exec(text);
  if (!found) fail(`cannot read ${JSON.stringify(text)}; write it as 'POST /path {"json": 1}'`);
  let json;
  try {
    json = found[3] === undefined ? undefined : JSON.parse(found[3]);
  } catch {
    json = undefined;
  }
  return { method: found[1].toUpperCase(), path: found[2], body: found[3], json };
}

function parseArguments(argv) {
  const options = { requests: [], headers: [], say: [], login: null, ws: null, cwd: process.cwd(), wait: 60, command: [] };
  const split = argv.indexOf("--");
  if (split >= 0) options.command = argv.slice(split + 1);
  const rest = split >= 0 ? argv.slice(0, split) : argv;
  for (let i = 0; i < rest.length; i++) {
    const name = rest[i];
    const value = () => (++i < rest.length ? rest[i] : fail(`${name} needs a value`));
    if (name === "--request") options.requests.push(parseRequest(value()));
    else if (name === "--login") options.login = parseRequest(value());
    else if (name === "--ws") options.ws = value();
    else if (name === "--say") options.say.push(value());
    else if (name === "--header") options.headers.push(value());
    else if (name === "--cwd") options.cwd = path.resolve(value());
    else if (name === "--wait") options.wait = Number(value());
    else if (/^\d+$/.test(name) && options.port === undefined) options.port = Number(name);
    else if (name === "-h" || name === "--help") {
      process.stdout.write(`${USAGE}\n`);
      process.exit(0);
    } else fail(`unknown argument ${name}\n${USAGE}`);
  }
  if (!options.port || options.port > 65535) fail(`which port does the app listen on?\n${USAGE}`);
  if (options.say.length && !options.ws) fail("--say needs --ws");
  if (options.headers.some((h) => !/^[\w-]+:\s*\S/.test(h) || /[\r\n]/.test(h))) fail("write a header as 'Name: value'");
  return options;
}

const options = parseArguments(process.argv.slice(2));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const short = (value, max = 90) => {
  const text = typeof value === "string" ? value : JSON.stringify(value) ?? "nothing";
  const shown = text.replace(/[^\x20-\x7e]/g, (c) => `\\x${c.codePointAt(0).toString(16).padStart(2, "0")}`);
  return shown.length > max ? `${shown.slice(0, max)}… (${text.length} characters)` : shown;
};

// ------------------------------------------------------------------------------------------------------- what was found

const found = new Map(); // title → { serious, cases: [text], more }
let attacks = 0;

function report(serious, title, text, more = "") {
  const entry = found.get(title) ?? { serious, cases: [], more };
  if (!entry.cases.includes(text)) entry.cases.push(text);
  found.set(title, entry);
}

const TRACES = /Traceback \(most recent call last\)|^\s+at .+\(?.*:\d+:\d+\)?$|File "[^"]+", line \d+|goroutine \d+ \[|\bat [\w.$]+\([\w]+\.java:\d+\)/m;

/** Also one inside JSON, where its line ends are written \\n. */
const TRACE = { test: (text) => TRACES.test(text.replaceAll("\\n", "\n")) };

/** What an answer gives away or admits, whatever the request was. */
function judge(name, answer) {
  if (!answer.status) return;
  if (answer.status >= 500 && answer.status !== 501 && answer.status !== 505) {
    report(true, `Wrong input is answered with ${answer.status}, as if the server had failed (refuse it with a 4xx)`, name);
  }
  if (TRACE.test(answer.body)) report(true, "An answer shows a stack trace", name);
  if (/root:.?:0:0:/.test(answer.body)) report(true, "A file outside the app can be read", name);
}

// ------------------------------------------------------------------------------------------------------- the app

const folder = fs.mkdtempSync(path.join(os.tmpdir(), "cf-attack-"));
const logFile = path.join(folder, "app.log");
let app = null;
let signedIn = { token: "", cookie: "" };

const logTail = (lines = 12) => {
  try {
    return fs.readFileSync(logFile, "utf8").trimEnd().split("\n").slice(-lines).join("\n");
  } catch {
    return "";
  }
};

function stopApp() {
  if (!app) return;
  try {
    process.kill(-app.pid, "SIGKILL");
  } catch {
    /* already gone */
  }
  app = null;
}

async function startApp() {
  const out = fs.openSync(logFile, "a");
  const [file, args] =
    options.command.length === 1 ? ["bash", ["-c", options.command[0]]] : [options.command[0], options.command.slice(1)];
  app = spawn(file, args, {
    cwd: options.cwd, detached: true, stdio: ["ignore", out, out],
    env: { ...process.env, PORT: String(options.port), BROWSER: "none" },
  });
  app.on("error", () => {});
  fs.closeSync(out);
  for (const until = Date.now() + options.wait * 1000; Date.now() < until; await sleep(150)) {
    if (await answers(1000)) return signIn();
    if (app.exitCode !== null) break;
  }
  const log = logTail(25);
  stopApp();
  fail(`the app does not answer on port ${options.port}:\n${log}`);
}

/** The memory of the app's processes in MB, or null where it cannot be read. */
function memory() {
  if (!app || !fs.existsSync("/proc/self/stat")) return null;
  let kb = 0;
  for (const pid of fs.readdirSync("/proc").filter((name) => /^\d+$/.test(name))) {
    try {
      const group = fs.readFileSync(`/proc/${pid}/stat`, "utf8").replace(/^.*\) /s, "").split(" ")[2];
      if (group !== String(app.pid)) continue;
      kb += Number(/VmRSS:\s+(\d+)/.exec(fs.readFileSync(`/proc/${pid}/status`, "utf8"))?.[1] ?? 0);
    } catch {
      /* ended meanwhile */
    }
  }
  return kb / 1024;
}

// ------------------------------------------------------------------------------------------------------- requests

/** Write ``bytes`` as they are and read what comes back. ``then``: "wait" for the answer, or "reset" the connection. */
function exchange(bytes, { ms = ANSWER_MS, then = "wait", from } = {}) {
  return new Promise((resolve) => {
    let got = Buffer.alloc(0);
    let quiet;
    const socket = net.connect({ host: HOST, port: options.port, ...(from ? { localAddress: from } : {}) });
    const done = (refused = false) => {
      clearTimeout(limit);
      clearTimeout(quiet);
      socket.destroy();
      const text = got.toString("latin1");
      const end = text.indexOf("\r\n\r\n");
      resolve({
        status: Number(/^HTTP\/1\.[01] (\d{3})/.exec(text)?.[1] ?? 0),
        head: end < 0 ? text : text.slice(0, end),
        body: end < 0 ? "" : text.slice(end + 4),
        refused,
      });
    };
    const limit = setTimeout(done, ms);
    socket.on("connect", () => {
      socket.write(bytes, () => {
        if (then === "reset") setTimeout(() => (socket.resetAndDestroy(), done()), 30);
      });
    });
    socket.on("data", (chunk) => {
      if (got.length < 512 * 1024) got = Buffer.concat([got, chunk]);
      clearTimeout(quiet);
      quiet = setTimeout(done, 1000);
    });
    socket.on("error", (error) => done(error.code === "ECONNREFUSED"));
    socket.on("close", () => done());
  });
}

function request(method, target, { headers = [], body, signed = true } = {}) {
  const lines = [`${method} ${target} HTTP/1.1`];
  const add = (line) => {
    const name = line.split(":")[0].toLowerCase();
    if (!lines.some((l, i) => i > 0 && l.split(":")[0].toLowerCase() === name)) lines.push(line);
  };
  headers.forEach(add);
  add(`Host: localhost:${options.port}`);
  add("Connection: close");
  options.headers.forEach(add);
  if (signed && signedIn.token) add(`Authorization: Bearer ${signedIn.token}`);
  if (signed && signedIn.cookie) add(`Cookie: ${signedIn.cookie}`);
  const payload = body === undefined ? Buffer.alloc(0) : Buffer.isBuffer(body) ? body : Buffer.from(body);
  if (body !== undefined && !/^(content-length|transfer-encoding):/im.test(lines.join("\n"))) add(`Content-Length: ${payload.length}`);
  return Buffer.concat([Buffer.from(`${lines.join("\r\n")}\r\n\r\n`, "latin1"), payload]);
}

const JSON_TYPE = "Content-Type: application/json";
const answers = async (ms = ANSWER_MS) => (await exchange(request("GET", "/", { signed: false }), { ms })).status > 0;

async function signIn() {
  signedIn = { token: "", cookie: "" };
  if (!options.login) return;
  const { method, path: target, body } = options.login;
  const answer = await exchange(request(method, target, { headers: [JSON_TYPE], body, signed: false }));
  try {
    const text = /^transfer-encoding:\s*chunked/im.test(answer.head) ? answer.body.slice(answer.body.indexOf("{"), answer.body.lastIndexOf("}") + 1) : answer.body;
    const value = JSON.parse(text);
    signedIn.token = String(value.token ?? value.access_token ?? value.accessToken ?? value.jwt ?? value.session ?? "");
  } catch {
    /* a cookie, then */
  }
  signedIn.cookie = [...answer.head.matchAll(/^set-cookie:\s*([^;\r\n]+)/gim)].map((m) => m[1]).join("; ");
  if (answer.status >= 400 || (!signedIn.token && !signedIn.cookie)) {
    const text = short(answer.body, 200);
    stopApp();
    fail(`--login did not sign in: ${method} ${target} was answered with ${answer.status} ${text}`);
  }
}

/** After an attack: does the app still answer? When not, that is the finding, and it is started again. */
async function stillThere(name) {
  attacks++;
  if (await answers()) return;
  await sleep(300);
  if (await answers()) return;
  const ended = app ? app.exitCode !== null || (await exchange(request("GET", "/"), { ms: 500 })).refused : true;
  const log = logTail();
  const cause = log.split("\n").find((line) => /^\S*(Error|Exception|panic|fatal)\b.*/i.test(line.trim()))?.trim().slice(0, 120);
  report(true, `${ended ? "ONE ATTACK STOPS THE SERVER for everyone" : "ONE ATTACK KEEPS THE SERVER from answering anyone"}${cause ? `: ${cause}` : ""}`, name, log);
  if (!options.command.length) return finish("The app no longer runs. Fix this, start it and run cf-attack again.");
  stopApp();
  await sleep(200);
  await startApp();
}

async function attack(name, bytes, how) {
  const answer = await exchange(bytes, how);
  judge(name, answer);
  await stillThere(name);
  return answer;
}

// ------------------------------------------------------------------------------------------------------- the attacks

async function addresses() {
  const targets = [
    "//", "///", "/\\", "/%", "/%zz", "/%00", "/%ff%fe", "/%c0%ae%c0%ae/", "/?", "/?%", "/?a[]=1&a[b]=2&a=%zz", "/?__proto__[x]=1",
    "/__proto__", "/constructor", "/toString", "*", "http://", "http://[", "http://[::1", "//[", "//@", "/:", "/a b", "/;", "/%0d%0aX-Bad:%201",
    `/${"a".repeat(12000)}`, `/?q=${"a".repeat(12000)}`, `/${"a/".repeat(3000)}`,
  ];
  for (const target of targets) await attack(`GET ${short(target)}`, request("GET", target));
  const up = ["../", "..%2f", "%2e%2e/", "..\\", "..%5c", "%2e%2e%2f", "....//"];
  for (const step of up) {
    for (const start of ["/", "/static/", "/public/", "/assets/", "/files/"]) {
      await attack(`GET ${start}${step}…etc/passwd`, request("GET", `${start}${step.repeat(9)}etc/passwd`));
    }
  }
  // Files of the project that no visitor should get.
  for (const name of [".env", ".git/config", ".git/HEAD", ".npmrc", "package.json", "package-lock.json", "pyproject.toml", "requirements.txt", "data/db.json", "database.sqlite"]) {
    const answer = await attack(`GET /${name}`, request("GET", `/${name}`, { signed: false }));
    let real = "";
    try {
      real = fs.readFileSync(path.join(options.cwd, name), "latin1").trim();
    } catch {
      /* the project has none */
    }
    if (answer.status === 200 && real.length > 10 && answer.body.includes(real.slice(0, 200))) {
      const secret = name.startsWith(".") || name.startsWith("data");
      report(secret, secret ? "Anyone can read a private file of the project" : "Anyone can read the project's own files", `GET /${name}`);
    }
  }
}

async function headers() {
  const cases = {
    "a Host that is no host": ["Host: [::1"], "an empty Host": ["Host: "], "a cookie that cannot be decoded": ["Cookie: a=%; b=%zz; __proto__=1; =; ;"],
    "Basic sign-in that is no base64": ["Authorization: Basic %%%"], "Basic sign-in without a colon": ["Authorization: Basic YWJj"],
    "an empty Bearer": ["Authorization: Bearer"], "a Bearer of 6000 characters": [`Authorization: Bearer ${"a".repeat(6000)}`],
    "a Bearer that looks like a token": ["Authorization: Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJhZG1pbiJ9."], "a Bearer in another alphabet": ["Authorization: Bearer \xff\xfe\xe9"],
    "a Range past the end": ["Range: bytes=99999999999-"], "a Range that is none": ["Range: bytes=--,a-b"], "a date that is none": ["If-Modified-Since: yesterday"],
    "an Accept that is none": ["Accept: ;;q=x,"], "an Origin that is none": ["Origin: http://["], "a Referer that is none": ["Referer: http://["],
    "a forged address": ["X-Forwarded-For: ', \"><script>", "X-Forwarded-Host: attacker.example", "X-Forwarded-Proto: x"],
    "an Expect nobody knows": ["Expect: everything"],
  };
  const targets = ["/", ...new Set(options.requests.filter((r) => r.method === "GET").map((r) => r.path))].slice(0, 3);
  for (const [name, lines] of Object.entries(cases)) {
    for (const target of targets) {
      const signed = !lines.some((l) => /^(authorization|cookie)/i.test(l));
      const answer = await attack(`GET ${target} with ${name}`, request("GET", target, { headers: lines, signed }));
      if (/^access-control-allow-origin:\s*(\*|http:\/\/\[)/im.test(answer.head) && /^access-control-allow-credentials:\s*true/im.test(answer.head)) {
        report(true, "Any website may call the app with its visitors' sign-in (CORS with credentials for every origin)", `GET ${target}`);
      }
    }
  }
  const posts = [options.login, ...options.requests].filter((r) => r && r.method !== "GET").slice(0, 4);
  for (const r of posts.length ? posts : [{ method: "POST", path: "/", body: "{}" }]) {
    const what = `${r.method} ${r.path}`;
    const body = r.body ?? "{}";
    const send = (name, lines, bytes, how) => attack(`${what} ${name}`, request(r.method, r.path, { headers: lines, body: bytes }), how);
    await send("with a length that is no number", [JSON_TYPE, "Content-Length: ten"], body);
    await send("with a negative length", [JSON_TYPE, "Content-Length: -5"], body);
    await send("with a length and chunks", [JSON_TYPE, `Content-Length: ${body.length}`, "Transfer-Encoding: chunked"], "0\r\n\r\n");
    await send("with broken chunks", [JSON_TYPE, "Transfer-Encoding: chunked"], "zz\r\nabc\r\n0\r\n\r\n");
    await send("that says gzip and is not", [JSON_TYPE, "Content-Encoding: gzip"], body);
    await send("without a type", [], body);
    await send("as a form without a boundary", ["Content-Type: multipart/form-data"], body);
    await send("as a broken form", ["Content-Type: multipart/form-data; boundary=x"], "--x\r\nContent-Disposition: form-data; name=\"a\"; filename=\"../../a\"\r\n\r\nabc");
    await send("in a character set nobody knows", ["Content-Type: application/json; charset=\"x-none"], body);
    await send("broken off half way", [JSON_TYPE, "Content-Length: 1000"], body.slice(0, 20), { then: "reset" });
  }
  await attack("a connection that is reset during the answer", request("GET", "/"), { then: "reset" });
  await attack("bytes that are no HTTP", Buffer.from("\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03\r\n\r\n", "latin1"), { ms: 1000 });
  await attack("a request of 200 headers", request("GET", "/", { headers: Array.from({ length: 200 }, (_, i) => `X-H${i}: ${i}`) }));
}

const LONG = "a".repeat(1_000_000);
const ODD = [
  null, true, 0, -1, 1e308, 0.1, "", " ", [], [null], {}, { $gt: "" }, { length: 3 }, { toString: 1 }, ["a", "b"], "__proto__", "constructor", "\u0000", "\ud800",
  "' OR '1'='1' --", "../../../../../../etc/passwd", "$(id)`id`", "<script>alert(1)</script>", "%", "%00", "\r\nX-Bad: 1", "{{7*7}}${7*7}", "9".repeat(400), LONG,
];
const WHOLE = ["", " ", "{", "null", "[]", "\"text\"", "1", "{}", "[{}]", "{\"__proto__\":{\"admin\":true}}", "[".repeat(50_000), "{\"a\":".repeat(20_000), "NaN", "{\"a\":1}x"];

/** The JSON object with each of its fields (and those one level down) left out or replaced, one at a time. */
function* changed(object) {
  const places = [];
  for (const [key, value] of Object.entries(object)) {
    places.push([key]);
    if (value && typeof value === "object" && !Array.isArray(value)) for (const inner of Object.keys(value)) places.push([key, inner]);
  }
  for (const place of places.slice(0, 12)) {
    const change = (edit) => {
      const copy = structuredClone(object);
      const parent = place.length === 1 ? copy : copy[place[0]];
      edit(parent, place.at(-1));
      return JSON.stringify(copy);
    };
    yield [`without ${place.join(".")}`, change((parent, key) => delete parent[key]), undefined];
    for (const odd of ODD) yield [`with ${place.join(".")} = ${short(odd, 40)}`, change((parent, key) => (parent[key] = odd)), odd];
  }
}

async function bodies() {
  for (const r of [options.login, ...options.requests].filter(Boolean)) {
    const what = `${r.method} ${r.path}`;
    const signed = r !== options.login;
    const send = (name, body) => attack(`${what} ${name}`, request(r.method, r.path, { headers: [JSON_TYPE], body, signed }));
    if (r.json && typeof r.json === "object" && !Array.isArray(r.json)) {
      for (const body of WHOLE) await send(`with the body ${body === "" ? "empty" : short(body, 40)}`, body);
      await send("with a body that is no UTF-8", Buffer.concat([Buffer.from("{\"a\":\""), Buffer.from([0xff, 0xfe, 0xc0]), Buffer.from("\"}")]));
      for (const [name, body, odd] of changed(r.json)) {
        const answer = await send(name, body);
        if (odd === LONG && answer.status >= 200 && answer.status < 300) {
          report(false, "A text of 1 MB is taken (is there a limit on its length?)", `${what} ${name.split(" = ")[0]}`);
        }
      }
    }
    const [target, query] = r.path.split("?");
    const last = target.replace(/[^/]*$/, "");
    const odd = ["%", "%00", "%ff", "..%2f..%2f..%2f..%2f..%2f..%2fetc%2fpasswd", "__proto__", "constructor", "-1", "NaN", "9".repeat(400), "%27%20OR%201=1", "a".repeat(6000), "%F0%9F%92%A5", "."];
    if (last !== "/" || target === "/") {
      for (const value of odd) {
        const answer = await attack(`${r.method} ${last}${short(value, 40)}`, request(r.method, last + value, { headers: r.body ? [JSON_TYPE] : [], body: r.body, signed }));
        void answer;
      }
    }
    const pairs = (query ?? "").split("&").filter(Boolean);
    for (let i = 0; i < pairs.length && i < 6; i++) {
      const key = pairs[i].split("=")[0];
      for (const value of [...odd, "", "a&" + key + "=b", "(((((((((((((((((((((((((a*)*)*)*)*$", "%5B", "%5C"]) {
        const others = pairs.map((p, j) => (j === i ? `${key}=${value}` : p)).join("&");
        await attack(`${r.method} ${target}?${key}=${short(value, 40)}`, request(r.method, `${target}?${others}`, { headers: r.body ? [JSON_TYPE] : [], body: r.body, signed }));
      }
    }
  }
}

/** A body of 300 MB, sent as fast as it is taken. A server refuses it early or lets it pass by; it does not keep it. */
async function hugeBody() {
  for (const r of [options.login, ...options.requests].filter((r) => r && !["GET", "HEAD", "DELETE"].includes(r.method)).slice(0, 5)) {
    const before = memory();
    let most = 0;
    const size = 300 * 1024 * 1024;
    const status = await new Promise((resolve) => {
      let sent = 0;
      let text = "";
      const socket = net.connect({ host: HOST, port: options.port });
      const limit = setTimeout(() => socket.destroy(), 20_000);
      const chunk = Buffer.alloc(1024 * 1024, "a");
      const push = () => {
        while (sent < size && socket.writable) {
          sent += chunk.length;
          if (sent % (10 * chunk.length) === 0) most = Math.max(most, (memory() ?? 0) - (before ?? 0));
          if (!socket.write(chunk)) return void socket.once("drain", push);
        }
      };
      socket.on("connect", () => {
        const start = r.json && Object.keys(r.json)[0] ? `{${JSON.stringify(Object.keys(r.json)[0])}:"` : "";
        socket.write(request(r.method, r.path, { headers: [r.json ? JSON_TYPE : "Content-Type: application/octet-stream", `Content-Length: ${size + start.length}`], body: start, signed: r !== options.login }));
        push();
      });
      socket.on("data", (d) => {
        text += d.toString("latin1");
        if (/^HTTP\/1\.[01] \d{3}/.test(text)) socket.end();
      });
      socket.on("error", () => {});
      socket.on("close", () => {
        clearTimeout(limit);
        resolve(Number(/^HTTP\/1\.[01] (\d{3})/.exec(text)?.[1] ?? 0));
      });
    });
    const name = `${r.method} ${r.path} with a body of 300 MB`;
    if (before !== null && most > 150) report(true, "The server keeps whatever it is sent in memory (a few such requests stop it): limit the body while reading it", `${name}: ${Math.round(most)} MB more memory`);
    else if (status >= 200 && status < 300) report(false, "A body of 300 MB is taken (is there a limit?)", name);
    await stillThere(name);
  }
}

async function slowClients() {
  const open = (bytes) =>
    new Promise((resolve) => {
      const socket = net.connect({ host: HOST, port: options.port }, () => socket.write(bytes, () => resolve(socket)));
      socket.on("error", () => resolve(socket));
      socket.on("data", () => {});
    });
  const post = options.login ?? options.requests.find((r) => r.method !== "GET") ?? { method: "POST", path: "/" };
  const half = request(post.method, post.path, { headers: [JSON_TYPE, "Content-Length: 100"], body: "{", signed: post !== options.login });
  for (const [count, bytes, name] of [
    [1, Buffer.from("GET / HTTP/1.1\r\nHost: localhost\r\nX-Slow: "), "one client that never finishes its request"],
    [1, half, `one client that never finishes ${post.method} ${post.path}`],
    [150, Buffer.from("GET / HTTP/1.1\r\nHost: localhost\r\nX-Slow: "), "150 clients that never finish their requests"],
  ]) {
    const sockets = await Promise.all(Array.from({ length: count }, () => open(bytes)));
    await sleep(100);
    const fine = await answers();
    sockets.forEach((s) => s.destroy());
    if (!fine) report(true, "SLOW CLIENTS KEEP THE SERVER from answering anyone else (serve each connection on its own)", name);
    await stillThere(name);
  }
}

/** Wrong passwords, all from one address of their own (127.77.x.y), so a limit does not meet the other attacks. */
async function guesses() {
  const login = options.login;
  if (!login?.json || typeof login.json !== "object") return;
  const secret = Object.keys(login.json).find((key) => /pass|pin|secret|code|key/i.test(key));
  if (!secret) return;
  const from = os.platform() === "linux" ? `127.77.${1 + crypto.randomInt(250)}.${1 + crypto.randomInt(250)}` : undefined;
  if (!from) return;
  const seen = [];
  for (let i = 0; i < 6; i++) {
    const tries = Array.from({ length: 10 }, (_, j) =>
      exchange(request(login.method, login.path, { headers: [JSON_TYPE], body: JSON.stringify({ ...login.json, [secret]: `guess-${i}-${j}` }), signed: false }), { from }));
    seen.push(...(await Promise.all(tries)).map((a) => a.status));
  }
  if (seen.some((s) => s >= 200 && s < 300)) report(true, "A wrong password signs in", `${login.method} ${login.path} with a wrong ${secret}`);
  else if (!seen.some((s) => s === 429 || s === 403 || s === 0)) {
    report(false, "Passwords can be guessed without end (60 wrong ones in a row were all answered; limit them per address and per account, with 429)", `${login.method} ${login.path}`);
  }
  await stillThere("60 wrong passwords");
  // The limit may count per account: a fresh start keeps it from the attacks that sign in.
  if (options.command.length) {
    stopApp();
    await sleep(200);
    await startApp();
  }
}

// ------------------------------------------------------------------------------------------------------- WebSocket

function frame(payload, { opcode = 1, fin = true, rsv = 0, masked = true, length } = {}) {
  const data = Buffer.isBuffer(payload) ? payload : Buffer.from(payload);
  const size = length ?? BigInt(data.length);
  const head = [(fin ? 0x80 : 0) | (rsv << 4) | opcode];
  let more = Buffer.alloc(0);
  if (size < 126n) head.push(Number(size));
  else if (size < 65536n) {
    head.push(126);
    more = Buffer.alloc(2);
    more.writeUInt16BE(Number(size));
  } else {
    head.push(127);
    more = Buffer.alloc(8);
    more.writeBigUInt64BE(size);
  }
  if (!masked) return Buffer.concat([Buffer.from(head), more, data]);
  head[1] |= 0x80;
  const mask = crypto.randomBytes(4);
  const hidden = Buffer.from(data);
  for (let i = 0; i < hidden.length; i++) hidden[i] ^= mask[i % 4];
  return Buffer.concat([Buffer.from(head), more, mask, hidden]);
}

class Client {
  text = "";
  status = 0;
  closed = false;

  constructor(target, extra = []) {
    this.ready = new Promise((resolve) => {
      this.socket = net.connect({ host: HOST, port: options.port }, () =>
        this.socket.write(request("GET", target, {
          headers: ["Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Version: 13", `Sec-WebSocket-Key: ${crypto.randomBytes(16).toString("base64")}`, `Origin: http://localhost:${options.port}`]
            .filter((line) => !extra.some((e) => e.split(":")[0] === line.split(":")[0])).concat(extra).filter((line) => !/:\s*$/.test(line)),
        })));
      const limit = setTimeout(resolve, ANSWER_MS);
      this.socket.on("data", (d) => {
        if (this.text.length < 1e6) this.text += d.toString("latin1");
        if (!this.status && this.text.includes("\r\n\r\n")) {
          this.status = Number(/^HTTP\/1\.1 (\d{3})/.exec(this.text)?.[1] ?? 0);
          clearTimeout(limit);
          resolve();
        }
      });
      this.socket.on("error", () => {});
      this.socket.on("close", () => {
        this.closed = true;
        clearTimeout(limit);
        resolve();
      });
    });
  }

  send(bytes) {
    if (!this.closed) this.socket.write(bytes);
  }

  end(reset = false) {
    if (reset && !this.closed) this.socket.resetAndDestroy();
    else this.socket.destroy();
  }
}

async function websocket() {
  if (!options.ws) return;
  const say = options.say.map((text) => text.replaceAll("$TOKEN", () => signedIn.token));
  const again = () => options.say.map((text) => text.replaceAll("$TOKEN", () => signedIn.token));
  let client = new Client(options.ws);
  await client.ready;
  if (client.status !== 101) {
    client.end();
    // A server that wants another Origin is right to refuse this one.
    client = new Client(options.ws, ["Origin: "]);
    await client.ready;
    if (client.status !== 101) return report(false, "The WebSocket could not be opened, so it was not attacked (which Origin does it want? give it with --header 'Origin: …')", `${options.ws} answered ${client.status || "nothing"}`);
  }
  client.end();
  const origin = options.headers.find((h) => /^origin:/i.test(h));
  const mine = origin ? [origin] : [];

  const foreign = new Client(options.ws, [`Origin: ${FOREIGN}`]);
  await foreign.ready;
  if (foreign.status === 101) report(false, "The WebSocket takes connections from pages of any website (check Origin against the app's own address)", `${options.ws} with Origin: ${FOREIGN}`);
  foreign.end();
  await stillThere(`${options.ws} from another website`);

  const upgrades = {
    "an upgrade on another path, then a reset": ["/no-such-path", []], "an upgrade on //, then a reset": ["//", []],
    "an upgrade from another website, then a reset": [options.ws, [`Origin: ${FOREIGN}`]], "an upgrade without a key": [options.ws, ["Sec-WebSocket-Key: "]],
    "an upgrade with a wrong version": [options.ws, ["Sec-WebSocket-Version: 99"]], "an upgrade to nothing known": [options.ws, ["Upgrade: h9"]],
    "an upgrade with a broken extension": [options.ws, ["Sec-WebSocket-Extensions: permessage-deflate; server_max_window_bits=99;;"]],
    "an upgrade with a query that cannot be decoded": [`${options.ws}?token=%zz`, []],
  };
  for (const [name, [target, extra]] of Object.entries(upgrades)) {
    const c = new Client(target, extra);
    c.socket.once("connect", () => setTimeout(() => c.end(true), 20)); // gone while it is being answered
    await sleep(120);
    const d = new Client(target, extra);
    await d.ready;
    d.end(true);
    await sleep(50);
    await stillThere(name);
  }

  const huge = 1n << 40n;
  const frames = {
    "a frame without a mask": frame("{}", { masked: false }), "a frame of an unknown kind": frame("{}", { opcode: 3 }), "a frame with reserved bits": frame("{}", { rsv: 7 }),
    "a frame that says it is 1 TB long": frame("{}", { length: huge }), "a frame with a negative length": frame("{}", { length: 1n << 63n }),
    "a ping of 200 bytes": frame("a".repeat(200), { opcode: 9 }), "a ping in pieces": frame("a", { opcode: 9, fin: false }), "text that is no UTF-8": frame(Buffer.from([0xff, 0xfe, 0xfd])),
    "a rest without a start": frame("a", { opcode: 0 }), "a close with half a code": frame("a", { opcode: 8 }), "a close with a wrong code": frame(Buffer.from([0, 1]), { opcode: 8 }),
    "a binary message": frame(Buffer.from([0, 1, 2, 255]), { opcode: 2 }), "an empty message": frame(""),
    "bytes that are no frame": crypto.randomBytes(500),
  };
  for (const [name, bytes] of Object.entries(frames)) {
    for (const signed of say.length ? [false, true] : [false]) {
      const c = new Client(options.ws, mine);
      await c.ready;
      if (signed) for (const text of again()) c.send(frame(text));
      await sleep(signed ? 60 : 0);
      c.send(bytes);
      await sleep(60);
      c.end(true);
      await sleep(30);
      await stillThere(`${name} on ${options.ws}${signed ? " after the sign-in" : ""}`);
    }
  }

  const texts = [...WHOLE, "{\"type\":null}", "{\"type\":\"__proto__\"}", "{\"type\":\"constructor\"}", "{\"type\":{}}"];
  const send = async (before, name, text) => {
    const c = new Client(options.ws, mine);
    await c.ready;
    for (const earlier of before) c.send(frame(earlier));
    if (before.length) await sleep(40);
    const from = c.text.length;
    c.send(frame(text));
    await sleep(text.length > 100_000 ? 150 : 30);
    const answer = c.text.slice(from);
    if (TRACE.test(answer)) report(true, "An answer shows a stack trace", `${options.ws}: ${name}`);
    c.end();
    await stillThere(`${options.ws}: ${name}`);
  };
  for (const text of texts) await send([], `the message ${short(text, 40)} before any sign-in`, text);
  for (let i = 0; i < say.length; i++) {
    const before = () => again().slice(0, i);
    let value;
    try {
      value = JSON.parse(again()[i]);
    } catch {
      continue;
    }
    if (i > 0) for (const text of texts) await send(before(), `the message ${short(text, 40)} as message ${i + 1}`, text);
    if (value && typeof value === "object" && !Array.isArray(value)) {
      for (const [name, text] of changed(value)) await send(before(), `message ${i + 1} ${name}`, text);
    }
  }

  // Forty megabytes in one message: taken whole, a few of them fill the memory.
  const before = memory();
  const big = new Client(options.ws, mine);
  await big.ready;
  const block = Buffer.alloc(1024 * 1024, "a");
  big.send(frame("a", { fin: false }));
  let most = 0;
  for (let i = 0; i < 200 && !big.closed; i++) {
    big.send(frame(block, { opcode: 0, fin: false }));
    await sleep(2);
    most = Math.max(most, (memory() ?? 0) - (before ?? 0));
  }
  await sleep(300);
  if (!big.closed) report(true, "The WebSocket takes a message of 200 MB (set the largest message, e.g. ws: maxPayload)", `${options.ws}${before === null ? "" : `: ${Math.round(most)} MB more memory`}`);
  big.end();
  await stillThere(`a message of 200 MB on ${options.ws}`);
}

// ------------------------------------------------------------------------------------------------------- the report

function finish(note = "") {
  stopApp();
  fs.rmSync(folder, { recursive: true, force: true });
  const all = [...found.entries()].sort((a, b) => Number(b[1].serious) - Number(a[1].serious));
  const problems = all.filter(([, f]) => f.serious).length;
  const lines = [`cf-attack: ${attacks} attacks on http://localhost:${options.port}: ${problems} problem${problems === 1 ? "" : "s"}${all.length > problems ? `, ${all.length - problems} to look at` : ""}`];
  for (const [title, { serious, cases, more }] of all) {
    lines.push("", `${serious ? "PROBLEM" : "LOOK AT"}  ${title}`, ...cases.slice(0, 6).map((c) => `  - ${c}`));
    if (cases.length > 6) lines.push(`  - and ${cases.length - 6} more like these`);
    if (more) lines.push("  The app's log:", ...more.split("\n").map((l) => `    ${l.slice(0, 300)}`));
  }
  if (!options.requests.length && !options.login) lines.push("", "Only addresses and headers were tried. Give the app's own requests with --request (and --login, --ws) to try those.");
  if (note) lines.push("", note);
  process.stdout.write(`${lines.join("\n")}\n`);
  process.exit(problems ? 1 : 0);
}

for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => (stopApp(), process.exit(130)));
process.on("exit", stopApp);

const running = await answers(1500);
if (options.command.length) {
  if (running) fail(`something answers on port ${options.port} already: stop it (cf-live --stop), take another port, or leave out the command`);
  await startApp();
} else {
  if (!running) fail(`nothing answers on port ${options.port}; give the command that starts the app after --`);
  await signIn();
}
await addresses();
await headers();
await bodies();
await slowClients();
await hugeBody();
await websocket();
await guesses();
finish();

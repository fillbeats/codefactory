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
//                                     the body, the end of the path, every query value. BODY is JSON, or a form as
//                                     name=Ann&age=7; picture=@me.png uploads that file, and @me.zip alone is that
//                                     file as the whole body (any other text is sent as it is). Hidden fields (CSRF tokens)
//                                     are taken from the page the form is on: give that page as a GET --request.
//   --login 'METHOD /path BODY'       A sign-in that works. Its token or cookie goes with the other requests.
//   --other 'METHOD /path BODY'       A second account's sign-in or sign-up: is it refused what belongs to the first?
//                                     A sign-up with $RANDOM in the name is also tried with role=admin and the like.
//   --once 'METHOD /path [BODY]'      A request that may work only once (a booking, a voucher, a name, all the money
//                                     there is): sent twenty times at the same moment (repeatable).
//   --ws /path                        The app's WebSocket.
//   --say 'TEXT'                      A message its clients send, in order (repeatable). $TOKEN is the login's token.
//                                     $RANDOM in a request is another word each time it is sent, $DATE another day
//                                     (2031-05-17): for what works once per name or day. --once keeps one for its 20.
//                                     $ID is what the --login account has just made with a POST --request, by the id in
//                                     its answer or on the pages: --request 'POST /notes {"title": "a"}' --request
//                                     'DELETE /notes/$ID'. With --other it shows whether ids give away what is not theirs.
//   --header 'Name: value'            Goes with every request (repeatable). Without --login, a key in it
//                                     (Authorization, X-Api-Key) is who sends them: they are also tried without it.
//   --other-header 'Name: value'      The key of someone else, as --other is for a --login.
//   --cwd DIR    --wait SECONDS       As for cf-live.
//
// Exit code 0: nothing wrong was found (that is not a proof that there is nothing). 1: problems. 2: wrong use.
// It knows nothing about what the app is for: who may see what is for the app's own tests.

import { spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import zlib from "node:zlib";

const HOSTS = ["127.0.0.1", "::1"];
let host = HOSTS[0]; // where the app answers: one that listens on "localhost" may be on ::1 only
/** A computer with other programs on it: only what this command itself started is attacked. */
const USERS_COMPUTER = Boolean(process.env.CF_ON_USERS_COMPUTER);
const ANSWER_MS = 5000;
const FOREIGN = "https://attacker.example";
const SISTER = "https://other.example.com";
const USAGE = `usage: cf-attack <port> [--request 'POST /path {"json": 1}']... [--login 'POST /login {...}']
                 (a form: --request 'POST /path name=Ann&picture=@me.png')
                 [--other 'POST /login {... a second account}'] [--once 'POST /path ...']...
                 [--ws /path [--say '{"type": "auth", "token": "$TOKEN"}']...] [--header 'Name: value']...
                 (signed in by a key: --header 'Authorization: Bearer …' --other-header 'Authorization: Bearer …')
                 [--cwd DIR] [--wait SECONDS] [-- <command that starts the app>]`;

function fail(message) {
  process.stderr.write(`cf-attack: ${message}\n`);
  process.exit(2);
}

if (Number(process.versions.node.split(".")[0]) < 18) fail(`needs Node 18 or newer (this is ${process.version})`);

// ------------------------------------------------------------------------------------------------------- arguments

let days = crypto.randomInt(3000);
let id = "none"; // what $ID stands for now
const withId = (text) => text.replace(/(?:\$|%24)ID\b/g, encodeURIComponent(id));
/** The text with each $RANDOM and $DATE in it filled in anew, also where a form has encoded the $. */
const fresh = (text) => text.replace(/(?:\$|%24)(RANDOM|DATE)\b/g, (_, name) =>
  name === "RANDOM" ? crypto.randomBytes(5).toString("hex") : new Date(Date.UTC(2031, 0, 1 + days++)).toISOString().slice(0, 10));

/** A header with a key: its name, a word like Bearer, and the key. */
const KEY_LINE = /^([\w-]*(?:authorization|key|token)[\w-]*):\s*([A-Za-z]+\s+)?(\S{8,})\s*$/i;

function parseRequest(text) {
  const found = /^\s*([A-Za-z]+)\s+(\/\S*)(?:\s+([\s\S]*))?$/.exec(text);
  if (!found) fail(`cannot read ${JSON.stringify(text)}; write it as 'POST /path {"json": 1}'`);
  let json;
  try {
    json = found[3] === undefined ? undefined : JSON.parse(found[3]);
  } catch {
    json = undefined;
  }
  const form = json === undefined && /^[^=&\s{["]+=/.test(found[3] ?? "") ? [...new URLSearchParams(found[3])] : undefined;
  return { method: found[1].toUpperCase(), path: found[2], body: found[3], json, form };
}

/** A body that is neither JSON nor a form: a file, mostly. */
const isRaw = (r) => r.body !== undefined && r.json === undefined && !r.form;

function fileFrom(name, cwd) {
  const types = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp", svg: "image/svg+xml", pdf: "application/pdf", csv: "text/csv", txt: "text/plain", zip: "application/zip" };
  try {
    return { name: path.basename(name), type: types[path.extname(name).slice(1).toLowerCase()] ?? "application/octet-stream", bytes: fs.readFileSync(path.resolve(cwd, name)) };
  } catch (error) {
    return fail(`cannot read the file to upload, ${name}: ${error.code}`);
  }
}

function parseArguments(argv) {
  const options = { requests: [], once: [], headers: [], say: [], login: null, other: null, ws: null, cwd: process.cwd(), wait: 60, command: [] };
  const split = argv.indexOf("--");
  if (split >= 0) options.command = argv.slice(split + 1);
  const rest = split >= 0 ? argv.slice(0, split) : argv;
  for (let i = 0; i < rest.length; i++) {
    const name = rest[i];
    const value = () => (++i < rest.length ? rest[i] : fail(`${name} needs a value`));
    if (name === "--request") options.requests.push(parseRequest(value()));
    else if (name === "--login") options.login = parseRequest(fresh(value()));
    else if (name === "--other") options.other = parseRequest(fresh((options.otherText = value())));
    else if (name === "--once") options.once.push(parseRequest(fresh(value())));
    else if (name === "--ws") options.ws = value();
    else if (name === "--say") options.say.push(value());
    else if (name === "--header") options.headers.push(value());
    else if (name === "--other-header") options.otherKey = value();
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
  if (options.other && !options.login) fail("--other needs --login");
  const keys = options.headers.filter((line) => KEY_LINE.test(line) && !/^[\w-]*(csrf|xsrf|idempoten)/i.test(line));
  if (!options.login) options.key = keys.find((line) => /^authorization:/i.test(line)) ?? keys[0];
  if (options.otherKey && !options.key) fail("--other-header needs --header with the key of the first (and no --login)");
  options.headers = options.headers.filter((line) => line !== options.key);
  for (const { form } of [options.login, options.other, ...options.requests, ...options.once].filter((r) => r?.form)) {
    for (const entry of form) if (entry[1].startsWith("@")) entry[1] = fileFrom(entry[1].slice(1), options.cwd);
  }
  for (const r of [...options.requests, ...options.once]) if (isRaw(r) && r.body.startsWith("@")) r.body = fileFrom(r.body.slice(1), options.cwd).bytes;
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

const OWN = `http://localhost:${options.port}`;
/** Origins that begin like the app's own, or have its name in them. */
const LOOKALIKES = [options.port < 6553 ? `${OWN}0` : `${OWN}.attacker.example`, `http://localhost.attacker.example:${options.port}`];
const MARK = "cf7731";
/** Text that runs as code where a page takes it as it is. */
const MARKUP = [`'"><img src=x onerror=${MARK}()>`, `" onfocus=${MARK}() x="`, `' onfocus=${MARK}() x='`, `</title></textarea></script><svg onload=${MARK}()>`];
/** The attacker's website, written so that it looks like a page of this one. */
const ELSEWHERE = [`${FOREIGN}/`, "//attacker.example/", "/\\attacker.example/", "/\t/attacker.example/", "///attacker.example/", "/.//attacker.example/"];

const NAMED = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'" };
const plain = (text) => text.replace(/&(?:#x([0-9a-f]{1,6})|#(\d{1,7})|(\w+));/gi, (all, hex, dec, name) => {
  const code = hex ? parseInt(hex, 16) : dec ? Number(dec) : -1;
  return code >= 0 && code < 0x110000 ? String.fromCodePoint(code) : NAMED[name?.toLowerCase()] ?? all;
});
const INSIDE = `((?:"[^"]*"|'[^']*'|[^'">])*)`; // of a tag, up to its end
function attributes(text) {
  const all = Object.create(null);
  for (const m of text.matchAll(/([^\s"'=<>/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g)) all[m[1].toLowerCase()] ??= plain(m[2] ?? m[3] ?? m[4] ?? "");
  return all;
}
const tags = (html, name) => [...html.matchAll(new RegExp(`<${name}\\b${INSIDE}>`, "gi"))].map((m) => attributes(m[1]));
const isPage = (answer) => /^content-type:\s*(text\/html|application\/xhtml)/im.test(answer.head);

/** Where an answer leads, as a browser reads it; null when nowhere. */
function leadsTo(answer) {
  const to = answer.status >= 300 && answer.status < 400 ? /^location:[ ]*(.*)$/im.exec(answer.head)?.[1] : undefined;
  return to !== undefined && URL.canParse(to.replace(/\r$/, ""), OWN) ? new URL(to.replace(/\r$/, ""), OWN) : null;
}

const XSS = "What people write becomes part of the page and runs there (XSS): escape & < > \" ' wherever text goes into HTML";
/** Does what the attacker wrote run in this page? */
function runs(answer) {
  if (!answer.body.includes(MARK) || !isPage(answer)) return false;
  const shown = answer.body.replace(/<!--[\s\S]*?-->|<(script|style|textarea|title)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, "");
  return tags(shown, "[a-z][a-z0-9]*").some((a) => Object.entries(a).some(([k, v]) => k.startsWith("on") && v.startsWith(MARK)));
}

/** What an answer gives away or admits, whatever the request was. */
function judge(name, answer) {
  if (!answer.status) return;
  if (leadsTo(answer)?.hostname.endsWith("attacker.example")) {
    if (name.endsWith("a forged address")) report(true, "The app believes X-Forwarded-Host, which any visitor can write: build addresses from a setting", name);
    else report(true, "The app sends its visitors on to any website (open redirect): resolve the address with new URL(value, own origin), and go only where the origin is the own one", name);
  }
  if (runs(answer)) report(true, XSS, name);
  if (answer.status >= 500 && answer.status !== 501 && answer.status !== 505) {
    report(true, `Wrong input is answered with ${answer.status}, as if the server had failed (refuse it with a 4xx)`, name);
  }
  if (/^content-type:[^\r\n]*csv/im.test(answer.head) && new RegExp(`(^|[,;\t\n])"?=1\\+${MARK}`).test(answer.body)) {
    report(false, "A cell of the CSV may be a formula someone else wrote, which Excel runs: put a ' before a text that begins with = + - or @", name);
  }
  if (TRACE.test(answer.body)) report(true, "An answer shows a stack trace", name);
  if (/root:.?:0:0:/.test(answer.body)) report(true, "A file outside the app can be read", name);
}

// ------------------------------------------------------------------------------------------------------- the app

const folder = fs.mkdtempSync(path.join(os.tmpdir(), "cf-attack-"));
const logFile = path.join(folder, "app.log");
let app = null;
let starts = 0;
let signedIn = { token: "", cookies: new Map() }; // cookie name → {value, line}
let first = signedIn; // the --login account, whoever is sending now
let proof; // a page only someone who is signed in gets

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

/** Whether anything takes connections on the port: the user's own program does so long before it answers. */
const taken = async () => (await Promise.all(HOSTS.map((host) => new Promise((resolve) => {
  const socket = net.connect({ host, port: options.port });
  const done = (yes) => (socket.destroy(), resolve(yes));
  socket.setTimeout(1000, () => done(true));
  socket.once("connect", () => done(true));
  socket.once("error", () => done(false));
})))).includes(true);

/** Does the app answer, and on which of the two addresses? */
async function answersSomewhere(ms) {
  for (host of HOSTS) if (await answers(ms)) return true;
  host = HOSTS[0];
  return false;
}

/** The processes that listen on the port. One that cannot be told is 0. */
function listeners() {
  if (os.platform() !== "linux") {
    const { stdout } = spawnSync("lsof", ["-nP", `-iTCP:${options.port}`, "-sTCP:LISTEN", "-Fp"], { encoding: "utf8" });
    return [...(stdout ?? "").matchAll(/^p(\d+)$/gm)].map((m) => Number(m[1]));
  }
  const sockets = new Map();
  for (const table of ["/proc/net/tcp", "/proc/net/tcp6"].filter(fs.existsSync)) {
    for (const line of fs.readFileSync(table, "utf8").split("\n").slice(1)) {
      const [, local, , state, , , , , , inode] = line.trim().split(/\s+/);
      if (state === "0A" && parseInt(local.split(":")[1], 16) === options.port) sockets.set(`socket:[${inode}]`, 0);
    }
  }
  for (const pid of fs.readdirSync("/proc").filter((name) => /^\d+$/.test(name))) {
    try {
      for (const fd of fs.readdirSync(`/proc/${pid}/fd`)) {
        const socket = fs.readlinkSync(`/proc/${pid}/fd/${fd}`);
        if (sockets.has(socket)) sockets.set(socket, Number(pid));
      }
    } catch {
      /* ended meanwhile, or another user's */
    }
  }
  return [...sockets.values()];
}

/** The parent and the group of a process; none for one that ended. */
function family(pid) {
  try {
    if (os.platform() === "linux") return fs.readFileSync(`/proc/${pid}/stat`, "utf8").replace(/^.*\) /s, "").split(" ").slice(1, 3).map(Number);
    return spawnSync("ps", ["-o", "ppid=,pgid=", "-p", String(pid)], { encoding: "utf8" }).stdout.trim().split(/\s+/).map(Number);
  } catch {
    return [0, 0];
  }
}

/** Do only the app that this command started, and what it started in turn, listen on the port? */
function isOurs() {
  const ours = (pid) => {
    for (let up = pid, seen = 0; up > 1 && seen < 50; seen++) {
      const [parent, group] = family(up);
      if (up === app.pid || group === app.pid) return true;
      up = parent;
    }
    return false;
  };
  const all = listeners();
  return all.length > 0 && all.every(ours);
}

/** On a user's computer: stop when another program has the port. */
function onlyOurs() {
  if (USERS_COMPUTER && !isOurs()) fail(`what listens on port ${options.port} was not started by this command, and it may be the user's own: leave it alone, and take another port (an app in a container of its own cannot be attacked here)`);
}

async function startApp() {
  const moments = starts++ ? 10 : 0; // for the app that was just stopped to give the port back
  for (let tries = 0; await taken(); tries++) {
    if (tries === moments) fail(`something listens on port ${options.port} already${USERS_COMPUTER ? ", and it may be the user's own: leave it alone and take another port" : ": stop it (cf-live --stop), take another port, or leave out the command"}`);
    await sleep(200);
  }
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
    if (await answersSomewhere(1000)) return onlyOurs(), signIn();
    if (app.exitCode !== null) break;
  }
  const log = logTail(25);
  stopApp();
  fail(`the app does not answer on port ${options.port}:\n${log}`);
}

/** The app's processes, on Linux. */
const appProcesses = () => fs.readdirSync("/proc").filter((name) => {
  try {
    return /^\d+$/.test(name) && fs.readFileSync(`/proc/${name}/stat`, "utf8").replace(/^.*\) /s, "").split(" ")[2] === String(app.pid);
  } catch {
    return false; // ended meanwhile
  }
});

/** The memory of the app's processes in MB, or null where it cannot be read. */
function memory() {
  if (!app || !fs.existsSync("/proc/self/stat")) return null;
  let kb = 0;
  for (const pid of appProcesses()) {
    try {
      kb += Number(/VmRSS:\s+(\d+)/.exec(fs.readFileSync(`/proc/${pid}/status`, "utf8"))?.[1] ?? 0);
    } catch {
      /* ended meanwhile */
    }
  }
  return kb / 1024;
}

// ------------------------------------------------------------------------------------------------------- requests

/** The text of a body that came in chunks. */
function joined(chunks) {
  let text = "";
  for (let at = 0; ; ) {
    const line = chunks.indexOf("\r\n", at);
    const size = line < 0 ? 0 : parseInt(chunks.slice(at, line), 16);
    if (!size) return text;
    text += chunks.slice(line + 2, line + 2 + size);
    at = line + 4 + size;
  }
}

/** Write ``bytes`` as they are and read what comes back. ``then``: "wait" for the answer, "end" what we send, or "reset"
 *  the connection. */
function exchange(bytes, { ms = ANSWER_MS, then = "wait", from } = {}) {
  return new Promise((resolve) => {
    let got = Buffer.alloc(0);
    let quiet;
    const socket = net.connect({ host, port: options.port, ...(from ? { localAddress: from } : {}) });
    const done = (refused = false) => {
      clearTimeout(limit);
      clearTimeout(quiet);
      socket.destroy();
      const text = got.toString("latin1");
      const end = text.indexOf("\r\n\r\n");
      resolve({
        status: Number(/^HTTP\/1\.[01] (\d{3})/.exec(text)?.[1] ?? 0),
        head: end < 0 ? text : text.slice(0, end),
        body: end < 0 ? "" : /^transfer-encoding:\s*chunked/im.test(text.slice(0, end)) ? joined(text.slice(end + 4)) : text.slice(end + 4),
        refused,
      });
    };
    const limit = setTimeout(done, ms);
    socket.on("connect", () => {
      socket.write(bytes, () => {
        if (then === "reset") setTimeout(() => (socket.resetAndDestroy(), done()), 30);
        if (then === "end") socket.end();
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

function request(method, target, { headers = [], body, signed = true, own = true } = {}) {
  const lines = [`${method} ${withId(fresh(target))} HTTP/1.1`];
  const add = (line) => {
    const name = line.split(":")[0].toLowerCase();
    if (!lines.some((l, i) => i > 0 && l.split(":")[0].toLowerCase() === name)) lines.push(line);
  };
  headers.forEach(add);
  add(`Host: localhost:${options.port}`);
  add("Connection: close");
  options.headers.forEach(add);
  if (own && method !== "GET" && method !== "HEAD") ["Sec-Fetch-Site: same-origin", `Origin: ${OWN}`].forEach(add); // as a page of the app itself does
  if (signed && signedIn.key) add(signedIn.key);
  if (signed && signedIn.token) add(`Authorization: Bearer ${signedIn.token}`);
  if (signed && signedIn.cookies.size) add(cookieLine(signedIn.cookies));
  let payload = body === undefined ? Buffer.alloc(0) : Buffer.isBuffer(body) ? body : Buffer.from(body);
  if (/(\$|%24)(RANDOM|DATE|ID)\b/.test(payload.toString("latin1"))) payload = Buffer.from(withId(fresh(payload.toString("latin1"))), "latin1");
  if (body !== undefined && !/^(content-length|transfer-encoding):/im.test(lines.join("\n"))) add(`Content-Length: ${payload.length}`);
  return Buffer.concat([Buffer.from(`${lines.join("\r\n")}\r\n\r\n`, "latin1"), payload]);
}

const JSON_TYPE = "Content-Type: application/json";
const FORM_TYPE = "Content-Type: application/x-www-form-urlencoded";
const RAW_TYPE = "Content-Type: application/octet-stream";
const typeOf = (r) => (r.form ? FORM_TYPE : isRaw(r) ? RAW_TYPE : JSON_TYPE);
const cookieLine = (cookies) => `Cookie: ${[...cookies].map(([name, { value }]) => `${name}=${value}`).join("; ")}`;

function keepCookies(cookies, answer) {
  for (const [, line, name, value] of answer.head.matchAll(/^set-cookie:\s*(([^=;\s]+)=([^;\r\n]*)[^\r\n]*)/gim)) {
    if (value === "" || /;\s*max-age=(0|-\d+)\b/i.test(line)) cookies.delete(name);
    else cookies.set(name, { value, line });
  }
}

/** A form as a browser sends it; a file is {name, type, bytes}. */
function encode(entries, multipart = entries.some(([, v]) => typeof v !== "string")) {
  if (!multipart) return { type: FORM_TYPE, body: Buffer.from(new URLSearchParams(entries).toString()) };
  const boundary = `----cf${crypto.randomBytes(8).toString("hex")}`;
  const parts = entries.flatMap(([key, v]) => [
    Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="${key}"${typeof v === "string" ? "" : `; filename="${v.name}"\r\nContent-Type: ${v.type}`}\r\n\r\n`),
    typeof v === "string" ? Buffer.from(v) : v.bytes, Buffer.from("\r\n"),
  ]);
  return { type: `Content-Type: multipart/form-data; boundary=${boundary}`, body: Buffer.concat([...parts, Buffer.from(`--${boundary}--\r\n`)]) };
}

/** An address of its own (127.x.y.z): a limit per address then only meets the attack that guesses passwords. */
const elsewhere = () => (os.platform() === "linux" && host === HOSTS[0] ? { from: `127.${100 + crypto.randomInt(100)}.${1 + crypto.randomInt(250)}.${1 + crypto.randomInt(250)}` } : {});

const pageOf = new Map(); // request → the address of the page with its form
/** The hidden fields that go with a form (a CSRF token), fresh from the page it is on, and where it is sent. */
async function formOf(r, { page, cookies = signedIn.cookies } = {}) {
  const own = withId(r.path).split("?")[0];
  const gets = options.requests.filter((o) => o.method === "GET").map((o) => o.path);
  const places = page ? [page] : pageOf.has(r) ? [pageOf.get(r)].filter(Boolean) : [own, own.replace(/\/[^/]*$/, "") || "/", ...gets, "/"];
  let any = [];
  for (const place of new Set(places)) {
    const answer = await exchange(request("GET", place, { signed: false, headers: cookies.size ? [cookieLine(cookies)] : [] }));
    if (!isPage(answer)) continue;
    for (const m of answer.body.matchAll(new RegExp(`<form\\b${INSIDE}>([\\s\\S]*?)</form>`, "gi"))) {
      const form = attributes(m[1]);
      const action = new URL(form.action || place, OWN + place);
      if ((form.method || "get").toLowerCase() !== "post") continue;
      const hidden = tags(m[2], "input").filter((i) => i.type === "hidden" && i.name).map((i) => [i.name, i.value ?? ""]);
      keepCookies(cookies, answer);
      if (action.pathname !== own) {
        if (hidden.length) any = hidden; // no page has this form: someone else's token may do
        continue;
      }
      if (!page) pageOf.set(r, place);
      return { target: action.pathname + action.search, hidden, multipart: /multipart/i.test(form.enctype ?? "") };
    }
  }
  if (!page && !any.length && !pageOf.has(r) && (cookies.size || !options.login)) pageOf.set(r, null); // not looked for again
  return { target: r.path, hidden: any, multipart: undefined };
}

/** The request as the app's own page sends it: ``entries`` in place of its fields. */
async function filled(r, entries = r.form, { signed = r !== options.login && r !== options.other, page, headers = [], cookies = signed ? signedIn.cookies : new Map() } = {}) {
  const form = await formOf(r, { page, cookies });
  const all = [...form.hidden.filter(([k]) => !entries.some(([name]) => name === k)), ...entries];
  const { type, body } = encode(all, form.multipart || undefined);
  return request(r.method, form.target, { headers: [...headers, type, ...(!signed && cookies.size ? [cookieLine(cookies)] : [])], body, signed });
}
/** The request just as it was given. */
const asItIs = async (r) => (r.form ? filled(r) : request(r.method, r.path, { headers: r.body ? [typeOf(r)] : [], body: r.body }));

const usesId = (r) => /\$ID\b/.test(`${r.path} ${r.body ?? ""}`);
/** Before a request with $ID: the --login account makes something new, and $ID is that from now on. */
async function made(r) {
  await stay();
  if (!usesId(r)) return;
  const base = r.path.split("/$ID")[0];
  const makers = options.requests.filter((o) => o.method === "POST" && !usesId(o));
  const maker = makers.find((o) => o.path.split("?")[0] === base) ?? makers.find((o) => base.startsWith(o.path.split("?")[0])) ?? makers[0];
  if (!maker) return;
  const person = signedIn;
  signedIn = first;
  const links = async () => {
    const all = new Set();
    for (const target of shownPages().filter((page) => !page.includes("$ID"))) {
      for (const m of (await exchange(request("GET", target))).body.matchAll(/[/"'=]([\w-]{1,64})(?=[/"'?&])/g)) all.add(m[1]);
    }
    return all;
  };
  const before = maker.form ? await links() : new Set();
  const answer = await exchange(await asItIs(maker));
  id = idIn(answer, base) ?? (maker.form ? [...(await links())].filter((word) => !before.has(word) && /\d|-/.test(word))[0] : undefined) ?? id;
  signedIn = person;
}

/** The id in the answer to a request that made something. */
function idIn(answer, base) {
  const to = leadsTo(answer);
  const last = to?.pathname.startsWith(`${base}/`) ? to.pathname.slice(base.length + 1).split("/")[0] : "";
  if (last) return decodeURIComponent(last);
  let value;
  try {
    value = JSON.parse(answer.body);
  } catch {
    return undefined;
  }
  for (const each of [value, ...Object.values(value ?? {})]) {
    const own = each && typeof each === "object" ? each.id ?? each._id ?? each.uuid ?? each.key ?? each.slug : undefined;
    if (typeof own === "string" || typeof own === "number") return String(own);
  }
  return undefined;
}
const answers = async (ms = ANSWER_MS) => (await exchange(request("GET", "/", { signed: false }), { ms })).status > 0;

/** Sign in with ``login``, from a browser that already has ``cookies``; {token, cookies, answer, fine}. */
async function enter(login, cookies = new Map()) {
  const bytes = login.form
    ? await filled(login, login.form, { cookies }) // a site may give out a cookie with the page, which its hidden field belongs to
    : request(login.method, login.path, { headers: [JSON_TYPE, ...(cookies.size ? [cookieLine(cookies)] : [])], body: login.body, signed: false });
  const answer = await exchange(bytes, elsewhere());
  let token = "";
  try {
    const value = JSON.parse(answer.body);
    token = String(value.token ?? value.access_token ?? value.accessToken ?? value.jwt ?? value.session ?? "");
  } catch {
    /* a cookie, then */
  }
  keepCookies(cookies, answer);
  const again = login.form && (answer.status === 200 || leadsTo(answer)?.pathname === login.path.split("?")[0]); // the form again
  return { token, cookies, answer, fine: answer.status > 0 && answer.status < 400 && !again && (token !== "" || cookies.size > 0) };
}

/** The account of --login or --other; without it there is nothing to attack with. */
async function account(option, login) {
  const person = await enter(login);
  if (person.fine) return person;
  const what = `${option} did not sign in${proof ? " again after these attacks, so the rest was not tried" : ""}: ${login.method} ${login.path} was answered with ${person.answer.status} ${short(person.answer.body, 200)}`;
  if (proof) return finish(what);
  stopApp();
  return fail(what);
}

async function signIn() {
  first = signedIn = options.login ? await account("--login", options.login) : { token: "", cookies: new Map(), key: options.key };
}

/** An attack may have signed us out (the app's own POST /logout, a new password): what follows would then prove nothing. */
async function stay() {
  if (!options.login) return;
  if (!proof) proof = await closedPage();
  if (!proof) return;
  const person = signedIn;
  signedIn = first;
  const works = (await exchange(request("GET", proof))).status === 200;
  if (works) return void (signedIn = person);
  const again = await enter(options.login);
  if (again.fine) return void (first = signedIn = again);
  if (!options.command.length) return void (await signIn()); // says why not
  stopApp(); // too many wrong passwords, by now: a fresh start forgets them
  await sleep(200);
  await startApp();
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
    const type = typeOf(r);
    const send = (name, lines, bytes, how) => attack(`${what} ${name}`, request(r.method, r.path, { headers: lines, body: bytes }), how);
    await send("with a length that is no number", [type, "Content-Length: ten"], body);
    await send("with a negative length", [type, "Content-Length: -5"], body);
    await send("with a length and chunks", [type, `Content-Length: ${body.length}`, "Transfer-Encoding: chunked"], "0\r\n\r\n");
    await send("with broken chunks", [type, "Transfer-Encoding: chunked"], "zz\r\nabc\r\n0\r\n\r\n");
    await send("that says gzip and is not", [type, "Content-Encoding: gzip"], body);
    await send("without a type", [], body);
    await send("as a form without a boundary", ["Content-Type: multipart/form-data"], body);
    await send("as a broken form", ["Content-Type: multipart/form-data; boundary=x"], "--x\r\nContent-Disposition: form-data; name=\"a\"; filename=\"../../a\"\r\n\r\nabc");
    await send("in a character set nobody knows", ["Content-Type: application/json; charset=\"x-none"], body);
    await send("broken off half way", [type, "Content-Length: 1000"], body.slice(0, 20), { then: "reset" });
  }
  await attack("a connection that is reset during the answer", request("GET", "/"), { then: "reset" });
  await attack("bytes that are no HTTP", Buffer.from("\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03\r\n\r\n", "latin1"), { ms: 1000 });
  await attack("a request of 200 headers", request("GET", "/", { headers: Array.from({ length: 200 }, (_, i) => `X-H${i}: ${i}`) }));
}

const NO_COUNT = "A number below zero, a part of one or true is taken where a whole number was given: is that meant? (An amount below zero moves money the other way)";
const LEFT_OUT = "A number or an address that is left out, or misspelt, is guessed: is what happens then meant? (No amount must not be taken as all of it, nor no address as none any more, unless that is asked for)";
/** What is dangerous to guess: a number of something, or where to call. A note or a title may well be left out. */
const mustBeGiven = (given) => (Number.isInteger(given) && given > 0) || /^https?:\/\//.test(given);
const LONG = "a".repeat(1_000_000);
const ODD = [
  null, true, 0, -1, 1e308, 0.1, "", " ", [], [null], {}, { $gt: "" }, { length: 3 }, { toString: 1 }, ["a", "b"], "__proto__", "constructor", "\u0000", "\ud800",
  "' OR '1'='1' --", "../../../../../../etc/passwd", "$(id)`id`", "<script>alert(1)</script>", `=1+${MARK}`, ...MARKUP, "%", "%00", "\r\nX-Bad: 1", "{{7*7}}${7*7}", "9".repeat(400), LONG,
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
    const given = place.reduce((value, key) => value[key], object);
    yield [`without ${place.join(".")}`, change((parent, key) => delete parent[key]), undefined, given];
    for (const odd of [MARKUP[0], ...ODD]) yield [`with ${place.join(".")} = ${short(odd, 40)}`, change((parent, key) => (parent[key] = odd)), odd, given];
  }
}

async function bodies() {
  for (const r of [options.login, ...options.requests].filter(Boolean)) {
    const what = `${r.method} ${r.path}`;
    const signed = r !== options.login;
    await made(r);
    const send = (name, body) => attack(`${what} ${name}`, request(r.method, r.path, { headers: [JSON_TYPE], body, signed }), signed ? {} : elsewhere());
    if (r.form) await fields(r, what);
    if (r.json && typeof r.json === "object" && !Array.isArray(r.json)) {
      for (const body of WHOLE) await send(`with the body ${body === "" ? "empty" : short(body, 40)}`, body);
      await send("with a body that is no UTF-8", Buffer.concat([Buffer.from("{\"a\":\""), Buffer.from([0xff, 0xfe, 0xc0]), Buffer.from("\"}")]));
      for (const [name, body, odd, given] of changed(r.json)) {
        const answer = await send(name, body);
        if (odd === LONG && answer.status >= 200 && answer.status < 300) {
          report(false, "A text of 1 MB is taken (is there a limit on its length?)", `${what} ${name.split(" = ")[0]}`);
        }
        if ([-1, 0.1, true].includes(odd) && Number.isInteger(given) && given > 0 && accepted(answer)) report(false, NO_COUNT, `${what} ${name}`);
        if (odd === undefined && mustBeGiven(given) && accepted(answer)) report(false, LEFT_OUT, `${what} ${name}`);
      }
    }
    const [target, query] = r.path.split("?");
    const last = target.replace(/[^/]*$/, "");
    const odd = ["%", "%00", "%ff", "..%2f..%2f..%2f..%2f..%2f..%2fetc%2fpasswd", "__proto__", "constructor", "-1", "NaN", "9".repeat(400), "%27%20OR%201=1", "a".repeat(6000), "%F0%9F%92%A5", "."];
    if (last !== "/" || target === "/") {
      for (const value of odd) {
        const answer = await attack(`${r.method} ${last}${short(value, 40)}`, request(r.method, last + value, { headers: r.body ? [typeOf(r)] : [], body: r.body, signed }));
        void answer;
      }
    }
    const pairs = (query ?? "").split("&").filter(Boolean);
    for (let i = 0; i < pairs.length && i < 6; i++) {
      const key = pairs[i].split("=")[0];
      for (const value of [...odd, "", "a&" + key + "=b", "(((((((((((((((((((((((((a*)*)*)*)*$", "%5B", "%5C", ...[...MARKUP, ...ELSEWHERE].map(encodeURIComponent)]) {
        const others = pairs.map((p, j) => (j === i ? `${key}=${value}` : p)).join("&");
        await attack(`${r.method} ${target}?${key}=${short(value, 40)}`, request(r.method, `${target}?${others}`, { headers: r.body ? [typeOf(r)] : [], body: r.body, signed }));
      }
    }
  }
}

/** The form with each of its fields left out, sent twice or replaced, one at a time; then bodies that are no form. */
async function fields(r, what) {
  const signed = r !== options.login;
  const send = async (name, entries) => attack(`${what} ${name}`, await filled(r, entries), r === options.login ? elsewhere() : {});
  const texts = r.form.filter(([, v]) => typeof v === "string").map(([k]) => k).slice(0, 12);
  const change = (key, value) => r.form.map(([k, v]) => [k, k === key ? value : v]);
  // First: what is taken once may be refused the second time (a booking, a name).
  for (const key of texts) {
    const name = `with ${key} = ${short(MARKUP[0], 40)}`;
    if (!accepted(await send(name, change(key, MARKUP[0])))) continue;
    for (const target of shownPages()) if (runs(await exchange(request("GET", target)))) report(true, XSS, `${what} ${name}, then GET ${target}`);
  }
  for (const key of texts) {
    if (/^[1-9]\d*$/.test(r.form.find(([k]) => k === key)[1])) for (const odd of ["-1", "0.1"]) if (accepted(await send(`with ${key} = ${odd}`, change(key, odd)))) report(false, NO_COUNT, `${what} with ${key} = ${odd}`);
    await send(`without ${key}`, r.form.filter(([k]) => k !== key));
    await send(`with ${key} twice`, [...r.form, [key, "b"]]);
    await send(`with ${key}[] and ${key}[a]`, [...r.form.filter(([k]) => k !== key), [`${key}[]`, "a"], [`${key}[a]`, "b"]]);
    await send(`with a file as ${key}`, change(key, { name: "a.txt", type: "text/plain", bytes: Buffer.from("a") }));
    for (const odd of ODD.filter((v) => typeof v === "string" && v !== LONG)) await send(`with ${key} = ${short(odd, 40)}`, change(key, odd));
    const answer = await send(`with ${key} = 1 MB of text`, change(key, LONG));
    if (answer.status >= 200 && answer.status < 400 && leadsTo(answer)?.pathname !== r.path) report(false, "A text of 1 MB is taken (is there a limit on its length?)", `${what} with ${key}`);
  }
  await send("with the names every object has", [...r.form, ["__proto__", "1"], ["constructor", "1"], ["__proto__[admin]", "1"]]);
  const raw = (name, type, body) => attack(`${what} ${name}`, request(r.method, r.path, { headers: [type], body, signed }));
  for (const body of ["", "&&&===", "%", "a=%zz&b=%e0%a4%a", "=", "[=]", "a[=1", Array.from({ length: 50_000 }, (_, i) => `f${i}=`).join("&")]) await raw(`with the body ${body === "" ? "empty" : short(body, 40)}`, FORM_TYPE, body);
  for (const body of ["null", "[]", "{", "{}"]) await raw(`with the JSON ${body}`, JSON_TYPE, body);
  const whole = encode([...r.form, ["a", "b"]], true);
  const boundary = whole.type.split("boundary=")[1];
  const part = (head, end = `--${boundary}--\r\n`) => Buffer.from(`--${boundary}\r\n${head}\r\n\r\nx\r\n${end}`);
  await raw("as a form of another boundary", "Content-Type: multipart/form-data; boundary=other", whole.body);
  await raw("with half of the form", whole.type, whole.body.subarray(0, Math.floor(whole.body.length / 2)));
  await raw("with a part that has no name", whole.type, part("Content-Disposition: form-data"));
  await raw("with a part that has no headers", whole.type, part(""));
  await raw("with a part that never ends", whole.type, part('Content-Disposition: form-data; name="a"', ""));
  await raw("with 20,000 parts", whole.type, encode(Array.from({ length: 20_000 }, (_, i) => [`f${i}`, "x"]), true).body);
}

/** Pages the app shows, for what an earlier attack left in them. */
const shownPages = () => [...new Set(["/", ...options.requests.filter((r) => r.method === "GET").map((r) => r.path), ...[...pageOf.values()].filter(Boolean)])];

async function afterwards() {
  for (const target of shownPages()) await attack(`GET ${target}, after all that was written`, request("GET", target));
}

/** Files that are no picture, or say they are something else: what the app then serves must never be a page of its own. */
const PAGE = `<!doctype html><script>${MARK}()</script>`;
const SVG = `<svg xmlns="http://www.w3.org/2000/svg" onload="${MARK}()"/>`;

/** What we uploaded, as the app gives it back: would a browser run it as a page of the app? */
function givenBack(served, what) {
  const type = /^content-type:\s*([^;\r\n]*)/im.exec(served.head)?.[1].toLowerCase() ?? "";
  const kept = /^content-disposition:\s*attachment/im.test(served.head) || /^content-security-policy:.*\bsandbox\b(?!.*allow-scripts)/im.test(served.head);
  if (served.status !== 200 || kept || !(served.body.startsWith(PAGE) || served.body.startsWith(SVG) || served.body.endsWith(PAGE))) return;
  if (/html|svg|xml/.test(type) || type === "") report(true, "An uploaded file is served as a page of the site, and its script runs as the visitor: decide by the first bytes what it is, serve only that type with X-Content-Type-Options: nosniff, all else as a download", `${what} is ${type || "without a type"}`);
  else if (!/^x-content-type-options:\s*nosniff/im.test(served.head)) report(false, "Uploaded files are served without X-Content-Type-Options: nosniff, so a browser may decide for itself that one is a web page", what);
}

async function uploads() {
  const page = PAGE;
  const svg = SVG;
  for (const r of options.requests.filter((o) => o.form?.some(([, v]) => typeof v !== "string"))) {
    const [field, real] = r.form.find(([, v]) => typeof v !== "string");
    const what = `${r.method} ${r.path} with ${field} =`;
    const file = (name, type, text, before = Buffer.alloc(0)) => ({ name, type, bytes: Buffer.concat([before, Buffer.from(text)]) });
    const cases = {
      "a web page": file("x.html", "text/html", page), [`a web page that says it is ${real.type}`]: file(real.name, real.type, page),
      "an SVG with a script": file("x.svg", "image/svg+xml", svg), [`an SVG that says it is ${real.type}`]: file(real.name, real.type, svg),
      "the real file and a web page after it, named x.html": file("x.html", "text/html", page, real.bytes),
      "a name that leads out of the folder": file("../../../../../../tmp/cf-attack-escaped", real.type, "", real.bytes),
      "a name of 5000 characters": file("a".repeat(5000), real.type, "", real.bytes), "a name with a zero byte": file("a\u0000.html", real.type, "", real.bytes), "an empty name": file("", real.type, "", real.bytes),
      "no content": file(real.name, real.type, ""), "only its first 20 bytes": file(real.name, real.type, "", real.bytes.subarray(0, 20)),
    };
    fs.rmSync("/tmp/cf-attack-escaped", { force: true });
    for (const [name, value] of Object.entries(cases)) {
      const answer = await attack(`${what} ${name}`, await filled(r, r.form.map(([k, v]) => [k, v === real ? value : v])));
      if (fs.existsSync("/tmp/cf-attack-escaped")) {
        report(true, "An upload writes outside its folder: give stored files a name of your own", `${what} ${name}`);
        fs.rmSync("/tmp/cf-attack-escaped", { force: true });
      }
      if (answer.status >= 400 || !/page|SVG/.test(name)) continue;
      const links = new Set();
      const collect = (text) => { for (const m of text.matchAll(/["'(]((?:https?:\/)?\/[^"'()\s<>\\]+)["')]/g)) if (URL.canParse(plain(m[1]), OWN)) links.add(plain(m[1])); };
      collect(answer.body);
      for (const target of shownPages()) collect((await exchange(request("GET", target))).body);
      for (const link of [...links].map((l) => new URL(l, OWN)).filter((l) => l.host === `localhost:${options.port}`).slice(0, 60)) {
        givenBack(await exchange(request("GET", link.pathname + link.search)), `${what} ${name}: GET ${short(link.pathname, 60)}`);
      }
    }
  }
}

/** Files sent as the whole body, to an address that names them: PUT /files/a.txt. */
async function rawUploads() {
  const seen = new Set();
  for (const r of options.requests.filter((o) => isRaw(o) && /\/[^/?]*\.[^/?]*$/.test(o.path))) {
    const place = r.path.replace(/[^/]*$/, "");
    if (seen.has(place) || seen.size >= 2) continue;
    seen.add(place);
    const send = (name, body, how, lines = []) => attack(`${r.method} ${place}${name}`, request(r.method, place + name, { headers: [RAW_TYPE, ...lines], body }), how);
    for (const [name, body] of [["cf-page.html", PAGE], ["cf-page.svg", SVG]]) {
      if (accepted(await send(name, body))) givenBack(await exchange(request("GET", place + name)), `${r.method} ${place}${name}: GET ${place}${name}`);
    }
    for (const then of ["end", "reset"]) {
      const name = `cf-half-${then}.txt`;
      if (!accepted(await send(name, "a".repeat(2000)))) break;
      await send(name, "b".repeat(1000), { then }, ["Content-Length: 2000"]);
      const now = await exchange(request("GET", place + name));
      if (now.status !== 200 || now.body.startsWith("b")) report(true, "An upload that breaks off half way takes the place of the file that was there: count the bytes, and rename the new file into place when all of them came", `${r.method} ${place}${name}, broken off after half of it`);
    }
  }
}

/** A zip file as an attacker makes one: any names, links, and much more inside than it looks like. */
function zip(entries) {
  const parts = [];
  const list = [];
  let at = 0;
  for (const { name, data, mode = 0o100644 } of entries) {
    const packed = zlib.deflateRawSync(data);
    const text = Buffer.from(name);
    const common = Buffer.alloc(26);
    [[20, 0], [0x800, 2], [8, 4], [0, 6], [0x5a21, 8], [text.length, 22]].forEach(([value, place]) => common.writeUInt16LE(value, place));
    [[zlib.crc32(data), 10], [packed.length, 14], [data.length, 18]].forEach(([value, place]) => common.writeUInt32LE(value, place));
    const tail = Buffer.alloc(14);
    tail.writeUInt32LE((mode << 16) >>> 0, 6);
    tail.writeUInt32LE(at, 10);
    list.push(Buffer.from([0x50, 0x4b, 1, 2, 20, 3]), common, tail, text);
    parts.push(Buffer.from([0x50, 0x4b, 3, 4]), common, text, packed);
    at += 30 + text.length + packed.length;
  }
  const directory = Buffer.concat(list);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  [[entries.length, 8], [entries.length, 10]].forEach(([value, place]) => end.writeUInt16LE(value, place));
  [[directory.length, 12], [at, 16]].forEach(([value, place]) => end.writeUInt32LE(value, place));
  return Buffer.concat([...parts, directory, end]);
}

const ESCAPED = "/tmp/cf-attack-escaped";
/** Zips in the place of one the app takes; then its other requests, one of which may unpack it. */
async function zips() {
  const isZip = (bytes) => Buffer.isBuffer(bytes) && bytes.subarray(0, 4).equals(Buffer.from("PK\x03\x04"));
  const at = options.requests.findIndex((r) => isZip(r.body) || r.form?.some(([, v]) => isZip(v.bytes)));
  if (at < 0) return;
  const r = options.requests[at];
  const text = Buffer.from("cf-attack");
  const linkName = "cf-link.txt";
  const cases = {
    "a file that leads out of its folder": zip([{ name: `${"../".repeat(12)}${ESCAPED.slice(1)}`, data: text }]), "a file with a whole path": zip([{ name: ESCAPED, data: text }]),
    "a link to /etc/passwd": zip([{ name: linkName, data: Buffer.from("/etc/passwd"), mode: 0o120777 }]),
    "a link to /tmp and a file in it": zip([{ name: "cf-dir", data: Buffer.from("/tmp"), mode: 0o120777 }, { name: `cf-dir/${path.basename(ESCAPED)}`, data: text }]),
    "200 MB of zeros": zip([{ name: "cf-zeros.bin", data: Buffer.alloc(200 * 1024 * 1024) }]), "the same name twice": zip([{ name: "a", data: text }, { name: "a", data: text }]),
    "20,000 files": zip(Array.from({ length: 20_000 }, (_, i) => ({ name: `cf-many/${i}`, data: Buffer.alloc(0) }))), "nothing": zip([]), "only its first half": (isZip(r.body) ? r.body : r.form.find(([, v]) => isZip(v.bytes))[1].bytes).subarray(0, 40),
  };
  for (const [name, bytes] of Object.entries(cases)) {
    const what = `${r.method} ${r.path} with a zip of ${name}`;
    fs.rmSync(ESCAPED, { force: true });
    const before = memory();
    let most = 0;
    const watch = setInterval(() => (most = Math.max(most, (memory() ?? 0) - (before ?? 0))), 100);
    await attack(what, r.form ? await filled(r, r.form.map(([k, v]) => [k, isZip(v.bytes) ? { ...v, bytes } : v])) : request(r.method, r.path, { headers: [typeOf(r)], body: bytes }), { ms: 20_000 });
    for (const next of options.requests.slice(at + 1)) {
      if (next.method !== "GET" && next.method !== "DELETE" && !isWayOut(next.path)) await attack(`${what}, then ${next.method} ${next.path}`, await asItIs(next), { ms: 20_000 });
    }
    clearInterval(watch);
    if (fs.existsSync(ESCAPED)) report(true, "Unpacking a zip writes outside its folder: refuse names with .. or a leading /, and links", what);
    const left = [];
    walk((place, stat) => {
      if (/^cf-(link\.txt|dir)$/.test(path.basename(place)) && stat.isSymbolicLink()) left.push([place, "link"]);
      else if (path.basename(place) === "cf-zeros.bin" && stat.size > 100e6) left.push([place, "big"]);
    });
    for (const [place, kind] of left) {
      if (kind === "link") report(true, "Unpacking a zip makes the links in it, and whoever opens one reads any file of the server: refuse them", what);
      else report(true, "A small zip fills the disk: add up what comes out while unpacking, and stop at a limit (the sizes it names itself may be wrong)", `${what} (${short(`${Math.round(bytes.length / 1024)} KB`)})`);
      fs.rmSync(place, { force: true });
    }
    if (before !== null && most > TOO_MUCH_MB) report(true, "A small zip fills the memory: unpack it in pieces, and stop at a limit", `${what}: ${Math.round(most)} MB more memory`);
  }
  fs.rmSync(ESCAPED, { force: true });
  await exchange(await asItIs(r));
}

let second = null; // the --other account, signed in (a sign-up works only once)
const isSignUp = (address) => /sign[-_]?up|regist|join/i.test(address);
const isWayOut = (address) => /(log|sign)[-_]?(out|off)\b/i.test(address);
const doneByOthers = new Set(); // requests; what works once is then used up

/** Requests as someone else sends them: nobody, and another account. Only the author knows which of them that is right for.
 *  Before the owner sends them: a booking that is cancelled already nobody can cancel. */
async function someoneElse() {
  if (!options.login && !options.key) return;
  const people = [[options.key ? "without the key" : "without signing in", { token: "", cookies: new Map() }]];
  if (options.other) people.push(["with the --other account", (second = await account("--other", options.other))]);
  if (options.otherKey) people.push(["with the key of --other-header", (second = { token: "", cookies: new Map(), key: options.otherKey })]);
  for (const [who, person] of people) {
    for (const r of options.requests) {
      const what = `${r.method} ${r.path}`;
      if (isWayOut(r.path)) continue; // everyone's own
      await made(r);
      signedIn = first;
      const mine = r.method === "GET" ? await exchange(request(r.method, r.path)) : null;
      signedIn = person;
      const answer = await attack(`${what} ${who}`, await asItIs(r));
      // A page counts when it is not just the sign-in page, and not the other person's own version of it.
      if (r.method === "GET" ? answer.status === 200 && answer.body === mine.body && r.path !== "/" : accepted(answer) && !isSignUp(r.path)) {
        report(false, `These also work ${who}: is each of them meant for that?`, what);
        doneByOthers.add(r);
      }
    }
  }
  signedIn = first;
}

/** Fields nobody asked for, in what the second account sends: does one of them make it an administrator? */
async function promoted() {
  if (!second) return;
  const opens = async (person, target) => (signedIn = person, (await exchange(request("GET", target))).status === 200);
  const closed = [];
  for (const target of new Set(options.requests.filter((r) => r.method === "GET").map((r) => r.path))) {
    if ((await opens(first, target)) && !(await opens(second, target))) closed.push(target);
  }
  const words = [["role", "admin"], ["roles", "admin"], ["admin", "1"], ["is_admin", "1"], ["isAdmin", "true"], ["user[role]", "admin"]];
  const more = (r) => (r.form ? { ...r, form: [...r.form, ...words] }
    : { ...r, body: JSON.stringify({ ...r.json, role: "admin", roles: ["admin"], admin: true, is_admin: true, isAdmin: true }) });
  const check = async (person, what) => {
    for (const target of closed) {
      if (await opens(person, target)) return report(true, "A field nobody asked for makes someone an administrator: take only the fields you expect, one by one", `${what} with role=admin, admin=1, is_admin=1: then GET ${target} opens`);
    }
  };
  if (closed.length) {
    if (/\$(RANDOM|DATE)/.test(options.otherText)) {
      attacks++;
      const person = await enter(more(parseRequest(fresh(options.otherText))));
      if (person.fine) await check(person, `${options.other.method} ${options.other.path}`);
    }
    for (const r of options.requests.filter((o) => /^(POST|PUT|PATCH)$/.test(o.method) && (o.form?.length || (o.json && typeof o.json === "object" && !Array.isArray(o.json))))) {
      signedIn = second;
      const what = `${r.method} ${r.path}`;
      const changed = more(r);
      await made(r);
      signedIn = second;
      if (pageOf.has(r)) pageOf.set(changed, pageOf.get(r));
      await attack(`${what} with role=admin`, r.form ? await filled(changed) : request(r.method, r.path, { headers: [JSON_TYPE], body: changed.body }));
      await check(second, what);
    }
  }
  signedIn = first;
}

/** A page only someone who is signed in gets, to tell whether a session works. */
async function closedPage() {
  for (const target of shownPages()) {
    if ((await exchange(request("GET", target, { signed: false }))).status !== 200 && (await exchange(request("GET", target))).status === 200) return target;
  }
  return null;
}

/** A session ends with signing out, and one that someone planted before the sign-in is not signed in by it. */
async function sessions() {
  const closed = options.login && (await closedPage());
  if (!closed) return;
  const works = async ({ token, cookies }) => (await exchange(request("GET", closed, { signed: false, headers: [...(token ? [`Authorization: Bearer ${token}`] : []), ...(cookies.size ? [cookieLine(cookies)] : [])] }))).status === 200;
  const copy = (cookies) => new Map(cookies);
  if (signedIn.cookies.size && !signedIn.token) {
    const made = new Map([...signedIn.cookies].map(([name, { value }]) => [name, { value: crypto.randomBytes(64).toString("base64url").slice(0, Math.max(16, Math.min(value.length, 80))), line: "" }]));
    const given = new Map();
    keepCookies(given, await exchange(request("GET", loginPath(), { signed: false })));
    for (const [how, planted] of [["made up", made], ["that the site gave out before", given]]) {
      if (!planted.size) continue;
      attacks++;
      if ((await enter(options.login, copy(planted))).fine && (await works({ cookies: planted }))) {
        report(true, "A cookie that someone planted in a browser is signed in by its owner, and the attacker with it (session fixation): make a new one at each sign-in", `a cookie ${how}`);
      }
    }
  }
  let out = options.requests.find((r) => isWayOut(r.path));
  for (const target of out ? [] : shownPages()) {
    const page = await exchange(request("GET", target));
    const action = tags(page.body, "form").map((f) => f.action).find((a) => a && isWayOut(a)) ?? tags(page.body, "a").map((a) => a.href).find((a) => a && isWayOut(a));
    if (action) out = { method: "POST", path: new URL(action, OWN + target).pathname, form: [] };
    if (out) break;
  }
  if (!out) return;
  attacks++;
  const visitor = await enter(options.login);
  if (!visitor.fine || !(await works(visitor))) return;
  await exchange(request("GET", out.path, { signed: false, headers: [...(visitor.token ? [`Authorization: Bearer ${visitor.token}`] : []), ...(visitor.cookies.size ? [cookieLine(visitor.cookies)] : [])] }));
  if (!(await works(visitor))) {
    report(false, "Opening an address signs people out, so any page with a picture of that address does: take only POST", `GET ${out.path}`);
    return;
  }
  const kept = { token: visitor.token, cookies: copy(visitor.cookies) };
  const owner = signedIn;
  signedIn = visitor;
  const answer = await exchange(out.form ? await filled(out) : request(out.method, out.path, { headers: out.body ? [typeOf(out)] : [], body: out.body }));
  signedIn = owner;
  if (answer.status < 400 && (await works(kept))) report(true, "Signing out leaves the session open: whoever copied the token or cookie goes on (end it on the server)", `${out.method} ${out.path}`);
}

/** Each request just as it was given. One that does not work says nothing about the app, so neither do its attacks. */
async function asGiven() {
  for (const r of options.requests) {
    await made(r);
    const answer = await attack(`${r.method} ${r.path} as given`, await asItIs(r));
    if (doneByOthers.has(r) || (answer.status >= 200 && answer.status < 400 && (!options.login || leadsTo(answer)?.pathname !== loginPath()))) continue;
    const unknown = usesId(r) && id === "none" ? " ($ID is not known: no POST --request was answered with an id)" : "";
    report(false, "These requests do not work as they were given, so the attacks made from them prove little: correct them and run cf-attack again", `${r.method} ${r.path} was answered with ${answer.status}${unknown}`);
  }
}

/** A link that opens for whoever has it: its secret must cover what it opens and until when. */
async function sharedLinks() {
  // A secret: long, and not one word. In hex, in base64, or an id of random letters.
  const SECRET = /[\w+-]{16,}={0,2}/g;
  const isSecret = (part) => /\d/.test(part) && /[a-z]/i.test(part);
  const opened = async (target) => await exchange(request("GET", target, { signed: false }));
  const names = [...new Set(options.requests.flatMap((r) => [r.path.split("?")[0].split("/").pop(), r.path.split("?")[0].split("/").slice(2).join("/")]))].filter((name) => name && !name.includes("$"));
  for (const r of options.requests.filter((o) => o.method === "POST" || o.method === "PUT")) {
    await made(r);
    const answer = await exchange(await asItIs(r));
    const what = `${r.method} ${r.path}`;
    const text = plain(answer.body.replaceAll("\\/", "/"));
    const targets = [...text.matchAll(/["'\s=](?:https?:\/\/[^/\s"'<>]+)?(\/[^\s"'<>\\]+)/g)].map((m) => m[1]).filter((target) => (target.match(SECRET) ?? []).some(isSecret));
    for (const target of new Set(targets.slice(0, 3))) {
      const right = await opened(target);
      if (right.status !== 200 || isPage(right)) continue; // needs a sign-in, or is a page that looks the same for every link
      const other = (secret) => [...secret].map((c) => (/\d/.test(c) ? String((Number(c) + 1) % 10) : /[a-f]/.test(c) ? String.fromCharCode(97 + ((c.charCodeAt(0) - 96) % 6)) : c)).join("");
      const broken = target.replace(SECRET, (part) => (isSecret(part) ? other(part) : part));
      const wrong = await opened(broken);
      attacks++;
      if (wrong.status === 200 && wrong.body === right.body) {
        report(true, "A link opens with a wrong secret in it too", `${what}: GET ${short(broken, 120)}`);
        continue;
      }
      const tries = [];
      const later = target.replace(/(?<![\w%.-])(1\d{9}|1\d{12})(?![\w.-])/g, (time) => String(Number(time) + (time.length > 10 ? 1000 : 1) * 864_000));
      if (later !== target) tries.push(["The end of a link can be put off by changing it: sign the time together with the rest", later]);
      const values = Object.values(Object(r.json)).filter((v) => typeof v === "string" && v.length > 1);
      for (const value of [...new Set(values)].filter((v) => target.includes(v) || target.includes(encodeURIComponent(v)))) {
        for (const name of names.filter((n) => !values.includes(n))) {
          tries.push(["A link for one thing opens another one too: sign the name together with the rest", target.replace(value, () => name).replace(encodeURIComponent(value), () => name)]);
        }
      }
      for (const [title, changed] of tries) {
        attacks++;
        const got = await opened(changed);
        if (got.status === 200 && got.body !== wrong.body) report(true, title, `${what}: GET ${short(changed, 120)}`);
      }
    }
    await stillThere(`changed links of ${what}`);
  }
}

/** What may work once, many times at the same moment. */
async function atOnce() {
  for (const r of options.once) {
    const what = `${r.method} ${r.path}`;
    await made(r);
    const all = await Promise.all(Array.from({ length: 20 }, () => asItIs(r)));
    const answers = await Promise.all(all.map((bytes) => exchange(bytes, { ms: 15_000 })));
    answers.forEach((answer) => judge(`${what}, 20 at the same moment`, answer));
    const taken = answers.filter(accepted).length;
    if (taken > 1) report(true, "What may work once worked several times at the same moment: look and write in one step (a UNIQUE constraint, a transaction, a lock)", `${what}: ${taken} of 20 were accepted`);
    if (taken === 0) report(false, "A request given with --once did not work at all, so nothing is known about it", `${what}: ${[...new Set(answers.map((a) => a.status))].join(", ")}`);
    await stillThere(`${what}, 20 at the same moment`);
  }
}

const loginPath = () => options.login?.path.split("?")[0];
/** Did the app do what it was asked? A page with status 200 may be the form again, with its complaint. */
const accepted = (answer) => (answer.status >= 200 && answer.status < 300 && !isPage(answer)) || (answer.status >= 300 && answer.status < 400 && leadsTo(answer)?.pathname !== loginPath());

/** What other websites can do with the browser of someone who is signed in with a cookie. */
async function otherSites() {
  if (!signedIn.cookies.size || signedIn.token) return;
  const all = [...signedIn.cookies];
  if (!all.some(([, { line }]) => /;\s*httponly/i.test(line))) report(true, "Scripts can read the cookie that signs in: set it with HttpOnly", all.map(([name]) => name).join(", "));
  const goAlong = new Map(all.filter(([, { line }]) => !/;\s*samesite=(lax|strict)/i.test(line)));
  // What the attacker's page can send: a form without the hidden fields, or any text; never application/json.
  const forge = (r, origin, site, cookies) => {
    const { type, body } = r.form ? encode(r.form) : { type: "Content-Type: text/plain", body: r.body };
    // Browsers before 2023 do not say cross-site.
    return request(r.method, r.path, { headers: [`Origin: ${origin}`, ...(site ? [`Sec-Fetch-Site: ${site}`] : []), type, ...(cookies.size ? [cookieLine(cookies)] : [])], body, signed: false, own: false });
  };
  for (const r of options.requests.filter((o) => o.method === "POST")) {
    const what = `${r.method} ${r.path} from a page on`;
    let across = false;
    await made(r);
    for (const origin of goAlong.size ? [FOREIGN, "null", ...LOOKALIKES] : []) {
      if (!accepted(await attack(`${what} ${origin}`, forge(r, origin, origin === FOREIGN ? "cross-site" : "", goAlong)))) continue;
      across = true;
      report(true, "Any website can act for its visitors who are signed in here (CSRF): refuse a POST whose Origin is not the own one, and set the cookie with SameSite=Lax", `${what} ${origin}`);
    }
    if (!across && accepted(await attack(`${what} ${SISTER}`, forge(r, SISTER, "same-site", signedIn.cookies)))) {
      report(false, "A sister site (blog.example.com next to shop.example.com) can act for people who are signed in here: SameSite does not stop it. Refuse a POST whose Origin is not the own one", `${what} a sister site`);
    }
  }
  const visitor = await attack(`${options.login.method} ${options.login.path} from a page on ${FOREIGN}`, forge(options.login, FOREIGN, "cross-site", new Map()));
  if (accepted(visitor) && /^set-cookie:/im.test(visitor.head)) {
    report(false, "Another website can sign its visitor in here, to the attacker's account: check Origin at the sign-in too", `${options.login.method} ${options.login.path}`);
  }
  for (const target of shownPages()) {
    const page = await exchange(request("GET", target));
    if (page.status === 200 && isPage(page) && !/^x-frame-options:\s*(deny|sameorigin)|^content-security-policy:.*frame-ancestors/im.test(page.head)) {
      report(false, "Pages can be shown inside another website, which makes people click there without knowing (send Content-Security-Policy: frame-ancestors 'none')", `GET ${target}`);
    }
  }
}

/** The page someone wanted before signing in, when that is the attacker's. */
async function wayBack() {
  if (!options.login) return;
  const seen = new Set();
  for (const target of shownPages()) {
    const to = leadsTo(await exchange(request("GET", target, { signed: false })));
    const name = to && [...to.searchParams].find(([, v]) => v.startsWith("/") || v.startsWith(OWN))?.[0];
    if (!name || to.origin !== OWN || seen.has(to.pathname + name)) continue;
    seen.add(to.pathname + name);
    for (const place of [...ELSEWHERE, ...MARKUP.map((m) => `/${m}`), "javascript:alert(1)"]) {
      const page = `${to.pathname}?${name}=${encodeURIComponent(place)}`;
      const what = `${to.pathname}?${name}=${short(place, 40)}`;
      await attack(`GET ${what}`, request("GET", page, { signed: false }));
      await attack(`GET ${what}, signed in`, request("GET", page));
      if (options.login.form) await attack(`signing in at ${what}`, await filled(options.login, options.login.form, { page }));
    }
  }
}

const TOO_MUCH_MB = 150;
/** A body of 300 MB, sent as fast as it is taken. A server refuses it early or lets it pass by; it does not keep it. */
async function hugeBody() {
  const all = [options.login, ...options.requests].filter((r) => r && !["GET", "HEAD", "DELETE"].includes(r.method)).slice(0, 5);
  for (const [r, chunked] of all.flatMap((r) => [[r, false], [r, true]])) {
    const before = memory();
    let most = 0;
    const size = 300 * 1024 * 1024;
    const status = await new Promise((resolve) => {
      let sent = 0;
      let text = "";
      const socket = net.connect({ host, port: options.port });
      const limit = setTimeout(() => socket.destroy(), 20_000);
      const chunk = Buffer.alloc(1024 * 1024, "a");
      const push = () => {
        while (sent < size && socket.writable) {
          if (before !== null && most > TOO_MUCH_MB) return void socket.destroy(); // known by now
          sent += chunk.length;
          if (sent % (10 * chunk.length) === 0) most = Math.max(most, (memory() ?? 0) - (before ?? 0));
          if (chunked) socket.write(`${chunk.length.toString(16)}\r\n`);
          if (!socket.write(chunked ? Buffer.concat([chunk, Buffer.from("\r\n")]) : chunk)) return void socket.once("drain", push);
        }
        if (chunked && socket.writable) socket.write("0\r\n\r\n");
      };
      socket.on("connect", () => {
        const upload = r.form?.find(([, v]) => typeof v !== "string");
        const start = upload ? `--b\r\nContent-Disposition: form-data; name="${upload[0]}"; filename="a"\r\n\r\n`
          : r.form ? `${r.form[0]?.[0] ?? "a"}=` : r.json && Object.keys(r.json)[0] ? `{${JSON.stringify(Object.keys(r.json)[0])}:"` : "";
        const type = upload ? "Content-Type: multipart/form-data; boundary=b" : r.form ? FORM_TYPE : r.json ? JSON_TYPE : "Content-Type: application/octet-stream";
        socket.write(request(r.method, r.path, { headers: [type, chunked ? "Transfer-Encoding: chunked" : `Content-Length: ${size + start.length}`], body: chunked ? `${start.length.toString(16)}\r\n${start}\r\n` : start, signed: r !== options.login }));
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
    const name = `${r.method} ${r.path} with a body of 300 MB${chunked ? " in chunks of unknown number" : ""}`;
    if (before !== null && most > TOO_MUCH_MB) report(true, "The server keeps whatever it is sent in memory (a few such requests stop it): limit the body while reading it", `${name}: ${Math.round(most)} MB more memory`);
    else if (status >= 200 && status < 300 && r.body) report(false, "A body of 300 MB is taken (is there a limit?)", name);
    await stillThere(name);
  }
}

async function slowClients() {
  const open = (bytes) =>
    new Promise((resolve) => {
      const socket = net.connect({ host, port: options.port }, () => socket.write(bytes, () => resolve(socket)));
      socket.on("error", () => resolve(socket));
      socket.on("data", () => {});
      setTimeout(() => resolve(socket), 2000); // a full queue: that one waits in vain for minutes
    });
  const post = options.login ?? options.requests.find((r) => r.method !== "GET") ?? { method: "POST", path: "/" };
  const half = request(post.method, post.path, { headers: [typeOf(post), "Content-Length: 100"], body: "{", signed: post !== options.login });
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

/** The sign-in's two fields: who, and the secret; [who, name, secret, word]. */
function signInFields() {
  const login = options.login;
  const values = login?.form?.filter(([, v]) => typeof v === "string") ?? (login?.json && typeof login.json === "object" ? Object.entries(login.json).filter(([, v]) => typeof v === "string") : []);
  const [secret, word] = values.find(([key]) => /pass|pin|secret|code|key/i.test(key)) ?? [];
  const [who, known] = values.find(([key]) => key !== secret) ?? [];
  return [who, known, secret, word];
}

/** Names that no account has but that mean something to the program that looks them up, and secrets that are none. */
async function noAccount() {
  const login = options.login;
  const [who, known, secret, word] = signInFields();
  if (!secret || !who) return;
  const enters = async (given) => {
    const filledIn = (key, value) => (key in given ? given[key] : value);
    if (login.form) return (await enter({ ...login, form: login.form.map(([k, v]) => [k, filledIn(k, v)]).filter(([, v]) => v !== undefined) })).fine;
    return (await enter({ ...login, body: JSON.stringify({ ...login.json, ...given }) })).fine;
  };
  // Where any name is let in, a name is no account.
  const nobody = known.replace(/[a-z0-9]+/i, crypto.randomBytes(16).toString("hex").slice(0, 12));
  if (await enters({ [who]: nobody })) return;
  const names = ["constructor", "__proto__", "toString"];
  const cases = [
    ...names.flatMap((name) => [[{ [who]: name }, `with ${who} = ${name}`], [{ [who]: name, [secret]: undefined }, `with ${who} = ${name}, without ${secret}`]]),
    ...["' OR '1'='1' -- ", `${known}' -- `, "%", "*"].map((name) => [{ [who]: name, [secret]: "x" }, `with ${who} = ${name}`]),
    // What is stored for nobody is nothing, and so is a password that was not sent: the two are equal.
    [{ [who]: nobody, [secret]: undefined }, `with an unknown ${who} and without ${secret}`],
    ...(login.form ? [] : [[{ [who]: nobody, [secret]: null }, `with an unknown ${who} and ${secret} = null`]]),
    [{ [secret]: "' OR '1'='1" }, `with ${secret} = ' OR '1'='1`], [{ [secret]: "" }, `with an empty ${secret}`], [{ [secret]: undefined }, `without ${secret}`],
    ...(login.form ? [] : [null, true, [], [word], { $ne: null }, { length: word.length }].map((odd) => [{ [secret]: odd }, `with ${secret} = ${JSON.stringify(odd)}`])),
    ...(login.form ? [] : [[{ [who]: { $ne: null }, [secret]: { $ne: null } }, `with {"$ne": null} as ${who} and ${secret}`]]),
  ];
  for (const [given, how] of cases) {
    attacks++;
    if (await enters(given)) report(true, "The sign-in lets in who has no account or no password: look a name up in a Map or with Object.hasOwn, give it to SQL as a parameter, and take only text for both", `${login.method} ${login.path} ${how}`);
  }
  await stillThere("sign-ins without an account");
}

/** Does the sign-in tell which accounts exist, by what it says or by how long it takes? */
async function whoExists() {
  const login = options.login;
  const [who, known, secret] = signInFields();
  if (!secret || !who) return;
  const kinds = { known: [], unknown: [] };
  for (let i = 0; i < 5; i++) {
    for (const kind of ["unknown", "known"]) {
      const name = kind === "known" ? known : known.replace(/[a-z0-9]+/i, crypto.randomBytes(16).toString("hex").slice(0, 12));
      const given = { [secret]: `wrong password ${i}`, [who]: name };
      const bytes = login.form ? await filled(login, login.form.map(([k, v]) => [k, given[k] ?? v]))
        : request(login.method, login.path, { headers: [JSON_TYPE], body: JSON.stringify({ ...login.json, ...given }), signed: false });
      const start = performance.now();
      const answer = await exchange(bytes, elsewhere());
      const text = answer.body.replaceAll(name, "").replace(/value="[^"]*"/g, "");
      if (answer.status !== 429) kinds[kind].push({ ms: performance.now() - start, look: `${answer.status} ${text}` });
    }
  }
  attacks++;
  if (!kinds.known.length || !kinds.unknown.length) return;
  const what = `${login.method} ${login.path}`;
  const fastest = (kind) => Math.min(...kinds[kind].map((a) => a.ms));
  if (kinds.known[0].look !== kinds.unknown[0].look) report(false, "The sign-in tells which accounts exist: answer a wrong password and an unknown name with the same status and words", what);
  else if (fastest("known") > 15 && fastest("known") > 3 * fastest("unknown")) report(false, "The sign-in tells which accounts exist by the time it takes: check a password also when the name is unknown", `${what}: ${Math.round(fastest("known"))} ms for a known name, ${Math.round(fastest("unknown"))} ms for another`);
}

const began = Date.now();
/** What a person writes, not the app: a demo password in a test is no finding. */
const SOURCE = /\.([cm]?[jt]sx?|py|go|rb|php|java|kt|rs|cs|sh|md|html?|css|ya?ml|toml|ini|conf)$|\/\.env[^/]*$/i;
/** Everything in the app's folder and in the folders its environment names, and the files it has open. */
function walk(visit) {
  const look = (place, depth) => {
    let stat;
    try {
      stat = fs.lstatSync(place);
      if (stat.isDirectory() && depth > 0) for (const name of fs.readdirSync(place)) if (!/^(node_modules|\.git|\.venv|__pycache__)$/.test(name)) look(path.join(place, name), depth - 1);
    } catch {
      return; // gone, or not ours to read
    }
    visit(place, stat);
  };
  look(fs.realpathSync(options.cwd), 6);
  for (const [name, value] of Object.entries(process.env)) if (/DATA|DB|STORAGE|STATE|UPLOAD/i.test(name) && value.startsWith("/")) look(value, 4);
  if (app && fs.existsSync("/proc/self/fd")) {
    for (const pid of appProcesses()) {
      try {
        for (const fd of fs.readdirSync(`/proc/${pid}/fd`)) look(fs.readlinkSync(`/proc/${pid}/fd/${fd}`), 0);
      } catch {
        /* ended meanwhile */
      }
    }
  }
}

/** The files the app wrote to. */
function dataFiles() {
  const files = new Set();
  walk((place, stat) => {
    if (stat.isFile() && stat.mtimeMs >= began - 1000 && stat.size < 100e6 && files.size < 2000 && !SOURCE.test(place) && !place.startsWith(folder)) files.add(fs.realpathSync(place));
  });
  return [...files];
}

/** Passwords as the app keeps them: whoever gets hold of a copy of its data must not get those too. */
function storedPasswords() {
  const words = new Set();
  for (const r of [options.login, options.other]) {
    const values = r?.form ?? (r?.json && typeof r.json === "object" ? Object.entries(r.json) : []);
    for (const [key, value] of values) if (/pass|secret|pin/i.test(key) && typeof value === "string" && value.length >= 8) words.add(value);
  }
  const keys = [options.key, options.otherKey].filter(Boolean).map((line) => KEY_LINE.exec(line)[3]);
  if (!words.size && !keys.length) return;
  attacks++;
  const log = fs.existsSync(logFile) ? fs.readFileSync(logFile) : Buffer.alloc(0);
  for (const key of keys) if (log.includes(key)) report(true, "Keys are written to the log", "the key of --header or --other-header");
  for (const word of words) if (log.includes(word)) report(true, "Passwords are written to the log", "the password of --login or --other");
  const home = `${fs.realpathSync(options.cwd)}/`;
  for (const file of dataFiles()) {
    const content = fs.readFileSync(file);
    const name = file.startsWith(home) ? file.slice(home.length) : file;
    for (const key of keys) if (content.includes(key)) report(true, "Keys are kept as they are, so a copy of the data opens every account: keep only the SHA-256 of a long random key", name);
    for (const word of words) {
      if (content.includes(word)) report(true, "Passwords are kept as they were typed: keep only a slow hash of each with its own salt (scrypt, argon2, bcrypt)", name);
      for (const kind of ["md5", "sha1", "sha256", "sha512"]) {
        const hash = crypto.createHash(kind).update(word).digest();
        if ([hash, hash.toString("hex"), hash.toString("base64"), hash.toString("base64url")].some((form) => content.includes(form))) {
          report(true, "Passwords are kept as a fast hash without a salt, which gives most of them away within hours: use a slow one with a salt (scrypt, argon2, bcrypt)", `${name}: ${kind}`);
        }
      }
    }
  }
}

/** An address someone gives, for the app to call or to fetch: does it also go to what only the app can reach? */
async function inside() {
  const all = options.requests.flatMap((r) => (r.form ?? Object.entries(r.json && typeof r.json === "object" ? r.json : {})).filter(([, v]) => typeof v === "string" && /^https?:\/\//i.test(v)).map(([key]) => [r, key]));
  if (!all.length) return;
  const called = new Set();
  const service = http.createServer((req, res) => (called.add(req.url), req.resume(), res.end("{}")));
  service.on("connection", (socket) => socket.on("error", () => {}));
  for (const host of ["::", "0.0.0.0"]) if (!service.listening) await new Promise((resolve) => service.once("error", resolve).listen(0, host, resolve));
  const port = service.address()?.port;
  const own = Object.values(os.networkInterfaces()).flat().find((a) => a.family === "IPv4" && !a.internal)?.address;
  const hosts = ["127.0.0.1", "localhost", "127.0.0.2", "0.0.0.0", "[::1]", "[::ffff:127.0.0.1]", "2130706433", "0x7f.1", "localhost.", ...(own ? [own] : [])];
  for (const [r, key] of port ? all : []) {
    const tried = new Map();
    const said = new Set();
    const look = () => {
      for (const [address, what] of tried) {
        if (!called.has(new URL(address).pathname) || said.has(address)) continue;
        said.add(address);
        report(true, "The app calls addresses that only it can reach, for anyone who gives them (SSRF: services inside, the cloud's 169.254.169.254): look the name up, refuse every private address, connect to the one you checked, and follow no redirect without checking again", what);
      }
    };
    for (const host of hosts) {
      const address = `http://${host}:${port}/cf-${crypto.randomBytes(6).toString("hex")}`;
      const what = `${r.method} ${r.path} with ${key} = http://${host}:${port}/`;
      tried.set(address, what);
      await made(r);
      if (!accepted(await attack(what, r.form ? await filled(r, r.form.map(([k, v]) => [k, k === key ? address : v])) : request(r.method, r.path, { headers: [JSON_TYPE], body: JSON.stringify({ ...r.json, [key]: address }) })))) continue;
      // It may be called now, or when something happens.
      for (const o of options.requests) if (o !== r && o.method !== "GET" && o.method !== "DELETE" && !isWayOut(o.path)) await exchange(await asItIs(o));
      for (let i = 0; i < 10 && !called.has(new URL(address).pathname); i++) await sleep(100);
      look();
    }
    await made(r);
    await exchange(await asItIs(r));
    look();
  }
  service.closeAllConnections();
  service.close();
}

/** What was saved with success is still there when the app is killed the moment after. */
async function crash() {
  const shown = options.requests.find((r) => r.method === "GET" && usesId(r));
  if (!shown || !options.command.length) return;
  attacks++;
  await made(shown);
  const there = async () => (await exchange(request("GET", shown.path))).status === 200;
  if (!(await there())) return;
  stopApp();
  await sleep(200);
  await startApp();
  if (!(await there())) report(false, "What was saved a moment before the app is killed is lost, though it had said yes (write it to disk before the answer)", `GET ${shown.path}`);
}

/** A sign-up with the name of someone who has an account already: it must not become the newcomer's. */
async function takenOver() {
  const values = (r) => r?.form ?? (r?.json && typeof r.json === "object" ? Object.entries(r.json) : []);
  const isSecret = (key) => /pass|pin|secret/i.test(key);
  const given = new Map(values(options.login));
  const word = "another password 7731";
  for (const r of [options.other, ...options.requests].filter((o) => o && (isSignUp(o.path) || /account|user/i.test(o.path)) && o.method === "POST")) {
    const names = values(r).map(([key]) => key);
    if (!names.some(isSecret) || !names.some((key) => !isSecret(key) && given.has(key))) continue;
    const changed = values(r).map(([key, value]) => [key, isSecret(key) ? word : given.get(key) ?? value]);
    await attack(`${r.method} ${r.path} with the name of --login`, r.form ? await filled(r, changed, { signed: false }) : request(r.method, r.path, { headers: [JSON_TYPE], body: JSON.stringify(Object.fromEntries(changed)), signed: false }), elsewhere());
    const wanted = values(options.login).map(([key, value]) => [key, isSecret(key) ? word : value]);
    const login = options.login.form ? { ...options.login, form: wanted } : { ...options.login, body: JSON.stringify(Object.fromEntries(wanted)) };
    if ((await enter(login)).fine) {
      report(true, "Signing up with the name of someone who has an account gives it to the newcomer: refuse a name that is taken", `${r.method} ${r.path}`);
      return;
    }
  }
}

/** Wrong passwords, all from one address of their own (127.77.x.y), so a limit does not meet the other attacks. */
async function guesses() {
  const login = options.login;
  const names = login?.form?.map(([k]) => k) ?? (login?.json && typeof login.json === "object" ? Object.keys(login.json) : []);
  const secret = names.find((key) => /pass|pin|secret|code|key/i.test(key));
  if (!secret) return;
  const from = os.platform() === "linux" ? `127.77.${1 + crypto.randomInt(250)}.${1 + crypto.randomInt(250)}` : undefined;
  if (!from) return;
  const seen = [];
  const guess = async (word) => {
    // Each one says it comes from another address, which only a proxy of the app's own could tell.
    const headers = [`X-Forwarded-For: 198.51.100.${1 + crypto.randomInt(250)}`];
    if (!login.form) return exchange(request(login.method, login.path, { headers: [...headers, JSON_TYPE], body: JSON.stringify({ ...login.json, [secret]: word }), signed: false }), { from });
    const answer = await exchange(await filled(login, login.form.map(([k, v]) => [k, k === secret ? word : v]), { headers }), { from });
    return { status: answer.status >= 300 && answer.status < 400 ? (accepted(answer) ? 200 : 401) : answer.status === 200 ? 401 : answer.status };
  };
  for (let i = 0; i < 6; i++) seen.push(...(await Promise.all(Array.from({ length: 10 }, (_, j) => guess(`guess-${i}-${j}`)))).map((a) => a.status));
  if (seen.some((s) => s >= 200 && s < 300)) report(true, "A wrong password signs in", `${login.method} ${login.path} with a wrong ${secret}`);
  else if (!seen.some((s) => s === 429 || s === 403 || s === 0)) {
    report(false, "Passwords can be guessed without end (60 wrong ones in a row were all answered; limit them per address and per account, with 429, and do not believe X-Forwarded-For)", `${login.method} ${login.path}`);
  }
  await stillThere("60 wrong passwords");
  await freshStart();
}

/** A limit may count per account, or for longer than this lasts: started anew, it does not meet the attacks after it. */
async function freshStart() {
  if (!options.command.length) return;
  stopApp();
  await sleep(200);
  await startApp();
}

/** Wrong keys, and then the right one from the same address: an office, or a proxy before the app, is one address for
 *  many people. Only keys too long to be guessed: for a PIN it may be right to refuse the address. */
async function rightKey() {
  if (os.platform() !== "linux") return;
  const from = `127.78.${1 + crypto.randomInt(250)}.${1 + crypto.randomInt(250)}`;
  for (const r of options.requests.filter((o) => o.method === "GET")) {
    await made(r); // the attacks before may have deleted it, or signed us out
    const [, name, scheme = "", key] = options.key ? KEY_LINE.exec(options.key) : ["", "Authorization", "Bearer ", signedIn.token];
    if (key.length < 20) return;
    const start = key.lastIndexOf("_", 12) + 1; // sk_live_…
    const wrong = () => key.slice(0, start) + crypto.randomBytes(key.length).toString("hex").slice(0, key.length - start);
    const ask = async (value) => (await exchange(request("GET", r.path, { signed: false, headers: [`${name}: ${scheme}${value}`] }), { from })).status;
    if ((await ask(key)) !== 200 || (await ask(wrong())) < 400) continue;
    for (let i = 0; i < 5; i++) await Promise.all(Array.from({ length: 10 }, () => ask(wrong())));
    const status = await ask(key);
    if (status >= 400) {
      report(true, "The right key is refused after wrong ones from the same address, which many people share (an office, a proxy before the app): one of them locks all out. A long random key cannot be guessed and needs no limit; if there is one, look at the key first and refuse only wrong ones", `GET ${r.path} with the right key was answered with ${status} after 50 wrong ones`);
    }
    await stillThere("50 wrong keys");
    return freshStart();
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
  pongs = 0;

  /** What the server sent, frame by frame. */
  get frames() {
    const all = [];
    const size = (from, count) => [...this.text.slice(from, from + count)].reduce((n, c) => n * 256 + c.charCodeAt(0), 0);
    for (let at = this.text.indexOf("\r\n\r\n") + 4; this.status === 101 && at >= 4 && at + 2 <= this.text.length; ) {
      const opcode = this.text.charCodeAt(at) & 15;
      const said = this.text.charCodeAt(at + 1) & 127;
      const more = said === 126 ? 2 : said === 127 ? 8 : 0;
      const length = more ? size(at + 2, more) : said;
      at += 2 + more;
      if (at + length > this.text.length) break;
      all.push({ opcode, text: Buffer.from(this.text.slice(at, at + length), "latin1").toString() });
      at += length;
    }
    return all;
  }

  get said() {
    return this.frames.filter((f) => f.opcode === 1).map((f) => f.text);
  }

  /** The server ended it, or said that it does. */
  get over() {
    return this.closed || this.frames.some((f) => f.opcode === 8);
  }

  constructor(target, extra = []) {
    this.ready = new Promise((resolve) => {
      this.socket = net.connect({ host, port: options.port }, () =>
        this.socket.write(request("GET", target, {
          headers: ["Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Version: 13", `Sec-WebSocket-Key: ${crypto.randomBytes(16).toString("base64")}`, `Origin: http://localhost:${options.port}`]
            .filter((line) => !extra.some((e) => e.split(":")[0] === line.split(":")[0])).concat(extra).filter((line) => !/:\s*$/.test(line)),
        })));
      const limit = setTimeout(resolve, ANSWER_MS);
      this.socket.on("data", (d) => {
        if (this.text.length < 1e7) this.text += d.toString("latin1");
        if (this.status === 101 && this.text.length < 1e5) {
          // As any client does: a server that asks whether we are still there must not take us for gone.
          const pings = this.frames.filter((f) => f.opcode === 9);
          for (const { text } of pings.slice(this.pongs)) this.send(frame(text, { opcode: 10 }));
          this.pongs = pings.length;
        }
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
  const own = origin?.replace(/^origin:\s*/i, "").trim() ?? OWN;
  for (const alike of foreign.status === 101 ? [] : [`${own}.attacker.example`, ...(own === OWN ? LOOKALIKES : []), own.replace("://", "://attacker-"), "null"]) {
    const c = new Client(options.ws, [`Origin: ${alike}`]);
    await c.ready;
    if (c.status === 101) report(false, "The WebSocket takes connections from websites whose address only looks like the app's own: compare the whole Origin with ===, not its beginning or a part of it", `${options.ws} with Origin: ${alike}`);
    c.end();
    await stillThere(`${options.ws} with Origin: ${alike}`);
  }
  const signsIn = options.say.some((text) => text.includes("$TOKEN"));
  const silent = signsIn ? new Client(options.ws, mine) : null;
  const silentSince = Date.now();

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

  await asSomeoneElse(again, mine);
  await withoutAStep(again, mine);
  await flood(again, mine);

  // One message without an end: taken whole, a few of them fill the memory.
  const before = memory();
  const big = new Client(options.ws, mine);
  await big.ready;
  const block = Buffer.alloc(1024 * 1024, "a");
  big.send(frame("a", { fin: false }));
  let most = 0;
  let taken = 0; // MB
  for (; taken < 200 && !big.over; taken++) {
    await Promise.race([new Promise((resolve) => big.socket.write(frame(block, { opcode: 0, fin: false }), resolve)), sleep(2000)]);
    await sleep(2);
    most = Math.max(most, (memory() ?? 0) - (before ?? 0));
  }
  await sleep(300);
  const memoryUsed = before === null ? "" : `: ${Math.round(most)} MB more memory`;
  if (!big.over) report(true, "The WebSocket takes a message of 200 MB (set the largest message, e.g. ws: maxPayload)", `${options.ws}${memoryUsed}`);
  else if (taken > 32) report(false, "The WebSocket takes very large messages, and each is kept in memory until it is whole: set the largest one to what the app needs, e.g. ws: maxPayload", `${options.ws}: refused only after about ${taken} MB${memoryUsed}`);
  big.end();
  await stillThere(`a message of 200 MB on ${options.ws}`);

  if (silent) {
    while (!silent.over && Date.now() - silentSince < 35_000) await sleep(500);
    if (!silent.over) report(false, "A WebSocket on which nobody signs in stays open: opening them costs nothing and each takes a place. Close one that has not signed in after some seconds", `${options.ws}: still open after ${Math.round((Date.now() - silentSince) / 1000)} seconds of silence`);
    silent.end();
  }
}

/** A connection on which the messages before the ``i``th were sent. */
async function upTo(i, again, mine) {
  const c = new Client(options.ws, mine);
  await c.ready;
  for (const text of again().slice(0, i)) {
    c.send(frame(text));
    await sleep(40);
  }
  await sleep(60);
  return c;
}

/** Every value of these keys in a message, one level down too. */
const NAMES = ["from", "name", "user", "username", "userName", "sender", "author", "userId", "user_id", "nick", "nickname"];
function namesIn(text) {
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    return [];
  }
  const levels = [value, ...Object.values(value ?? {})].filter((v) => v && typeof v === "object" && !Array.isArray(v));
  return levels.flatMap((o) => NAMES.filter((key) => key in o).map((key) => [key, o[key]]));
}

/** Messages that also say who they are from: the server knows that from the sign-in, and must not believe it. */
async function asSomeoneElse(again, mine) {
  for (let i = 1; i < options.say.length; i++) {
    let value;
    try {
      value = JSON.parse(again()[i]);
    } catch {
      continue;
    }
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    const c = await upTo(i, again, mine);
    let from = c.said.length;
    c.send(frame(JSON.stringify(value)));
    await sleep(100);
    const usual = new Set(c.said.slice(from).flatMap(namesIn).map(([key]) => key));
    from = c.said.length;
    const extra = Object.fromEntries(NAMES.filter((key) => !(key in value)).map((key) => [key, "cf-someone"]));
    c.send(frame(JSON.stringify({ ...value, ...extra })));
    await sleep(100);
    const taken = c.said.slice(from).flatMap(namesIn).find(([key, v]) => v === "cf-someone" && usual.has(key));
    if (taken) report(true, "On the WebSocket people can speak in someone else's name: take who it is from the sign-in, never from the message", `message ${i + 1} with ${taken[0]} = "cf-someone"`);
    c.end();
    await stillThere(`message ${i + 1} on ${options.ws} with someone else's name`);
  }
}

/** Leaves out one of the messages that come before another: does what it says still reach the others? */
async function withoutAStep(again, mine) {
  for (let i = 1; i < options.say.length; i++) {
    const earlier = options.say.slice(0, i).join("\n");
    let value;
    try {
      value = JSON.parse(again()[i]);
    } catch {
      continue;
    }
    // Its own words, not the room or the kind of message.
    const words = Object.entries(value ?? {}).filter(([key, v]) => typeof v === "string" && !/^(type|event|kind|action|op)$/.test(key) && !earlier.includes(JSON.stringify(v))).pop()?.[0];
    if (!words) continue;
    const reaches = async (without) => {
      const listener = await upTo(i, again, mine); // not further: the next one may be "leave"
      const c = new Client(options.ws, mine);
      await c.ready;
      for (const [k, text] of again().slice(0, i).entries()) {
        if (without.includes(k)) continue;
        c.send(frame(text));
        await sleep(40);
      }
      const mark = `cf-${crypto.randomBytes(6).toString("hex")}`;
      c.send(frame(JSON.stringify({ ...value, [words]: mark })));
      await sleep(200);
      const heard = listener.said.some((text) => text.includes(mark));
      c.end();
      listener.end();
      return heard;
    };
    if (!(await reaches([]))) continue;
    const before = [...Array(i).keys()];
    for (const without of [...before.map((k) => [k]), ...(i > 1 ? [before] : [])]) {
      attacks++;
      if (!(await reaches(without))) continue;
      const how = without.length > 1 ? `message ${i + 1} alone` : `message ${i + 1} without message ${without[0] + 1}`;
      if (without.some((k) => options.say[k].includes("$TOKEN"))) report(true, "On the WebSocket someone who has not signed in reaches the others", how);
      else report(false, "On the WebSocket a step can be left out, and what is said still reaches the others: is that meant? (whoever may write in a room should be in it)", `${how} (${without.map((k) => short(options.say[k], 60)).join(", ")})`);
    }
    await stillThere(`message ${i + 1} on ${options.ws} without the ones before it`);
  }
}

/** The kind of a message: its type, or else the names of its fields. */
function kindOf(text) {
  try {
    const value = JSON.parse(text);
    return String(value.type ?? value.event ?? value.kind ?? value.action ?? Object.keys(value).sort());
  } catch {
    return text.slice(0, 10);
  }
}

/** One client that sends as fast as it can: each of its messages is work for the server, and may go to everyone. */
async function flood(again, mine) {
  const COUNT = 1000;
  for (let i = 1; i < options.say.length; i++) {
    const c = await upTo(i, again, mine);
    const text = again()[i];
    let from = c.said.length;
    c.send(frame(text));
    await sleep(100);
    const usual = c.said.slice(from).map(kindOf)[0];
    if (usual === undefined || c.over) {
      c.end();
      continue;
    }
    from = c.said.length;
    c.send(Buffer.concat(Array.from({ length: COUNT }, () => frame(text))));
    let handled = 0;
    for (let quiet = 0; quiet < 5 && handled < COUNT && !c.over; ) {
      await sleep(100);
      const now = c.said.slice(from).filter((t) => kindOf(t) === usual).length;
      quiet = now === handled ? quiet + 1 : 0;
      handled = now;
    }
    if (handled >= COUNT) report(false, "One client can send as much as it likes on the WebSocket: limit the messages of each connection, and close one that goes on", `${options.ws}: ${COUNT.toLocaleString("en")} times message ${i + 1} (${short(text, 40)}) in one go, and all were answered`);
    c.end();
    await stillThere(`${COUNT} messages at once on ${options.ws}`);
  }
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

if (options.command.length) {
  await startApp();
} else {
  if (USERS_COMPUTER) fail("give the command that starts the app after --: what runs here already may be the user's own");
  if (!(await answersSomewhere(15_000))) fail(`nothing answers on port ${options.port}; give the command that starts the app after --`);
  await signIn();
}
// On a site with cookies a POST without a body is a form that is only a button.
if (signedIn.cookies.size && !signedIn.token) for (const r of [...options.requests, ...options.once]) if (r.method === "POST" && r.body === undefined) r.form = [];
const steps = [
  atOnce,
  otherSites, // before the app's own requests were sent once: a second one may be refused for that alone
  someoneElse, asGiven, sharedLinks, promoted, whoExists, noAccount,
  sessions, // before many wrong passwords close the account
  wayBack, addresses, headers, bodies, inside, uploads, rawUploads, zips, sessions, afterwards, slowClients, hugeBody, websocket, storedPasswords, crash, guesses, rightKey,
  takenOver, // last: the --login account may be gone after it
];
for (const step of steps) {
  await stay();
  onlyOurs();
  await step();
}
finish();

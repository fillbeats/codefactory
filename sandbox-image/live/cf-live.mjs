#!/usr/bin/env node
// cf-live: share the web app you built with the user, running, like a preview link (contracts 1.9.0, D-36).
//
//   cf-live <port> [--title TEXT] [--cwd DIR] [--wait SECONDS] -- <command ...>
//       Start the app with <command> (in its own session, so it keeps running after the agent finishes), wait until
//       it answers on <port>, and share it. Run again to restart it or share another app (one per task).
//   cf-live <port> [--title TEXT]      Share an app that already runs on <port>. It stops when your terminal does,
//                                      so prefer giving the command.
//   cf-live --status                   What is shared, and whether it answers.
//   cf-live --stop                     Stop sharing (and stop the app cf-live started).
//   cf-live --ensure [--json]          Code Factory, after the agent: restart what stopped, report the app.
//   cf-live --forward <port>           Internal: the forwarder from the live port to the app.
//
// Code Factory reaches the sandbox on LIVE_PORT (9000); the forwarder passes every connection (HTTP, WebSocket) to
// the app on 127.0.0.1 or ::1, so an app that listens only on localhost works too. State and logs are in
// /workspace/.cf-live, outside the repository.

import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";

const LIVE_PORT = 9000;
const DIR = process.env.CF_LIVE_DIR || "/workspace/.cf-live";
const STATE = path.join(DIR, "state.json");
const APP_LOG = path.join(DIR, "app.log");
const FORWARD_LOG = path.join(DIR, "forward.log");
const TITLE_MAX = 80;

const USAGE = `usage: cf-live <port> [--title TEXT] [--cwd DIR] [--wait SECONDS] -- <command ...>
       cf-live <port> [--title TEXT]
       cf-live --status | --stop | --ensure [--json]`;

function fail(message, code = 2) {
  process.stderr.write(`cf-live: ${message}\n`);
  process.exit(code);
}

function readState() {
  try {
    return JSON.parse(fs.readFileSync(STATE, "utf8"));
  } catch {
    return null;
  }
}

function writeState(state) {
  fs.mkdirSync(DIR, { recursive: true });
  fs.writeFileSync(STATE + ".tmp", JSON.stringify(state, null, 2));
  fs.renameSync(STATE + ".tmp", STATE);
}

/** Whether something accepts connections on port, on 127.0.0.1 or ::1. */
function answers(port, timeoutMs = 1000) {
  const tryHost = (host) =>
    new Promise((resolve) => {
      const socket = net.connect({ host, port });
      const done = (ok) => {
        socket.destroy();
        resolve(ok);
      };
      socket.setTimeout(timeoutMs, () => done(false));
      socket.once("connect", () => done(true));
      socket.once("error", () => done(false));
    });
  return tryHost("127.0.0.1").then((ok) => ok || tryHost("::1"));
}

function alive(pid) {
  if (!pid) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

/** Stop a process cf-live started, with its whole process group (npm → node → the dev server). */
function stopGroup(pid) {
  if (!alive(pid)) return;
  for (const target of [-pid, pid]) {
    try {
      process.kill(target, "SIGTERM");
    } catch {
      /* already gone */
    }
  }
}

async function waitFor(check, seconds) {
  const until = Date.now() + seconds * 1000;
  while (Date.now() < until) {
    if (await check()) return true;
    await new Promise((r) => setTimeout(r, 500));
  }
  return check();
}

function tail(file, lines = 30) {
  try {
    return fs.readFileSync(file, "utf8").split("\n").slice(-lines).join("\n");
  } catch {
    return "";
  }
}

function startDetached(argv, { cwd, log, env }) {
  fs.mkdirSync(DIR, { recursive: true });
  const out = fs.openSync(log, "a");
  // One argument is a shell command line ("npm run build && npm start"); several are the program and its arguments.
  const [file, args] = argv.length === 1 ? ["bash", ["-c", argv[0]]] : [argv[0], argv.slice(1)];
  const child = spawn(file, args, { cwd, detached: true, stdio: ["ignore", out, out], env });
  child.unref();
  fs.closeSync(out);
  return child.pid;
}

async function startForwarder(state) {
  stopGroup(state.forward_pid);
  const self = new URL(import.meta.url).pathname;
  state.forward_pid = startDetached([process.execPath, self, "--forward", String(state.port)], {
    cwd: "/",
    log: FORWARD_LOG,
    env: process.env,
  });
  return waitFor(() => answers(LIVE_PORT), 10);
}

async function startApp(state, waitSeconds) {
  stopGroup(state.app_pid);
  const env = { ...process.env, PORT: String(state.port), BROWSER: "none" };
  fs.mkdirSync(DIR, { recursive: true });
  fs.writeFileSync(APP_LOG, `--- ${new Date().toISOString()} cf-live: ${state.command.join(" ")}\n`, { flag: "a" });
  state.app_pid = startDetached(state.command, { cwd: state.cwd, log: APP_LOG, env });
  return waitFor(() => answers(state.port), waitSeconds);
}

// ------------------------------------------------------------------------------------------- the forwarder

function forward(port) {
  const server = net.createServer((client) => {
    const connect = (host, fallback) => {
      const upstream = net.connect({ host, port });
      upstream.once("connect", () => {
        // Only a connected upstream is tied to the client: a refused first try must not close it (::1 fallback).
        client.once("error", () => upstream.destroy());
        client.once("close", () => upstream.destroy());
        upstream.once("close", () => client.destroy());
        client.pipe(upstream);
        upstream.pipe(client);
      });
      upstream.once("error", (error) => {
        if (fallback && error.code === "ECONNREFUSED" && !client.destroyed) connect(fallback, null);
        else client.destroy();
      });
    };
    client.pause(); // until the app's side is connected: pipe() resumes it, so no byte is lost
    connect("127.0.0.1", "::1");
  });
  server.on("error", (error) => {
    process.stderr.write(`cf-live forwarder: ${error.message}\n`);
    process.exit(1);
  });
  server.listen(LIVE_PORT, "0.0.0.0");
}

// ------------------------------------------------------------------------------------------- commands

function parseShare(argv) {
  const dash = argv.indexOf("--");
  const own = dash === -1 ? argv : argv.slice(0, dash);
  const command = dash === -1 ? [] : argv.slice(dash + 1);
  const opts = { title: null, cwd: process.cwd(), wait: 180 };
  let port = null;
  for (let i = 0; i < own.length; i++) {
    const a = own[i];
    if (a === "--title") opts.title = own[++i];
    else if (a === "--cwd") opts.cwd = path.resolve(own[++i] ?? "");
    else if (a === "--wait") opts.wait = Number(own[++i]);
    else if (/^\d+$/.test(a) && port === null) port = Number(a);
    else fail(`unexpected argument: ${a}\n${USAGE}`);
  }
  if (port === null || port < 1 || port > 65535) fail(`give the app's port\n${USAGE}`);
  if (port === LIVE_PORT) fail(`port ${LIVE_PORT} is Code Factory's own; serve the app on another port (3000, 5173…)`);
  if (!Number.isFinite(opts.wait) || opts.wait < 1) fail("--wait needs a number of seconds");
  if (dash !== -1 && command.length === 0) fail(`nothing after --\n${USAGE}`);
  if (!fs.existsSync(opts.cwd)) fail(`no such folder: ${opts.cwd}`);
  const title = (opts.title ?? path.basename(opts.cwd) ?? "App").replace(/\s+/g, " ").trim().slice(0, TITLE_MAX) || "App";
  return { port, title, cwd: opts.cwd, command, wait: opts.wait };
}

async function share(argv) {
  const want = parseShare(argv);
  const old = readState();
  if (old) {
    stopGroup(old.app_pid);
    stopGroup(old.forward_pid);
  }
  const state = { port: want.port, title: want.title, cwd: want.cwd, command: want.command, started_at: new Date().toISOString() };
  if (want.command.length) {
    process.stdout.write(`cf-live: starting ${want.command.join(" ")} (log: ${APP_LOG})\n`);
    if (!(await startApp(state, want.wait))) {
      writeState(state);
      fail(`the app did not answer on port ${want.port} within ${want.wait}s. Its log:\n${tail(APP_LOG)}`, 1);
    }
  } else if (!(await answers(want.port))) {
    fail(`nothing answers on port ${want.port}. Start it with: cf-live ${want.port} -- <command>`, 1);
  }
  if (!(await startForwarder(state))) {
    writeState(state);
    fail(`could not open the live port. Forwarder log:\n${tail(FORWARD_LOG)}`, 1);
  }
  writeState(state);
  const keeps = want.command.length
    ? "It keeps running after you finish; the user can open it from the task."
    : "Warning: it stops when your terminal does. Give the command (cf-live <port> -- <command>) so it keeps running.";
  process.stdout.write(`cf-live: "${state.title}" is live on port ${state.port}. ${keeps}\n`);
}

async function status() {
  const state = readState();
  if (!state) return process.stdout.write("cf-live: nothing shared\n");
  const app = await answers(state.port);
  const fwd = await answers(LIVE_PORT);
  process.stdout.write(
    `cf-live: "${state.title}" on port ${state.port}: app ${app ? "answers" : "does NOT answer"}, ` +
      `live port ${fwd ? "open" : "closed"}${state.command?.length ? `, command: ${state.command.join(" ")}` : ""}\n`,
  );
}

function stop() {
  const state = readState();
  if (state) {
    stopGroup(state.app_pid);
    stopGroup(state.forward_pid);
    fs.rmSync(STATE, { force: true });
  }
  process.stdout.write("cf-live: stopped\n");
}

/** After the agent: whatever stopped (the terminal closed, the app crashed) is started again. One JSON line. */
async function ensure(json) {
  const state = readState();
  const report = (r) => {
    process.stdout.write(json ? JSON.stringify(r) + "\n" : `cf-live: ${r.ok ? "live" : "not live"} ${r.reason ?? ""}\n`);
  };
  if (!state) return report({ ok: false, reason: "nothing shared" });
  let restarted = false;
  if (!(await answers(state.port))) {
    if (!state.command?.length) return report({ ok: false, reason: "the app stopped and cf-live has no command to start it" });
    restarted = true;
    if (!(await startApp(state, 180))) {
      writeState(state);
      return report({ ok: false, reason: "the app did not start again", port: state.port, title: state.title });
    }
  }
  if (!(await answers(LIVE_PORT)) || !alive(state.forward_pid)) {
    restarted = true;
    if (!(await startForwarder(state))) return report({ ok: false, reason: "the live port did not open" });
  }
  writeState(state);
  report({ ok: true, port: state.port, title: state.title, restarted });
}

const argv = process.argv.slice(2);
if (argv[0] === "--forward") forward(Number(argv[1]));
else if (argv[0] === "--status") await status();
else if (argv[0] === "--stop") stop();
else if (argv[0] === "--ensure") await ensure(argv.includes("--json"));
else if (argv[0] === "-h" || argv[0] === "--help" || argv.length === 0) process.stdout.write(USAGE + "\n");
else await share(argv);

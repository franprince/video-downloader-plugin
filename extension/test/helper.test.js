import { test } from "node:test";
import assert from "node:assert/strict";
import { HelperClient } from "../lib/helper.js";

class FakePort {
  constructor() {
    this.sent = [];
    this.messageListeners = [];
    this.disconnectListeners = [];
    this.onMessage = { addListener: (fn) => this.messageListeners.push(fn) };
    this.onDisconnect = { addListener: (fn) => this.disconnectListeners.push(fn) };
  }
  postMessage(msg) { this.sent.push(msg); }
  disconnect() {}
  reply(msg) { this.messageListeners.forEach((fn) => fn(msg)); }
  drop() { this.disconnectListeners.forEach((fn) => fn(this)); }
  last() { return this.sent.at(-1); }
}

const HELLO = { ok: true, version: 1, ytDlp: "2026.08.19", ffmpeg: true, node: true, downloadDir: "/home/fran/Descargas" };

function setup() {
  const ports = [];
  let error;
  const client = new HelperClient({
    connect: () => { const p = new FakePort(); ports.push(p); return p; },
    lastError: () => error,
  });
  return { client, ports, setError: (e) => { error = e; } };
}

async function started() {
  const s = setup();
  const hello = s.client.start();
  s.ports[0].reply({ id: s.ports[0].last().id, ...HELLO });
  await hello;
  return s;
}

test("start resolves and status ok", async () => {
  const { client, ports } = setup();
  const hello = client.start();
  assert.equal(client.status.status, "connecting");
  assert.equal(ports[0].last().type, "hello");
  ports[0].reply({ id: ports[0].last().id, ...HELLO });
  assert.equal((await hello).downloadDir, "/home/fran/Descargas");
  assert.deepEqual(client.status, { status: "ok", message: null, fix: null });
});

test("deps missing", async () => {
  const { client, ports } = setup();
  const hello = client.start();
  ports[0].reply({ id: ports[0].last().id, ...HELLO, ytDlp: null, ffmpeg: false, node: true });
  await hello;
  assert.deepEqual(client.status, { status: "deps", message: "Missing: yt-dlp, ffmpeg", fix: "sudo dnf install yt-dlp ffmpeg" });
});

test("node missing maps to nodejs", async () => {
  const { client, ports } = setup();
  const hello = client.start();
  ports[0].reply({ id: ports[0].last().id, ...HELLO, node: false });
  await hello;
  assert.deepEqual(client.status, { status: "deps", message: "Missing: Node.js", fix: "sudo dnf install nodejs" });
});

test("out-of-order replies correlate by id", async () => {
  const { client, ports } = await started();
  const a = client.request("match", { url: "a" });
  const idA = ports[0].last().id;
  const b = client.request("match", { url: "b" });
  const idB = ports[0].last().id;
  assert.notEqual(idA, idB);
  assert.deepEqual(ports[0].last(), { id: idB, type: "match", url: "b" });
  ports[0].reply({ id: idB, ok: true, extractor: "B" });
  ports[0].reply({ id: idA, ok: true, extractor: "A" });
  assert.equal((await a).extractor, "A");
  assert.equal((await b).extractor, "B");
});

test("ok:false rejects with reply attached", async () => {
  const { client, ports } = await started();
  const p = client.request("probe", { url: "x" });
  ports[0].reply({ id: ports[0].last().id, ok: false, error: "x", drm: true });
  await assert.rejects(p, (err) => err.message === "x" && err.reply.drm === true);
});

test("test_disconnect_rejects_pending", async () => {
  const { client, ports, setError } = await started();
  const a = client.request("probe", { url: "a" });
  const b = client.request("probe", { url: "b" });
  setError("Native host has exited.");
  ports[0].drop();
  await assert.rejects(a, { message: "Helper stopped: Native host has exited." });
  await assert.rejects(b, { message: "Helper stopped: Native host has exited." });
  assert.equal(client.status.status, "missing");
  assert.equal(client.status.fix, "./install.sh");
});

test("host not found", async () => {
  const { client, ports, setError } = setup();
  const hello = client.start();
  setError("Specified native messaging host not found.");
  ports[0].drop();
  await assert.rejects(hello);
  assert.equal(client.status.message, "The helper isn't installed or didn't start (Specified native messaging host not found).");
});

test("request without a connection rejects", async () => {
  const { client } = setup();
  await assert.rejects(client.request("match", { url: "a" }), /Helper stopped/);
});

test("events and status listeners fire", async () => {
  const { client, ports } = setup();
  const statuses = [];
  const events = [];
  client.onStatus((s) => statuses.push(s.status));
  client.onEvent((e) => events.push(e));
  const hello = client.start();
  ports[0].reply({ id: ports[0].last().id, ...HELLO });
  await hello;
  ports[0].reply({ event: "progress", downloadId: "d1", percent: 10, speed: 1, eta: 2 });
  assert.deepEqual(statuses, ["connecting", "ok"]);
  assert.deepEqual(events, [{ event: "progress", downloadId: "d1", percent: 10, speed: 1, eta: 2 }]);
});

test("start again reconnects", async () => {
  const { client, ports, setError } = await started();
  setError("Native host has exited.");
  ports[0].drop();
  const hello = client.start();
  assert.equal(ports.length, 2);
  ports[1].reply({ id: ports[1].last().id, ...HELLO });
  await hello;
  assert.equal(client.status.status, "ok");
});

test("request invokes onId synchronously with sent id", async () => {
  const { client, ports } = await started();
  let seenId = null;
  const p = client.request("probe", { url: "https://a/1.m3u8" }, { onId: (id) => { seenId = id; } });
  assert.equal(seenId, ports[0].last().id);
  ports[0].reply({ id: seenId, ok: true, info: {} });
  await p;
});

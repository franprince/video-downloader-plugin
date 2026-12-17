import { test } from "node:test";
import assert from "node:assert/strict";
import { HelperClient } from "../lib/helper.js";

class FakePort {
  constructor() {
    this.sent = [];
    this.disconnected = 0;
    this.messageListeners = [];
    this.disconnectListeners = [];
    this.onMessage = { addListener: (fn) => this.messageListeners.push(fn) };
    this.onDisconnect = { addListener: (fn) => this.disconnectListeners.push(fn) };
  }
  postMessage(msg) { this.sent.push(msg); }
  disconnect() { this.disconnected++; }
  reply(msg) { this.messageListeners.forEach((fn) => fn(msg)); }
  drop() { this.disconnectListeners.forEach((fn) => fn(this)); }
  last() { return this.sent.at(-1); }
}

const HELLO = { ok: true, version: 1, ytDlp: "2026.08.19", ffmpeg: true, node: true, downloadDir: "/home/fran/Descargas" };

function setup({ reconnectDelays, connect } = {}) {
  const ports = [];
  const timers = [];
  let nextTimerId = 1;
  let error;
  let clock = 0;
  const client = new HelperClient({
    now: () => clock,
    connect: () => {
      if (connect) return connect(ports);
      const p = new FakePort();
      ports.push(p);
      return p;
    },
    lastError: () => error,
    setTimeout: (fn, delay) => {
      const entry = { id: nextTimerId++, fn, delay, cancelled: false };
      timers.push(entry);
      return entry.id;
    },
    clearTimeout: (id) => {
      const entry = timers.find((t) => t.id === id);
      if (entry) entry.cancelled = true;
    },
    ...(reconnectDelays !== undefined ? { reconnectDelays } : {}),
  });
  return {
    client,
    ports,
    timers,
    setError: (e) => { error = e; },
    advanceClock: (ms) => { clock += ms; },
    pendingTimers: () => timers.filter((t) => !t.cancelled),
    runNextTimer: () => {
      const idx = timers.findIndex((t) => !t.cancelled);
      assert.notEqual(idx, -1, "expected a pending timer");
      const [entry] = timers.splice(idx, 1);
      entry.fn();
      return entry;
    },
  };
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
  const { client, ports, setError, pendingTimers } = await started();
  const a = client.request("probe", { url: "a" });
  const b = client.request("probe", { url: "b" });
  setError("Native host has exited.");
  ports[0].drop();
  await assert.rejects(a, { message: "Helper stopped: Native host has exited." });
  await assert.rejects(b, { message: "Helper stopped: Native host has exited." });
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (Native host has exited).",
    fix: null,
  });
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 1000);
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

test("transient disconnect after healthy hello auto-reconnects with backoff and resets retry counter", async () => {
  const { client, ports, setError, pendingTimers, runNextTimer, advanceClock } = await started();
  const statuses = [];
  client.onStatus((s) => statuses.push(s.status));

  // First crash: schedules 1000ms retry, transitions to reconnecting with crash reason (never emits missing or connecting).
  setError("Native host has exited.");
  ports[0].drop();
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (Native host has exited).",
    fix: null,
  });
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 1000);

  // Attempt 1 timer keeps reconnecting status and does not revert to connecting.
  runNextTimer();
  assert.equal(ports.length, 2);
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (Native host has exited).",
    fix: null,
  });
  ports[1].drop();
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (Native host has exited).",
    fix: null,
  });
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 2000);

  // Attempt 2 succeeds -> status returns to ok and retry counter resets.
  runNextTimer();
  assert.equal(ports.length, 3);
  assert.equal(client.status.status, "reconnecting");
  ports[2].reply({ id: ports[2].last().id, ...HELLO });
  await Promise.resolve();
  assert.deepEqual(client.status, { status: "ok", message: null, fix: null });
  assert.equal(statuses.includes("missing"), false);
  assert.equal(statuses.includes("connecting"), false);

  // A crash after the connection has been up a while starts backoff fresh from 1000ms.
  advanceClock(60_000);
  ports[2].drop();
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 1000);
});

test("exhausted automatic reconnects transition to stopped with no install hint, not missing", async () => {
  const { client, ports, setError, pendingTimers, runNextTimer } = await started();
  const observed = [];
  client.onStatus((s) => observed.push(s));

  setError("Native host has exited.");
  ports[0].drop();
  assert.equal(client.status.status, "reconnecting");
  assert.equal(client.status.fix, null);
  assert.equal(pendingTimers()[0].delay, 1000);

  runNextTimer();
  assert.equal(client.status.status, "reconnecting");
  ports[1].drop();
  assert.equal(pendingTimers()[0].delay, 2000);

  runNextTimer();
  assert.equal(client.status.status, "reconnecting");
  ports[2].drop();
  assert.equal(pendingTimers()[0].delay, 4000);

  runNextTimer();
  assert.equal(client.status.status, "reconnecting");
  ports[3].drop();
  assert.equal(pendingTimers().length, 0);
  assert.equal(client.status.status, "stopped");
  assert.equal(client.status.fix, null);
  assert.equal(client.status.message, "The helper stopped unexpectedly (Native host has exited).");
  assert.equal(observed.some((s) => s.status === "missing" || s.status === "connecting"), false);
  assert.equal(observed.filter((s) => s.status === "reconnecting").every((s) => s.fix === null), true);
});

test("manual start during reconnecting cancels pending timer and resets status to connecting", async () => {
  const { client, ports, setError, pendingTimers } = await started();
  setError("Native host has exited.");
  ports[0].drop();
  assert.equal(client.status.status, "reconnecting");
  assert.equal(pendingTimers().length, 1);

  const manual = client.start();
  assert.equal(pendingTimers().length, 0);
  assert.deepEqual(client.status, { status: "connecting", message: null, fix: null });
  assert.equal(ports.length, 2);
  ports[1].reply({ id: ports[1].last().id, ...HELLO });
  await manual;
  assert.deepEqual(client.status, { status: "ok", message: null, fix: null });
});

test("disconnect before first healthy hello stays missing with ./install.sh and schedules no retry", async () => {
  const { client, ports, setError, pendingTimers } = setup();
  const hello = client.start();
  setError("Specified native messaging host not found.");
  ports[0].drop();
  await assert.rejects(hello);
  assert.equal(client.status.status, "missing");
  assert.equal(client.status.fix, "./install.sh");
  assert.equal(pendingTimers().length, 0);
});

test("stale or overlapping start() ignores status update when port is no longer active", async () => {
  const { client, ports } = setup();
  const statuses = [];
  client.onStatus((s) => statuses.push(s.status));

  const first = client.start();
  const firstId = ports[0].last().id;
  // Resolve port 0 hello, then supersede with a second start() before first's await resumes.
  ports[0].reply({ id: firstId, ...HELLO });
  const second = client.start();
  await first;

  // Port 0 must not have flipped status to ok while port 1 is still connecting.
  assert.equal(client.status.status, "connecting");
  assert.deepEqual(statuses, ["connecting", "connecting"]);

  // Now port 1 completes hello -> status transitions to ok.
  ports[1].reply({ id: ports[1].last().id, ...HELLO });
  await second;
  assert.equal(client.status.status, "ok");
  assert.deepEqual(statuses, ["connecting", "connecting", "ok"]);
});

test("a helper that answers hello and then crashes is retried a bounded number of times, then stopped", async () => {
  const { client, ports, setError, pendingTimers, runNextTimer, advanceClock } = await started();
  setError("Native host has exited.");
  ports[0].drop();
  for (let i = 0; i < 20 && pendingTimers().length; i++) {
    runNextTimer();
    const port = ports.at(-1);
    port.reply({ id: port.last().id, ...HELLO });
    await Promise.resolve();
    advanceClock(5_000); // up for a few seconds only, then crashes again
    port.drop();
  }
  assert.equal(ports.length, 4); // the first connection + 3 retries
  assert.equal(pendingTimers().length, 0);
  assert.equal(client.status.status, "stopped");

  // "Try again" gives a fresh set of retries.
  client.start();
  assert.equal(ports.length, 5);
  ports[4].reply({ id: ports[4].last().id, ...HELLO });
  await Promise.resolve();
  ports[4].drop();
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 1000);
});

test("a helper uninstalled after it ran shows the install hint instead of retrying", async () => {
  const { client, ports, setError, pendingTimers } = await started();
  setError("Specified native messaging host not found.");
  ports[0].drop();
  assert.equal(client.status.status, "missing");
  assert.equal(client.status.fix, "./install.sh");
  assert.equal(pendingTimers().length, 0);
});

test("synchronous postMessage throw rejects and removes entry from pending", async () => {
  const { client, ports } = await started();
  const origPost = ports[0].postMessage.bind(ports[0]);
  ports[0].postMessage = () => { throw new Error("Attempting to use a disconnected port object"); };

  await assert.rejects(
    client.request("probe", { url: "https://a/1" }),
    { message: "Attempting to use a disconnected port object" },
  );
  assert.equal(client._pending.size, 0);

  ports[0].postMessage = origPost;
  const next = client.request("match", { url: "https://a/2" });
  ports[0].reply({ id: ports[0].last().id, ok: true, extractor: "ok" });
  assert.equal((await next).extractor, "ok");
  assert.equal(client._pending.size, 0);
});

test("synchronous connect throw on initial start transitions to missing without retry", async () => {
  const { client, pendingTimers } = setup({
    connect: () => { throw new Error("Native messaging unavailable"); },
  });
  const statuses = [];
  client.onStatus((s) => statuses.push(s.status));

  await assert.rejects(client.start(), { message: "Native messaging unavailable" });
  assert.deepEqual(client.status, {
    status: "missing",
    message: "The helper isn't installed or didn't start (Native messaging unavailable).",
    fix: "./install.sh",
  });
  assert.equal(pendingTimers().length, 0);
  assert.deepEqual(statuses, ["connecting", "missing"]);
});

test("synchronous connect throw during auto-reconnect continues backoff and reaches stopped", async () => {
  let failConnect = false;
  const { client, ports, setError, pendingTimers, runNextTimer } = setup({
    connect: (list) => {
      if (failConnect) throw new Error("connect failed");
      const p = new FakePort();
      list.push(p);
      return p;
    },
  });
  const hello = client.start();
  ports[0].reply({ id: ports[0].last().id, ...HELLO });
  await hello;

  setError("Native host has exited.");
  ports[0].drop();
  assert.equal(client.status.status, "reconnecting");
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 1000);

  failConnect = true;
  runNextTimer();
  await Promise.resolve();
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (connect failed).",
    fix: null,
  });
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 2000);

  runNextTimer();
  await Promise.resolve();
  assert.equal(client.status.status, "reconnecting");
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 4000);

  runNextTimer();
  await Promise.resolve();
  assert.equal(pendingTimers().length, 0);
  assert.deepEqual(client.status, {
    status: "stopped",
    message: "The helper stopped unexpectedly (connect failed).",
    fix: null,
  });
});

test("ok:false hello reply on the first start disconnects the port and retries: the helper is installed", async () => {
  const { client, ports, pendingTimers } = setup();
  const hello = client.start();
  ports[0].reply({ id: ports[0].last().id, ok: false, error: "unsupported version" });

  await assert.rejects(hello, (err) => err.message === "unsupported version" && err.reply?.ok === false);
  assert.equal(ports[0].disconnected, 1);
  assert.equal(client._port, null);
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (unsupported version).",
    fix: null,
  });
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 1000);
});

test("a hello error that says 'not found' after a crash is a crash, not an uninstalled helper", async () => {
  const { client, ports, setError, pendingTimers, runNextTimer } = await started();
  setError("Native host has exited.");
  ports[0].drop();
  runNextTimer();
  ports[1].reply({ id: ports[1].last().id, ok: false, error: "yt-dlp not found" });
  await Promise.resolve();
  assert.equal(client.status.status, "reconnecting");
  assert.equal(client.status.fix, null);
  assert.equal(pendingTimers()[0].delay, 2000);
});

test("ok:false hello reply during auto-reconnect disconnects port and continues backoff", async () => {
  const { client, ports, setError, pendingTimers, runNextTimer } = await started();
  setError("Native host has exited.");
  ports[0].drop();
  assert.equal(pendingTimers()[0].delay, 1000);

  runNextTimer();
  assert.equal(ports.length, 2);
  ports[1].reply({ id: ports[1].last().id, ok: false, error: "handshake failed" });
  await Promise.resolve();
  assert.equal(ports[1].disconnected, 1);
  assert.equal(client._port, null);
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (handshake failed).",
    fix: null,
  });
  assert.equal(pendingTimers().length, 1);
  assert.equal(pendingTimers()[0].delay, 2000);

  runNextTimer();
  assert.equal(ports.length, 3);
  ports[2].reply({ id: ports[2].last().id, ...HELLO });
  await Promise.resolve();
  assert.deepEqual(client.status, { status: "ok", message: null, fix: null });
});

test("port.disconnect throwing during _open error cleanup still transitions status and rethrows original error", async () => {
  const { client, ports, pendingTimers } = setup();
  const hello = client.start();
  ports[0].disconnect = () => { throw new Error("disconnect boom"); };
  ports[0].reply({ id: ports[0].last().id, ok: false, error: "bad hello" });

  await assert.rejects(hello, { message: "bad hello" });
  assert.equal(client._port, null);
  assert.deepEqual(client.status, {
    status: "reconnecting",
    message: "The helper stopped unexpectedly (bad hello).",
    fix: null,
  });
  assert.equal(pendingTimers().length, 1);
});

test("overlapping start() during a failing hello does not clobber newer port or status", async () => {
  const { client, ports } = setup();
  const statuses = [];
  client.onStatus((s) => statuses.push(s.status));

  const first = client.start();
  const firstId = ports[0].last().id;
  ports[0].reply({ id: firstId, ok: false, error: "stale failure" });
  const second = client.start();

  await assert.rejects(first, { message: "stale failure" });
  assert.equal(ports[1].disconnected, 0);
  assert.equal(client.status.status, "connecting");
  assert.deepEqual(statuses, ["connecting", "connecting"]);

  ports[1].reply({ id: ports[1].last().id, ...HELLO });
  await second;
  assert.equal(client.status.status, "ok");
  assert.deepEqual(statuses, ["connecting", "connecting", "ok"]);
});

// Talks to the native helper over one long-lived port. The open port also keeps
// the MV3 service worker alive.

export const HOST_NAME = "com.fran.video_downloader";

// [hello field, is it missing?, name shown, dnf package]
const TOOLS = [
  ["ytDlp", (v) => v === null, "yt-dlp", "yt-dlp"],
  ["ffmpeg", (v) => v === false, "ffmpeg", "ffmpeg"],
  ["node", (v) => v === false, "Node.js", "nodejs"],
];

const DEFAULT_RECONNECT_DELAYS = [1000, 2000, 4000];
// A connection must stay up this long before its crash gets a fresh set of retries; otherwise a
// helper that answers hello and then dies (say, on a probe re-sent after each reconnect) would be
// restarted every second forever.
const DEFAULT_STABLE_MS = 60_000;

export class HelperClient {
  constructor({
    connect,
    lastError,
    setTimeout: setTimer = (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: clearTimer = (id) => globalThis.clearTimeout(id),
    reconnectDelays = DEFAULT_RECONNECT_DELAYS,
    stableMs = DEFAULT_STABLE_MS,
    now = () => Date.now(),
  }) {
    this._connect = connect;
    this._lastError = lastError;
    this._setTimeout = setTimer;
    this._clearTimeout = clearTimer;
    this._reconnectDelays = reconnectDelays;
    this._stableMs = stableMs;
    this._now = now;
    this._connectedAt = null;
    this._port = null;
    this._nextId = 1;
    this._pending = new Map();
    this._eventListeners = [];
    this._statusListeners = [];
    this._status = { status: "connecting", message: null, fix: null };
    this._hasConnected = false;
    this._reconnectAttempt = 0;
    this._reconnectTimer = null;
  }

  get status() {
    return this._status;
  }

  onEvent(fn) {
    this._eventListeners.push(fn);
  }

  onStatus(fn) {
    this._statusListeners.push(fn);
  }

  // A start from outside (worker startup, the user's "Try again") gets a fresh set of retries.
  start() {
    this._reconnectAttempt = 0;
    return this._open();
  }

  async _open({ reconnecting = false } = {}) {
    this._cancelReconnect();
    this._connectedAt = null;
    if (this._port) {
      const old = this._port;
      this._port = null; // so its disconnect is ignored
      this._rejectAll("Helper stopped: reconnecting");
      old.disconnect();
    }
    if (!reconnecting) {
      this._setStatus({ status: "connecting", message: null, fix: null });
    }
    let port = null;
    let hello;
    try {
      port = this._connect();
      this._port = port;
      port.onMessage.addListener((msg) => {
        if (port === this._port) this._onMessage(msg);
      });
      port.onDisconnect.addListener(() => {
        if (port === this._port) this._onDisconnect();
      });

      hello = await this.request("hello", {});
    } catch (err) {
      if (port === null || port === this._port) {
        this._port = null;
        if (port) {
          try {
            port.disconnect();
          } catch {}
        }
        // An error reply to hello means the helper is installed and ran, whatever its text says
        // (e.g. "yt-dlp not found"): treat it as a crash, never as "not installed".
        this._onDisconnect(err?.message, { hostRan: Boolean(err?.reply) });
      }
      throw err;
    }
    if (port !== this._port) return hello;
    this._hasConnected = true;
    this._connectedAt = this._now();
    const missing = TOOLS.filter(([field, isMissing]) => isMissing(hello[field]));
    if (missing.length) {
      this._setStatus({
        status: "deps",
        message: `Missing: ${missing.map(([, , name]) => name).join(", ")}`,
        fix: `sudo dnf install ${missing.map(([, , , pkg]) => pkg).join(" ")}`,
      });
    } else {
      this._setStatus({ status: "ok", message: null, fix: null });
    }
    return hello;
  }

  request(type, fields, { onId } = {}) {
    if (!this._port) return Promise.reject(new Error("Helper stopped: not connected"));
    const id = this._nextId++;
    if (onId) onId(id);
    return new Promise((resolve, reject) => {
      this._pending.set(id, { resolve, reject });
      try {
        this._port.postMessage({ id, type, ...fields });
      } catch (err) {
        this._pending.delete(id);
        reject(err);
      }
    });
  }

  _onMessage(msg) {
    if (msg.event) {
      this._eventListeners.forEach((fn) => fn(msg));
      return;
    }
    const pending = this._pending.get(msg.id);
    if (!pending) return;
    this._pending.delete(msg.id);
    if (msg.ok) {
      pending.resolve(msg);
    } else {
      const err = new Error(msg.error || "Helper error");
      err.reply = msg;
      pending.reject(err);
    }
  }

  _onDisconnect(reason, { hostRan = false } = {}) {
    // chrome.runtime.lastError is only readable inside this callback.
    reason = reason || this._lastError() || "the helper exited";
    this._cancelReconnect();
    this._port = null;
    this._rejectAll(`Helper stopped: ${reason}`);
    if (this._connectedAt !== null && this._now() - this._connectedAt >= this._stableMs) {
      this._reconnectAttempt = 0;
    }
    this._connectedAt = null;
    // "Specified native messaging host not found.": uninstalled, even if it ran earlier.
    if (!hostRan && (!this._hasConnected || /not found/i.test(reason))) {
      this._setStatus({
        status: "missing",
        message: `The helper isn't installed or didn't start (${reason.replace(/\.$/, "")}).`,
        fix: "./install.sh",
      });
      return;
    }
    const crashMessage = `The helper stopped unexpectedly (${reason.replace(/\.$/, "")}).`;
    if (this._reconnectAttempt < this._reconnectDelays.length) {
      const delay = this._reconnectDelays[this._reconnectAttempt++];
      this._setStatus({
        status: "reconnecting",
        message: crashMessage,
        fix: null,
      });
      this._reconnectTimer = this._setTimeout(() => {
        this._reconnectTimer = null;
        this._open({ reconnecting: true }).catch(() => {});
      }, delay);
      return;
    }
    this._setStatus({
      status: "stopped",
      message: crashMessage,
      // It ran, so reinstalling won't help; the banner keeps Try again.
      fix: null,
    });
  }

  _cancelReconnect() {
    if (this._reconnectTimer !== null) {
      this._clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _rejectAll(message) {
    const pending = [...this._pending.values()];
    this._pending.clear();
    pending.forEach(({ reject }) => reject(new Error(message)));
  }

  _setStatus(status) {
    this._status = status;
    this._statusListeners.forEach((fn) => fn(status));
  }
}

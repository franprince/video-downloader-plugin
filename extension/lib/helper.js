// Talks to the native helper over one long-lived port. The open port also keeps
// the MV3 service worker alive.

export const HOST_NAME = "com.fran.video_downloader";

// [hello field, is it missing?, name shown, dnf package]
const TOOLS = [
  ["ytDlp", (v) => v === null, "yt-dlp", "yt-dlp"],
  ["ffmpeg", (v) => v === false, "ffmpeg", "ffmpeg"],
  ["node", (v) => v === false, "Node.js", "nodejs"],
];

export class HelperClient {
  constructor({ connect, lastError }) {
    this._connect = connect;
    this._lastError = lastError;
    this._port = null;
    this._nextId = 1;
    this._pending = new Map();
    this._eventListeners = [];
    this._statusListeners = [];
    this._status = { status: "connecting", message: null, fix: null };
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

  async start() {
    if (this._port) {
      const old = this._port;
      this._port = null; // so its disconnect is ignored
      this._rejectAll("Helper stopped: reconnecting");
      old.disconnect();
    }
    this._setStatus({ status: "connecting", message: null, fix: null });
    const port = this._connect();
    this._port = port;
    port.onMessage.addListener((msg) => {
      if (port === this._port) this._onMessage(msg);
    });
    port.onDisconnect.addListener(() => {
      if (port === this._port) this._onDisconnect();
    });

    const hello = await this.request("hello", {});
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
      this._port.postMessage({ id, type, ...fields });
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

  _onDisconnect() {
    // chrome.runtime.lastError is only readable inside this callback.
    const reason = this._lastError() || "the helper exited";
    this._port = null;
    this._rejectAll(`Helper stopped: ${reason}`);
    this._setStatus({
      status: "missing",
      message: `The helper isn't installed or didn't start (${reason.replace(/\.$/, "")}).`,
      fix: "./install.sh",
    });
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

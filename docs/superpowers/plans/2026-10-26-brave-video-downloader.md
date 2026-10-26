# Brave Video Downloader Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Brave MV3 extension plus a local Python native-messaging helper that finds videos on the current tab and downloads the best quality as an MP4 into `~/Descargas` with yt-dlp and ffmpeg, with no speed cap.

**Architecture:** The extension (plain JS ES modules, no build step) detects videos two ways: it asks the helper whether yt-dlp has a dedicated extractor for each tab or frame URL (path A), and it sniffs HLS, DASH and large video-file requests with `webRequest` (path B). The service worker keeps one long-lived native port to the helper, and the popup talks only to the service worker. The helper (Python stdlib only) matches URLs in-process against `yt_dlp`'s extractor classes, and runs `yt-dlp` as a subprocess to probe and download. It parses progress lines that yt-dlp prints through a custom template, and owns all download state.

**Tech Stack:** Chromium MV3 (Brave 1.97 RPM), plain JS + `node --test` (Node 22), Python 3.14 stdlib + `unittest`, yt-dlp 2026.08.19, ffmpeg 8.1.3, bash.

**Spec:** `docs/superpowers/specs/2026-10-26-brave-video-downloader-design.md`

## Global Constraints

- Helper: Python 3.14, **standard library only**, shebang `#!/usr/bin/python3` (system Python, where `yt_dlp` is importable). Import `yt_dlp` only for URL matching (and for its cookie jar in `fetch_text`). Probing and downloading always shell out to `yt-dlp`.
- **Every `yt-dlp` call passes `--ignore-config --js-runtimes node`.** This was checked on 2026-10-26: without the runtime flag, yt-dlp warns "No supported JavaScript runtime could be found" on YouTube and some formats may be missing. Node is at `/usr/bin/node`.
- Every `yt-dlp` call puts `--` before the URL.
- Helper stdout carries **only** framed native messages. All logging goes to stderr.
- Native host name `com.fran.video_downloader`. Extension display name "Brave Video Downloader". Extension ID `ighfmliadocnhmlklegpoghakpacgfnf`, fixed by this `key` in `extension/manifest.json`:
  `MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtZdBocvi8ioWVa6reRZcWQb4fkuZLnxy6Jd1jlQQLzsYpLvv0Z+cXP7CoygIWGfrE5MV6utou5C1tPz313El62LXR3pwobElRwi4YAglHd7V0EVVtWJfDHk4XMOwrTx4gXqSIzFxQnK/6Q/ggflGnjbkSF2Omz2PqaD+xKlyAR285SxDu55Ll7IIOzYkvv7zk6n3o2c3A/UvV4j8AUDXvM/ethtwQ4jA5oOHYXjpnKOZ600O7AWGnVirlLrAizBmbD+XltJ7kR13Ayo9l+s/rvrnUXfSTerjccxnjUaBv77cAmiXoaTsfWCVU4I4ER6e5g9xONiWvhrsvXkSDWUCDwIDAQAB`
  (The private key was discarded. Unpacked extensions don't need it.)
- Extension: Manifest V3, plain JS ES modules, **no bundler, no npm dependencies**. Load it unpacked from `extension/`.
- Downloads go to `xdg-user-dir DOWNLOAD` (`/home/fran/Descargas` here). The output is always `.mp4`. **Never overwrite an existing file.**
- yt-dlp writes intermediate files to a per-download temp dir `~/.cache/brave-video-downloader/work/<downloadId>/` (`-P temp:`). Only the finished file ever appears in Downloads.
- `install.sh` needs no sudo and writes only under `~/.config` (`$XDG_CONFIG_HOME` if set).
- No network calls except fetching video data, video metadata and thumbnails. No telemetry, no update checks, no remote fonts or scripts in the popup.
- DRM: never attempt to download it. Detect it and say "DRM-protected — can't be downloaded."
- Format selection, checked on 2026-10-26 against a 4K YouTube video: best = `-f "bv*+ba/b" -S "res,fps,vcodec:h264,acodec:aac"` (picked 315+140, 2160p VP9 + AAC). A chosen height H = `-S "res:H,fps,vcodec:h264,acodec:aac"` (for H=1080 it picked 299+140, avc1 + AAC).
- Test commands, run from the repo root:
  - helper: `python3 -m unittest discover -s helper/tests -t helper -v`
  - extension: `node --test 'extension/test/*.test.js'`

## Shared contracts

Every task's Interfaces block refers to these. Change them only here.

**Native messages.** Each extension→helper request carries `id` (an integer, unique per port) and `type`. Each reply echoes the `id` and is either `{id, ok: true, ...}` or `{id, ok: false, error: string}`.

| type | request fields | ok reply fields |
|---|---|---|
| `hello` | none | `version: 1, ytDlp: string\|null, ffmpeg: bool, node: bool, downloadDir: string` |
| `match` | `url` | `extractor: string\|null` |
| `probe` | `url, kind: "site"\|"stream", streamKind: "hls"\|"dash"\|"file"\|null, extractor: string\|null, referer: string\|null, headers: {name: value}, cookies: WireCookie[], title: string\|null` | `info: ProbeInfo` (a failed reply also has `drm: bool`) |
| `download` | `downloadId: string`, plus every probe field except `title`, plus `title: string, height: int\|null, useCookies: bool` | none (events follow) |
| `cancel` | `downloadId` | none |
| `reveal` | `path` | none |

Helper→extension events have no `id`:
`{event: "progress", downloadId, percent: number 0–100, speed: number|null (bytes/s), eta: number|null (s)}`, `{event: "merging", downloadId}`, `{event: "done", downloadId, path}`, `{event: "error", downloadId, message}`, `{event: "cancelled", downloadId}`.

`ProbeInfo = {isPlaylist: bool, title: string, thumbnail: string|null, duration: number|null, extractor: string, live: bool, drm: bool, heights: int[] (descending, unique), childUrls: string[], useCookies: bool}`

`WireCookie = {name, value, domain, path, secure: bool, httpOnly: bool, hostOnly: bool, expirationDate?: number}` (a subset of `chrome.cookies.Cookie`)

**Extension shapes.**

`Item = {key (= url), source: "site"|"stream", kind: "site"|"hls"|"dash"|"file", url, pageUrl, referer: string|null, headers: {}, extractor: string|null, title: string, thumbnail: string|null, status: "probing"|"ready"|"failed", info: ProbeInfo|null, error: string|null, drm: bool}`

`Download = {downloadId, itemKey, tabId, title, tag, thumbnail, duration, height: int|null, state: "downloading"|"merging"|"done"|"error", percent, speed, eta, path: string|null, error: string|null, request: <download request without cookies>, finishedAt: number|null}`

Popup ↔ service worker, over `chrome.runtime.connect({name: "popup"})`:
- popup → SW: `{type: "subscribe", tabId}`, `{type: "download", tabId, key, height}`, `{type: "cancel", downloadId}`, `{type: "retry", downloadId}`, `{type: "reprobe", tabId, key}`, `{type: "reveal", path}`, `{type: "dismiss", downloadId}`, `{type: "reconnect"}`
- SW → popup: `{type: "state", helper: {status: "connecting"|"ok"|"missing"|"deps", message: string|null, fix: string|null}, items: Item[], downloads: Download[]}`

**Progress lines.** yt-dlp prints these, with the templates defined in Task 5:
- `BVD-PARTS <json format_id> <json list of {format_id, filesize, filesize_approx}>`. The list is `[]` for a single-format download (checked).
- `BVD-PROGRESS <json info.format_id> <json {status, downloaded_bytes, total_bytes?, total_bytes_estimate?, speed?, eta?, fragment_index?, fragment_count?}>`. Missing keys are left out (checked).
- `BVD-DONE <json final path>`

## Review Focus

1. **Japanese or very long titles.** ext4 allows 255 *bytes* per name, and a Japanese character takes 3 bytes in UTF-8. The title must be cut at a character boundary. yt-dlp's temp names (`<stem>.f299.mp4.part-Frag123.part`) must still fit. → Task 2: `test_long_japanese_title_truncated_at_char_boundary`
2. **Titles with `%`, `/`, nothing but dots or spaces, or no title at all.** `%` must be escaped in the `-o` template, `/` must not create a subfolder, and an empty result becomes `video`. → Task 2: `test_slash_and_controls`, `test_empty_titles_fall_back`, `test_escape_template`
3. **A subtitle download fails (YouTube HTTP 429) and the whole download dies.** A good video shouldn't be lost over subtitles. → Task 7: `test_subtitle_failure_retries_without_subs`
4. **The helper dies or hangs mid-request.** Every pending row should end in an error, never an endless "Checking…" spinner or a stuck progress bar. → Task 6: `test_probe_timeout`; Task 13: `test_disconnect_rejects_pending`; Task 15: `test_fail_active`
5. **The same video downloaded twice, or a file with that name already exists.** Each download gets its own name, and the old file is untouched. → Task 2: `test_unique_path_*`; Task 7: `test_existing_file_not_overwritten`, `test_concurrent_same_title_get_distinct_names`

---

## Before Task 1

The repo has no commits yet. Make the existing docs the first commit on `main`, then branch:

```bash
git add README.md docs/
git commit -m "docs: design spec and implementation plan"
git switch -c v1
```

Every "Commit" step below stages that task's files (`git add <files>`) before `git commit`.

### Task 1: Helper package and native-messaging framing

**Files:**
- Create: `.gitignore` (`__pycache__/`, `*.pyc`, `node_modules/`)
- Create: `helper/bvd/__init__.py` (empty), `helper/bvd/framing.py`
- Test: `helper/tests/__init__.py` (empty), `helper/tests/test_framing.py`

**Interfaces:**
- Produces: `read_message(stream: BinaryIO) -> dict | None` (`None` on a clean EOF), `write_message(stream: BinaryIO, obj: dict) -> None`, `class FramingError(Exception)`, `class MessageTooLarge(FramingError)`, `MAX_OUTGOING = 1024 * 1024`

- [ ] **Step 1: Write the failing tests**

```python
class FramingTest(unittest.TestCase):
    def test_roundtrip_utf8(self):
        buf = io.BytesIO()
        write_message(buf, {"id": 1, "type": "hello", "t": "会員限定"})
        buf.seek(0)
        self.assertEqual(read_message(buf), {"id": 1, "type": "hello", "t": "会員限定"})

    def test_prefix_is_native_endian_uint32_of_body_length(self):
        buf = io.BytesIO()
        write_message(buf, {"a": 1})
        raw = buf.getvalue()
        self.assertEqual(struct.unpack("=I", raw[:4])[0], len(raw) - 4)

    def test_eof_returns_none(self):
        self.assertIsNone(read_message(io.BytesIO(b"")))

    def test_truncated_body_raises(self):
        with self.assertRaises(FramingError):
            read_message(io.BytesIO(struct.pack("=I", 10) + b"{}"))

    def test_outgoing_limit(self):
        buf = io.BytesIO()
        with self.assertRaises(MessageTooLarge):
            write_message(buf, {"x": "a" * MAX_OUTGOING})
        self.assertEqual(buf.getvalue(), b"")
```

- [ ] **Step 2: Run** `python3 -m unittest discover -s helper/tests -t helper -p test_framing.py -v`. Expected: FAIL (`ModuleNotFoundError: bvd.framing`).
- [ ] **Step 3: Implement `helper/bvd/framing.py`.** Encode with `json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")` and the `struct` format `"=I"`. Check the size before writing anything, then flush after each message.
- [ ] **Step 4: Run** the same command. Expected: 5 tests PASS.
- [ ] **Step 5: Commit** `git add .gitignore helper && git commit -m "feat(helper): native messaging framing"`

### Task 2: Filenames

**Files:**
- Create: `helper/bvd/filenames.py`
- Test: `helper/tests/test_filenames.py`

**Interfaces:**
- Produces: `sanitize_title(title: str | None, max_bytes: int = 200) -> str`, `unique_path(directory: Path, stem: str, reserved: Collection[Path] = ()) -> Path` (always `.mp4`), `escape_template(stem: str) -> str`

The 200-byte cap leaves room for ` (99)`, `.mp4` and yt-dlp's temp suffixes within ext4's 255-byte limit.

- [ ] **Step 1: Write the failing tests**

```python
def test_keeps_japanese(self):
    self.assertEqual(sanitize_title("【会員限定】ライブ配信 アーカイブ"), "【会員限定】ライブ配信 アーカイブ")
def test_slash_and_controls(self):
    self.assertEqual(sanitize_title("AC/DC\tLive\n2026"), "AC-DC Live 2026")
def test_empty_titles_fall_back(self):
    for t in (None, "", "   ", "...", "\x00"):
        self.assertEqual(sanitize_title(t), "video")
def test_strips_leading_dots_and_outer_space(self):
    self.assertEqual(sanitize_title("  .hidden clip. "), "hidden clip")
def test_long_japanese_title_truncated_at_char_boundary(self):
    out = sanitize_title("あ" * 100)
    self.assertEqual(out, "あ" * 66)          # 198 bytes
    self.assertLessEqual(len(out.encode()), 200)
def test_escape_template(self):
    self.assertEqual(escape_template("100% real"), "100%% real")
def test_unique_path_free(self):            # tmp dir empty
    self.assertEqual(unique_path(d, "Clip"), d / "Clip.mp4")
def test_unique_path_existing(self):        # Clip.mp4 and Clip (1).mp4 exist
    self.assertEqual(unique_path(d, "Clip"), d / "Clip (2).mp4")
def test_unique_path_reserved(self):
    self.assertEqual(unique_path(d, "Clip", reserved={d / "Clip.mp4"}), d / "Clip (1).mp4")
```

- [ ] **Step 2: Run** `python3 -m unittest discover -s helper/tests -t helper -p test_filenames.py -v`. Expected: FAIL (import error).
- [ ] **Step 3: Implement.** In `sanitize_title`: replace `/` with `-`, replace control characters (`\x00`–`\x1f`, `\x7f`) with spaces, collapse runs of whitespace, then strip outer whitespace and leading or trailing dots. Truncate by UTF-8 bytes (`encode()[:max_bytes].decode("utf-8", "ignore")`) and strip again. Use `"video"` if the result is empty. Change nothing else.
- [ ] **Step 4: Run.** Expected: all PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(helper): safe, non-colliding filenames"` (after `git add helper`)

### Task 3: Cookie file

**Files:**
- Create: `helper/bvd/cookiefile.py`
- Test: `helper/tests/test_cookiefile.py`

**Interfaces:**
- Produces: `write_cookie_file(cookies: list[dict], directory: Path) -> Path`. It writes a Netscape-format file with mode 0600 (`tempfile.mkstemp(dir=directory, prefix="cookies-", suffix=".txt")`). The caller deletes it.

- [ ] **Step 1: Write the failing tests**

```python
PERSISTENT = {"name": "sid", "value": "abc", "domain": ".bitfan.net", "path": "/", "secure": True,
              "httpOnly": True, "hostOnly": False, "expirationDate": 1798761600.5}
SESSION = {"name": "tok", "value": "x1", "domain": "bitfan.net", "path": "/live", "secure": False,
           "httpOnly": False, "hostOnly": True}

def test_lines(self):
    text = write_cookie_file([PERSISTENT, SESSION], d).read_text()
    self.assertTrue(text.startswith("# Netscape HTTP Cookie File\n"))
    self.assertIn("#HttpOnly_.bitfan.net\tTRUE\t/\tTRUE\t1798761600\tsid\tabc\n", text)
    self.assertIn("bitfan.net\tFALSE\t/live\tFALSE\t0\ttok\tx1\n", text)
def test_mode_0600(self):
    self.assertEqual(write_cookie_file([SESSION], d).stat().st_mode & 0o777, 0o600)
def test_skips_values_that_break_format(self):
    bad = dict(SESSION, value="a\tb")
    self.assertNotIn("a\tb", write_cookie_file([bad], d).read_text())
def test_yt_dlp_accepts_it(self):
    from yt_dlp.cookies import YoutubeDLCookieJar
    jar = YoutubeDLCookieJar(str(write_cookie_file([PERSISTENT, SESSION], d))); jar.load()
    self.assertEqual(sorted(c.name for c in jar), ["sid", "tok"])
```

- [ ] **Step 2: Run** `... -p test_cookiefile.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** For a hostOnly cookie, use its domain without a leading dot and the include-subdomains flag `FALSE`. Otherwise the domain gets a leading dot and `TRUE`. Expiry is `int(expirationDate)`, or `0` for session cookies (yt-dlp treats 0 as a session cookie). Prefix the line with `#HttpOnly_` when `httpOnly`. Skip any cookie whose name or value contains `\t`, `\r` or `\n`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(helper): netscape cookie file writer"`

### Task 4: Progress tracker

**Files:**
- Create: `helper/bvd/progress.py`
- Test: `helper/tests/test_progress.py`

**Interfaces:**
- Consumes: the progress line formats in Shared contracts.
- Produces: `class ProgressTracker` with `feed(line: str) -> dict | None`. It returns `{"event": "progress", "percent": float, "speed": float|None, "eta": int|None}`, `{"event": "merging"}` or `{"event": "done", "path": str}` (no `downloadId`, which the caller adds), or `None` for any other line.

The algorithm, which the tests pin down:
- Ignore `BVD-PROGRESS` lines until a `BVD-PARTS` line has been seen. Then ignore any line whose format_id is not one of the parts' ids, or the single format_id when the list is empty. Subtitle and thumbnail downloads show up this way.
- Part fraction = `downloaded_bytes / (total_bytes or total_bytes_estimate)`. When neither total is known, use `fragment_index / fragment_count`.
- Weights: if every part has `filesize or filesize_approx`, weight each part by its size. Otherwise weight the parts equally. Overall = sum of the earlier parts' weights + this part's weight × its fraction.
- Percent = `round(100 × overall, 1)`, clamped to [0, 100] and never lower than the last value emitted.
- When the last part, or the only one, reports `"status": "finished"`, emit `{"event": "merging"}` once.
- Parse each line as two JSON values with `json.JSONDecoder().raw_decode`. Return `None` for malformed lines.

- [ ] **Step 1: Write the failing tests**

```python
PARTS = 'BVD-PARTS "133+140" [{"format_id": "133", "filesize": 433081, "filesize_approx": 433080}, {"format_id": "140", "filesize": 309288, "filesize_approx": 309287}]'
def prog(fid, **p): return f'BVD-PROGRESS {json.dumps(fid)} {json.dumps(p)}'

def test_unrelated_lines(self):
    t = ProgressTracker()
    self.assertIsNone(t.feed("[youtube] Extracting URL"))
    self.assertIsNone(t.feed("BVD-PROGRESS not json"))
def test_progress_before_parts_ignored(self):
    self.assertIsNone(ProgressTracker().feed(prog("133", status="downloading", downloaded_bytes=1, total_bytes=2)))
def test_two_parts_weighted_by_size(self):
    t = ProgressTracker(); t.feed(PARTS)
    self.assertEqual(t.feed(prog("133", status="downloading", downloaded_bytes=216540, total_bytes=433081, speed=2000000.0, eta=3)),
                     {"event": "progress", "percent": 29.2, "speed": 2000000.0, "eta": 3})
    self.assertEqual(t.feed(prog("133", status="finished", downloaded_bytes=433081, total_bytes=433081))["percent"], 58.3)
    self.assertEqual(t.feed(prog("140", status="downloading", downloaded_bytes=154644, total_bytes=309288))["percent"], 79.2)
    self.assertEqual(t.feed(prog("140", status="finished", downloaded_bytes=309288, total_bytes=309288)), {"event": "merging"})
    self.assertEqual(t.feed('BVD-DONE "/home/fran/Descargas/Me at the zoo.mp4"'),
                     {"event": "done", "path": "/home/fran/Descargas/Me at the zoo.mp4"})
def test_single_part_ignores_foreign_ids(self):
    t = ProgressTracker(); t.feed('BVD-PARTS "133" []')
    self.assertEqual(t.feed(prog("133", status="downloading", downloaded_bytes=1024, total_bytes=433081))["percent"], 0.2)
    self.assertIsNone(t.feed(prog(None, status="finished", downloaded_bytes=10, total_bytes=10)))
def test_fragments_when_no_totals(self):
    t = ProgressTracker(); t.feed('BVD-PARTS "hls-1080p" []')
    self.assertEqual(t.feed(prog("hls-1080p", status="downloading", downloaded_bytes=5000000, fragment_index=30, fragment_count=120))["percent"], 25.0)
def test_equal_weights_when_a_size_is_unknown(self):
    t = ProgressTracker()
    t.feed('BVD-PARTS "a+b" [{"format_id": "a", "filesize": null, "filesize_approx": null}, {"format_id": "b", "filesize": 100, "filesize_approx": 100}]')
    self.assertEqual(t.feed(prog("a", status="downloading", downloaded_bytes=50, total_bytes=100))["percent"], 25.0)
def test_never_goes_backwards(self):
    t = ProgressTracker(); t.feed('BVD-PARTS "x" []')
    t.feed(prog("x", status="downloading", downloaded_bytes=50, total_bytes_estimate=100))
    self.assertEqual(t.feed(prog("x", status="downloading", downloaded_bytes=50, total_bytes_estimate=200))["percent"], 50.0)
```

- [ ] **Step 2: Run** `... -p test_progress.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `ProgressTracker` in `helper/bvd/progress.py` following the algorithm above.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(helper): yt-dlp progress tracker"`

### Task 5: yt-dlp commands and probe parsing

**Files:**
- Create: `helper/bvd/commands.py`, `helper/bvd/probe.py` (only the pure functions in this task)
- Test: `helper/tests/test_commands.py`, `helper/tests/test_probe_parse.py`

**Interfaces:**
- Consumes: `escape_template` (Task 2). The line formats in Shared contracts.
- Produces, in `commands.py`:
  - `PROGRESS_TEMPLATE = 'download:BVD-PROGRESS %(info.format_id)j %(progress.{status,downloaded_bytes,total_bytes,total_bytes_estimate,speed,eta,fragment_index,fragment_count})j'`
  - `PARTS_PRINT = 'before_dl:BVD-PARTS %(format_id)j %(requested_formats.:.{format_id,filesize,filesize_approx})j'`
  - `DONE_PRINT = 'after_move:BVD-DONE %(filepath)j'`
  - `build_probe_cmd(req: dict, cookie_path: Path | None, ytdlp_cmd: Sequence[str] = ("yt-dlp",)) -> list[str]`
  - `build_download_cmd(req: dict, cookie_path: Path | None, home: Path, temp: Path, stem: str, subs: bool, ytdlp_cmd: Sequence[str] = ("yt-dlp",)) -> list[str]`
- Produces, in `probe.py`: `parse_probe(info: dict, kind: str, fallback_title: str | None = None) -> dict` (a ProbeInfo with `useCookies=False`), `needs_login(output: str) -> bool`, `is_drm_error(output: str) -> bool`, `short_error(output: str) -> str`

Shared argument rules for both builders: `[*ytdlp_cmd, "--ignore-config", "--js-runtimes", "node", "--no-playlist", "--no-warnings"]`. Then add `--cookies <path>` if a cookie path is given. Use `--referer <value>` from `headers["Referer"]`, or from `req["referer"]` when there is no such header. Pass every other header as `--add-headers "Name:Value"`. Add `--force-generic-extractor` when `kind == "stream"`. Put `"--", url` last.
- Probe adds `-J --flat-playlist`.
- Download adds `-f "bv*+ba/b"`, `-S "res,fps,vcodec:h264,acodec:aac"` (or `res:<height>,...` when a height is given), `--merge-output-format mp4 --remux-video mp4 -N 8 --embed-metadata --no-overwrites --no-mtime --no-simulate --newline --quiet --progress --progress-delta 0.5 --progress-template PROGRESS_TEMPLATE --print PARTS_PRINT --print DONE_PRINT -P home:<home> -P temp:<temp> -o "<escaped stem>.%(ext)s"`. When `subs` is true, also add `--embed-subs --sub-langs all,-live_chat`. Leave out `--write-auto-subs`, so only real subtitles get embedded.

- [ ] **Step 1: Write the failing tests**

`test_commands.py`, which asserts on membership and adjacency (write a small `adjacent(cmd, a, b)` helper):
- `test_probe_site_no_cookies`: the command starts with `["yt-dlp", "--ignore-config", "--js-runtimes", "node"]`, contains `-J` and `--flat-playlist`, ends with `["--", url]`, and contains neither `--cookies` nor `--force-generic-extractor`.
- `test_probe_stream_headers`: for `headers={"Referer": "https://bitfan.net/live/1", "Origin": "https://bitfan.net", "User-Agent": "UA"}`, the command has the pairs `--referer https://bitfan.net/live/1`, `--add-headers Origin:https://bitfan.net`, `--add-headers User-Agent:UA` and `--force-generic-extractor`.
- `test_embed_referer`: with `req["referer"] = "https://blog.example/post"` and no headers, the command has `--referer https://blog.example/post`.
- `test_download_best`: `-S res,fps,vcodec:h264,acodec:aac`, `-f bv*+ba/b`, `--merge-output-format mp4`, `--remux-video mp4`, `-N 8`, `--no-overwrites`, `--no-mtime`, `-P home:/dl`, `-P temp:/tmp/x`, `-o 100%% real.%(ext)s` for stem `"100% real"`, `--progress-template PROGRESS_TEMPLATE`, and both `--print` values.
- `test_download_height`: height 1080 gives `-S res:1080,fps,vcodec:h264,acodec:aac`.
- `test_download_subs_toggle`: with `subs=True` the command has `--embed-subs` and `--sub-langs all,-live_chat`. With `subs=False` it has neither.
- `test_cookies`: `--cookies /w/c.txt` appears when a cookie path is given.

`test_probe_parse.py`:

```python
YT = {"title": "Clip", "extractor_key": "Youtube", "thumbnail": "https://i.ytimg.com/vi/x/maxres.jpg", "duration": 3725,
      "formats": [{"format_id": "315", "height": 2160, "vcodec": "vp9", "protocol": "https", "url": "u1"},
                  {"format_id": "299", "height": 1080, "vcodec": "avc1", "protocol": "https", "url": "u2"},
                  {"format_id": "137", "height": 1080, "vcodec": "avc1", "protocol": "https", "url": "u3"},
                  {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "protocol": "https", "url": "u4"}]}
def test_site(self):
    self.assertEqual(parse_probe(YT, "site"), {"isPlaylist": False, "title": "Clip", "thumbnail": YT["thumbnail"],
        "duration": 3725, "extractor": "Youtube", "live": False, "drm": False, "heights": [2160, 1080],
        "childUrls": [], "useCookies": False})
def test_playlist(self):  self.assertTrue(parse_probe({"_type": "playlist", "title": "x"}, "site")["isPlaylist"])
def test_all_drm(self):   # every format has has_drm=True → drm True, heights []
def test_mixed_drm(self): # one DRM 1080 format, one clear 720 → drm False, heights [720]
def test_live(self):      # is_live=True → live; live_status "is_upcoming" → live; "was_live" → not live
def test_hls_children_and_stream_title(self):
    info = {"title": "master", "extractor_key": "Generic", "manifest_url": "https://c/master.m3u8",
            "formats": [{"format_id": "hls-720", "height": 720, "vcodec": "avc1", "protocol": "m3u8_native", "url": "https://c/720.m3u8"}]}
    p = parse_probe(info, "stream", fallback_title="Fan club live 2026/10/01")
    self.assertEqual((p["childUrls"], p["title"]), (["https://c/720.m3u8"], "Fan club live 2026/10/01"))
def test_needs_login(self):
    for s in ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video",
              "ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users.",
              "ERROR: [youtube] abc: Join this channel to get access to members-only content like this video"):
        self.assertTrue(needs_login(s))
    for s in ("ERROR: [youtube] abc: Video unavailable", "ERROR: HTTP Error 404: Not Found"):
        self.assertFalse(needs_login(s))
def test_drm_error(self):
    self.assertTrue(is_drm_error("ERROR: [generic] x: This video is DRM protected"))
    self.assertFalse(is_drm_error("ERROR: HTTP Error 403: Forbidden"))
def test_short_error(self):
    self.assertEqual(short_error("[info] x\nERROR: [vimeo] 123: HTTP Error 403: Forbidden\n"), "[vimeo] 123: HTTP Error 403: Forbidden")
    self.assertEqual(short_error(""), "yt-dlp failed")
    self.assertEqual(len(short_error("ERROR: " + "x" * 1000)), 300)   # ends with "…"
```

- [ ] **Step 2: Run** `... -p 'test_commands.py' -v` and `... -p 'test_probe_parse.py' -v`. Expected: FAIL.
- [ ] **Step 3: Implement `commands.py` and the four pure functions in `probe.py`.** `heights` come only from formats with `vcodec != "none"`, a `height`, and no `has_drm`. `childUrls` are the `url`s of formats whose `protocol` starts with `m3u8`. Leave out `manifest_url`. Use `title = fallback_title or info.get("title") or ""` for streams, and `info.get("title") or ""` for sites. `drm` is true when there are formats and all of them have `has_drm`. `needs_login` matches, case-insensitively, `Sign in`, `Private video`, `members-only`, `This video is private`. `is_drm_error` matches `\bDRM\b`. `short_error` takes the last line starting with `ERROR:` and strips that prefix. If there is no such line, it takes the last non-empty line. It caps the result at 300 characters, the last one being `…`.
- [ ] **Step 4: Run** both test files. Expected: PASS.
- [ ] **Step 5: Verify against real yt-dlp.** Build a download command for `https://www.youtube.com/watch?v=jNQXAC9IVRw` with `home` and `temp` under a scratch dir, and run it. Expected output: a `BVD-PARTS "133+140" [...]` line, `BVD-PROGRESS` lines, then `BVD-DONE "<home>/Me at the zoo.mp4"`. The temp dir must be empty afterwards.
- [ ] **Step 6: Commit** `git commit -m "feat(helper): yt-dlp command builders and probe parsing"`

### Task 6: HLS summary and probe runner

**Files:**
- Create: `helper/bvd/hls.py`
- Modify: `helper/bvd/probe.py` (add `run_probe`)
- Create: `helper/tests/fake_ytdlp.py` (a test double, reused in Tasks 7 and 9)
- Test: `helper/tests/test_hls.py`, `helper/tests/test_run_probe.py`

**Interfaces:**
- Consumes: `build_probe_cmd`, `parse_probe`, `needs_login`, `is_drm_error`, `short_error` (Task 5), `write_cookie_file` (Task 3)
- Produces: `hls_summary(text: str) -> {"master": bool, "live": bool, "duration": float|None}`, `fetch_text(url: str, headers: dict, cookie_path: Path | None, timeout: float = 15) -> str`, and `run_probe(req: dict, work_dir: Path, ytdlp_cmd: Sequence[str] = ("yt-dlp",), timeout: float = 90) -> dict`, which returns the reply body `{"ok": True, "info": ProbeInfo}` or `{"ok": False, "error": str, "drm": bool}` without an `id`.

`fake_ytdlp.py`: when the env var `FAKE_YTDLP_LOG` is set, append `json.dumps(sys.argv[1:])` to that file. Then act on `FAKE_YTDLP_MODE`:
- `probe-ok`: print a YT-like info JSON and exit 0.
- `probe-login`: without `--cookies`, write `ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video` to stderr and exit 1. With it, behave like `probe-ok`.
- `probe-drm`: write `ERROR: [generic] x: This video is DRM protected` to stderr and exit 1.
- `hang`: `time.sleep(30)`.
- The `dl-*` modes are added in Task 7.

`run_probe` rules:
- Write the cookie file into `work_dir` when `req["cookies"]` is non-empty, and always delete it in `finally`.
- When `extractor` starts with `Youtube`, try without cookies first. Retry with cookies only if the first attempt failed, `needs_login(output)` is true, and there are cookies. For any other extractor, use cookies whenever there are any.
- Set `info.useCookies` to whether the successful attempt used cookies.
- On a timeout, return `error = "Timed out while checking this video"`.
- When `streamKind == "hls"`, `fetch_text` the first `childUrls` entry (or `url` when there are none) and apply `hls_summary`: `live |= summary.live`, and `duration = duration or summary.duration`. If the fetch fails, log it to stderr and keep the probe result.
- `fetch_text` uses `urllib.request` with an `HTTPCookieProcessor` over `yt_dlp.cookies.YoutubeDLCookieJar(cookie_path).load()`, sends the captured headers, and reads at most 2 MB.

- [ ] **Step 1: Write the failing tests**

`test_hls.py`:
- `test_master`: text with `#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n720.m3u8\n` → `{"master": True, "live": False, "duration": None}`
- `test_vod`: `#EXTINF:6.0,` ×3 plus `#EXTINF:4.5,` and `#EXT-X-ENDLIST` → `{"master": False, "live": False, "duration": 22.5}`
- `test_live`: the same without `#EXT-X-ENDLIST` → `live: True`, `duration: 22.5`
- `test_vod_type_without_endlist`: `#EXT-X-PLAYLIST-TYPE:VOD` and no ENDLIST → `live: False`

`test_run_probe.py`. Use `[sys.executable, FAKE]` as `ytdlp_cmd`, `mock.patch.dict(os.environ, ...)` for the mode and log, and a temp `work_dir`:
- `test_youtube_tries_without_cookies_first`: mode `probe-login`, `extractor="Youtube"`, one cookie → `ok` is true, `info["useCookies"]` is true, the log has 2 calls, and only the second contains `--cookies`.
- `test_youtube_public_skips_cookies`: mode `probe-ok` → 1 call with no `--cookies`, and `useCookies` is false.
- `test_other_sites_use_cookies`: `extractor="Vimeo"` → 1 call with `--cookies`, and `useCookies` is true.
- `test_cookie_file_deleted`: after any run, `list(work_dir.glob("cookies-*"))` is `[]`.
- `test_drm_error_flagged`: mode `probe-drm` → `{"ok": False, "error": "[generic] x: This video is DRM protected", "drm": True}`
- `test_probe_timeout`: mode `hang` with `timeout=1` → `{"ok": False, "error": "Timed out while checking this video", "drm": False}`
- `test_hls_live_detected`: mode `probe-ok`, `kind="stream"`, `streamKind="hls"`, with `bvd.probe.fetch_text` patched to return a playlist that has no ENDLIST → `info["live"]` is true.

- [ ] **Step 2: Run** both files. Expected: FAIL.
- [ ] **Step 3: Implement** `hls.py`, `fake_ytdlp.py` and `run_probe`. Use `subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)`, and kill the process if it times out.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(helper): probe runner with youtube cookie fallback and hls live detection"`

### Task 7: Download manager

**Files:**
- Create: `helper/bvd/downloads.py`
- Modify: `helper/tests/fake_ytdlp.py` (add the `dl-*` modes)
- Test: `helper/tests/test_downloads.py`

**Interfaces:**
- Consumes: `build_download_cmd`, `short_error` (Task 5), `ProgressTracker` (Task 4), `sanitize_title`, `unique_path` (Task 2), `write_cookie_file` (Task 3)
- Produces: `class DownloadManager(emit: Callable[[dict], None], downloads_dir: Path, work_dir: Path, ytdlp_cmd: Sequence[str] = ("yt-dlp",))` with `start(req: dict) -> None` (non-blocking, one thread per download), `cancel(download_id: str) -> None` and `cancel_all() -> None`. Every event it emits carries `downloadId`, matching Shared contracts.

Behaviour:
- Under a lock, pick the final path with `unique_path(downloads_dir, sanitize_title(req["title"]), reserved=<in-flight paths>)`. Reserve that path until the download ends, and pass its stem to `build_download_cmd`.
- The temp dir is `work_dir / downloadId`. It holds the cookie file (only when `useCookies`) and yt-dlp's temp files, and it gets `rmtree`d in `finally`.
- Launch with `subprocess.Popen(cmd, stdout=PIPE, stderr=STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})`. Feed every line to the tracker and emit the non-`None` results. Keep the last 50 other lines for error messages.
- If the exit code is 0 and `done` was emitted, that's success. If the exit code is 0 without `done`, emit error `"yt-dlp finished without producing a file"`.
- If the process failed with `subs=True` and the output contains `subtitles`, run once more with `subs=False`.
- On any other failure, emit `{"event": "error", "message": short_error(output)}`.
- To cancel: `os.killpg(pid, SIGTERM)`, wait 5 s, then `SIGKILL`. After that, emit `cancelled` instead of `error`.

`fake_ytdlp.py` download modes read `-P home:`, `-P temp:` and `-o` from argv. The final name is the `-o` value with `%%`→`%` and `%(ext)s`→`mp4`.
- `dl-ok`: print `BVD-PARTS "1+2" [...]` (sizes 100 and 50), two progress lines per part plus `finished`, write `b"video"` to the final path, print `BVD-DONE "<path>"`, exit 0.
- `dl-subs-fail`: if `--embed-subs` is in argv, print `ERROR: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests` and exit 1. Otherwise behave like `dl-ok`.
- `dl-fail`: print `ERROR: [vimeo] 123: HTTP Error 403: Forbidden` and exit 1.
- `dl-slow`: print the PARTS line and one progress line, create `<temp>/x.part`, then sleep 30.

- [ ] **Step 1: Write the failing tests.** Collect events in a `queue.Queue`, and write a helper `wait_for(q, event, timeout=10)` that returns the list of events up to and including that one.
- `test_success`: `dl-ok`, title `"Clip"` → the events include `progress`, `merging`, then `done` with path `downloads_dir/"Clip.mp4"`. The file exists, and `work_dir/<id>` doesn't.
- `test_existing_file_not_overwritten`: write `b"old"` to `Clip.mp4` first → `done` path is `Clip (1).mp4`, and `Clip.mp4` still reads `b"old"`.
- `test_subtitle_failure_retries_without_subs`: `dl-subs-fail` → `done`. The log has 2 calls, and the second has no `--embed-subs`.
- `test_failure_reports_error`: `dl-fail` → `{"event": "error", "downloadId": id, "message": "[vimeo] 123: HTTP Error 403: Forbidden"}`, and `downloads_dir` is empty.
- `test_cancel_kills_and_cleans`: `dl-slow` → wait for `progress`, call `cancel(id)` → `cancelled` arrives within 10 s, `work_dir/<id>` is gone, and `downloads_dir` is empty.
- `test_concurrent_same_title_get_distinct_names`: start two `dl-ok` downloads titled `"Clip"` back to back → the two done paths are `{"Clip.mp4", "Clip (1).mp4"}`.
- [ ] **Step 2: Run** `... -p test_downloads.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `DownloadManager` and the fake's `dl-*` modes.
- [ ] **Step 4: Run.** Expected: PASS, and the whole helper suite still passes.
- [ ] **Step 5: Commit** `git commit -m "feat(helper): download manager with cancel, temp dir and subtitle fallback"`

### Task 8: URL matching, reveal and environment

**Files:**
- Create: `helper/bvd/matching.py`, `helper/bvd/reveal.py`, `helper/bvd/env.py`
- Test: `helper/tests/test_matching.py`, `helper/tests/test_reveal.py`, `helper/tests/test_env.py`

**Interfaces:**
- Produces:
  - `match_url(url: str) -> str | None`
  - `reveal_command(path: Path) -> list[str]`, `reveal(path: Path) -> None`
  - `find_tools() -> {"ytDlp": str|None, "ffmpeg": bool, "node": bool}`, `downloads_dir() -> Path`, `cache_dir() -> Path`

`match_url` rules: only `http`/`https` URLs. Load `[c for c in gen_extractor_classes() if c.ie_key() != "Generic"]` once and cache it at module level (about 0.33 s). Take the **first** class whose `suitable(url)` is true. Return its `ie_key()` only if `getattr(c, "_RETURN_TYPE", None) in ("video", "any")` and `c.working()`. Otherwise return `None`. Playlist pages and unknown types fall through, so they never trigger a network probe.

- [ ] **Step 1: Write the failing tests.** These expectations were checked on 2026-10-26:

```python
CASES = {"https://vimeo.com/76979871": "Vimeo", "https://player.vimeo.com/video/76979871": "Vimeo",
         "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "Youtube", "https://youtu.be/dQw4w9WgXcQ": "Youtube",
         "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123": "YoutubeTab",
         "https://www.youtube.com/": None, "https://vimeo.com/channels/staffpicks": None,
         "https://example.com/foo.m3u8": None, "https://bitfan.net/": None, "about:blank": None}
```

`test_reveal_command`: for `Path("/home/fran/Descargas/it's ライブ.mp4")`, the command equals `["gdbus", "call", "--session", "--dest", "org.freedesktop.FileManager1", "--object-path", "/org/freedesktop/FileManager1", "--method", "org.freedesktop.FileManager1.ShowItems", "['" + path.as_uri() + "']", ""]`. Also assert that `"'" not in path.as_uri()`.
`test_downloads_dir`: with `subprocess.run` patched to return stdout `"/home/fran/Descargas\n"`, the result is `Path("/home/fran/Descargas")`. When it raises `FileNotFoundError`, the result is `Path.home() / "Downloads"`.
`test_cache_dir`: `XDG_CACHE_HOME=/c` → `Path("/c/brave-video-downloader")`. With it unset → `~/.cache/brave-video-downloader`.

- [ ] **Step 2: Run** the three files. Expected: FAIL.
- [ ] **Step 3: Implement.** `reveal` runs `reveal_command` with `timeout=5`. If that raises or exits non-zero, it falls back to `subprocess.Popen(["xdg-open", str(path.parent)], start_new_session=True)`. `find_tools` uses `shutil.which` and gets the version from `yt-dlp --version` (stripped).
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(helper): extractor matching, show-in-folder, environment checks"`

### Task 9: Host dispatcher and entry point

**Files:**
- Create: `helper/bvd/host.py`, `helper/bvd_host.py` (executable, `#!/usr/bin/python3`, calls `sys.exit(bvd.host.main())`)
- Test: `helper/tests/test_host.py`

**Interfaces:**
- Consumes: everything from Tasks 1–8.
- Produces: `class Host(inp: BinaryIO, out: BinaryIO, *, ytdlp_cmd: Sequence[str], downloads_dir: Path, work_dir: Path)` with `run() -> int`, and `main() -> int`. `main` reads three test overrides from the environment: `BVD_YTDLP_CMD` (a JSON list, default `["yt-dlp"]`), `BVD_DOWNLOAD_DIR` (default `downloads_dir()`), and `XDG_CACHE_HOME` (through `cache_dir()`). The work dir is `cache_dir()/"work"`.

Dispatch, following the Shared contracts table:
- `hello`, `match` and `cancel` run inline.
- `probe` and `reveal` run on a `ThreadPoolExecutor(max_workers=4)`.
- `download` replies `{id, ok: true}` and then calls `manager.start`.
- An unknown type replies `{id, ok: false, error: "unknown request type: <type>"}`. A missing type gets the same reply with `<type>` = `None`.
- Any exception in a handler becomes `{id, ok: false, error: str(e)}`.
- All writes go through one lock. If a reply is too large (`MessageTooLarge`), send `{id, ok: false, error: "reply too large"}` instead.
- On EOF: `manager.cancel_all()`, shut down the executor, return 0.
- `logging` goes to stderr only.

- [ ] **Step 1: Write the failing tests.** Spawn `[sys.executable, "helper/bvd_host.py"]` with `BVD_YTDLP_CMD=[python, fake]`, a temp `BVD_DOWNLOAD_DIR` and a temp `XDG_CACHE_HOME`. Send framed requests, close stdin, then read **every** frame from stdout:
- `test_hello`: the reply has `ok` true, `version` 1, and the keys `ytDlp`, `ffmpeg`, `node`, `downloadDir`.
- `test_match`: `{"id": 2, "type": "match", "url": "https://vimeo.com/76979871"}` → `{"id": 2, "ok": True, "extractor": "Vimeo"}`
- `test_unknown`: `{"id": 3, "type": "nope"}` → `{"id": 3, "ok": False, "error": "unknown request type: nope"}`
- `test_download_events`: with `FAKE_YTDLP_MODE=dl-ok`, a download request (`downloadId` `"d1"`) → the reply has `ok` true, and a `done` event for `"d1"` arrives before EOF. Keep stdin open until `done`.
- `test_stdout_is_only_frames`: after all of the above, the bytes left on stdout after the last frame are `b""`, and the process exits 0 within 5 s of stdin closing.
- [ ] **Step 2: Run** `... -p test_host.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `host.py` and `bvd_host.py`, then `chmod +x helper/bvd_host.py`.
- [ ] **Step 4: Run** the whole helper suite. Expected: all PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(helper): native host dispatcher"`

### Task 10: Extension scaffold and media classifier

**Files:**
- Create: `package.json` (`{"private": true, "type": "module", "scripts": {"test": "node --test 'extension/test/*.test.js'"}}`, no dependencies)
- Create: `extension/manifest.json`, `extension/icons/icon{16,32,48,128}.png`, `extension/background.js` (empty module for now), `extension/lib/media.js`
- Test: `extension/test/media.test.js`

**Interfaces:**
- Produces: `classifyRequest({url, method, statusCode, requestHeaders, responseHeaders}) -> null | {kind: "hls"|"dash"|"file", url, size: number|null}`, where both header arguments are `[{name, value}]`.

`manifest.json`: `manifest_version` 3, `name` "Brave Video Downloader", `version` "0.1.0", `minimum_chrome_version` "116", `key` from Global Constraints, `permissions` `["webRequest", "webNavigation", "cookies", "storage", "nativeMessaging", "scripting"]`, `host_permissions` `["<all_urls>"]`, `background` `{"service_worker": "background.js", "type": "module"}`, `action` `{"default_popup": "popup/popup.html", "default_icon": {...}}`, `icons`.

Icons: a white ↓ arrow on a rounded `#e5533d` square. For each size N, run `magick -size NxN xc:none -fill '#e5533d' -draw 'roundrectangle 0,0 N-1,N-1 R,R' -fill white -draw 'polygon …' extension/icons/iconN.png`. Draw the arrow's polygon scaled to N.

Classification rules:
- Only `GET` requests with status 200 or 206.
- Segments return `null`: a path ending in `.ts`, `.m4s` or `.aac`, or a content type of `video/mp2t` or `video/iso.segment`.
- `hls`: the path ends in `.m3u8`, or the content type (lowercased, without parameters) is one of `application/vnd.apple.mpegurl`, `application/x-mpegurl`, `audio/mpegurl`, `audio/x-mpegurl`.
- `dash`: the path ends in `.mpd`, or the content type is `application/dash+xml`.
- `file`: the content type starts with `video/`, or the path ends in `.mp4` or `.webm`. Size is the Content-Range total on a 206, otherwise Content-Length, and it must be ≥ 1 048 576. An unknown size means `null`.
- A request `Range` header that doesn't start with `bytes=0-` (a mid-file range) means `null`.

- [ ] **Step 1: Write the failing tests** (`node:test` + `node:assert/strict`), using a helper `req(url, {ct, len, status = 200, method = "GET", range, contentRange})`:
- `hls by extension`: `https://cdn.bitfan.net/live/abc/master.m3u8?token=1` with ct `application/octet-stream` → `{kind: "hls", url, size: null}`
- `hls by content type`: `https://x/playlist?id=1` with ct `application/x-mpegURL; charset=utf-8` → `hls`
- `dash`: `.mpd`, and ct `application/dash+xml` → `dash`
- `big mp4`: ct `video/mp4`, len `"5242880"` → `{kind: "file", size: 5242880}`
- `small mp4`: len `"500000"` → `null`
- `range from 0`: status 206, range `bytes=0-`, contentRange `bytes 0-1048575/73400320` → size `73400320`
- `mid-file range`: range `bytes=1048576-` → `null`
- `segments`: `.ts`, `.m4s`, ct `video/mp2t`, ct `video/iso.segment` → each `null`
- `POST or 404` → `null`
- [ ] **Step 2: Run** `node --test 'extension/test/*.test.js'`. Expected: FAIL (module not found).
- [ ] **Step 3: Implement** `media.js`, the manifest and the icons.
- [ ] **Step 4: Run.** Expected: PASS. Then load `extension/` unpacked in `brave://extensions` (Developer mode). Expected: no manifest errors, and the ID shows as `ighfmliadocnhmlklegpoghakpacgfnf`.
- [ ] **Step 5: Commit** `git commit -m "feat(extension): manifest, icons and media request classifier"`

### Task 11: Install script

**Files:**
- Create: `helper/bvd/install_util.py`, `install.sh` (executable)
- Test: `helper/tests/test_install_util.py`

**Interfaces:**
- Consumes: `extension/manifest.json` `key` (Task 10), `helper/bvd_host.py` (Task 9)
- Produces: `extension_id(key_b64: str) -> str`, `host_manifest(host_path: str, ext_id: str) -> dict`, and `main(argv) -> int`. `python3 -m bvd.install_util <manifest.json> <host_path>` prints the host manifest JSON.

ID algorithm: take the first 32 hex characters of `sha256(base64decode(key))` and map each digit `0-9a-f` to `a-p`.

`install.sh` (`set -euo pipefail`). Before the dependency check, use only bash builtins, so the check still works with an empty PATH. Find the repo with `REPO="$(cd "${BASH_SOURCE[0]%/*}" && pwd)"`.
1. `command -v` each of `python3`, `yt-dlp`, `ffmpeg`. For any that are missing, print `Missing: <names>` and `Install with: sudo dnf install <names>`, then exit 1. If `node` is missing, only warn: `YouTube needs Node.js: sudo dnf install nodejs`.
2. `chmod +x helper/bvd_host.py`, then `mkdir -p "${XDG_CONFIG_HOME:-$HOME/.config}/BraveSoftware/Brave-Browser/NativeMessagingHosts"`. Write `com.fran.video_downloader.json` there with `(cd helper && python3 -m bvd.install_util ../extension/manifest.json "$REPO/helper/bvd_host.py")`.
3. Print the extension ID and the steps: open `brave://extensions`, turn on Developer mode, Load unpacked → `$REPO/extension`, then reopen the popup.

- [ ] **Step 1: Write the failing tests**

```python
KEY = "<the key from Global Constraints>"
def test_extension_id(self):
    self.assertEqual(extension_id(KEY), "ighfmliadocnhmlklegpoghakpacgfnf")
def test_manifest_key_matches(self):
    self.assertEqual(extension_id(json.load(open("extension/manifest.json"))["key"]), "ighfmliadocnhmlklegpoghakpacgfnf")
def test_host_manifest(self):
    self.assertEqual(host_manifest("/r/helper/bvd_host.py", "ighfmliadocnhmlklegpoghakpacgfnf"), {
        "name": "com.fran.video_downloader", "description": "Brave Video Downloader helper",
        "path": "/r/helper/bvd_host.py", "type": "stdio",
        "allowed_origins": ["chrome-extension://ighfmliadocnhmlklegpoghakpacgfnf/"]})
```

- [ ] **Step 2: Run** `... -p test_install_util.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `install_util.py` and `install.sh`.
- [ ] **Step 4: Verify.** Run the tests (expected PASS). Then run `H=$(mktemp -d); HOME=$H XDG_CONFIG_HOME= ./install.sh`. Expected: exit 0, and `$H/.config/BraveSoftware/Brave-Browser/NativeMessagingHosts/com.fran.video_downloader.json` holds valid JSON whose `path` points at this repo. Then run `env -i PATH=/nonexistent /usr/bin/bash ./install.sh`. Expected: exit 1, printing `sudo dnf install python3 yt-dlp ffmpeg`.
- [ ] **Step 5: Install it for real** with `./install.sh`. Expected: the manifest is written to the real `~/.config/...`, and the three other hosts in that folder are untouched.
- [ ] **Step 6: Commit** `git commit -m "feat: install script registers the native host"`

### Task 12: Request context (replay headers and cookies)

**Files:**
- Create: `extension/lib/request.js`
- Test: `extension/test/request.test.js`

**Interfaces:**
- Produces: `pickReplayHeaders(requestHeaders: {name, value}[]) -> {Referer?, Origin?, "User-Agent"?}`, `cookieDomains(urls: string[]) -> string[]` (unique, sorted), `wireCookies(chromeCookies: object[]) -> WireCookie[]` (mapped to the WireCookie fields, de-duplicated by `domain|path|name`, first one wins)

`cookieDomains`: skip anything that isn't http(s). Keep IPs and single-label hosts as they are. Otherwise keep the last two labels, or the last three when the TLD has two letters and the second-to-last label is one of `co com ne or ac go net org gov edu`. Over-collecting cookies is harmless, because yt-dlp only sends a cookie to the domains it matches.

- [ ] **Step 1: Write the failing tests**
- `pickReplayHeaders([{name: "referer", value: "https://bitfan.net/live/1"}, {name: "User-Agent", value: "UA"}, {name: "Accept", value: "*/*"}, {name: "origin", value: "https://bitfan.net"}])` deep-equals `{Referer: "https://bitfan.net/live/1", "User-Agent": "UA", Origin: "https://bitfan.net"}`
- `cookieDomains(["https://www.bitfan.net/live/1", "https://cdn2.bitfan-cdn.jp/x.m3u8", "https://www.example.co.jp/", "http://192.168.1.10/x", "http://localhost:8080/", "about:blank", "blob:https://x/1"])` deep-equals `["192.168.1.10", "bitfan-cdn.jp", "bitfan.net", "example.co.jp", "localhost"]`
- `wireCookies` on two cookies with the same domain, path and name, plus one other, each carrying extra `storeId`, `sameSite` and `session` fields → 2 results that hold exactly the WireCookie keys, with `expirationDate` only where the input had one.
- [ ] **Step 2: Run** `node --test 'extension/test/*.test.js'`. Expected: FAIL.
- [ ] **Step 3: Implement** `request.js`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(extension): replay headers and cookie collection helpers"`

### Task 13: Helper client

**Files:**
- Create: `extension/lib/helper.js`
- Test: `extension/test/helper.test.js`

**Interfaces:**
- Consumes: the Shared contracts native messages.
- Produces: `class HelperClient({connect: () => Port, lastError: () => string|undefined})` with `start(): Promise<helloReply>`, `request(type: string, fields: object): Promise<reply>`, `onEvent(fn)`, `onStatus(fn)`, and a `status` getter returning `{status, message, fix}`. In production, `connect = () => chrome.runtime.connectNative("com.fran.video_downloader")` and `lastError = () => chrome.runtime.lastError?.message`.

Rules:
- `request` assigns an incrementing `id` and resolves with the matching reply. If the reply has `ok: false`, it rejects with `Error(reply.error)` that has `err.reply = reply` attached.
- Status after `hello`: `ok`, or `deps` with `message: "Missing: yt-dlp, ffmpeg"` and `fix: "sudo dnf install yt-dlp ffmpeg"`. The names come from `ytDlp === null`, `ffmpeg === false` and `node === false`, where node maps to the dnf package `nodejs`.
- On disconnect: reject every pending request with `Error("Helper stopped: " + lastError())`. Set the status to `missing` with `message: "The helper isn't installed or didn't start (" + lastError() + ")."` and `fix: "./install.sh"`. If `start()` was still pending, it rejects too.
- Calling `start()` again creates a new port.

- [ ] **Step 1: Write the failing tests** with a `FakePort` (`postMessage` records the message, `onMessage` and `onDisconnect` collect listeners, and the methods `reply(msg)` and `drop()` fire them):
- `start resolves and status ok`
- `deps missing`: hello `{ytDlp: null, ffmpeg: false, node: true}` → status `{status: "deps", message: "Missing: yt-dlp, ffmpeg", fix: "sudo dnf install yt-dlp ffmpeg"}`
- `out-of-order replies correlate by id`
- `ok:false rejects with reply attached`: a reply `{ok: false, error: "x", drm: true}` → the rejection has `err.message === "x"` and `err.reply.drm === true`.
- `test_disconnect_rejects_pending`: with two requests in flight, `drop()` with lastError `"Native host has exited."` → both reject with `"Helper stopped: Native host has exited."`, and status becomes `missing`.
- `host not found`: `drop()` before the hello reply with `"Specified native messaging host not found."` → `start()` rejects, and `status.message` contains that text.
- `events and status listeners fire`
- `start again reconnects`: `connect` is called twice.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** `helper.js`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(extension): native helper client"`

### Task 14: Tab store

**Files:**
- Create: `extension/lib/tabs.js`
- Test: `extension/test/tabs.test.js`

**Interfaces:**
- Produces: `visibleItems(items: Item[]) -> Item[]` and `class TabStore` with:
  - `addStream(tabId, {kind, url, size, headers, pageUrl}) -> Item|null` (`null` when the URL is already known)
  - `addSite(tabId, {url, pageUrl, referer, extractor}) -> Item|null`
  - `setProbe(tabId, key, {ok, info?, error?, drm?})`
  - `setProbing(tabId, key)`
  - `setPageMeta(tabId, {title, thumbnail})`
  - `reset(tabId)`, `resetSite(tabId)`, `removeTab(tabId)`
  - `get(tabId, key) -> Item|undefined`
  - `items(tabId) -> Item[]` (visible ones only), `count(tabId) -> number`
  - `allItems() -> [tabId, Item][]`
  - `onChange(fn(tabId))`

Rules:
- New items start as `status: "probing"`.
- A site item's title is the URL until its probe succeeds, and then `info.title`. A stream item's title and thumbnail come from the tab's page meta, both when the meta is set and for items added later.
- A successful probe sets `status: "ready"` and `info`. If `info.isPlaylist` is true, the item is removed instead.
- A failed probe sets `status: "failed"`, `error`, and `drm: !!drm`.
- `visibleItems`: if any `site` item exists, hide every `stream` item. Hide any stream item whose URL is in another item's `info.childUrls`. Site items come first, then stream items in the order they were found.
- `onChange` fires after every mutation.

- [ ] **Step 1: Write the failing tests**
- `duplicate stream ignored`: the second `addStream` with the same URL returns `null`, and `count` is 1.
- `site hides streams`: one stream plus one site → `items()` is just the site item.
- `master hides its media playlists`: add `…/master.m3u8` and `…/720.m3u8`, then `setProbe(master, {ok: true, info: {childUrls: ["…/720.m3u8"], …}})` → `items()` is just the master.
- `playlist probe removes item`: `info.isPlaylist` true → the item is gone.
- `failed probe keeps error and drm`
- `resetSite keeps streams`: `resetSite` removes only the site items, and `reset` removes everything.
- `tabs isolated`: items in tab 1 don't show up in tab 2.
- `page meta applies to existing and new stream items`
- `onChange fires with tabId`
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** `tabs.js`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(extension): per-tab media store with de-duplication"`

### Task 15: Download store

**Files:**
- Create: `extension/lib/downloads.js`
- Test: `extension/test/downloads.test.js`

**Interfaces:**
- Consumes: `Item` and `Download` from Shared contracts, and the helper events.
- Produces: `class DownloadStore({storage, now = Date.now})` with:
  - `load(): Promise`
  - `create({item, tabId, height, request}) -> Download` (`downloadId` is `request.downloadId`, which the caller generates with `crypto.randomUUID()`)
  - `apply(event)`
  - `dismiss(downloadId)`
  - `get(downloadId)`
  - `list() -> Download[]` (newest first)
  - `failActive(message)`
  - `onChange(fn)`

  `storage` has the shape of `chrome.storage.local` (`get(key) -> Promise<{[key]: value}>`, `set(obj) -> Promise`), and the data is kept under the key `downloads`.

Rules:
- `create` takes `title`, `thumbnail` and `duration` from `item.info` (falling back to `item.title` and `item.thumbnail`). It sets `tag` to `""` (the popup computes it), `state: "downloading"` and `percent: 0`.
- `progress` updates `percent`, `speed` and `eta`. `merging` sets the state. `done` sets `state: "done"`, `path`, `percent: 100` and `finishedAt: now()`. `error` sets `state: "error"`, `error` and `finishedAt`. `cancelled` removes the record.
- Events with an unknown `downloadId` are ignored.
- Persist only `done` and `error` records, keeping the newest 20 by `finishedAt`, after every change to them and after `dismiss`.
- `failActive(message)` turns every `downloading` or `merging` record into `error` with that message.

- [ ] **Step 1: Write the failing tests** (with a `FakeStorage` backed by a plain object):
- `create then progress, merging, done`, where `done` is persisted.
- `error persisted with message`
- `cancelled removes`
- `dismiss removes and persists`
- `keeps last 20 finished`: finish 25 → storage holds 20, and `list()` returns the 20 newest.
- `load restores finished`
- `test_fail_active`: a `downloading` record and a `merging` one → both become `error` with `"The helper stopped, so this download stopped."`. A `done` record stays as it is.
- `unknown id ignored`
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** `downloads.js`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(extension): download store with history of 20"`

### Task 16: Service worker wiring

**Files:**
- Modify: `extension/background.js`
- Create: `extension/lib/pagemeta.js` (exports `readPageMeta()`, a self-contained function for `chrome.scripting.executeScript`)

**Interfaces:**
- Consumes: `classifyRequest` (Task 10), `pickReplayHeaders`, `cookieDomains`, `wireCookies` (Task 12), `HelperClient` (13), `TabStore` (14), `DownloadStore` (15), and the popup port protocol from Shared contracts.
- Produces: the popup port behaviour, plus `globalThis.bvd = {tabs, downloads, helper}` for debugging from the SW console.

Wiring. Register every listener synchronously at the top level.
- On startup: `helper.start()` and `downloads.load()`.
- `webRequest.onBeforeSendHeaders` (`<all_urls>`, `["requestHeaders", "extraHeaders"]`): remember the request headers in a `Map` keyed by `requestId`. Remove the entry on `onCompleted` and `onErrorOccurred`, and cap the map at 2000 entries.
- `webRequest.onHeadersReceived` (`["responseHeaders", "extraHeaders"]`): skip `tabId < 0`. Call `classifyRequest`. When it returns media, call `tabs.addStream` with `headers: pickReplayHeaders(...)` and the tab URL as `pageUrl`. For a new item, fetch page meta with `chrome.scripting.executeScript({target: {tabId, frameIds: [0]}, func: readPageMeta})`. The title is `(await chrome.tabs.get(tabId)).title`, and the thumbnail is `<video poster>` or else `og:image`. Then probe.
- `webNavigation.onCommitted`: for `frameId === 0`, call `tabs.reset(tabId)`. Then run `checkSite`.
- `webNavigation.onHistoryStateUpdated`: for `frameId === 0`, call `tabs.resetSite(tabId)` (stream items survive SPA URL changes). Then run `checkSite`.
- `checkSite(tabId, frameId, url)`: skip anything that isn't http(s). Cache `match` results per URL. If an extractor matched, call `addSite` with `referer` = the tab URL when `frameId !== 0`, otherwise `null`, and then probe.
- Probe: cookies are `wireCookies` over `chrome.cookies.getAll({domain})` for each of `cookieDomains([item.pageUrl, item.url])`. The request fields map from the item as `kind: item.source`, `streamKind: item.source === "stream" ? item.kind : null`, and `title: item.source === "stream" ? item.title : null`. Send `helper.request("probe", ...)` and then call `tabs.setProbe`. If it rejects, call `setProbe(..., {ok: false, error: err.message, drm: !!err.reply?.drm})`.
- Badge: on `tabs.onChange`, call `chrome.action.setBadgeText({tabId, text: count ? String(count) : ""})`, and set the badge background color once to `#e5533d`. Call `chrome.tabs.onRemoved` → `tabs.removeTab`.
- Helper events go to `downloads.apply`. When the helper status changes to anything other than `ok`, call `downloads.failActive("The helper stopped, so this download stopped.")`. When it changes back to `ok`, re-probe every item that isn't `ready`.
- Download, both for a popup `download` and a `retry`: build the request from the Shared contracts download fields, mapped the same way as the probe, with `downloadId: crypto.randomUUID()`. Use `title: item.info.title || item.title`. Collect cookies fresh, and only when `info.useCookies`. Call `downloads.create`, then `helper.request("download", ...)`. If that rejects, apply an `error` event. For `retry`, re-launch `d.request` with a new `downloadId` and then dismiss the old record.
- Popup port: on `subscribe`, remember the tabId and post `state` right away. Post `state` again on every tab, download or status change. `reconnect` calls `helper.start()`. `reveal` calls `helper.request("reveal", {path})`. `reprobe` calls `setProbing`, then probe. `dismiss` and `cancel` act as their names say.

- [ ] **Step 1: Run the unit suite.** `node --test 'extension/test/*.test.js'` and the helper suite must both still PASS.
- [ ] **Step 2: Reload the extension** in `brave://extensions` and open its service worker console. Expected: no errors, and `bvd.helper.status.status === "ok"`.
- [ ] **Step 3: Path A check.** Open `https://vimeo.com/76979871`. Expected: the badge shows `1`. In the SW console, `bvd.tabs.items(<tabId>)[0]` has `status: "ready"`, `info.heights[0] >= 1080` and `extractor: "Vimeo"`.
- [ ] **Step 4: Path B check.** Open `https://hlsjs.video-dev.org/demo/` and let it play. Expected: the badge shows `1`, and the item has `kind: "hls"` and a non-empty `info.heights`. Its media playlists are hidden.
- [ ] **Step 5: SPA check.** On YouTube, click from one video to another. Expected: the badge stays `1`, and the item URL follows the new video.
- [ ] **Step 6: Commit** `git commit -m "feat(extension): service worker wiring"`

### Task 17: Popup

**Files:**
- Create: `extension/lib/format.js`, `extension/lib/rows.js`, `extension/popup/popup.html`, `extension/popup/popup.css`, `extension/popup/popup.js`, `extension/icons/logo.svg`
- Test: `extension/test/format.test.js`, `extension/test/rows.test.js`

**Interfaces:**
- Consumes: the popup port protocol and the `Item` and `Download` shapes (Shared contracts).
- Produces: `formatDuration(s) -> string`, `formatSpeed(bytesPerSec) -> string`, `qualityLabel(height) -> string`, `typeTag(itemLike) -> string`, and `buildRows(items: Item[], downloads: Download[]) -> ({rowKind: "download", download} | {rowKind: "item", item})[]`

`buildRows`: first every download (from any tab, newest first). Then each item that has no download with that `itemKey` in state `downloading`, `merging` or `done`.

Row states in `popup.js`:

| State | What the row shows |
|---|---|
| item `probing` | `Checking…`, Download disabled |
| item `failed` + `drm` | red `DRM-protected — can't be downloaded`, no Retry |
| item `failed` | red error, **Retry** (`reprobe`) |
| ready + `info.live` | `LIVE` tag, `Live now — download once the archive is up`, no Download |
| ready + `info.drm` | the DRM message |
| ready | `qualityLabel(info.heights[0] ?? null)` + **Download** + ▾. The ▾ menu lists every height and only appears when there are ≥ 2. |
| download `downloading` | bar with the percent inside, `formatSpeed` on the right, red **Cancel** |
| download `merging` | indeterminate bar labelled `Merging…`, Cancel |
| download `done` | **Show in folder** + × (dismiss) |
| download `error` | red message + **Retry** + × |

Layout follows spec § Popup: dark theme, 420 px wide, one rounded card per video, the thumbnail on the left with `formatDuration` overlaid at the bottom (a plain placeholder block when there's none), and the type tag before a title clamped to two lines. When there are no rows: `logo.svg` and `Waiting for media…`. When `helper.status !== "ok"`, show a banner above the list with `message`, the `fix` command in `<code>` (for `missing`, the text `Run ./install.sh in the brave-video-downloader folder`), and a **Try again** button (`reconnect`). Use system fonts only, no remote assets. Thumbnails are `<img>` tags pointing at the probe's thumbnail URL.

- [ ] **Step 1: Write the failing tests**
- `formatDuration`: 4352 → `"1:12:32"`, 245 → `"4:05"`, `null` → `""`
- `formatSpeed`: 1536000 → `"1.5 MB/s"`, 850000 → `"850 kB/s"`, `null` → `""` (decimal units)
- `qualityLabel`: 1080 → `"1080p"`, `null` → `"Best"`
- `typeTag`: `{source: "site", extractor: "Youtube"}` → `"YouTube"`, `"YoutubeTab"` → `"YouTube"`, `"Vimeo"` → `"Vimeo"`, `"Dailymotion"` → `"Dailymotion"`, `{source: "stream", kind: "hls"}` → `"HLS"`, `"dash"` → `"DASH"`, file `…/a.webm?x=1` → `"WEBM"`, other files → `"MP4"`
- `buildRows` keeps the downloads in the order it's given (`DownloadStore.list()` is already newest first). Items `[a, b]` with downloads `[dA = {itemKey: "a", state: "downloading"}, dZ = {itemKey: "z", state: "done"}]` → `[download dA, download dZ, item b]`. With `dA.state = "error"` → `[download dA, download dZ, item a, item b]`, because an error doesn't hide its item.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** `format.js`, `rows.js` and the popup files. `popup.js` gets the tab with `chrome.tabs.query({active: true, currentWindow: true})`, connects the port, sends `subscribe`, and re-renders the whole list on every `state` message.
- [ ] **Step 4: Run** the unit tests (expected PASS). Then check by hand in Brave on `https://vimeo.com/76979871` that each state looks like the VDH layout: idle, ▾ menu, downloading with percent and speed, Cancel, Merging…, Show in folder (Dolphin opens with the file selected), dismiss. Close and reopen the popup mid-download. Expected: the progress continues.
- [ ] **Step 5: Commit** `git commit -m "feat(extension): popup"`

### Task 18: Manual end-to-end checklist and README

**Files:**
- Create: `docs/manual-test-checklist.md`
- Modify: `README.md` (status, install, usage, test commands)

- [ ] **Step 1: Write the checklist.** For each case, list the URL or setup, the clicks, and the expected result:
  1. bitfan members-only HLS archive → a playable MP4 at full speed. Note the MB/s seen.
  2. Vimeo on vimeo.com.
  3. Vimeo embedded in another site (the Referer comes from the embedding page).
  4. One of Fran's own YouTube videos → best quality, with sound, as MP4. Check with `ffprobe` that the codecs are as expected.
  5. Cancel mid-download → no file in `~/Descargas`, and `~/.cache/brave-video-downloader/work/` is empty.
  6. Close the popup mid-download → the download finishes, and reopening the popup shows it.
  7. Helper not installed (temporarily rename the host manifest) → the banner with the fix appears, and **Try again** works after renaming it back.
  8. A DRM-protected page (e.g. a Netflix title page) → the DRM message, and nothing is attempted.
  9. Download the same video twice → `Title (1).mp4`, and the first file is untouched.
  10. Each success case takes ≤ 3 clicks: icon, Download, done.
- [ ] **Step 2: Run** the checklist and record pass or fail per line in the file. Fix failures with superpowers:systematic-debugging before going on.
- [ ] **Step 3: Update README.md.** Status, `./install.sh`, loading unpacked, and both test commands.
- [ ] **Step 4: Run both test suites.** Expected: all PASS.
- [ ] **Step 5: Commit** `git commit -m "docs: manual end-to-end checklist and README"`

# Brave Video Downloader — Design

Date: 2026-10-26
Status: design written, waiting for Fran's approval. Next step after approval: write the implementation plan (`superpowers:writing-plans`), then build.

## Why this exists

Fran uses Video DownloadHelper (VDH) in Brave. It works, but the free tier caps every download at about 700 KB/s, so a 1 h 12 min stream takes forever. Fran wants a personal replacement that behaves the same way, with no cap, no watermark and no account.

Real uses so far:
- Vimeo videos.
- Backing up old videos from Fran's own YouTube channel.
- A members-only HLS live-stream archive on a Japanese fan-club site (bitfan). VDH could download it, just slowly. yt-dlp probably has no extractor for that site.

How Fran uses VDH today: **click the toolbar icon → pick the highest quality → download.** The new tool must stay that simple.

Note for the bulk YouTube backup: Google Takeout can export every upload on the channel, usually as the original uploaded file. Fran has been told this. The extension is for one-off downloads.

## What success looks like

1. The bitfan-style members-only HLS stream downloads to a playable MP4, at whatever speed the site and connection allow (well above 700 KB/s).
2. A Vimeo video (on vimeo.com, and embedded in another site) downloads at best quality, with sound, as an MP4.
3. One of Fran's own YouTube videos downloads at best quality, with sound, as an MP4.
4. Each of these takes at most three clicks from the page: icon, Download, done.

## Goals

- A Brave (Chromium, Manifest V3) extension that detects videos on the current tab, shows a count badge on its icon, and lists them in a popup modelled on VDH's.
- One-click download of the highest quality, video and audio merged into an MP4, saved to Fran's Downloads folder (`~/Descargas`, from `xdg-user-dir DOWNLOAD`).
- A local helper program (a native messaging host) that does the downloading and merging with yt-dlp and ffmpeg. Fran agreed to install a helper alongside the extension, like VDH's CoApp.
- A per-row progress bar showing percentage, speed and a Cancel button. Finished rows get "Show in folder". Errors are shown in the row, never swallowed.
- An install script that connects the extension and helper, with no sudo needed.

## Non-goals

- **DRM-protected streams** (Netflix, Disney+, Widevine in general). The tool must not try to break DRM. VDH can't do it either. When a stream is DRM-protected, say so in the row.
- Publishing to the Chrome Web Store, or supporting Firefox, Windows or macOS. This is for Fran's Fedora machine only.
- Playlist or whole-channel downloads. Google Takeout covers the channel backup. *(Claude's call. Easy to add later with yt-dlp.)*
- VDH extras Fran didn't ask for: converting to other formats (MP3 and so on), recording the tab, downloading image galleries, a settings page. *(Claude's call.)*
- Recording streams that are **still live**. The row shows a `LIVE` tag and says it can't be downloaded until the archive is up. Archives of finished streams, like the bitfan one, are in scope. *(Claude's call.)*

## Anti-goals (would be a failure even if it "works")

- Any speed cap, artificial delay, watermark, nag screen or account.
- Telemetry or any network call that isn't part of fetching the video.
- A download that fails silently or leaves a broken file without telling Fran.
- A file that won't play in a normal player. "Normal MP4" is the target.
- A popup that needs more clicks than VDH's for the common case.

## Environment and constraints (verified on 2026-10-26)

- Fedora 44, KDE Plasma 6 on X11.
- Brave installed from the **RPM** (`brave-browser-1.97.59`), not the Flatpak, so native messaging works without sandbox workarounds. The host manifest directory already exists and holds other hosts: `~/.config/BraveSoftware/Brave-Browser/NativeMessagingHosts/`.
- `yt-dlp 2026.08.19` (Fedora RPM), and it's importable from system Python as `yt_dlp`. `yt-dlp -F` on a YouTube URL works on this machine, using the installed Node 22 as its JavaScript runtime.
- `ffmpeg 8.1.3`, the full build rather than `ffmpeg-free`.
- Python 3.14. The helper should use the standard library only (no pip installs) and call yt-dlp and ffmpeg as subprocesses.
- sudo needs a password, so the install script must not need it. It should only write to `~/.config` and `~/.local`.

## How it works

### Parts

```
brave-video-downloader/
  extension/      MV3 extension, plain JS/HTML/CSS, no build step (loaded unpacked)
  helper/         Python native messaging host (stdlib only)
  install.sh      registers the helper with Brave, checks dependencies
  docs/
```

*(Claude's call: no bundler or framework, so Fran can load the extension straight from the repo in `brave://extensions` and edit it in VS Code.)*

### Two ways a video gets found

**A. Sites yt-dlp knows (Vimeo, YouTube, about 1,800 others).**
When a tab or one of its frames navigates, the extension asks the helper whether yt-dlp has a dedicated extractor for that URL. This is a local check that makes no network request. It means asking yt-dlp's extractors whether the URL is suitable, and ignoring the catch-all "generic" extractor. If one matches, the page URL is the video. The helper then gets the title, thumbnail, duration and available qualities (`yt-dlp -J --no-playlist`) and caches them per URL.

- Check **frame URLs** too, not just the tab URL. A Vimeo video embedded on another site loads `player.vimeo.com/video/<id>` in an iframe, and that iframe URL needs the embedding page sent as the Referer.
- YouTube changes pages without a full navigation (SPA). Watch `webNavigation.onHistoryStateUpdated` as well as `onCommitted`.

**B. Everything else: stream sniffing, VDH-style.**
The extension watches network requests with non-blocking `webRequest` listeners, which MV3 allows. It records requests that look like media:
- HLS playlists (`.m3u8`, or `application/vnd.apple.mpegurl` / `application/x-mpegURL`)
- DASH manifests (`.mpd`, `application/dash+xml`)
- direct files with a `video/*` content type, `.mp4` or `.webm`, of at least 1 MB according to Content-Length

For each one it captures the request headers that matter for replaying it (Referer, Origin, User-Agent) using `onBeforeSendHeaders` with `extraHeaders`. Noise filtering:
- Ignore segment requests: `.ts`, `.m4s`, fragment and byte-range requests.
- If a master HLS playlist was captured, hide the media playlists it references.
- If path A matched the tab, hide path-B items for that tab so Vimeo and YouTube don't appear twice.

The stream URL, headers and cookies (below) go to the helper, which runs yt-dlp on the stream URL directly to list the qualities. yt-dlp's generic HLS/DASH handling covers AES-128 encrypted HLS, which is not DRM.

The list for a tab resets when its main frame navigates to a new page.

### Logins (members-only content)

The extension reads cookies for the page's domain and the media's domain with `chrome.cookies.getAll` (this needs the `cookies` permission). It sends them to the helper, which writes a Netscape-format cookies file (mode 0600), passes it to yt-dlp with `--cookies`, and deletes it afterwards. This avoids reading Brave's encrypted cookie database through KWallet.

*(Claude's call, YouTube only: yt-dlp warns that using account cookies with YouTube can get the account flagged. So for YouTube, try **without** cookies first, and retry once with cookies only if yt-dlp reports the video as private or sign-in-required. Fran's backup may include unlisted or private uploads.)*

### Download

The helper runs yt-dlp as a subprocess per download, so cancelling means killing that process group and cleaning up the `.part` files. Starting flags, to be verified:

- Highest resolution first. At equal resolution, prefer H.264 + AAC so the file plays everywhere. If the top resolution only exists in VP9 or AV1, still take it. The MP4 container holds those fine. A possible starting point is `-f "bv*+ba/b" -S "res,fps,vcodec:h264,acodec:aac"`. Check what this actually picks against a YouTube video with 1440p and up.
- `--merge-output-format mp4`, plus `--remux-video mp4` for single-file results that come in another container.
- `-N 8` (concurrent fragments) for HLS and DASH. This is where the speed gain over VDH comes from on segmented streams.
- `--newline` and a JSON `--progress-template`, so the helper can parse percentage, speed and ETA line by line. When video and audio download separately, show progress across both. During the ffmpeg merge, show a "Merging…" state.
- `--embed-metadata`. Embed real subtitles (not auto-generated ones) when there are any. *(Claude's call. VDH's row shows a subtitles indicator.)*
- Output: `~/Descargas/<title>.mp4`, keeping non-Latin titles like Japanese. Only strip characters that aren't allowed in filenames. For path B, the title is the tab title. **Never overwrite an existing file.** Pick a non-colliding name or report "already downloaded" with Show in folder. Builder's choice.

The quality arrow next to Download lists the other resolutions, for the rare time Fran wants a smaller file.

### Extension ↔ helper

- Native messaging over `chrome.runtime.connectNative`, using a long-lived port that also keeps the MV3 service worker alive while it's open (Chrome 105+). Messages are JSON with a 4-byte native-endian length prefix. Host-to-browser messages are limited to 1 MB.
- Requests: `match(url)`, `probe(url, headers, cookies)`, `download(id, url, format, headers, cookies)`, `cancel(id)`, `reveal(path)`. Events: `progress`, `merging`, `done(path)`, `error(message)`. Exact shape is the builder's choice.
- The helper owns download state, so **closing the popup or the tab must not stop a download**. *(Claude's call: quitting Brave may stop in-flight downloads. That's acceptable for v1.)*
- "Show in folder" uses the `org.freedesktop.FileManager1.ShowItems` D-Bus call so Dolphin opens with the file selected. If that fails, it falls back to `xdg-open` on the folder.
- If the helper isn't installed or yt-dlp/ffmpeg is missing, the popup says exactly that and shows the command to fix it, instead of an empty list.

### Popup (copy the look of Fran's VDH screenshot)

Dark theme. One rounded card per video:
- Thumbnail on the left, with the duration overlaid at the bottom.
- A small type tag (`HLS`, `DASH`, `MP4`, `YouTube`, `Vimeo`…) before the title. The title wraps to two lines.
- Idle state: the best quality (e.g. `1080p`) and a **Download** button with a small ▾ arrow for other qualities.
- Downloading: a progress bar with the percentage inside it, speed on the right, and a red **Cancel** button.
- Merging: an indeterminate bar labelled "Merging…".
- Done: **Show in folder**.
- Error: a short message in red and **Retry**.

When nothing has been found, the popup shows a logo and "Waiting for media…". Finished downloads stay in the popup until dismissed. The last 20 are kept in `chrome.storage.local`. *(Claude's call.)*

The badge on the toolbar icon is the count of videos found on the active tab, updated as the tab or the active tab changes.

### Install

`./install.sh`:
1. Checks for `python3`, `yt-dlp` and `ffmpeg`. If any is missing, it prints the `sudo dnf install …` line and stops.
2. Writes the host manifest to `~/.config/BraveSoftware/Brave-Browser/NativeMessagingHosts/<host-name>.json`. The manifest points at the helper inside this repo, so edits take effect without reinstalling. `allowed_origins` is the extension's ID.
3. Tells Fran to load `extension/` unpacked in `brave://extensions` with Developer mode on.

The extension ID must stay stable across reloads and machines. Put a fixed public `key` in `extension/manifest.json`, so the ID is known in advance and `install.sh` can write it into `allowed_origins`. The host name is the builder's choice (e.g. `com.fran.video_downloader`), lowercase, using dots and underscores only.

## Testing

- **Helper unit tests** (Python `unittest`): message framing, progress-line parsing, cookie-file writing, choosing a filename that doesn't collide.
- **Extension unit tests** (`node --test`, Node 22 is installed): the pure functions that classify requests as media or noise, de-duplicate master and media playlists, and hide path-B items when path A matched.
- **Manual end-to-end checklist**, written into the repo: the four success cases above, plus cancel mid-download, close popup mid-download, helper not installed, and a DRM-protected page.

## Left to the builder

- Module layout inside `extension/` and `helper/`, message schema details, the icon, and the extension's display name. Avoid using "Video DownloadHelper" itself.
- How many downloads run at once.
- Where path-B thumbnails and durations come from. For example, the page's `<video poster>` or `og:image` via `chrome.scripting`, and the sum of `#EXTINF` durations in the HLS playlist. If none is available, show a plain placeholder.
- Whether to also check URLs against yt-dlp in the background or only when the popup opens. The badge should still be right without opening the popup.
- Exact yt-dlp flags, as long as they meet the quality, container and speed goals above.

## Claude's calls (for Fran to check)

These were not discussed. Each is marked *(Claude's call)* above:
- No playlist or channel downloads, no MP3 conversion, no tab recording, no settings page in v1.
- Streams that are still live can't be downloaded. Finished archives can.
- Plain JS with no build step.
- YouTube tries without cookies first.
- At equal resolution, prefer H.264 + AAC. Never give up resolution for compatibility.
- Embed real subtitles when available.
- Keep the last 20 finished downloads in the popup.
- Quitting Brave may stop downloads that are still running.

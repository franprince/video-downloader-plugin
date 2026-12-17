# <img src="extension/icons/logo.svg" alt="" width="32" height="32" align="absmiddle"> Koma — Video Downloader

**Koma** (from Japanese コマ, meaning a single film or video frame) is a personal Video DownloadHelper replacement for Chromium-based browsers (such as Brave) on Fedora: click the icon, pick the highest quality, download. No speed cap. The extension finds videos on the page, and a local helper does the downloading with `yt-dlp` and `ffmpeg`.

## Status (2026-10-26)

v1 is built. Automated tests pass, and most of the end-to-end checklist passed in a headless Brave. The cases that need your logins or your desktop are still open: see [`docs/manual-test-checklist.md`](docs/manual-test-checklist.md).

- Design: [`docs/superpowers/specs/2026-10-26-brave-video-downloader-design.md`](docs/superpowers/specs/2026-10-26-brave-video-downloader-design.md)
- Implementation plan: [`docs/superpowers/plans/2026-10-26-brave-video-downloader.md`](docs/superpowers/plans/2026-10-26-brave-video-downloader.md)

## Install

```bash
./install.sh
```

The script checks for `python3`, `yt-dlp` and `ffmpeg` and prints the `dnf` line if any is missing. It registers the native helper with Brave by writing one file under `~/.config`, so no sudo is needed. Then:

1. Open `brave://extensions` and turn on **Developer mode**.
2. Click **Load unpacked** and pick the `extension/` folder.

The extension ID is always `ighfmliadocnhmlklegpoghakpacgfnf`, because the key is fixed in `manifest.json`. The helper runs straight from this repo, so edits take effect without reinstalling: reload the extension in `brave://extensions` to restart the helper.

> **Backward compatibility:** Although the extension is branded **Koma**, internal identifiers (`com.fran.video_downloader` native messaging host ID, `helper/bvd_host.py`, and the repository folder name `brave-video-downloader`) remain unchanged so already-installed native helpers continue to work without re-registration.

## Use

Open a page with a video. The toolbar badge shows how many videos were found. Click the icon, then **Download**. Use **▾** for a smaller quality. Files go to your Downloads folder (`xdg-user-dir DOWNLOAD`) as MP4 and never overwrite an existing file.

## Layout

```
extension/   MV3 extension, plain JS, no build step
  background.js   service worker: detection, badge, relay to the helper
  popup/          the popup
  lib/            pure modules (unit-tested with node --test)
helper/      Python native messaging host, standard library only
  bvd_host.py     entry point Brave starts
  bvd/            framing, probing, downloads, matching, …
  plugins/        repository-local yt-dlp compatibility fixes
install.sh   registers the helper with Brave
scripts/     maintenance scripts (PSL update, icon generation)
docs/        design, plan, manual checklist
```

## Tests

```bash
python3 -m unittest discover -s helper/tests -t helper -v
node --test 'extension/test/*.test.js'
```

## Bilibili

The helper includes a local backport of the [pending yt-dlp Bilibili extractor fix](https://github.com/yt-dlp/yt-dlp/pull/17898).
It supports language-prefixed URLs such as `/en/video/` and reads video details from Bilibili's API when the page no longer includes them.
Matching, probing and downloading all use the same plugin; the system yt-dlp installation is unchanged.
Real captions can be embedded, while Bilibili's scrolling-comment XML (`danmaku`) is excluded because ffmpeg cannot embed it as subtitles.
Bilibili's direct video and audio transfers use 16 parallel byte-range requests. Before downloading a selected stream, the plugin samples the provided mirrors away from the often-cached file prefix and chooses the fastest valid response. It verifies the length of every range and the complete file, so missing data cannot silently produce a finished download. No additional downloader is required.
This takes effect on new downloads automatically; cancel and retry an already running transfer to use an updated plugin.

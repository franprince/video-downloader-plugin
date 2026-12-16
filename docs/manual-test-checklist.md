# Manual end-to-end checklist

Run this in Brave after `./install.sh` and loading `extension/` unpacked. Unless a case says otherwise, "Download" means: click the toolbar icon, then **Download** on the row.

Result column:
- **Claude (headless)**: Claude ran the case on 2026-10-26 in a headless Brave 1.97 with this extension and the real helper. Downloads went to a scratch folder, not `~/Descargas`.
- **Fran**: still to do. It needs your logins, your desktop, or your normal (non-headless) Brave.

| # | Case | Steps | Expected | Result |
|---|---|---|---|---|
| 1 | bitfan members-only HLS archive | Log in to the fan club, open the archive page, start playback, then Download | Playable MP4 in `~/Descargas`. Note the MB/s shown: it should be well above 0.7 MB/s | **Fran** |
| 2 | Vimeo on vimeo.com | Open `https://vimeo.com/7809605`, then Download | MP4 with sound at the top quality offered | **Claude (headless)**: pass. 720p H.264 + AAC, 748 s |
| 2b | Vimeo, logged in | Same as 2, but logged in to Vimeo in Brave, with one of the videos you actually want | Downloads at its best quality | **Fran** |
| 3 | Vimeo embedded in another site | A page with a `player.vimeo.com/video/<id>` iframe | Badge 1. The row uses the embedding page as Referer and downloads | **Claude (headless)**: pass (local test page embedding 7809605) |
| 4 | Your own YouTube video | One of your uploads (also try an unlisted one), then Download | Best quality, with sound, as MP4. Check with `ffprobe -v error -show_entries stream=codec_name,height -of compact "<file>"` | **Claude (headless)**: pass on a public video (`jNQXAC9IVRw`): H.264 + AAC + real subtitles. **Fran**: your own and unlisted videos |
| 5 | Cancel mid-download | Download something long, then **Cancel** | Row goes back to idle. No file in `~/Descargas`, and `~/.cache/brave-video-downloader/work/` is empty. No yt-dlp left running | **Claude (headless)**: pass (1080p HLS cancelled at ~30%) |
| 6 | Close the popup mid-download | Download, then close the popup right away | The download finishes. Reopening the popup shows it done | **Claude (headless)**: pass |
| 7 | Helper not installed | Rename `~/.config/BraveSoftware/Brave-Browser/NativeMessagingHosts/com.fran.video_downloader.json`, then reload the extension | Red banner telling you to run `./install.sh`. After renaming the file back, **Try again** clears it | **Claude (headless)**: pass when the helper dies mid-session (same banner, and Try again reconnects). **Fran**: the not-installed case |
| 8 | DRM-protected page | e.g. `https://reference.dashif.org/dash.js/latest/samples/drm/widevine.html`, or a Netflix title | Row says "DRM-protected — can't be downloaded", and nothing is attempted | **Claude (headless)**: pass (Widevine DASH sample, and Vimeo 76979871, which Vimeo serves with FairPlay DRM) |
| 9 | Same video twice | Download the same video again | New file named `Title (1).mp4`. The first file is untouched | **Claude (headless)**: pass |
| 10 | Clicks | Any success case | Toolbar icon → Download → done: no more than 3 clicks | **Claude (headless)**: pass by design (2 clicks). **Fran**: confirm in the real popup |
| 11 | Show in folder | After a download, click **Show in folder** | Dolphin opens with the file selected | **Fran** (not clicked in automation, to avoid opening windows on your desktop) |
| 12 | Live stream | A stream that is live right now | `LIVE` tag and "Live now — download once the archive is up". No Download button | **Fran** |
| 13 | Bilibili, including localized URLs | Open `https://www.bilibili.com/en/video/BV1nx411u79K/`, then Download | Video is detected and produces a playable MP4 with sound; scrolling comments do not break subtitle embedding | **Codex (native helper, 2026-10-26)**: pass without cookies. Full 80.384 s download, 360p H.264 + AAC, checked with ffprobe. Standard and `/en/` URLs also passed probing. **Fran**: confirm your logged-in video and available qualities in the popup |
| 13b | Bilibili slow large transfer | Download `https://www.bilibili.com/zh-Hans/video/BV1KqTa6XEAA/` at 1080p | Speed holds beyond the cached prefix; complete MP4 with sound | **Codex (2026-10-26)**: complete 51-minute video downloaded through the normal yt-dlp command path in 175.3 s. Final MP4 is 1,231,220,982 bytes: H.264 1080p + AAC. Average throughput was about 7 MB/s, with later 15 s windows around 6–9 MB/s. ffprobe verified both streams; ffmpeg decoded playback at 0, 1500 and 3068 s. Cold-region single-connection samples were 0.12–0.33 MB/s. Loopback integration tests verify actual concurrency, exact file bytes, and failure on a missing range |

## Things worth knowing

- **Vimeo:** this yt-dlp version (2026.08.19) can't read `vimeo.com/<id>` pages without a Vimeo login. When that page probe fails, the helper retries through the embed player (`player.vimeo.com/video/<id>`), which works for many public videos. Some Vimeo videos come back DRM-protected (FairPlay), and those are flagged as DRM. If a Vimeo video you need fails, log in to vimeo.com in Brave and retry.
- **YouTube** is probed without your cookies first. It retries with them only if YouTube says the video is private or needs a sign-in.
- **Bilibili:** the repository-local yt-dlp plugin backports the metadata API fallback and localized URL support from upstream PR #17898. Both probing and downloading load it explicitly. Scrolling-comment XML (`danmaku`) is excluded from subtitle embedding; actual captions remain enabled.
- **Bilibili speed:** selected direct video/audio files use 16 parallel 1 MiB ranges. Mirror selection samples away from the often-cached prefix; testing only the beginning can hide slow uncached regions. Missing or incorrectly sized ranges fail the transfer. An in-progress transfer keeps its existing connection; retry it to pick up the plugin update.
- **Helper log:** Brave writes the helper's log lines (`bvd-helper …`) to its own stderr. To see them, start Brave from a terminal.

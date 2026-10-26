#!/usr/bin/env bash
# Register the helper with Brave as a native messaging host. No sudo needed:
# it only writes one file under ~/.config.
set -euo pipefail

# Builtins only until the dependency check, so it works even with a broken PATH.
REPO="$(cd "${BASH_SOURCE[0]%/*}" && pwd)"
HOST_NAME="com.fran.video_downloader"

missing=()
for tool in python3 yt-dlp ffmpeg; do
  command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
if ((${#missing[@]})); then
  echo "Missing: ${missing[*]}"
  echo "Install with: sudo dnf install ${missing[*]}"
  exit 1
fi
if ! command -v node >/dev/null 2>&1; then
  echo "Warning: YouTube needs Node.js: sudo dnf install nodejs"
fi

chmod +x "$REPO/helper/bvd_host.py"
target_dir="${XDG_CONFIG_HOME:-$HOME/.config}/BraveSoftware/Brave-Browser/NativeMessagingHosts"
mkdir -p "$target_dir"
(cd "$REPO/helper" && python3 -m bvd.install_util "$REPO/extension/manifest.json" "$REPO/helper/bvd_host.py") \
  > "$target_dir/$HOST_NAME.json"
ext_id="$(cd "$REPO/helper" && python3 -c 'import json,sys; from bvd.install_util import extension_id; print(extension_id(json.load(open(sys.argv[1]))["key"]))' "$REPO/extension/manifest.json")"

echo "Helper registered: $target_dir/$HOST_NAME.json"
echo
echo "Now load the extension (ID $ext_id):"
echo "  1. Open brave://extensions and turn on Developer mode."
echo "  2. Click \"Load unpacked\" and pick: $REPO/extension"
echo "  3. Open the extension's popup. If it was already open, close and reopen it."

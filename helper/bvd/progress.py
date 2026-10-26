"""Turn yt-dlp's BVD-* output lines (see commands.py) into progress events."""

import json

_decoder = json.JSONDecoder()


def _json_values(text: str) -> list:
    """Parse whitespace-separated JSON values, e.g. '"133" {"status": ...}'."""
    values, pos = [], 0
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            return values
        value, pos = _decoder.raw_decode(text, pos)
        values.append(value)


class ProgressTracker:
    def __init__(self):
        self._ids: list[str] | None = None  # format ids in download order; None until BVD-PARTS
        self._weights: list[float] = []
        self._percent = 0.0
        self._merging_sent = False

    def feed(self, line: str) -> dict | None:
        line = line.strip()
        tag, _, rest = line.partition(" ")
        try:
            values = _json_values(rest)
        except ValueError:
            return None
        if tag == "BVD-PARTS" and len(values) == 2:
            self._set_parts(*values)
        elif tag == "BVD-PROGRESS" and len(values) == 2 and isinstance(values[1], dict):
            return self._progress(*values)
        elif tag == "BVD-DONE" and len(values) == 1 and isinstance(values[0], str):
            return {"event": "done", "path": values[0]}
        return None

    def _set_parts(self, format_id, parts) -> None:
        if isinstance(parts, list) and parts:
            self._ids = [p.get("format_id") for p in parts]
            sizes = [p.get("filesize") or p.get("filesize_approx") for p in parts]
            if all(isinstance(s, (int, float)) and s > 0 for s in sizes):
                total = sum(sizes)
                self._weights = [s / total for s in sizes]
            else:
                self._weights = [1 / len(parts)] * len(parts)
        else:
            self._ids = [format_id]
            self._weights = [1.0]

    def _progress(self, format_id, p: dict) -> dict | None:
        if self._ids is None or format_id not in self._ids or self._merging_sent:
            return None
        index = self._ids.index(format_id)
        if p.get("status") == "finished" and index == len(self._ids) - 1:
            self._merging_sent = True
            self._percent = 100.0
            return {"event": "merging"}

        fraction = self._fraction(p)
        overall = sum(self._weights[:index]) + self._weights[index] * fraction
        self._percent = max(self._percent, min(100.0, max(0.0, round(100 * overall, 1))))
        return {"event": "progress", "percent": self._percent, "speed": p.get("speed"), "eta": p.get("eta")}

    @staticmethod
    def _fraction(p: dict) -> float:
        if p.get("status") == "finished":
            return 1.0
        total = p.get("total_bytes") or p.get("total_bytes_estimate")
        if total:
            return (p.get("downloaded_bytes") or 0) / total
        if p.get("fragment_count"):
            return (p.get("fragment_index") or 0) / p["fragment_count"]
        return 0.0

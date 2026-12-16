#!/usr/bin/env python3
"""Generate bundled Public Suffix List data for the extension and native helper.

Fetches https://publicsuffix.org/list/public_suffix_list.dat (or reads --input),
normalizes all ICANN and PRIVATE multi-label rules to lowercase ASCII punycode,
and writes identical compact TLD-grouped datasets to:
  - extension/lib/psl-data.js
  - helper/bvd/psl_data.py

Usage:
  python3 scripts/update_psl.py
  python3 scripts/update_psl.py --input /path/to/public_suffix_list.dat
  python3 scripts/update_psl.py --check
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
import urllib.request
from pathlib import Path

PSL_URL = "https://publicsuffix.org/list/public_suffix_list.dat"
REPO_ROOT = Path(__file__).resolve().parent.parent
JS_OUT = REPO_ROOT / "extension" / "lib" / "psl-data.js"
PY_OUT = REPO_ROOT / "helper" / "bvd" / "psl_data.py"


def _normalize_label(label: str) -> str:
    if label == "*":
        return "*"
    lowered = label.lower()
    if lowered.isascii():
        return lowered
    return lowered.encode("idna").decode("ascii").lower()


def parse_psl(raw_text: str) -> str:
    """Parse a public_suffix_list.dat document into compact TLD-grouped lines.

    Single-label plain rules (e.g. 'com') are omitted because they are
    mathematically equivalent to the PSL implicit '*' default rule.
    All multi-label normal, wildcard ('*.'), and exception ('!') rules from
    both ICANN and PRIVATE sections are preserved in punycode ASCII form.
    """
    by_tld: dict[str, set[str]] = collections.defaultdict(set)
    seen_icann = False
    seen_private = False

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("//"):
            if "===BEGIN ICANN DOMAINS===" in line:
                seen_icann = True
            elif "===BEGIN PRIVATE DOMAINS===" in line:
                seen_private = True
            continue

        rule = line.split()[0]
        is_exception = rule.startswith("!")
        body = rule[1:] if is_exception else rule
        labels = body.split(".")

        if len(labels) < 2:
            if is_exception or body == "*":
                raise ValueError(f"Unexpected single-label special rule: {rule!r}")
            # Single-label plain TLD rule is equivalent to implicit '*' default.
            continue

        if any("*" in lbl and lbl != "*" for lbl in labels):
            raise ValueError(f"Unsupported partial wildcard label in rule: {rule!r}")
        if any(lbl == "*" for lbl in labels[1:]):
            raise ValueError(f"Unsupported non-leftmost wildcard in rule: {rule!r}")
        if is_exception and labels[0] == "*":
            raise ValueError(f"Unsupported wildcard exception rule: {rule!r}")

        norm_labels = [_normalize_label(lbl) for lbl in labels]
        tld = norm_labels[-1]
        prefix = ("!" if is_exception else "") + ".".join(norm_labels[:-1])
        by_tld[tld].add(prefix)

    if not (seen_icann and seen_private):
        raise ValueError("Input does not contain both ICANN and PRIVATE PSL sections")

    lines = [f"{tld}:{','.join(sorted(rules))}" for tld, rules in sorted(by_tld.items())]
    return "\n".join(lines)


def render_js(payload: str) -> str:
    header = (
        "// Auto-generated from the Mozilla Public Suffix List (MPL-2.0).\n"
        "// Source: https://publicsuffix.org/list/public_suffix_list.dat\n"
        "// Refresh with: python3 scripts/update_psl.py\n"
        "// Format: one '<tld>:<prefix1>,<prefix2>,...' entry per line (ICANN + PRIVATE).\n"
    )
    return f"{header}export const PSL_RULES = {json.dumps(payload)};\n"


def render_py(payload: str) -> str:
    header = (
        '"""Auto-generated from the Mozilla Public Suffix List (MPL-2.0).\n'
        "\n"
        "Source: https://publicsuffix.org/list/public_suffix_list.dat\n"
        "Refresh with: python3 scripts/update_psl.py\n"
        "Format: one '<tld>:<prefix1>,<prefix2>,...' entry per line (ICANN + PRIVATE).\n"
        '"""\n\n'
    )
    return f"{header}PSL_RULES = {json.dumps(payload)}\n"


def _extract_js_payload(text: str) -> str:
    marker = "export const PSL_RULES = "
    idx = text.find(marker)
    if idx < 0:
        raise ValueError(f"Missing PSL_RULES export in {JS_OUT}")
    literal = text[idx + len(marker):].strip().rstrip(";")
    return json.loads(literal)


def _extract_py_payload(text: str) -> str:
    marker = "PSL_RULES = "
    idx = text.find(marker)
    if idx < 0:
        raise ValueError(f"Missing PSL_RULES constant in {PY_OUT}")
    literal = text[idx + len(marker):].strip()
    return json.loads(literal)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh bundled Public Suffix List datasets.")
    parser.add_argument("--input", type=Path, help="Read public_suffix_list.dat from a local file instead of fetching.")
    parser.add_argument("--url", default=PSL_URL, help=f"URL to fetch PSL from (default: {PSL_URL}).")
    parser.add_argument("--check", action="store_true", help="Verify generated JS and Python files are in sync.")
    args = parser.parse_args(argv)

    if args.check and not args.input:
        js_payload = _extract_js_payload(JS_OUT.read_text(encoding="utf-8"))
        py_payload = _extract_py_payload(PY_OUT.read_text(encoding="utf-8"))
        if js_payload != py_payload:
            print("ERROR: extension/lib/psl-data.js and helper/bvd/psl_data.py are out of sync.", file=sys.stderr)
            return 1
        print(f"OK: JS and Python PSL datasets match ({len(js_payload.splitlines())} TLDs, {len(js_payload)} bytes).")
        return 0

    if args.input:
        raw_text = args.input.read_text(encoding="utf-8")
    else:
        with urllib.request.urlopen(args.url, timeout=30) as resp:
            raw_text = resp.read().decode("utf-8")

    payload = parse_psl(raw_text)
    js_content = render_js(payload)
    py_content = render_py(payload)

    if args.check:
        ok = True
        if not JS_OUT.exists() or JS_OUT.read_text(encoding="utf-8") != js_content:
            print(f"ERROR: {JS_OUT} is out of date.", file=sys.stderr)
            ok = False
        if not PY_OUT.exists() or PY_OUT.read_text(encoding="utf-8") != py_content:
            print(f"ERROR: {PY_OUT} is out of date.", file=sys.stderr)
            ok = False
        return 0 if ok else 1

    JS_OUT.write_text(js_content, encoding="utf-8")
    PY_OUT.write_text(py_content, encoding="utf-8")
    tld_count = len(payload.splitlines())
    rule_count = sum(len(line.split(":", 1)[1].split(",")) for line in payload.splitlines())
    print(f"Wrote {JS_OUT.relative_to(REPO_ROOT)} and {PY_OUT.relative_to(REPO_ROOT)} "
          f"({rule_count} multi-label rules across {tld_count} TLDs, {len(payload)} bytes).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

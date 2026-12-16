"""Does yt-dlp have a dedicated extractor for this URL? A local check, no network."""

from dataclasses import dataclass
from functools import cache
import re
import sys
import threading
from urllib.parse import urlsplit

try:
    import re._parser as _re_parser
except ImportError:  # pragma: no cover - Python < 3.11
    import sre_parse as _re_parser

from .ytdlp_plugins import load_plugins

_MAX_AST_STATES = 256
_HTTP_SCHEMES = ("http://", "https://")
_HOST_DELIMS = frozenset("/?#:")
_UNSAFE_WILDCARD_CHARS = _HOST_DELIMS | frozenset("@")
_VALID_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-.")

# Fast path for the common simple pattern shape without needing full regex AST parsing.
_SIMPLE_DOMAIN_RE = re.compile(
    r"^\^?https?\??://(?:\(\?:www\\\.\)\?)?"
    r"((?:[a-zA-Z0-9-]+\\\.)+[a-zA-Z0-9-]+)"
    r"(?:/|\\\?|\\#|:|\(\?:[/?#$|]|\[[/?#])"
)


@dataclass(frozen=True)
class _ExtractorIndex:
    by_domain: dict[str, tuple[tuple[int, object], ...]]
    fallback: tuple[tuple[int, object], ...]


_INDEX_LOCK = threading.Lock()
_INDEX_CACHE: tuple[object, _ExtractorIndex] | None = None


@cache
def _extractors() -> list:
    from yt_dlp.extractor import gen_extractor_classes  # about 0.3 s, so load once

    load_plugins()
    return [c for c in gen_extractor_classes() if c.ie_key() != "Generic"]


def _ytdlp_base_info() -> tuple[tuple[type, ...], frozenset[object], frozenset[object]]:
    """Return loaded yt-dlp base extractor classes and their default matching functions."""
    bases: list[type] = []
    suitable_funcs: set[object] = set()
    match_funcs: set[object] = set()
    for mod_name, cls_name in (
        ("yt_dlp.extractor.common", "InfoExtractor"),
        ("yt_dlp.extractor.lazy_extractors", "LazyLoadExtractor"),
    ):
        mod = sys.modules.get(mod_name)
        cls = getattr(mod, cls_name, None) if mod is not None else None
        if cls is None:
            continue
        bases.append(cls)
        suitable_funcs.add(getattr(cls.suitable, "__func__", cls.suitable))
        match_funcs.add(getattr(cls._match_valid_url, "__func__", cls._match_valid_url))
    return tuple(bases), frozenset(suitable_funcs), frozenset(match_funcs)


def _has_custom_suitable(extractor: object, bases: tuple[type, ...],
                         default_suitable: frozenset[object],
                         default_match: frozenset[object]) -> bool:
    if not bases or not isinstance(extractor, type) or not issubclass(extractor, bases):
        return False
    suitable_fn = getattr(extractor.suitable, "__func__", extractor.suitable)
    if suitable_fn not in default_suitable:
        return True
    match_fn = getattr(extractor._match_valid_url, "__func__", extractor._match_valid_url)
    return match_fn not in default_match


def _has_top_level_pipe(pattern: str) -> bool:
    depth = 0
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
        else:
            if ch == "[":
                in_class = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "|" and depth == 0:
                return True
        i += 1
    return False


def _step_char(states: set[tuple], ch: str) -> set[tuple]:
    out: set[tuple] = set()
    for st in states:
        phase = st[0]
        if phase == "done":
            out.add(st)
        elif phase == "scheme":
            prefix = st[1] + ch
            if prefix in _HTTP_SCHEMES:
                out.add(("host", "", True))
            elif any(s.startswith(prefix) for s in _HTTP_SCHEMES):
                out.add(("scheme", prefix))
        elif phase == "host":
            _, suffix, exact = st
            if ch in _HOST_DELIMS:
                out.add(("done", suffix, exact))
            elif ch == "@":
                out.add(("host", "", True))
            elif ch in _VALID_HOST_CHARS:
                out.add(("host", suffix + ch, exact))
    return out


def _step_any_host_char(states: set[tuple]) -> set[tuple] | None:
    out: set[tuple] = set()
    for st in states:
        phase = st[0]
        if phase == "done":
            out.add(st)
        elif phase == "scheme":
            return None
        elif phase == "host":
            out.add(("host", "", False))
    return out


def _step_end(states: set[tuple]) -> set[tuple]:
    out: set[tuple] = set()
    for st in states:
        if st[0] == "host":
            out.add(("done", st[1], st[2]))
        elif st[0] == "done":
            out.add(st)
    return out


def _analyze_char_class(items: list) -> tuple[frozenset[str] | None, bool]:
    """Return (explicit_chars, is_safe_host_wildcard) for an IN AST node."""
    negate = bool(items and items[0][0] == _re_parser.NEGATE)
    if negate:
        excluded: set[str] = set()
        for op, val in items[1:]:
            if op == _re_parser.LITERAL:
                excluded.add(chr(val).lower())
            elif op == _re_parser.RANGE:
                for code in range(val[0], val[1] + 1):
                    excluded.add(chr(code).lower())
            else:
                return None, False
        return None, _UNSAFE_WILDCARD_CHARS.issubset(excluded)

    chars: set[str] = set()
    has_wildcard = False
    for op, val in items:
        if op == _re_parser.LITERAL:
            chars.add(chr(val).lower())
        elif op == _re_parser.RANGE:
            lo, hi = val
            if hi - lo <= 15:
                for code in range(lo, hi + 1):
                    chars.add(chr(code).lower())
            else:
                if any(lo <= ord(d) <= hi for d in _UNSAFE_WILDCARD_CHARS):
                    return None, False
                has_wildcard = True
        elif op == _re_parser.CATEGORY:
            if val in (_re_parser.CATEGORY_WORD, _re_parser.CATEGORY_DIGIT):
                has_wildcard = True
            else:
                return None, False
        else:
            return None, False

    if has_wildcard or len(chars) > 16:
        if chars & _UNSAFE_WILDCARD_CHARS:
            return None, False
        return None, True
    return frozenset(chars), False


def _eval_ast(seq, states: set[tuple]) -> set[tuple] | None:
    for op, av in seq:
        if not states or all(s[0] == "done" for s in states):
            return states
        if len(states) > _MAX_AST_STATES:
            return None
        if op == _re_parser.LITERAL:
            states = _step_char(states, chr(av).lower())
        elif op in (_re_parser.NOT_LITERAL, _re_parser.ANY):
            return None
        elif op == _re_parser.AT:
            if av in (_re_parser.AT_BEGINNING, _re_parser.AT_BEGINNING_STRING, _re_parser.AT_BOUNDARY):
                continue
            if av in (_re_parser.AT_END, _re_parser.AT_END_STRING):
                states = _step_end(states)
            else:
                return None
        elif op == _re_parser.SUBPATTERN:
            states = _eval_ast(av[3], states)
            if states is None:
                return None
        elif op == _re_parser.BRANCH:
            next_states: set[tuple] = set()
            for branch in av[1]:
                res = _eval_ast(branch, states)
                if res is None:
                    return None
                next_states |= res
                if len(next_states) > _MAX_AST_STATES:
                    return None
            states = next_states
        elif op in (_re_parser.MAX_REPEAT, _re_parser.MIN_REPEAT):
            min_rep, max_rep, sub = av
            if min_rep == 0 and max_rep == 1:
                res = _eval_ast(sub, states)
                if res is None:
                    return None
                states = states | res
            elif max_rep != _re_parser.MAXREPEAT and max_rep <= 4:
                cur = states
                acc = set(states) if min_rep == 0 else set()
                for i in range(1, max_rep + 1):
                    cur = _eval_ast(sub, cur)
                    if cur is None:
                        return None
                    if i >= min_rep:
                        acc |= cur
                    if len(acc) > _MAX_AST_STATES:
                        return None
                states = acc
            else:
                cur = states
                acc = set(states) if min_rep == 0 else set()
                if min_rep >= 1:
                    cur = _eval_ast(sub, cur)
                    if cur is None:
                        return None
                    acc |= cur
                for _ in range(3):
                    nxt = _eval_ast(sub, cur)
                    if nxt is None:
                        return None
                    if nxt <= acc:
                        break
                    acc |= nxt
                    cur = nxt
                    if len(acc) > _MAX_AST_STATES:
                        return None
                else:
                    if any(s[0] == "done" for s in cur - states):
                        return None
                    collapsed: set[tuple] = set()
                    for s in acc:
                        if s[0] == "done":
                            collapsed.add(s)
                        elif s[0] == "host":
                            collapsed.add(("host", "", False))
                        else:
                            return None
                    acc = collapsed
                states = acc
        elif op == _re_parser.IN:
            chars, is_safe_wc = _analyze_char_class(av)
            if chars is not None:
                next_states = set()
                for ch in chars:
                    next_states |= _step_char(states, ch)
                states = next_states
            elif is_safe_wc:
                states = _step_any_host_char(states)
                if states is None:
                    return None
            else:
                return None
        elif op in (_re_parser.ASSERT, _re_parser.ASSERT_NOT):
            # Lookarounds do not consume input; ignoring them is a sound over-approximation.
            continue
        else:
            return None
    return states


def _extract_pattern_domains(pattern: str) -> frozenset[str] | None:
    """Return lowercase domain suffixes for a regex, or None if it must stay in fallback."""
    simple = _SIMPLE_DOMAIN_RE.match(pattern)
    if simple and not _has_top_level_pipe(pattern):
        return frozenset((simple.group(1).replace("\\.", ".").lower(),))

    try:
        parsed = _re_parser.parse(pattern)
    except re.error:
        return None

    states = _eval_ast(parsed, {("scheme", "")})
    if states is None:
        return None

    domains: set[str] = set()
    for st in states:
        phase = st[0]
        if phase == "scheme":
            continue
        if phase == "host":
            return None
        _, suffix, exact = st
        suffix = suffix.rstrip(".")
        if not suffix:
            return None
        if not exact:
            if suffix.startswith("."):
                suffix = suffix.lstrip(".")
            elif "." in suffix:
                suffix = suffix.split(".", 1)[1]
            else:
                return None
        else:
            suffix = suffix.lstrip(".")
        if "." not in suffix:
            return None
        domains.add(suffix)
    return frozenset(domains)


def _build_index(extractors: list) -> _ExtractorIndex:
    bases, default_suitable, default_match = _ytdlp_base_info()
    by_domain: dict[str, list[tuple[int, object]]] = {}
    fallback: list[tuple[int, object]] = []

    for idx, extractor in enumerate(extractors):
        if _has_custom_suitable(extractor, bases, default_suitable, default_match):
            fallback.append((idx, extractor))
            continue

        valid_url = getattr(extractor, "_VALID_URL", None)
        if valid_url is False:
            continue

        if isinstance(valid_url, str):
            patterns = (valid_url,)
        elif isinstance(valid_url, (list, tuple)) and all(isinstance(p, str) for p in valid_url):
            patterns = tuple(valid_url)
        else:
            fallback.append((idx, extractor))
            continue

        if not patterns:
            fallback.append((idx, extractor))
            continue

        domains: set[str] = set()
        indexable = True
        for pattern in patterns:
            extracted = _extract_pattern_domains(pattern)
            if extracted is None:
                indexable = False
                break
            domains |= extracted

        if not indexable:
            fallback.append((idx, extractor))
        else:
            for domain in domains:
                by_domain.setdefault(domain, []).append((idx, extractor))

    return _ExtractorIndex(
        by_domain={domain: tuple(entries) for domain, entries in by_domain.items()},
        fallback=tuple(fallback),
    )


def _get_index(extractors: list) -> _ExtractorIndex:
    global _INDEX_CACHE
    cached = _INDEX_CACHE
    if cached is not None and cached[0] is extractors:
        return cached[1]
    with _INDEX_LOCK:
        cached = _INDEX_CACHE
        if cached is not None and cached[0] is extractors:
            return cached[1]
        index = _build_index(extractors)
        _INDEX_CACHE = (extractors, index)
        return index


def _candidates_for_url(url: str, extractors: list, index: _ExtractorIndex):
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        hostname = None

    if not hostname:
        return extractors

    host = hostname.rstrip(".")
    if not host:
        return extractors

    matched: dict[int, object] = {}
    parts = host.split(".")
    by_domain = index.by_domain
    for i in range(len(parts)):
        suffix = ".".join(parts[i:])
        entries = by_domain.get(suffix)
        if entries:
            for idx, extractor in entries:
                matched[idx] = extractor

    for idx, extractor in index.fallback:
        matched[idx] = extractor

    return [matched[idx] for idx in sorted(matched)]


def match_url(url: str) -> str | None:
    if not url.startswith(("http://", "https://")):
        return None
    extractors = _extractors()
    index = _get_index(extractors)
    for extractor in _candidates_for_url(url, extractors, index):
        try:
            is_suitable = extractor.suitable(url)
        except ValueError:
            continue
        if is_suitable:
            # Use yt-dlp's own pick (the first match). Playlist-only pages fall through,
            # so they never trigger a network probe.
            if getattr(extractor, "_RETURN_TYPE", None) in ("video", "any") and extractor.working():
                return extractor.ie_key()
            return None
    return None

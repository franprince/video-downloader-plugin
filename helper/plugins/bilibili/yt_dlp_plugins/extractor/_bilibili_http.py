"""Parallel ranges for the direct files returned by Bilibili's video API."""

import os
import re
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.downloader import PROTOCOL_MAP
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.networking import Request
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import DownloadError

_PROTOCOL = 'bvd_http_ranges'
_CHUNK = 1024 * 1024
_SAMPLE = 128 * 1024
_REGISTERED = weakref.WeakSet()


@dataclass
class _Candidate:
    url: str
    size: int
    speed: float


def _sample(downloader, url, headers, offset):
    """Check range support and sample away from the often-cached file prefix."""
    started = time.monotonic()
    received = 0
    size = None
    request = Request(url, headers={
        **headers, 'Range': f'bytes={offset}-{offset + _SAMPLE - 1}',
        'Accept-Encoding': 'identity',
    }, extensions={'timeout': 2, 'cookiejar': YoutubeDLCookieJar()})
    try:
        with downloader.urlopen(request) as response:
            match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
            if response.status != 206 or not match or int(match[1]) != offset:
                return None
            size = int(match[3])
            if not size or int(match[2]) != min(offset + _SAMPLE, size) - 1:
                return None
            if response.headers.get('Content-Encoding', 'identity') != 'identity':
                return None
            while received < _SAMPLE:
                data = response.read(min(16384, _SAMPLE - received))
                if not data:
                    break
                received += len(data)
                if time.monotonic() - started >= 1:
                    break
    except Exception:
        # A slow or unavailable mirror must not prevent using another mirror.
        pass
    if size and received:
        return _Candidate(url, size, received / max(time.monotonic() - started, 0.001))
    return None


class _BilibiliRangesFD(DashSegmentsFD):
    FD_NAME = 'bilibili-ranges'

    def __init__(self, ydl, params):
        super().__init__(ydl, {
            **params, 'concurrent_fragment_downloads': 16,
            'skip_unavailable_fragments': False,
        })

    def _get_fragments(self, fmt, ctx, extra_query):
        resumed = ctx['fragment_index']
        for index, fragment in enumerate(fmt['fragments']):
            if index < resumed:
                continue
            yield {
                'frag_index': index + 1, 'index': index,
                'fragment_count': len(fmt['fragments']),
                'url': fragment['url'], 'byte_range': fragment['byte_range'],
            }

    def download_and_append_fragments(self, ctx, fragments, info_dict, **kwargs):
        def checked_content(content, index):
            byte_range = info_dict['fragments'][index - 1]['byte_range']
            if len(content) != byte_range['end'] - byte_range['start']:
                raise DownloadError('Bilibili returned an incomplete media range')
            return content

        kwargs.update(is_fatal=lambda _: True, pack_func=checked_content)
        try:
            return super().download_and_append_fragments(ctx, fragments, info_dict, **kwargs)
        finally:
            ctx['dest_stream'].close()

    def real_download(self, filename, info_dict):
        result = super().real_download(filename, info_dict)
        if result and os.path.getsize(filename) != info_dict['filesize']:
            raise DownloadError('Bilibili media size did not match the complete file')
        return result


class _BilibiliRangesPP(PostProcessor):
    def run(self, info):
        if info.get('extractor_key') != 'BiliBili':
            return [], info
        formats = info.get('requested_formats') or [info]
        eligible_formats = []
        tasks = []
        for fmt in formats:
            if fmt.get('fragments') or fmt.get('protocol') not in (None, 'http', 'https'):
                continue
            format_index = len(eligible_formats)
            eligible_formats.append(fmt)
            headers = {
                key: value for key, value in (fmt.get('http_headers') or info.get('http_headers') or {}).items()
                if key.lower() not in ('cookie', 'authorization', 'range')
            }
            urls = list(dict.fromkeys([fmt['url'], *fmt.get('_bvd_backup_urls', [])]))
            estimate = fmt.get('filesize') or fmt.get('filesize_approx') or 0
            offset = int(estimate * 0.67)
            for url in urls:
                tasks.append((format_index, url, headers, offset))
        if tasks:
            grouped = [[] for _ in eligible_formats]
            max_workers = min(3 * len(eligible_formats), 6, len(tasks))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [
                    (format_index, pool.submit(_sample, self._downloader, url, headers, offset))
                    for format_index, url, headers, offset in tasks
                ]
                for format_index, future in futures:
                    candidate = future.result()
                    if candidate:
                        grouped[format_index].append(candidate)
            for fmt, candidates in zip(eligible_formats, grouped, strict=True):
                if not candidates:
                    continue
                # Backup URLs refer to the same file; reject inconsistent mirrors.
                expected = candidates[0].size
                selected = max((candidate for candidate in candidates if candidate.size == expected), key=lambda c: c.speed)
                fmt.update({
                    'url': selected.url, 'protocol': _PROTOCOL, 'filesize': selected.size,
                    'fragments': [{
                        'url': selected.url,
                        'byte_range': {'start': start, 'end': min(start + _CHUNK, selected.size)},
                    } for start in range(0, selected.size, _CHUNK)],
                })
                fmt.get('downloader_options', {}).pop('http_chunk_size', None)
        if info.get('requested_formats'):
            info['protocol'] = '+'.join(fmt['protocol'] for fmt in formats)
        return [], info


def prepare_formats(formats, play_info, downloader):
    """Preserve provided mirrors and configure only selected Bilibili streams."""
    def entries(value):
        if isinstance(value, dict):
            if value.get('baseUrl') or value.get('base_url') or value.get('url'):
                yield value
            for child in value.values():
                yield from entries(child)
        elif isinstance(value, list):
            for child in value:
                yield from entries(child)

    backups = {
        entry.get('baseUrl') or entry.get('base_url') or entry.get('url'):
        entry.get('backupUrl') or entry.get('backup_url') or []
        for entry in entries(play_info)
    }
    for fmt in formats:
        fmt['_bvd_backup_urls'] = backups.get(fmt.get('url'), [])
    if downloader not in _REGISTERED:
        downloader.add_post_processor(_BilibiliRangesPP(downloader), when='before_dl')
        _REGISTERED.add(downloader)
    return formats


PROTOCOL_MAP[_PROTOCOL] = _BilibiliRangesFD

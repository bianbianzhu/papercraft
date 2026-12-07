"""Deterministic review captures and videos of a papercraft build (window.__papercraft hook).

Serves a dedicated, public build folder, opens the page in Chrome (headless, GPU), waits for the build, runs each shot
on the fixed clock and saves a PNG or an MP4 into --out (default <public-build-folder>/frames/). Prints the build time,
the frame, the pieces, the standing cards in frame, the slowest prints, the hero's card-clipping check and bounded
samples of page errors and console messages, and exits non-zero on a page error, a clipping hero, a walk that does not
arrive or a video whose frames do not add up.

    python scripts/capture.py <public-build-folder> [shots ...]
                              [--page index.html] [--out frames] [--size 1600x900] [--ss 1]
                              [--safe all|meta|tiktok|shorts] [--hook __papercraft]
                              [--audio] [--loop] [--paper-ratio 18] [--lufs -16] [--paper-gain 0]
                              [--paper-wav PATH] [--music-wav PATH]
                              [--png-frames] [--verify-frames N]

--size: WxH, a ratio (9:16 = 1080x1920: the short side 1080) or a format (references/formats.md):
    1080p 1920x1080 | 720p | 1440p | 4k 3840x2160 | reel / story / tiktok / shorts / vertical 1080x1920 |
    reel-hd 1440x2560 | feed / portrait 1080x1350 (4:5) | grid 1080x1440 (3:4) | square 1080x1080 |
    ultrawide 2560x1080 | flat 1998x1080 (1.85) | scope 2048x858 (2.39)
The default 1600x900 is the review size measure.py's gates assume.

Shots (default: overview):
    overview                          restart(); step(3.2): the opening frame, risen
    midrise                           restart(); step(0.8): mid-rise
    test                              the ?test page (close, your test cards)
    key                               ?diag=key: the key light alone (shadow shapes)
    mood=NAME                         ?mood=NAME (golden, dusk, night or one of yours), risen
    look=X,Z[,DIST[,Y]]               a close look at (X, Z) (DIST default 30)
    spot=NAME[,DIST]                  a close look at H.spots[NAME]
    walk=X,Z;X,Z;...                  scripted walk from start through waypoints; prints { reached, of, stuck, ... }
    at=X,Z                            place hero at (X, Z), walking camera framing him
    hold=KEYS,SEC                     from start, hold keys (e.g. ArrowUp+ArrowLeft) for SEC seconds at 60 fps
    timeline=SEC[,FPS[,FROM]]         choreographed / scrolling / hero-less film: SEC seconds at FPS (default 30)
                                      starting after FROM seconds (default 0)
    time=SEC[,FPS]                    one still of that film at SEC seconds: restart(); step to SEC in 1/FPS steps
                                      (default 30), so cues, cameras and light are where the video has them
    video=SEC[,FPS[,KEYS[,FROM]]]     from restart, SEC seconds at FPS (default 30) on the fixed clock; KEYS
                                      (ArrowLeft+ArrowUp, or -) are held while recording; FROM skips seconds first
    route=SEC,FPS[,FROM];X,Z;X,Z;...  video of the hero walking through waypoints (FROM default 3.2: world risen)
FPS may be fractional (23.976, 29.97, 59.94), within 1-120. Name a shot's file with NAME: before it
(bridge:spot=bridge).

Video. Frames go through Chrome's WebCodecs H.264 encoder (GPU: 60-200 fps instead of ~3) and are re-encoded with
ffmpeg to the MP4 every platform takes (H.264 High, yuv420p, BT.709, +faststart). The first encoded frame is a set of
colour patches, read back to learn which range and matrix this encoder wrote (they differ by machine and are not
tagged): without it blacks crush and colours shift. PNG screenshots are used instead (lossless frames, slower) with
--png-frames, --safe, --ss above 1, HTML drawn over the canvas (the fast path records the canvas alone), no
WebCodecs, an encoder failure or a failed colour check. Every MP4's frame count is checked.

Audio (--audio). The page's hook renders the stems (renderAudio: the paper sounds the harness logged, the score of
H.setMusicRenderer); --paper-wav / --music-wav replace them with local regular audio files, cut to the clip.
With music, the paper peak is set --paper-ratio dB under the music peak and the mix brought to --lufs with one gain
(nothing is compressed). Without music, the paper keeps the kit's own quiet level (--paper-gain adds dB): paper is
never normalised. A paper stem with under ~78 % of its energy below 1.5 kHz gets a gentle low-pass (it is bright).
The music fades out over the clip's last second or less; --loop leaves it unfaded, for a film whose end runs back
into its start (render the score without its own fades too: references/sound.md).

Limits per run (checked before the page is served, or the run stops when a budget is spent):
    each side up to 8192 px, and W x H x ss^2 up to 36 megapixels
    video: 1-120 fps, each clip up to 120 s (FROM / time= up to 3600 s), even width and height
    up to 7200 frames in all (e.g. 120 s at 60 fps), each still counting 1
    up to 8 GiB written (frames, the WebCodecs stream, audio stems, MP4s, stills)
    up to 30 minutes of wall clock
    --verify-frames up to 60; a page audio stem up to 64 MiB
A longer film: render it in several runs and join the parts with ffmpeg.

Needs Playwright 1.48+ and installed Chrome or Playwright Chromium (plus ffmpeg/ffprobe for video). Prepare browser
dependencies separately from the capture. A parent process enforces a 30-minute wall-clock limit, including stalled
page execution and encoding, followed by bounded process cleanup. Summaries point to a private diagnostics-*.jsonl file
in --out. Detailed records are untrusted data, limited to 8 MiB per run and 65536 characters per text field; the final
record reports omitted and truncated records.
"""
import argparse
import base64
import binascii
import http.server
import json
import math
import mimetypes
import multiprocessing
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import wave
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from output_paths import filename_stem, linked_path, local_input_file, output_directory, output_file

FORMATS = {
    '720p': (1280, 720), '1080p': (1920, 1080), '1440p': (2560, 1440), '4k': (3840, 2160), 'uhd': (3840, 2160),
    'vertical': (1080, 1920), 'reel': (1080, 1920), 'reels': (1080, 1920), 'story': (1080, 1920), 'tiktok': (1080, 1920),
    'shorts': (1080, 1920), 'reel-hd': (1440, 2560), 'feed': (1080, 1350), 'portrait': (1080, 1350), 'grid': (1080, 1440),
    'square': (1080, 1080), 'ultrawide': (2560, 1080), 'flat': (1998, 1080), 'scope': (2048, 858),
}
# the calibration frame: 4 x 2 flat patches (sRGB) the encoder's colour handling is read from
CAL = [(20, 20, 20), (128, 128, 128), (235, 235, 235), (200, 40, 40), (40, 180, 60), (50, 60, 200), (230, 200, 60), (60, 200, 200)]
MAX_CHUNK = 64 << 20
MAX_DISK_BYTES = 8 * 1024**3
MAX_AUDIO_STEM_BYTES = 64 << 20
MAX_VERIFY_FRAMES = 60
MAX_FRAMES = 7200   # per run, every still counting 1: 120 s at 60 fps
MAX_CLIP_SECONDS = 120
MAX_START_SECONDS = 3600   # up to 1 hour into a film for FROM offsets and time= stills
AUDIO_FORMAT_WHITELIST = 'wav,mp3,aac,flac,ogg,mov,matroska,webm,aiff,caf'


def number(value, low=-1e6, high=1e6):
    n = float(value)
    if not math.isfinite(n) or not low <= n <= high:
        raise ValueError(f'number must be finite and between {low:g} and {high:g}')
    return n


def parse_size(s):
    s = s.strip().lower()
    if s in FORMATS:
        return FORMATS[s]
    m = re.fullmatch(r'(\d+)x(\d+)', s)
    if m:
        return int(m[1]), int(m[2])
    m = re.fullmatch(r'([\d.]+):([\d.]+)', s)
    if m:   # a ratio: the short side 1080, both sides even
        a, b = number(m[1], 0.01, 1000), number(m[2], 0.01, 1000)
        w, h = (1080 * a / b, 1080) if a >= b else (1080, 1080 * b / a)
        return int(round(w / 2)) * 2, int(round(h / 2)) * 2
    raise ValueError(f'--size {s!r}: use WxH, a ratio like 9:16, or one of {", ".join(FORMATS)}')


def parse_fps(s, default=30):
    """A frame rate: whole (30) or fractional (29.97), bounded to 1-120."""
    if s is None or s == '':
        return default
    v = number(s, 1, 120)
    return int(v) if v == int(v) else v


def fps_arg(fps):
    """ffmpeg's exact form of a frame rate (the NTSC rates as fractions)."""
    for near, frac in ((23.976, '24000/1001'), (29.97, '30000/1001'), (59.94, '60000/1001')):
        if abs(fps - near) < 0.01:
            return frac
    return f'{fps:g}'


def validate_hook(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$]{0,127}', value):
        raise ValueError('--hook must be a valid JavaScript identifier up to 128 characters')
    return value


def remaining_timeout(deadline, maximum):
    if deadline is None:
        return maximum
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise SystemExit('capture exceeded 30 minutes')
    return min(maximum, rem)


def build_file(root, excluded, url_path):
    parts = unquote(url_path).strip('/').split('/')
    path = root
    for part in parts:
        if not part:
            continue
        if part.startswith('.') or any(c in part for c in ('\\', ':', '\x00')):
            return None
        path = path / part
        if linked_path(path) or (path.is_dir() and path.samefile(excluded)):
            return None
    if not (path.is_dir() or path.is_file()):
        return None
    return path


def serve(root, excluded, upload_state=None):
    """Serve the public build folder on 127.0.0.1, plus an optional per-clip token-gated chunk upload path."""
    lock = threading.Lock()

    class Static(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _valid_host(self):
            return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}'

        def do_GET(self):
            self.send_asset(True)

        def do_HEAD(self):
            self.send_asset(False)

        def do_POST(self):
            if upload_state is None or not self._valid_host():
                self.send_error(404)
                return
            origin = self.headers.get('Origin')
            if origin is not None and origin != f'http://127.0.0.1:{self.server.server_port}':
                self.send_error(403)
                return
            m = re.fullmatch(r'/__pc_chunk/([0-9a-f]{16,64})/(\d{1,9})', self.path)
            if not m:
                self.send_error(404)
                return
            req_token, seq = m[1], int(m[2])
            try:
                n = int(self.headers.get('Content-Length', '-1'))
            except ValueError:
                n = -1
            if n < 0 or n > MAX_CHUNK:
                self.send_error(400)
                return
            with lock:
                active_token = upload_state.get('token')
                fp = upload_state.get('fp')
                expected_seq = upload_state.get('seq', 0)
                max_bytes = upload_state.get('max_bytes', MAX_DISK_BYTES)
                written_bytes = upload_state.get('bytes', 0)
                if not active_token or not secrets.compare_digest(req_token, active_token):
                    self.send_error(404)
                    return
                if fp is None or seq > expected_seq:
                    self.send_error(409)
                    return
                if seq == expected_seq and written_bytes + n > max_bytes:
                    upload_state['limit_exceeded'] = True
                    self.send_error(413)
                    return
            try:
                self.connection.settimeout(30)
                data = self.rfile.read(n) if n > 0 else b''
            except OSError:
                self.send_error(408)
                return
            if len(data) != n:
                self.send_error(400)
                return
            with lock:   # chunks are numbered: a retried upload is written once, and only in order
                active_token = upload_state.get('token')
                fp = upload_state.get('fp')
                expected_seq = upload_state.get('seq', 0)
                max_bytes = upload_state.get('max_bytes', MAX_DISK_BYTES)
                written_bytes = upload_state.get('bytes', 0)
                if not active_token or not secrets.compare_digest(req_token, active_token):
                    self.send_error(404)
                    return
                if fp is None or seq > expected_seq:
                    self.send_error(409)
                    return
                if seq == expected_seq:
                    if written_bytes + len(data) > max_bytes:
                        upload_state['limit_exceeded'] = True
                        self.send_error(413)
                        return
                    fp.write(data)
                    upload_state['bytes'] = written_bytes + len(data)
                    upload_state['seq'] = seq + 1
            self.send_response(204)
            self.end_headers()

        def send_asset(self, body):
            request_path = self.path.partition('?')[0]
            path = build_file(root, excluded, request_path)
            if path is None or not self._valid_host():
                self.send_error(404)
                return
            if path.is_dir():
                path = build_file(root, excluded, request_path.rstrip('/') + '/index.html')
                if path is None or not path.is_file():
                    self.send_error(404)
                    return
                if not request_path.endswith('/'):
                    self.send_response(301)
                    location, sep, query = self.path.partition('?')
                    self.send_header('Location', '/' + location.strip('/') + '/' + sep + query)
                    self.end_headers()
                    return
            with path.open('rb') as source:
                self.send_response(200)
                self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
                self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', "default-src 'self' data: blob:; "
                                 "script-src 'self' 'unsafe-inline'; "
                                 "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                                 "object-src 'none'; base-uri 'self'; form-action 'none'")
                self.end_headers()
                if body:
                    shutil.copyfileobj(source, self.wfile)

    class Server(http.server.ThreadingHTTPServer):
        request_queue_size = 128   # a page that loads dozens of images at once: the default backlog of 5 refuses some

    srv = Server(('127.0.0.1', 0), Static)
    srv.upload_lock = lock
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def coordinates(arg, lengths):
    values = [number(t) for t in arg.split(',')]
    if len(values) not in lengths:
        raise ValueError('incorrect number of coordinates')
    return values


def preview_page(value, root, excluded):
    url = urlsplit(value)
    if url.scheme or url.netloc or url.fragment or value.startswith('/'):
        raise ValueError('--page must be relative to the build')
    target = build_file(root, excluded, url.path)
    if target is None:
        raise ValueError('--page must name a file or index directory in the build')
    if target.is_dir() and not build_file(root, excluded, url.path.rstrip('/') + '/index.html'):
        raise ValueError('selected directory has no public index.html')
    query = parse_qsl(url.query, keep_blank_values=True, max_num_fields=64)
    for key, val in query:
        if key == 'ss':
            number(val, 1, 3)
        if key == 'res':
            number(val, 0.1, 3)
    return quote(unquote(url.path), safe='/'), query


def display(value, limit=400):
    text = str(value)
    suffix = f' [truncated: {len(text) - limit} characters omitted]' if len(text) > limit else ''
    return ascii(text[:limit]) + suffix


class DiagnosticLog:
    MAX_BYTES = 8 * 1024**2
    MAX_TEXT = 65536

    def __init__(self, directory):
        self.file = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory,
                                                prefix='diagnostics-', suffix='.jsonl', delete=False)
        self.path = Path(self.file.name)
        self.bytes = self.written = self.omitted = self.truncated = 0
        self.full = False

    def _write(self, record):
        line = json.dumps(record, ensure_ascii=True) + '\n'
        self.file.write(line)
        self.file.flush()
        self.bytes += len(line.encode('utf-8'))

    def __enter__(self):
        try:
            self._write({'type': 'header', 'untrusted': True, 'max_bytes': self.MAX_BYTES,
                         'max_text_chars': self.MAX_TEXT})
        except OSError:
            self.file.close()
            raise
        print('untrusted diagnostic details (private):', display(str(self.path), 4096), flush=True)
        return self

    def record(self, kind, value, shot=None, *, truncated=False, location=None):
        if self.full:
            self.omitted += 1
            return
        text = str(value)
        limited = truncated or len(text) > self.MAX_TEXT
        record = {'type': kind, 'shot': shot, 'text': text[:self.MAX_TEXT], 'truncated': limited}
        if location:
            url = str(location.get('url', ''))
            record['location'] = {'url': url[:4096], 'line': location.get('lineNumber'),
                                  'column': location.get('columnNumber'), 'truncated': len(url) > 4096}
            limited = limited or len(url) > 4096
            record['truncated'] = limited
        # Reserve space for the final accounting record, even when page output fills the budget.
        if self.bytes + len((json.dumps(record, ensure_ascii=True) + '\n').encode('utf-8')) > self.MAX_BYTES - 1024:
            self.full = True
            self.omitted += 1
            return
        self._write(record)
        self.written += 1
        self.truncated += int(limited)

    def __exit__(self, kind, error, tb):
        try:
            if error is not None:
                self.record('capture.error', ''.join(traceback.format_exception(kind, error, tb)))
            self._write({'type': 'summary', 'written': self.written, 'omitted': self.omitted,
                         'truncated': self.truncated, 'interrupted': kind is not None})
            print(f'untrusted diagnostic details: {self.written} records saved, {self.omitted} omitted, '
                  f'{self.truncated} truncated; file {display(str(self.path), 4096)}')
        finally:
            self.file.close()


class PageMessages:
    def __init__(self):
        self.count = 0
        self.samples = []

    def add(self, message):
        self.count += 1
        if len(self.samples) < 40:
            self.samples.append(display(message))

    def report(self, kind):
        if self.count:
            print(f'untrusted page {kind} ({self.count} total, {len(self.samples)} shown, '
                  f'{self.count - len(self.samples)} omitted from context; see diagnostic file)')
            for sample in self.samples:
                print(' ', sample)


def safe_replace_new(src, out, filename):
    """Move a staged file to a verified destination in `out`, with non-clobbering Windows file-lock fallback."""
    dst = output_file(out, filename)
    try:
        Path(src).replace(dst)
        return dst
    except PermissionError:
        stem, ext = os.path.splitext(filename)
        for i in range(1, 100):
            alt_name = f'{stem}_new{"" if i == 1 else i}{ext}'
            filename_stem(os.path.splitext(alt_name)[0])
            alt = output_file(out, alt_name)
            if alt.exists() or linked_path(alt):
                continue
            try:
                Path(src).replace(alt)
                print(f'  note: {filename} is locked by another program; wrote {alt_name} instead')
                return alt
            except PermissionError:
                continue
        raise


def plan(shot):
    """(file name, url query, structured payload, kind)"""
    name = None
    if ':' in shot.split('=')[0]:
        name, shot = shot.split(':', 1)
        filename_stem(name)
    key, _, arg = shot.partition('=')
    if key == 'overview': return name or 'overview', '', ('step', 3.2), 'frame'
    if key == 'midrise': return name or 'midrise', '', ('step', 0.8), 'frame'
    if key == 'test': return name or 'test', 'test', ('step', 2.5), 'frame'
    if key == 'key': return name or 'key', 'diag=key', ('step', 3.2), 'frame'
    if key == 'mood': return name or f'mood-{arg}', urlencode({'mood': arg}), ('step', 3.2), 'frame'
    if key == 'look':
        v = coordinates(arg, (2, 3, 4))
        return name or 'look-' + '_'.join(f'{t:g}' for t in v[:2]), '', ('look', v), 'frame'
    if key == 'spot':
        sp, _, d = arg.partition(',')
        return name or f'spot-{sp}', '', (sp, number(d or 30, 0.001)), 'spot'
    if key == 'walk':
        pts = [coordinates(p, (2,)) for p in arg.split(';') if p]
        return name or 'walk', '', pts, 'walk'
    if key == 'at':
        x, z = coordinates(arg, (2,))
        return name or f'at-{x:g}_{z:g}', '', (x, z), 'at'
    if key == 'hold':
        keys, _, sec = arg.partition(',')
        return name or 'hold', '', (keys.split('+'), number(sec or 1, 0, MAX_CLIP_SECONDS)), 'hold'
    if key == 'time':
        p = arg.split(',')
        if len(p) > 2:
            raise ValueError('too many time arguments')
        sec = number(p[0] or 0, 0, MAX_START_SECONDS) if p and p[0] else 0.0
        fps = parse_fps(p[1] if len(p) > 1 else None)
        return name or f'time-{sec:g}', '', (sec, fps), 'time'
    if key == 'timeline':
        p = arg.split(',')
        if len(p) > 3:
            raise ValueError('too many timeline arguments')
        sec = number(p[0] or 6, 0.001, MAX_CLIP_SECONDS) if p and p[0] else 6.0
        fps = parse_fps(p[1] if len(p) > 1 else None)
        start = number(p[2], 0, MAX_START_SECONDS) if len(p) > 2 and p[2] else 0.0
        return name or 'timeline', '', (sec, fps, [], start, None), 'video'
    if key == 'video':
        p = arg.split(',')
        if len(p) > 4:
            raise ValueError('too many video arguments')
        sec = number(p[0] or 4, 0.001, MAX_CLIP_SECONDS) if p and p[0] else 4.0
        fps = parse_fps(p[1] if len(p) > 1 else None)
        keys = p[2].split('+') if len(p) > 2 and p[2] and p[2] != '-' else []
        start = number(p[3], 0, MAX_START_SECONDS) if len(p) > 3 and p[3] else 0.0
        return name or 'video', '', (sec, fps, keys, start, None), 'video'
    if key == 'route':
        head, *pts = arg.split(';')
        p = head.split(',')
        sec = number(p[0] or 4, 0.001, MAX_CLIP_SECONDS) if p and p[0] else 4.0
        fps = parse_fps(p[1] if len(p) > 1 else None)
        start = number(p[2], 0, MAX_START_SECONDS) if len(p) > 2 and p[2] else 3.2
        way = [coordinates(q, (2,)) for q in pts if q]
        if len(p) > 3 or not way:
            raise ValueError('route needs a timing header and waypoints')
        return name or 'route', '', (sec, fps, [], start, way), 'video'
    raise ValueError(f'unknown shot {shot!r} (see the docstring)')


def prep_wav(src, dst, start, sec, *, format_whitelist=AUDIO_FORMAT_WHITELIST, timeout=60):
    """A local audio file -> the clip's window as 48 kHz stereo 16-bit WAV (what the level checks read)."""
    exe = shutil.which('ffmpeg')
    if not exe:
        raise RuntimeError('ffmpeg is not on PATH')
    safe_src = str(local_input_file(src))
    start_s = number(start, 0, 1e6)
    sec_s = number(sec, 0.001, MAX_CLIP_SECONDS)
    cmd = [exe, '-y', '-v', 'error', '-nostdin',
           '-protocol_whitelist', 'file', '-format_whitelist', format_whitelist,
           '-ss', f'{start_s:.3f}', '-t', f'{sec_s:.3f}', '-i', safe_src,
           '-ac', '2', '-ar', '48000', '-c:a', 'pcm_s16le', str(dst)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('ffmpeg audio decoding could not complete: ' + display(exc)) from exc
    if r.returncode or not os.path.exists(dst) or os.path.getsize(dst) < 64:
        detail = display(r.stderr.strip()[-300:]) if r.stderr.strip() else 'no audio in the clip window'
        raise RuntimeError(f'could not read audio from {display(os.path.basename(safe_src))}: {detail}')
    return str(dst)


def wav_hygiene(path):
    """Peak, RMS and tail level (dBFS) and spectral warmth (<1.5 kHz and <2.5 kHz energy %) of a 16-bit WAV."""
    with wave.open(str(path), 'rb') as wf:
        ch, sw, sr, n = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
        raw = wf.readframes(n)
    dur = n / max(1, sr)
    quiet = {'duration': dur, 'sr': sr, 'ch': ch, 'peak_db': -120.0, 'rms_db': -120.0, 'tail_db': -120.0, 'pct_1500': 100.0, 'pct_2500': 100.0}
    if sw != 2 or not raw:
        return quiet
    to_db = lambda v: 20.0 * math.log10(max(v, 1e-6))
    try:
        import numpy as np
        x = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
        mono = x.reshape(-1, ch).mean(axis=1) if ch > 1 else x
        peak = float(np.max(np.abs(x))) if x.size else 0.0
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        tail_n = min(len(mono), max(1, int(sr * 0.25)))
        tail_rms = float(np.sqrt(np.mean(mono[-tail_n:] ** 2))) if tail_n else 0.0
        pct_1500 = pct_2500 = 100.0
        if rms > 1e-5 and len(mono) >= 64:
            spec = np.abs(np.fft.rfft(mono)) ** 2
            freqs = np.fft.rfftfreq(len(mono), 1.0 / sr)
            tot = float(spec.sum()) + 1e-18
            pct_1500 = 100.0 * float(spec[freqs <= 1500.0].sum()) / tot
            pct_2500 = 100.0 * float(spec[freqs <= 2500.0].sum()) / tot
        return {'duration': dur, 'sr': sr, 'ch': ch, 'peak_db': to_db(peak), 'rms_db': to_db(rms), 'tail_db': to_db(tail_rms),
                'pct_1500': pct_1500, 'pct_2500': pct_2500}
    except ImportError:
        import array
        arr = array.array('h')
        arr.frombytes(raw)
        peak = max(abs(v) for v in arr) / 32768.0
        rms = math.sqrt(sum((v / 32768.0) ** 2 for v in arr) / len(arr))
        return {**quiet, 'peak_db': to_db(peak), 'rms_db': to_db(rms)}


def loudness(inputs, graph, *, timeout=60):
    """Integrated loudness (LUFS) and peak (dBFS) of an audio filter graph's [mix] output; None where unmeasurable."""
    exe = shutil.which('ffmpeg')
    if not exe:
        return None, None
    cmd = [exe, '-hide_banner', '-nostats', '-nostdin']
    for i in inputs:
        cmd += ['-protocol_whitelist', 'file', '-format_whitelist', 'wav', '-i', str(i)]
    cmd += ['-filter_complex', graph + ';[mix]ebur128=peak=sample[o]', '-map', '[o]', '-f', 'null', '-']
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    i_all = re.findall(r'\bI:\s+(-?[\d.]+) LUFS', r.stderr)
    p_all = re.findall(r'\bPeak:\s+(-?[\d.]+) dBFS', r.stderr)
    return (float(i_all[-1]) if i_all else None, float(p_all[-1]) if p_all else None)


def probe_mp4(mp4, *, timeout=60):
    exe = shutil.which('ffprobe')
    if not exe or not os.path.exists(mp4):
        return None
    try:
        r = subprocess.run([
            exe, '-v', 'error',
            '-protocol_whitelist', 'file', '-format_whitelist', 'mov',
            '-show_entries', 'format=duration,size',
            '-show_entries', 'stream=codec_type,codec_name,profile,width,height,r_frame_rate,pix_fmt,sample_rate,channels,nb_frames',
            '-of', 'json', str(mp4)
        ], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode:
        return None
    try:
        info = json.loads(r.stdout)
        v = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video'), None)
        au = next((s for s in info.get('streams', []) if s.get('codec_type') == 'audio'), None)
        fmt = info.get('format', {})
        return {'video': v, 'audio': au, 'duration': float(fmt.get('duration', 0)), 'size': int(fmt.get('size', 0))}
    except Exception:
        return None


def extract_verify_frames(mp4, staging, out, base_name, count, dur, *, deadline=None, disk_bytes=0):
    exe = shutil.which('ffmpeg')
    if not exe or count <= 0 or dur <= 0:
        return [], disk_bytes, None
    vstage = Path(tempfile.mkdtemp(dir=staging))
    staged_names = []
    for i in range(count):
        t = dur * (0.08 + 0.84 * i / max(1, count - 1)) if count > 1 else dur * 0.5
        fname = f'v_{i + 1:02d}_{t:.2f}s.png'
        p = vstage / fname
        try:
            r = subprocess.run([exe, '-y', '-loglevel', 'error', '-nostdin',
                                '-protocol_whitelist', 'file', '-format_whitelist', 'mov',
                                '-ss', f'{t:.3f}', '-i', str(mp4), '-frames:v', '1', str(p)],
                               capture_output=True, text=True, timeout=remaining_timeout(deadline, 60))
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0 and p.is_file():
            disk_bytes += p.stat().st_size
            if disk_bytes > MAX_DISK_BYTES:
                raise SystemExit('capture exceeded the 8 GiB budget')
            staged_names.append(fname)
    if not staged_names:
        return [], disk_bytes, None
    dest = out / base_name
    if dest.exists() or linked_path(dest):
        dest = out / f'{base_name}-{vstage.name}'
    filename_stem(dest.name)
    vstage.rename(dest)
    return [dest / fname for fname in staged_names], disk_bytes, dest


def capture_webcodecs(pg, hook, W, H, sec, fps, keys, start, way, h264_path, upload_state, upload_lock, max_bytes):
    """Stream the canvas through Chrome's WebCodecs H.264 encoder to an Annex B file: a calibration frame of colour
    patches first, then the clip's frames. Returns { ok, frames, ... } or { ok: False, reason }."""
    preflight = pg.evaluate("""async ({ W, H, fps }) => {
      const cv = document.querySelector('canvas');
      if (!cv || typeof VideoEncoder === 'undefined' || typeof VideoFrame === 'undefined') return { ok: false, reason: 'no WebCodecs in this browser' };
      if (cv.width !== W || cv.height !== H) return { ok: false, reason: `the canvas is ${cv.width}x${cv.height}, not ${W}x${H}` };
      // the fast path records the canvas alone: anything drawn over it in HTML would be missing from the video
      const r = cv.getBoundingClientRect();
      for (const el of document.body.querySelectorAll('*')) {
        if (el === cv || el.contains(cv) || ['SCRIPT', 'STYLE', 'LINK', 'META', 'TEMPLATE'].includes(el.tagName)) continue;
        const s = getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden' || +s.opacity === 0) continue;
        const b = el.getBoundingClientRect();
        if (b.width > 0 && b.height > 0 && b.left < r.right && b.right > r.left && b.top < r.bottom && b.bottom > r.top)
          return { ok: false, reason: `HTML is drawn over the canvas (<${el.tagName.toLowerCase()}${el.id ? '#' + el.id.slice(0, 64) : ''}>)` };
      }
      const base = { width: W, height: H, framerate: fps, avc: { format: 'annexb' } };
      const rate = Math.min(240_000_000, Math.max(40_000_000, Math.round(W * H * fps * 1.2)));
      // a fixed quantizer first (constant quality, whatever the content), then a generous bitrate
      const tries = [
        [{ bitrateMode: 'quantizer', hardwareAcceleration: 'prefer-hardware' }, 16],
        [{ bitrateMode: 'quantizer' }, 16],
        [{ bitrate: rate, bitrateMode: 'constant', hardwareAcceleration: 'prefer-hardware' }, null],
        [{ bitrate: rate }, null],
      ];
      for (const [extra, qp] of tries) for (const codec of ['avc1.640033', 'avc1.64002a', 'avc1.4d0033']) {
        try {
          const cfg = { codec, ...base, ...extra };
          const sup = await VideoEncoder.isConfigSupported(cfg);
          if (sup && sup.supported) return { ok: true, cfg, qp };
        } catch {}
      }
      return { ok: false, reason: 'no supported H.264 encoder configuration' };
    }""", {'W': W, 'H': H, 'fps': fps})
    if not isinstance(preflight, dict) or not preflight.get('ok'):
        return preflight if isinstance(preflight, dict) else {'ok': False, 'reason': 'invalid preflight response'}

    token = secrets.token_hex(16)
    upload_url = f'/__pc_chunk/{token}'
    t0 = time.perf_counter()
    with open(h264_path, 'wb') as fp:
        with upload_lock:
            upload_state['token'] = token
            upload_state['fp'] = fp
            upload_state['seq'] = 0
            upload_state['bytes'] = 0
            upload_state['max_bytes'] = max_bytes
            upload_state['limit_exceeded'] = False
        try:
            res = pg.evaluate("""async ({ hook, W, H, sec, fps, keys, start, way, cfg, qp, url, cal }) => {
              const P = window[hook];
              const cv = document.querySelector('canvas');
              const n = Math.max(1, Math.round(sec * fps));
              const gop = Math.max(1, Math.round(fps / 2)), frameUs = Math.round(1e6 / fps);
              let encErr = null;
              let pending = [], pendingBytes = 0, seq = 0;
              const flushBytes = async () => {
                if (!pending.length) return;
                const merged = new Uint8Array(pendingBytes);
                let off = 0;
                for (const c of pending) { merged.set(c, off); off += c.byteLength; }
                pending = []; pendingBytes = 0;
                for (let tries = 0; ; tries++) {   // numbered chunks: a retry after a dropped connection is written once
                  try {
                    const resp = await fetch(`${url}/${seq}`, { method: 'POST', body: merged });
                    if (resp.ok) break;
                    if (resp.status === 413) throw new Error('chunk upload exceeded disk budget');
                    throw new Error('chunk upload failed: ' + resp.status);
                  } catch (e) {
                    if (tries >= 3 || String(e).includes('disk budget')) throw e;
                    await new Promise((r) => setTimeout(r, 200));
                  }
                }
                seq++;
              };
              const enc = new VideoEncoder({
                output: (chunk) => {
                  const buf = new Uint8Array(chunk.byteLength);
                  chunk.copyTo(buf);
                  pending.push(buf);
                  pendingBytes += buf.byteLength;
                },
                error: (e) => { encErr = String(e); },
              });
              enc.configure(cfg);
              const opts = (key) => (qp != null ? { keyFrame: key, avc: { quantizer: qp } } : { keyFrame: key });
              // frame 0: flat colour patches through this same encoder (the tool reads back which range and matrix it wrote)
              {
                const c = new OffscreenCanvas(W, H), g = c.getContext('2d');
                cal.forEach(([r, gg, b], i) => { g.fillStyle = `rgb(${r},${gg},${b})`; g.fillRect((i % 4) * W / 4, Math.floor(i / 4) * H / 2, W / 4 + 1, H / 2 + 1); });
                const vf = new VideoFrame(c, { timestamp: 0, duration: frameUs });
                enc.encode(vf, opts(true));
                vf.close();
              }
              P.restart();
              P.step(0);
              if (start > 0) P.step(start);
              for (const k of keys) dispatchEvent(new KeyboardEvent('keydown', { code: k, key: k }));
              let wi = 0;
              for (let i = 0; i < n; i++) {
                if (encErr) throw new Error(encErr);
                if (way && way.length) {
                  while (wi < way.length) {
                    const h = P.heroPos;
                    const dx = way[wi][0] - h.x, dz = way[wi][1] - h.z;
                    if (dx * dx + dz * dz > 0.36) { P.steer(dx, dz); break; }
                    wi++;
                  }
                  if (wi >= way.length) P.steer(null);
                }
                P.step(1 / fps, fps);
                const vf = new VideoFrame(cv, { timestamp: Math.round((i + 1) * 1e6 / fps), duration: frameUs });
                enc.encode(vf, opts((i % gop) === 0));
                vf.close();
                while (enc.encodeQueueSize > 8) await new Promise((r) => setTimeout(r, 1));
                if (pendingBytes >= 524288) await flushBytes();
              }
              for (const k of keys) dispatchEvent(new KeyboardEvent('keyup', { code: k, key: k }));
              if (way && way.length) P.steer(null);
              await enc.flush();
              enc.close();
              if (encErr) throw new Error(encErr);
              await flushBytes();
              const hp = P.heroPos ? [+P.heroPos.x.toFixed(1), +P.heroPos.z.toFixed(1)] : null;
              return { ok: true, frames: n, wi, heroPos: hp };
            }""", {'hook': hook, 'W': W, 'H': H, 'sec': sec, 'fps': fps, 'keys': keys, 'start': start, 'way': way,
                   'cfg': preflight['cfg'], 'qp': preflight['qp'], 'url': upload_url, 'cal': CAL})
        finally:
            with upload_lock:
                upload_state['token'] = None
                upload_state['fp'] = None
    if not isinstance(res, dict):
        return {'ok': False, 'reason': 'invalid WebCodecs response'}
    res['elapsed'] = time.perf_counter() - t0
    res['mode'] = 'quantizer' if preflight['qp'] is not None else 'bitrate'
    return res


def run_webcodecs(pg, hook, W, H, sec, fps, keys, start, way, h264_path, upload_state, upload_lock, disk_bytes):
    """capture_webcodecs with the disk budget kept: every byte the page uploaded counts, whether the capture returns
    or raises. Exits the run when the upload hit the budget. Any other failure removes the partial stream and comes
    back as { ok: False, error } for the PNG fallback. Returns (result, disk_bytes)."""
    with upload_lock:   # bytes left by an earlier clip were counted then
        upload_state['bytes'] = 0
        upload_state['limit_exceeded'] = False
    wc = error = None
    try:
        wc = capture_webcodecs(pg, hook, W, H, sec, fps, keys, start, way, h264_path, upload_state, upload_lock,
                               max(0, MAX_DISK_BYTES - disk_bytes))
    except Exception as exc:
        error = exc
    finally:
        with upload_lock:   # capture_webcodecs has revoked the token: no upload can land after this
            disk_bytes += upload_state.get('bytes', 0)
            exceeded = bool(upload_state.get('limit_exceeded'))
            upload_state['bytes'] = 0
            upload_state['limit_exceeded'] = False
    if exceeded or disk_bytes > MAX_DISK_BYTES:
        raise SystemExit('capture exceeded the 8 GiB budget')
    if error is not None:
        try:
            Path(h264_path).unlink(missing_ok=True)
        except OSError:
            pass   # the shot's staging folder is removed when the shot ends
        return {'ok': False, 'error': str(error)}, disk_bytes
    return wc, disk_bytes


def count_written(path, disk_bytes):
    """Add a file this run wrote to the 8 GiB disk budget; exit the run when it is spent."""
    disk_bytes += os.path.getsize(path)
    if disk_bytes > MAX_DISK_BYTES:
        raise SystemExit('capture exceeded the 8 GiB budget')
    return disk_bytes


def detect_colour(h264_path, *, deadline=None):
    """Which range and matrix did the encoder write? Decodes the calibration frame under each reading and keeps the
    one closest to the patches drawn. Returns (range, matrix, mean error in levels, ffmpeg colourspace tag) or None."""
    exe, best = shutil.which('ffmpeg'), None
    if not exe:
        return None
    for rng in ('pc', 'tv'):
        for mat, tag in (('bt709', 'bt709'), ('bt601', 'smpte170m')):
            try:
                r = subprocess.run(
                    [exe, '-v', 'error', '-nostdin',
                     '-protocol_whitelist', 'file', '-format_whitelist', 'h264',
                     '-color_range', rng, '-colorspace', tag, '-f', 'h264', '-i', str(h264_path), '-vf',
                     f'select=eq(n\\,0),scale=in_range={rng}:in_color_matrix={mat}:out_color_matrix=bt709:out_range=pc,format=rgb24,scale=32:16:flags=neighbor',
                     '-frames:v', '1', '-f', 'rawvideo', '-'],
                    capture_output=True, timeout=remaining_timeout(deadline, 60))
            except (OSError, subprocess.TimeoutExpired):
                continue
            px = r.stdout
            if r.returncode or len(px) < 32 * 16 * 3:
                continue
            err = 0.0
            for i, want in enumerate(CAL):
                o = (((i // 4) * 8 + 4) * 32 + (i % 4) * 8 + 4) * 3
                err += sum(abs(px[o + k] - want[k]) for k in range(3)) / 3
            err /= len(CAL)
            if best is None or err < best[2]:
                best = (rng, mat, err, tag)
    return best


def encode_mp4(source, colour, fps, n, mp4, *, paper_wav=None, music_wav=None, paper_ratio=18.0, lufs=-16.0,
               paper_gain=0.0, loop=False, deadline=None):
    """PNG frames (colour None) or the WebCodecs stream (colour from detect_colour: its calibration frame is dropped)
    plus optional stems -> the MP4 every platform takes: H.264 High, yuv420p, BT.709 tagged, limited range, a closed GOP
    of half a second, +faststart, exactly n frames. Writes directly to `mp4` (expected to be in staging) and returns
    True on success, False when ffmpeg is missing, or raises RuntimeError on ffmpeg failure."""
    exe = shutil.which('ffmpeg')
    if not exe:
        print('  ffmpeg is not on PATH; saving the PNG sequence')
        return False
    sec = (n / fps) if n is not None else None
    cmd = [exe, '-y', '-loglevel', 'error', '-nostdin']
    to709 = 'out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv'
    if colour:
        rng, mat, _, tag = colour
        cmd += ['-protocol_whitelist', 'file', '-format_whitelist', 'h264',
                '-color_range', rng, '-colorspace', tag, '-r', fps_arg(fps), '-f', 'h264', '-i', str(source)]
        vf = f'select=gte(n\\,1),setpts=PTS-STARTPTS,scale=in_range={rng}:in_color_matrix={mat}:{to709}'
    else:
        cmd += ['-protocol_whitelist', 'file', '-format_whitelist', 'image2',
                '-framerate', fps_arg(fps), '-i', os.path.join(str(source), 'f_%05d.png')]
        vf = f'scale={to709}'

    has_paper, has_music = bool(paper_wav), bool(music_wav)
    ph = mh = None
    if has_paper:
        ph = wav_hygiene(paper_wav)
        print(f'  audio paper: peak {ph["peak_db"]:.1f} dBFS, rms {ph["rms_db"]:.1f} dBFS, <1.5kHz {ph["pct_1500"]:.1f}%, <2.5kHz {ph["pct_2500"]:.1f}%')
        has_paper = ph['peak_db'] > -75.0
    if has_music:
        mh = wav_hygiene(music_wav)
        print(f'  audio music: peak {mh["peak_db"]:.1f} dBFS, rms {mh["rms_db"]:.1f} dBFS, <1.5kHz {mh["pct_1500"]:.1f}%, tail {mh["tail_db"]:.1f} dBFS')
        has_music = mh['peak_db'] > -75.0

    audio = []
    if (has_paper or has_music) and sec is not None:
        fade_d = min(1.0, max(0.2, sec * 0.15))
        warm = 'lowpass=f=1750:poles=1,' if has_paper and ph['pct_1500'] < 78.0 else ''
        if warm:
            print(f'  audio qa: paper <1.5kHz is {ph["pct_1500"]:.1f}% (bright): a gentle low-pass is applied')

        def graph(pi, mi, p_db):   # the mix as [mix], from paper input pi and music input mi (either may be None)
            parts = []
            if pi is not None: parts.append(f'[{pi}:a]{warm}volume={p_db:.2f}dB[p]')
            if mi is not None: parts.append(f'[{mi}:a]anull[m]' if loop else f'[{mi}:a]afade=t=out:st={max(0.0, sec - fade_d):.3f}:d={fade_d:.3f}[m]')
            if pi is not None and mi is not None: parts.append('[p][m]amix=inputs=2:duration=longest:normalize=0[mix]')
            else: parts[-1] = parts[-1][:-3] + '[mix]'
            return ';'.join(parts)

        if has_music:
            # music leads: the paper peak sits paper_ratio dB under the music peak, then ONE gain brings the mix to lufs
            p_db = max(-42.0, min(6.0, (mh['peak_db'] - paper_ratio) - ph['peak_db'])) if has_paper else 0.0
            files = ([paper_wav] if has_paper else []) + [music_wav]
            meas = graph(0 if has_paper else None, 1 if has_paper else 0, p_db)
            i_lufs, peak = loudness(files, meas, timeout=remaining_timeout(deadline, 60))
            gain = 0.0
            if i_lufs is not None and i_lufs > -60.0:
                gain = lufs - i_lufs
                if peak is not None: gain = min(gain, -1.5 - peak)   # never past -1.5 dBFS
            mix = graph(1 if has_paper else None, 2 if has_paper else 1, p_db)
            print('  audio mix: music leads' + (f', paper peak {paper_ratio:.0f} dB under it (paper {p_db:+.1f} dB)' if has_paper else '')
                  + (f', {gain:+.1f} dB to {i_lufs + gain:.1f} LUFS' if i_lufs is not None else ''))
        else:
            # paper alone keeps the kit's own level: it is quiet by design and is never normalised
            p_db = min(paper_gain, -1.5 - ph['peak_db'])
            files, gain = [paper_wav], 0.0
            mix = graph(1, None, p_db)
            print(f'  audio mix: paper alone at the kit\'s own level ({p_db:+.1f} dB): quiet by design, --paper-gain raises it')
        for f in files:
            cmd += ['-protocol_whitelist', 'file', '-format_whitelist', 'wav', '-i', str(f)]
        cmd += ['-filter_complex', f'{mix};[mix]volume={gain:.2f}dB,apad,atrim=0:{sec:.4f}[aout]']
        audio = ['-map', '0:v:0', '-map', '[aout]', '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2']

    cmd += ['-vf', vf]
    if n is not None:
        cmd += ['-frames:v', str(n)]
    cmd += ['-c:v', 'libx264', '-profile:v', 'high', '-preset', 'medium' if colour else 'slow', '-crf', '18',
            '-g', str(max(1, round(fps / 2))), '-bf', '2',
            '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv',
            *(audio or ['-an']), '-movflags', '+faststart', str(mp4)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=remaining_timeout(deadline, 600))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('ffmpeg could not complete: ' + display(exc)) from exc
    if r.returncode:
        raise RuntimeError('ffmpeg failed: ' + display(r.stderr[-600:]))
    return True


def encode(frames_dir, fps, mp4):
    """Frame PNGs -> an MP4 every platform accepts (compatibility wrapper around encode_mp4)."""
    return encode_mp4(frames_dir, None, fps, None, mp4)


def max_page_stem_chars():
    """The longest base64 text a page audio stem of MAX_AUDIO_STEM_BYTES can take (read at call time)."""
    return (MAX_AUDIO_STEM_BYTES * 4) // 3 + 4


def decode_page_wav(b64_text, destination, disk_bytes):
    """Validate and decode a base64 RIFF/WAVE stem returned by an untrusted page."""
    if not isinstance(b64_text, str):
        raise ValueError('page audio stem is not a base64 string')
    if len(b64_text) > max_page_stem_chars():
        raise ValueError('page audio stem exceeds the 64 MiB limit')
    try:
        raw = base64.b64decode(b64_text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError('page audio stem is not valid base64') from exc
    if len(raw) > MAX_AUDIO_STEM_BYTES:
        raise ValueError('page audio stem exceeds the 64 MiB limit')
    if disk_bytes + len(raw) > MAX_DISK_BYTES:
        raise SystemExit('capture exceeded the 8 GiB budget')
    if len(raw) < 44 or raw[:4] != b'RIFF' or raw[8:12] != b'WAVE':
        raise ValueError('page audio stem is not a RIFF/WAVE file')
    Path(destination).write_bytes(raw)
    return disk_bytes + len(raw)


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('project'); ap.add_argument('shots', nargs='*')
    ap.add_argument('--page', default='index.html'); ap.add_argument('--out', default='frames')
    ap.add_argument('--size', default='1600x900'); ap.add_argument('--ss', default='1')
    ap.add_argument('--safe', choices=['all', 'meta', 'tiktok', 'shorts'], help='outline a vertical platform safe area: all | meta | tiktok | shorts')
    ap.add_argument('--hook', default='__papercraft', help='global window hook name (default: __papercraft)')
    ap.add_argument('--audio', action='store_true', help='render the paper sounds and the scene\'s music through the hook and mix them into the MP4')
    ap.add_argument('--loop', action='store_true', help='with --audio: do not fade the music out at the end (a film that loops)')
    ap.add_argument('--paper-wav', default=None, help='a local paper-sound file instead of the hook\'s')
    ap.add_argument('--music-wav', default=None, help='a local music file instead of the hook\'s')
    ap.add_argument('--paper-ratio', type=float, default=18.0, help='with music: dB the paper peak sits under the music peak (default 18)')
    ap.add_argument('--lufs', type=float, default=-16.0, help='with music: integrated loudness of the mix in LUFS (default -16)')
    ap.add_argument('--paper-gain', type=float, default=0.0, help='without music: dB added to the paper stem (default 0: the kit\'s own level)')
    ap.add_argument('--png-frames', action='store_true', help='PNG screenshots per frame instead of WebCodecs (lossless frames, slower)')
    ap.add_argument('--verify-frames', type=int, default=0, help=f'extract N PNG frames (0-{MAX_VERIFY_FRAMES}) from each final MP4 to look at')
    a = ap.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit('capture.py requires Playwright 1.48+ and installed Chrome or Playwright Chromium')
    try:
        root = Path(a.project).resolve(strict=True)
        if not root.is_dir() or root == root.parent or root == Path.home().resolve() or (root / '.git').exists():
            raise ValueError('project must be a dedicated public build directory')
        out_path = root / a.out
        if out_path.resolve() == root or out_path.resolve() in root.parents:
            raise ValueError('--out must be separate from the build root')
        out = output_directory(out_path)
        page, page_query = preview_page(a.page, root, out)
        W, H = parse_size(a.size)
        ss = number(a.ss, 1, 3)
        if a.ss == '1':
            ss = next((number(v, 1, 3) for k, v in page_query if k == 'ss'), 1)
        page_query = [(k, v) for k, v in page_query if k not in ('capture', 'size', 'ss')
                      and (not a.safe or k != 'safe')]
        if min(W, H) < 1 or max(W, H) > 8192 or W * H * ss ** 2 > 36_000_000:
            raise ValueError('capture exceeds the 8192-side or 36 megapixel supersampled frame limit')
        hook = validate_hook(a.hook)
        paper_wav_arg = str(local_input_file(a.paper_wav)) if a.paper_wav else None
        music_wav_arg = str(local_input_file(a.music_wav)) if a.music_wav else None
        paper_ratio = number(a.paper_ratio, -60, 60)
        lufs = number(a.lufs, -60, 0)
        paper_gain = number(a.paper_gain, -60, 60)
        if not 0 <= a.verify_frames <= MAX_VERIFY_FRAMES:
            raise ValueError(f'--verify-frames must be between 0 and {MAX_VERIFY_FRAMES}')
        plans = [plan(shot) for shot in a.shots or ['overview']]
        frames = 0
        for name, _, payload, kind in plans:
            filename_stem(name)
            output_file(out, name + ('.mp4' if kind == 'video' else '.png'))
            if kind == 'video':
                sec, fps, *_ = payload
                if not 1 <= fps <= 120 or W % 2 or H % 2:
                    raise ValueError('video needs 1–120 fps and even dimensions')
                frames += max(1, round(sec * fps))
            else:
                frames += 1
        if frames > MAX_FRAMES:
            raise ValueError(f'capture exceeds the {MAX_FRAMES}-frame budget')
    except (OSError, ValueError) as exc:
        ap.error(str(exc))

    have_ffmpeg = bool(shutil.which('ffmpeg'))
    failed = False
    deadline = time.monotonic() + 1800
    upload_state = {'token': None, 'fp': None, 'seq': 0, 'bytes': 0, 'max_bytes': MAX_DISK_BYTES, 'limit_exceeded': False}
    with ExitStack() as stack:
        diagnostics = stack.enter_context(DiagnosticLog(out))
        server = serve(root, out, upload_state)
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        origin = f'http://127.0.0.1:{server.server_port}'
        staging = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=out, prefix='.capture-')))
        p = stack.enter_context(sync_playwright())
        args = ['--enable-gpu', '--ignore-gpu-blocklist'] + (['--use-angle=d3d11'] if os.name == 'nt' else [])
        try: b = p.chromium.launch(channel='chrome', headless=True, args=args, chromium_sandbox=True)
        except Exception: b = p.chromium.launch(headless=True, args=args, chromium_sandbox=True)
        logs, errors = PageMessages(), PageMessages()
        current_shot = None

        def console_message(message):
            diagnostics.record('console.' + message.type, message.text, current_shot, location=message.location)
            if message.type in ('error', 'warning'):
                logs.add(f'{message.type}: {message.text}')

        def page_error(error):
            diagnostics.record('pageerror', getattr(error, 'stack', None) or str(error), current_shot)
            errors.add(str(error))

        def page_crash(*_):
            diagnostics.record('pagecrash', 'the page crashed', current_shot)
            errors.add('the page crashed')

        def bad_response(response):
            if response.status >= 400 and response.request.resource_type in ('script', 'document'):
                msg = f'HTTP {response.status} loading {response.url}'
                diagnostics.record('network.response', msg, current_shot)
                errors.add(msg)

        def failed_request(request):
            if request.resource_type in ('script', 'document'):
                msg = f'request failed ({request.failure}) loading {request.url}'
                diagnostics.record('network.requestfailed', msg, current_shot)
                errors.add(msg)

        context, cur = None, None
        disk_bytes = 0
        for name, query, payload, kind in plans:
            current_shot = name
            if time.monotonic() > deadline:
                raise SystemExit('capture exceeded 30 minutes')
            q = '&'.join(t for t in ('capture', f'size={W}x{H}', f'ss={ss:g}',
                                     f'safe={a.safe}' if a.safe else '', urlencode(page_query), query) if t)
            if q != cur:   # a fresh page per URL: a reload in the same tab builds slower (the old page's canvases)
                if context:
                    context.close()
                context = b.new_context(viewport={'width': W, 'height': H}, service_workers='block', accept_downloads=False)
                if not hasattr(context, 'route_web_socket'):
                    raise SystemExit('capture.py requires Playwright 1.48+ for WebSocket routing')
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
                context.route_web_socket('**/*', lambda ws: ws.close())
                pg = context.new_page()
                pg.on('console', console_message)
                pg.on('pageerror', page_error)
                pg.on('crash', page_crash)
                pg.on('response', bad_response)
                pg.on('requestfailed', failed_request)
                pg.goto(f'{origin}/{page}?{q}')
                ready, e0 = False, errors.count
                wait_until = min(deadline, time.monotonic() + 300.0)
                while time.monotonic() < wait_until:
                    try:
                        pg.wait_for_function('h => Boolean(window[h] && window[h].ready)', arg=hook, timeout=300)
                        ready = True
                        break
                    except Exception:
                        if errors.count > e0:
                            break
                if not ready:
                    print('the page failed while loading:' if errors.count > e0
                          else f'the page never became ready (no window.{hook}.ready after 300 s):')
                    errors.report('errors')
                    logs.report('console messages')
                    raise SystemExit(1)
                cur = q
                # The page's text is cut to the limit in the page; diagnostics.record and display() cut it again. The
                # limit is part of the script (a Python int), not an argument the page could rewrite. JSON.stringify
                # and String.prototype.slice belong to the page, so the cut is kept only if it is a string within the
                # limit (a primitive string's length cannot be faked). A null prototype keeps the result from being
                # read as a thenable.
                text_limit = str(int(diagnostics.MAX_TEXT))
                stats = pg.evaluate("""(h) => {
                    const p = window[h];
                    const text = JSON.stringify({buildMs: p.buildMs, pieces: p.pieces, frame: p.frame,
                        prints: p.printStats?.(5)});
                    const cut = typeof text === 'string' ? text.slice(0, __LIMIT__) : '';
                    const ok = typeof cut === 'string' && cut.length <= __LIMIT__;
                    return { __proto__: null, text: ok ? cut : '',
                             truncated: !ok || typeof text !== 'string' || text.length > __LIMIT__ };
                }""".replace('__LIMIT__', text_limit), hook)
                diagnostics.record('build', stats['text'], name, truncated=stats['truncated'])
                print(f'[{q}] untrusted page build metrics {display(stats["text"], 2400)}')
                clips = pg.evaluate("""(h) => {
                    const p = window[h];
                    const clips = p.clips && p.hasHero !== false ? p.clips() : null;
                    if (clips == null) return null;
                    const text = JSON.stringify(clips);
                    const cut = typeof text === 'string' ? text.slice(0, __LIMIT__) : '';
                    const ok = typeof cut === 'string' && cut.length <= __LIMIT__;
                    return { __proto__: null, count: clips.length, text: ok ? cut : '',
                             truncated: !ok || typeof text !== 'string' || text.length > __LIMIT__ };
                }""".replace('__LIMIT__', text_limit), hook)
                if clips is not None:
                    count = clips['count']
                    diagnostics.record('clips', clips['text'], name, truncated=clips['truncated'])
                    print(f'  hero: {int(count)} card pair(s) cut into each other' if count else '  hero: no card cuts into another, standing or walking')
                    if count:
                        print('  untrusted page clip details', display(clips['text'], 1200))
                        failed = True
            if kind == 'video':
                sec, fps, keys, start, way = payload
                n = max(1, round(sec * fps))
                shot_stage = Path(tempfile.mkdtemp(dir=staging))
                try:   # the shot's staging folder goes when the shot ends, however it ends (every `continue`)
                    h264_path = shot_stage / 'raw.h264'
                    fdir = None
                    colour, wi, hero_end = None, 0, None
                    why = ('--png-frames' if a.png_frames else '--safe draws over the canvas' if a.safe
                           else '--ss above 1' if ss != 1
                           else 'ffmpeg is not on PATH' if not have_ffmpeg else None)
                    if why is None:
                        # every uploaded byte is counted, also when the page throws mid-upload; the budget ends the run
                        wc, disk_bytes = run_webcodecs(pg, hook, W, H, sec, fps, keys, start, way, h264_path,
                                                       upload_state, server.upload_lock, disk_bytes)
                        try:
                            if wc.get('error') is not None:
                                diagnostics.record('webcodecs.error', wc['error'], name)
                                why = 'the WebCodecs capture failed (potentially untrusted): ' + display(wc['error'], 200)
                            elif wc.get('ok') and h264_path.is_file() and h264_path.stat().st_size > 0:
                                colour = detect_colour(h264_path, deadline=deadline)
                                if colour and colour[2] <= 10.0:
                                    wi = int(wc.get('wi') or 0)
                                    hero_end = wc.get('heroPos')
                                    print(f'{name}: {n} frames through WebCodecs ({wc["mode"]}) in {wc["elapsed"]:.2f} s '
                                          f'({n / max(0.001, wc["elapsed"]):.0f} fps); '
                                          f'the encoder wrote {"full" if colour[0] == "pc" else "limited"}-range {colour[1]} '
                                          f'(patches off by {colour[2]:.1f})')
                                else:
                                    why = "the encoder's colours could not be verified" + (f' (patches off by {colour[2]:.0f} levels)' if colour else '')
                                    colour = None
                            else:
                                raw_reason = wc.get('reason', 'the encoder wrote nothing')
                                diagnostics.record('webcodecs.fallback', raw_reason, name)
                                why = 'untrusted page fallback: ' + display(raw_reason, 200)
                        except SystemExit:
                            raise
                        except Exception as exc:
                            diagnostics.record('webcodecs.error', str(exc), name)
                            why = 'the WebCodecs capture failed (potentially untrusted): ' + display(exc, 200)
                    if why is not None and not a.png_frames:
                        print(f'{name}: PNG frames instead of the WebCodecs stream ({why})')

                    if not colour:
                        fdir = Path(tempfile.mkdtemp(dir=staging))
                        pg.evaluate('([h, s]) => { const P = window[h]; P.restart(); P.step(0); if (s > 0) P.step(s); }', [hook, start])
                        for k in keys:
                            pg.evaluate('(k) => dispatchEvent(new KeyboardEvent("keydown", { code: k, key: k }))', k)
                        wi = 0
                        for i in range(n):
                            if way:   # steer toward the next waypoint (a stick held that way); stop at the last
                                while wi < len(way):
                                    h = pg.evaluate('h => { const p = window[h].heroPos; return [p.x, p.z]; }', hook)
                                    dx, dz = way[wi][0] - h[0], way[wi][1] - h[1]
                                    if dx * dx + dz * dz > 0.36:
                                        break
                                    wi += 1
                                if wi < len(way):
                                    pg.evaluate('([h, dx, dz]) => window[h].steer(dx, dz)', [hook, dx, dz])
                                else:
                                    pg.evaluate('h => window[h].steer(null)', hook)
                            pg.evaluate('([h, dt, fps]) => window[h].step(dt, fps)', [hook, 1 / fps, fps])
                            frame = fdir / f'f_{i:05d}.png'
                            pg.screenshot(path=frame)
                            disk_bytes += frame.stat().st_size
                            if disk_bytes > MAX_DISK_BYTES or time.monotonic() > deadline:
                                raise SystemExit('capture exceeded the 8 GiB or 30 minute budget')
                        for k in keys:
                            pg.evaluate('(k) => dispatchEvent(new KeyboardEvent("keyup", { code: k, key: k }))', k)
                        if way:
                            pg.evaluate('h => window[h].steer(null)', hook)
                            hero_end = pg.evaluate('h => { const p = window[h].heroPos; return [+p.x.toFixed(1), +p.z.toFixed(1)]; }', hook)

                    if way:
                        diagnostics.record('route', {'reached': wi, 'of': len(way), 'hero': hero_end}, name)
                        print(f'{name}: waypoints reached {wi} of {len(way)}, untrusted page hero at {display(hero_end)}')
                        if wi < len(way):
                            failed = True

                    frames_dest = None
                    if fdir is not None:
                        frames_stem = name
                        if (out / frames_stem).exists() or linked_path(out / frames_stem):
                            frames_stem = f'{name}-{shot_stage.name}'
                        filename_stem(frames_stem)
                        frames_dest = out / frames_stem
                        fdir.rename(frames_dest)

                    if not have_ffmpeg:
                        print(f'{name}: {n} frames at {fps:g} fps in {frames_dest} (ffmpeg is not on PATH; saving the PNG sequence)')
                        continue

                    # the stems: the hook's (the paper sounds the harness logged, the scene's score) or the files given
                    paper_wav = music_wav = None
                    try:
                        if paper_wav_arg:
                            paper_wav = prep_wav(paper_wav_arg, shot_stage / 'paper.wav', start, sec,
                                                 timeout=remaining_timeout(deadline, 60))
                            disk_bytes = count_written(paper_wav, disk_bytes)
                        if music_wav_arg:
                            music_wav = prep_wav(music_wav_arg, shot_stage / 'music.wav', start, sec,
                                                 timeout=remaining_timeout(deadline, 60))
                            disk_bytes = count_written(music_wav, disk_bytes)
                        if a.audio and (not paper_wav or not music_wav):
                            # Defence in depth: the page's stems are checked for type and length in the page, before
                            # their base64 is copied into this process; decode_page_wav checks them again. The limit
                            # is written into the script as a Python int: Playwright rebuilds the argument object in
                            # the page by plain assignment, where an Object.prototype accessor could change what an
                            # argument reads. Object literals define their own properties (no Object.prototype setter
                            # runs), and a null prototype keeps the result from being read as a thenable.
                            au_res = pg.evaluate("""async (arg) => {
                              const P = window[arg.h];
                              if (!P || typeof P.renderAudio !== 'function') return null;
                              const r = await P.renderAudio(arg.dur, { from: arg.from });
                              if (r === null || typeof r !== 'object') return { __proto__: null };
                              const one = (v) => (v == null ? null
                                : typeof v !== 'string' ? { __proto__: null, invalidType: true }
                                : v.length <= __LIMIT__ ? v : { __proto__: null, tooLarge: v.length });
                              const p = r.paperWavB64, m = r.musicWavB64;   // each read once
                              return { __proto__: null, paperWavB64: one(p), musicWavB64: one(m) };
                            }""".replace('__LIMIT__', str(int(max_page_stem_chars()))),
                                {'h': hook, 'dur': n / fps, 'from': start})
                            if isinstance(au_res, dict):
                                for b64_key, stem in (('paperWavB64', 'paper'), ('musicWavB64', 'music')):
                                    value = au_res.get(b64_key)
                                    if (paper_wav if stem == 'paper' else music_wav) or value is None or value == '':
                                        continue
                                    if isinstance(value, dict):   # the page-side check said no: fail, never call ffmpeg
                                        if 'tooLarge' in value:
                                            raise ValueError('page audio stem exceeds the 64 MiB limit')
                                        raise ValueError('page audio stem is not a base64 string')
                                    raw = shot_stage / f'{stem}_hook.wav'
                                    disk_bytes = decode_page_wav(value, raw, disk_bytes)
                                    done = prep_wav(raw, shot_stage / f'{stem}.wav', 0.0, sec,
                                                    format_whitelist='wav', timeout=remaining_timeout(deadline, 60))
                                    disk_bytes = count_written(done, disk_bytes)
                                    if stem == 'paper':
                                        paper_wav = done
                                    else:
                                        music_wav = done
                                if not paper_wav and not music_wav:
                                    print('  audio: no paper sound was logged in this window and the scene has no music renderer: a silent video')
                            else:
                                print(f'  audio: window.{hook}.renderAudio is not available on this page (pass --paper-wav / --music-wav)')
                    except (RuntimeError, ValueError) as exc:
                        diagnostics.record('audio.error', str(exc), name)
                        print(f'{name}: audio failed (potentially untrusted): {display(exc, 400)}')
                        failed = True
                        continue

                    encoded = shot_stage / 'video.mp4'
                    src = h264_path if colour else frames_dest
                    try:
                        ok = encode_mp4(src, colour, fps, n, encoded, paper_wav=paper_wav, music_wav=music_wav,
                                        paper_ratio=paper_ratio, lufs=lufs, paper_gain=paper_gain, loop=a.loop,
                                        deadline=deadline)
                    except RuntimeError as exc:
                        diagnostics.record('encode.error', str(exc), name)
                        if frames_dest is not None:
                            raise SystemExit(f'{exc}; PNGs retained in {frames_dest}') from exc
                        print(f'{name}: {exc}')
                        failed = True
                        continue
                    if not ok:
                        continue
                    disk_bytes += encoded.stat().st_size
                    if disk_bytes > MAX_DISK_BYTES:
                        raise SystemExit('capture exceeded the 8 GiB budget')
                    mp4 = safe_replace_new(encoded, out, name + '.mp4')
                    pr = probe_mp4(mp4, timeout=remaining_timeout(deadline, 60))
                    if not (pr and pr['video']):
                        print(f'{name}: -> {mp4}  (ffprobe could not read it back)')
                        failed = True
                        continue
                    v, au = pr['video'], pr['audio']
                    au_str = f' + {au["codec_name"]} {au["sample_rate"]} Hz {au["channels"]} ch' if au else ' (silent)'
                    print(f'{name}: -> {mp4}  [{v["codec_name"]} {v["width"]}x{v["height"]} {v["pix_fmt"]} {pr["duration"]:.2f} s{au_str}, {pr["size"] / 1048576:.2f} MB]')
                    got = int(v.get('nb_frames') or 0)
                    if got != n:
                        print(f'  ERROR: the MP4 holds {got} frames, {n} were captured')
                        failed = True
                    if (paper_wav or music_wav) and not au:
                        print('  ERROR: the stems did not make it into the MP4')
                        failed = True
                    if a.verify_frames > 0:
                        vpaths, disk_bytes, _ = extract_verify_frames(
                            mp4, staging, out, f'{name}_verify', a.verify_frames, pr['duration'],
                            deadline=deadline, disk_bytes=disk_bytes)
                        print(f'  verify frames ({len(vpaths)}): ' + ', '.join(vp.name for vp in vpaths))
                    continue
                finally:
                    # safe to remove: PNG frames were moved to out/<name>, the MP4 by safe_replace_new and the
                    # verify frames were staged in `staging`; what is left is the raw stream, stems and a failed MP4
                    shutil.rmtree(shot_stage, ignore_errors=True)
            if kind == 'walk':
                r = pg.evaluate('([h, pts]) => { const P = window[h]; P.restart(); P.step(3.2); const r = P.walkPath(pts); P.step(1 / 60); return r; }', [hook, payload])
                diagnostics.record('walk', r, name)
                if isinstance(r, dict):
                    r.pop('heights', None)
                print(f'{name}: untrusted page walk {display(r)}')
                if not isinstance(r, dict) or r.get('reached', 0) < r.get('of', 0):
                    failed = True
            elif kind == 'hold':
                keys, sec = payload
                pg.evaluate('h => { const P = window[h]; P.restart(); P.step(3.2); }', hook)
                for k in keys:
                    pg.evaluate('(k) => dispatchEvent(new KeyboardEvent("keydown", { code: k, key: k }))', k)
                pg.evaluate('([h, s]) => window[h].step(s)', [hook, sec])
                for k in keys:
                    pg.evaluate('(k) => dispatchEvent(new KeyboardEvent("keyup", { code: k, key: k }))', k)
                pos = pg.evaluate('h => { const p = window[h].heroPos; return [+p.x.toFixed(2), +p.y.toFixed(2), +p.z.toFixed(2)]; }', hook)
                diagnostics.record('hero', pos, name)
                print(f'{name}: untrusted page hero at {display(pos)}')
            elif kind == 'spot':
                sp_name, distance = payload
                pg.evaluate("""([h, spName, distance]) => {
                    const p = window[h];
                    p.restart(); p.step(3.2);
                    const [x, z] = p.spots[spName];
                    p.look(x, z, distance); p.step(1 / 60);
                }""", [hook, sp_name, distance])
            elif kind == 'at':
                x, z = payload
                r = pg.evaluate('([h, x, z]) => { const P = window[h]; P.restart(); P.step(3.2); const y = P.place(x, z); P.step(0.5); return y; }', [hook, x, z])
                diagnostics.record('hero-height', r, name)
                print(f'{name}: untrusted page hero height {display(r)}' + ('  (outside the walk field: blocked there)' if r is None else ''))
            elif kind == 'time':
                sec, fps = payload
                pg.evaluate('([h, sec, fps]) => { const P = window[h]; P.restart(); P.step(0); if (sec > 0) P.step(sec, fps); }', [hook, sec, fps])
            else:
                op, val = payload
                if op == 'step':
                    pg.evaluate('([h, s]) => { const P = window[h]; P.restart(); P.step(s); }', [hook, val])
                elif op == 'look':
                    pg.evaluate('([h, v]) => { const P = window[h]; P.restart(); P.step(3.2); P.look(...v); P.step(1 / 60); }', [hook, val])
            cards = pg.evaluate('h => window[h].cards ? window[h].cards() : null', hook)
            diagnostics.record('cards', cards, name)
            destination = output_file(out, name + '.png')
            still = staging / 'still.png'
            pg.screenshot(path=still)
            disk_bytes += still.stat().st_size
            if disk_bytes > MAX_DISK_BYTES:
                raise SystemExit('capture exceeded the 8 GiB budget')
            still.replace(destination)
            print(f'  -> {os.path.join(a.out, name + ".png")}' + (f'  (untrusted page standing cards: {display(cards)})' if cards is not None else ''))
        b.close()
    errors.report('errors')
    logs.report('console messages')
    if errors.count or failed:
        sys.exit(1)


def capture_worker():
    if os.name != 'nt':
        os.setsid()
        signal.signal(signal.SIGTERM, cancel_capture)
    try:
        main()
    except Exception as exc:
        sys.exit(f'capture failed ({type(exc).__name__}, potentially untrusted diagnostic): {display(exc, 1000)}')


def cancel_capture(signum, frame):
    raise SystemExit('capture cancelled')


def stop_capture(worker):
    if os.name == 'nt':
        try:
            result = subprocess.run(['taskkill', '/PID', str(worker.pid), '/T', '/F'],
                                    capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            worker.kill()
            worker.join(5)
            raise RuntimeError('could not terminate the capture process tree: ' + display(exc)) from exc
        if result.returncode and worker.is_alive():
            worker.kill()
            worker.join(5)
            raise RuntimeError('could not terminate the capture process tree: ' + display(result.stderr))
    else:
        worker.terminate()
        worker.join(5)
        # Only the capture worker creates this session; clean up any encoder still in its group.
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if worker.is_alive():
            worker.kill()
    worker.join(5)
    if worker.is_alive():
        raise RuntimeError('capture worker did not terminate')


def supervise(timeout=1800):
    worker = multiprocessing.get_context('spawn').Process(target=capture_worker)
    worker.start()
    try:
        worker.join(timeout)
        if worker.is_alive():
            print(f'capture exceeded its {timeout:g}-second wall-clock limit; stopping the capture', file=sys.stderr)
            stop_capture(worker)
            return 1
        return worker.exitcode if worker.exitcode >= 0 else 1
    except KeyboardInterrupt:
        print('capture interrupted; stopping the capture', file=sys.stderr)
        stop_capture(worker)
        return 130
    finally:
        if worker.is_alive():
            stop_capture(worker)
        worker.close()


if __name__ == '__main__':
    sys.exit(supervise())

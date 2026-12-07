import contextlib
import http.client
import http.server
import io
import json
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import ab_sheet
import capture
import extract_cutouts
import measure
import output_paths
import paper_textures
from PIL import Image


def stalled_worker():
    if os.name != 'nt':
        os.setsid()
    time.sleep(60)


def worker_with_child(port_file, ready):
    os.setsid()
    child = subprocess.Popen(
        [sys.executable, '-c',
         'import signal,socket,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); '
         's=socket.socket(); s.bind(("127.0.0.1",0)); s.listen(); '
         'print(s.getsockname()[1],flush=True); time.sleep(60)'],
        stdout=subprocess.PIPE, text=True)
    port_file.write_text(child.stdout.readline().strip())
    ready.set()
    time.sleep(60)


class ReachedServe(Exception):
    """Raised by a patched capture.serve: the run passed every check made before serving."""


@contextlib.contextmanager
def recording_server():
    """A loopback HTTP server that records every request path and answers 404."""
    requests = []

    class Recorder(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(404)
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        server.server_close()


def hls_playlist(port):
    """A standard HLS media playlist (with the tags ffmpeg's HLS probe looks for); its segment is on `port`."""
    return ('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n'
            f'#EXTINF:2.0,\nhttp://127.0.0.1:{port}/segment0.ts\n#EXT-X-ENDLIST\n')


def ffconcat_script(name):
    """An ffconcat script naming a file in its own folder (a relative name passes ffconcat's default safe=1)."""
    return f"ffconcat version 1.0\nfile '{name}'\n"


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='papercraft-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()

    def assert_disguised_media_blocked(self, secret, reject, disguise, input_args, output_args, output_suffix):
        """Shared by the prep_wav and measure.py checks. Two vectors: an HLS playlist whose segment is on a loopback
        server that records requests, and an ffconcat script naming `secret` (a file beside it).

        Experiment: `reject(path)` must refuse each vector, saved under its own extension and disguised with the
        `disguise` extension, and the server must see no request. Control: this machine's ffmpeg, given the same
        input options as the code under test (`input_args`, e.g. its -ss) but no whitelist, must really fetch the
        segment or decode `secret` (`output_args` into a file ending in `output_suffix`). Where it does not, the
        vector cannot be reproduced on this ffmpeg build and the subtest is skipped, not counted as a pass. This
        shows that these two vectors are blocked; it does not show that ffmpeg never reaches out for any format."""
        ffmpeg = shutil.which('ffmpeg')
        folder = secret.parent
        with recording_server() as (port, requests):
            for label, suffix, body in [('HLS playlist', '.m3u8', hls_playlist(port)),
                                        ('ffconcat script', '.ffconcat', ffconcat_script(secret.name))]:
                with self.subTest(vector=label):
                    stem = suffix[1:]
                    for path in (folder / f'{stem}-vector{suffix}', folder / f'{stem}-vector{disguise}'):
                        path.write_text(body)
                        reject(path)
                    self.assertEqual(requests, [])
                    control = folder / f'{stem}-control{suffix}'
                    control.write_text(body)
                    control_out = folder / f'{stem}-control-out{output_suffix}'
                    try:
                        run = subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-y', *input_args, '-i', str(control),
                                              *output_args, str(control_out)],
                                             capture_output=True, text=True, timeout=30)
                        lines = run.stderr.strip().splitlines()
                        why = next((line for line in lines if 'whitelist' in line), lines[-1] if lines else
                                   f'exit code {run.returncode}, {"no" if not control_out.is_file() else "an empty"} '
                                   f'output file')
                    except subprocess.TimeoutExpired:
                        run, why = None, 'timed out'
                    if suffix == '.m3u8':
                        reproduced = bool(requests)
                        requests.clear()
                    else:
                        reproduced = (run is not None and run.returncode == 0 and control_out.is_file()
                                      and control_out.stat().st_size > 0)
                    if not reproduced:
                        self.skipTest(f'control group: this ffmpeg build does not reproduce the {label} vector '
                                      f'without whitelists ({why[-160:]!r}); the rejection above is not counted '
                                      f'as a pass')

    def test_public_server_boundaries_and_nested_pages(self):
        root = self.base / 'public'
        root.mkdir()
        out = root / 'frames'
        out.mkdir()
        (root / 'nested').mkdir()
        (root / 'empty').mkdir()
        for path, body in [
            (root / 'index.html', 'home'), (root / 'nested/index.html', 'nested'),
            (root / '.hidden', 'private fixture'), (out / 'frame.png', 'output fixture'),
            (self.base / 'outside.txt', 'outside fixture'), (root / 'data.json', '{}'),
        ]:
            path.write_text(body)
        server = capture.serve(root, out)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, headers=None):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                connection.request('GET', path, headers=headers or {})
                response = connection.getresponse()
                return response.status, response.read(), dict(response.getheaders())
            finally:
                connection.close()

        for path in ['/.hidden', '/%2ehidden', '/frames/frame.png', '/empty/',
                     '/../outside.txt', '/%2e%2e/outside.txt', '/nested%5c..%5coutside.txt']:
            with self.subTest(path=path):
                self.assertEqual(request(path)[0], 404)
        if os.name != 'nt':
            (root / 'link.txt').symlink_to(self.base / 'outside.txt')
            self.assertEqual(request('/link.txt')[0], 404)
        self.assertEqual(request('/nested')[0], 301)
        self.assertEqual(request('/nested/')[1], b'nested')
        self.assertEqual(request('/data.json')[1], b'{}')
        self.assertEqual(request('/', {'Host': 'untrusted.invalid'})[0], 404)
        self.assertIn("connect-src 'self'", request('/')[2]['Content-Security-Policy'])
        self.assertEqual(capture.preview_page('nested/?mood=day', root, out),
                         ('nested/', [('mood', 'day')]))
        for page in ['https://example.invalid/', '../outside.txt', 'empty/']:
            with self.subTest(page=page), self.assertRaises(ValueError):
                capture.preview_page(page, root, out)

    def test_output_names_and_symlinks(self):
        for name in ['../outside', '/absolute', 'x/y', 'x\\y', '.hidden', 'CON', 'NUL.txt',
                     'bad\nname', 'trailing.', 'a' * 161]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                output_paths.filename_stem(name)
        for name in ['bridge', 'mood-golden', 'at-1_2']:
            self.assertEqual(output_paths.filename_stem(name), name)
        if os.name == 'nt':
            return
        out = output_paths.output_directory(self.base / 'out')
        sentinel = self.base / 'sentinel.txt'
        sentinel.write_text('unchanged')
        (out / 'shot.png').symlink_to(sentinel)
        with self.assertRaises(ValueError):
            output_paths.output_file(out, 'shot.png')
        (self.base / 'alias').symlink_to(out, target_is_directory=True)
        with self.assertRaises(ValueError):
            output_paths.output_directory(self.base / 'alias/nested')
        self.assertEqual(sentinel.read_text(), 'unchanged')

    def test_local_input_file_policy(self):
        regular = self.base / 'input.wav'
        regular.write_bytes(b'RIFF')
        self.assertEqual(output_paths.local_input_file(regular), regular)
        self.assertEqual(output_paths.local_input_file(str(regular)), regular)
        (self.base / 'folder').mkdir()
        # Refused by their spelling alone, before anything touches the file system (on Windows, before a UNC path
        # is opened). '//' + an existing file resolves to that file on POSIX, so only the prefix check refuses it.
        syntactic = ['', 'input\x00.wav', 'https://example.invalid/a.wav', 'file:///etc/passwd', '//host/x',
                     '\\\\host\\x', '/\\host\\x']
        if os.name != 'nt':
            syntactic.append('/' + str(regular))
        for value in syntactic:
            with self.subTest(value=value), self.assertRaises(ValueError), \
                    mock.patch.object(output_paths.Path, 'resolve', side_effect=AssertionError('resolved')):
                output_paths.local_input_file(value)
        # A link that resolves to a UNC path is refused before its type is checked (on Windows, before it is opened).
        for unc in ('//host/share/a.wav', '\\\\host\\share\\a.wav'):
            with self.subTest(resolved=unc), self.assertRaises(ValueError), \
                    mock.patch.object(output_paths.Path, 'resolve', return_value=output_paths.Path(unc)), \
                    mock.patch.object(output_paths.Path, 'is_file', side_effect=AssertionError('is_file called')):
                output_paths.local_input_file(regular)
        rejected = [self.base / 'folder', self.base / 'missing.wav', *syntactic]
        if os.name != 'nt':
            link = self.base / 'link.wav'
            link.symlink_to(regular)
            self.assertEqual(output_paths.local_input_file(link), regular)   # the resolved target
            (self.base / 'dangling').symlink_to(self.base / 'nowhere')
            (self.base / 'loop-a').symlink_to(self.base / 'loop-b')
            (self.base / 'loop-b').symlink_to(self.base / 'loop-a')
            (self.base / 'folder-link').symlink_to(self.base / 'folder', target_is_directory=True)
            os.mkfifo(self.base / 'fifo')
            (self.base / 'fifo-link').symlink_to(self.base / 'fifo')
            rejected += [self.base / name for name in ('dangling', 'loop-a', 'folder-link', 'fifo', 'fifo-link')]
        for value in rejected:
            with self.subTest(value=value), self.assertRaises(ValueError):
                output_paths.local_input_file(value)

    def test_shot_values_cannot_inject_javascript_or_paths(self):
        for shot in ['spot=bridge,NaN', 'spot=bridge,Infinity', 'spot=bridge,0);anything()',
                     '../escape:overview', 'video=121,30']:
            with self.subTest(shot=shot), self.assertRaises(ValueError):
                capture.plan(shot)
        self.assertEqual(capture.plan('bridge:spot=bridge,30')[2:], (('bridge', 30.0), 'spot'))
        for shot in ['mood=../escape', 'spot=../escape']:
            with self.subTest(shot=shot), self.assertRaises(ValueError):
                output_paths.filename_stem(capture.plan(shot)[0])

    def test_page_messages_are_bounded_and_escaped(self):
        logs = capture.PageMessages()
        for _ in range(50):
            logs.add('\x1b[31m\n' + 'X' * 1000)
        self.assertEqual(logs.count, 50)
        self.assertEqual(len(logs.samples), 40)
        self.assertNotIn('\x1b', logs.samples[0])
        self.assertNotIn('\n', logs.samples[0])
        self.assertNotIn('X' * 401, logs.samples[0])
        self.assertIn('[truncated:', logs.samples[0])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            logs.report('console')
        self.assertIn('untrusted page console (50 total, 40 shown, 10 omitted from context', output.getvalue())

    def test_diagnostic_log_retains_long_and_late_messages_privately(self):
        long_message = '\x1b[31m\n' + 'x' * 2000 + 'debug-tail'
        with contextlib.redirect_stdout(io.StringIO()) as output, capture.DiagnosticLog(self.base) as log:
            for i in range(50):
                log.record('console.warning', f'warning-{i}', 'overview')
            log.record('pageerror', long_message, 'overview')
        raw = log.path.read_text()
        records = [json.loads(line) for line in raw.splitlines()]
        self.assertTrue(records[0]['untrusted'])
        self.assertEqual(records[-2]['text'], long_message)
        self.assertIn('warning-49', raw)
        self.assertNotIn('\x1b', raw)
        self.assertEqual(records[-1]['omitted'], 0)
        self.assertEqual(records[-1]['truncated'], 0)
        self.assertIn(str(log.path), output.getvalue())
        if os.name != 'nt':
            self.assertEqual(log.path.stat().st_mode & 0o077, 0)

    def test_diagnostic_log_reports_event_and_file_limits(self):
        with mock.patch.object(capture.DiagnosticLog, 'MAX_BYTES', 4096), \
                mock.patch.object(capture.DiagnosticLog, 'MAX_TEXT', 100), \
                contextlib.redirect_stdout(io.StringIO()) as output, capture.DiagnosticLog(self.base) as log:
            for i in range(50):
                log.record('console.warning', '\u2603' * 120, 'overview')
            log.record('build', 'already bounded upstream', truncated=True)
        records = [json.loads(line) for line in log.path.read_text().splitlines()]
        self.assertLessEqual(log.path.stat().st_size, 4096)
        self.assertEqual(records[-1]['type'], 'summary')
        self.assertGreater(records[-1]['omitted'], 0)
        self.assertGreater(records[-1]['truncated'], 0)
        self.assertEqual(records[-1]['written'] + records[-1]['omitted'], 51)
        self.assertTrue(all(record['truncated'] for record in records[1:-1]))
        self.assertTrue(all(len(record['text']) <= 100 for record in records[1:-1]))
        self.assertIn('omitted', output.getvalue())

    def test_diagnostic_log_preserves_failure_trace_and_marks_interruption(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, 'fixture failure'):
            with capture.DiagnosticLog(self.base) as log:
                raise RuntimeError('fixture failure')
        records = [json.loads(line) for line in log.path.read_text().splitlines()]
        self.assertEqual(records[-2]['type'], 'capture.error')
        self.assertIn('RuntimeError: fixture failure', records[-2]['text'])
        self.assertTrue(records[-1]['interrupted'])

    def test_capture_rejects_resource_overruns_before_serving(self):
        root = self.base / 'public'
        root.mkdir()
        (root / 'index.html').write_text('fixture')
        for args in [
            ['--size', '9000x10'], ['--size', '4k', '--ss', '3'],
            ['video=120,120'], ['video=1,121'],
            ['--page', 'index.html?ss=NaN'], ['--page', 'index.html?res=1000'],
        ]:
            with self.subTest(args=args), mock.patch.object(sys, 'argv', ['capture.py', str(root), *args]), \
                    mock.patch.object(capture, 'serve') as serve, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    capture.main()
                self.assertEqual(result.exception.code, 2)
                serve.assert_not_called()

    def test_frame_budget_boundary_is_checked_before_serving(self):
        root = self.base / 'public'
        root.mkdir()
        (root / 'index.html').write_text('fixture')

        def shots_totalling(total):   # 120 s clips at up to 120 fps, then stills (1 frame each)
            shots, left = [], total
            while left >= 120:
                fps = min(120, left // 120)
                shots.append(f'c{len(shots)}:timeline=120,{fps}')
                left -= 120 * fps
            return shots + [f's{i}:overview' for i in range(left)]

        def frames(shots):   # the count capture.main makes
            total = 0
            for shot in shots:
                _, _, payload, kind = capture.plan(shot)
                total += max(1, round(payload[0] * payload[1])) if kind == 'video' else 1
            return total

        at_limit = shots_totalling(capture.MAX_FRAMES)
        over = at_limit + ['overview']
        self.assertEqual(frames(at_limit), capture.MAX_FRAMES)
        self.assertEqual(frames(over), capture.MAX_FRAMES + 1)
        with mock.patch.object(sys, 'argv', ['capture.py', str(root), *at_limit]), \
                mock.patch.object(capture, 'serve', side_effect=ReachedServe) as serve, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(ReachedServe):
                capture.main()
        serve.assert_called_once()
        with mock.patch.object(sys, 'argv', ['capture.py', str(root), *over]), \
                mock.patch.object(capture, 'serve') as serve, contextlib.redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(SystemExit) as result:
                capture.main()
        self.assertEqual(result.exception.code, 2)
        self.assertIn(f'{capture.MAX_FRAMES}-frame budget', errors.getvalue())
        serve.assert_not_called()

    def test_supervisor_terminates_stalled_worker(self):
        before = {child.pid for child in multiprocessing.active_children()}
        started = time.monotonic()
        with mock.patch.object(capture, 'capture_worker', stalled_worker), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(capture.supervise(timeout=0.5), 1)
        self.assertIn('wall-clock limit', errors.getvalue())
        self.assertLess(time.monotonic() - started, 12)
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)

    @unittest.skipIf(os.name == 'nt', 'POSIX process-group cleanup')
    def test_cancellation_also_terminates_worker_descendants(self):
        context = multiprocessing.get_context('spawn')
        ready = context.Event()
        port_file = self.base / 'child-port'
        worker = context.Process(target=worker_with_child, args=(port_file, ready))
        worker.start()
        try:
            self.assertTrue(ready.wait(10))
            port = int(port_file.read_text())
            capture.stop_capture(worker)
            self.assertFalse(worker.is_alive())
            deadline = time.monotonic() + 2
            while True:
                with socket.socket() as connection:
                    connection.settimeout(1)
                    result = connection.connect_ex(('127.0.0.1', port))
                if result or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            self.assertNotEqual(result, 0)
        finally:
            if worker.is_alive():
                capture.stop_capture(worker)
            worker.close()

    def test_video_rejects_urls_and_invalid_times_without_starting_ffmpeg(self):
        local = self.base / 'fixture.mp4'
        local.write_bytes(b'fixture')
        cases = [('https://example.invalid/a.mp4', '0'), ('//example.invalid/a.mp4', '0'),
                 ('/\\example.invalid\\a.mp4', '0'), ('file:///etc/passwd', '0'),
                 (str(local), 'NaN'), (str(local), 'inf'), (str(local), '-1')]
        for path, at in cases:
            with self.subTest(path=path, at=at), mock.patch.object(measure.subprocess, 'run') as run:
                with self.assertRaises(SystemExit):
                    measure.video_frame(path, at)
                run.assert_not_called()

    def test_measure_image_inputs_use_local_policy_and_handle_decompression_bombs(self):
        img = self.base / 'sample.png'
        Image.new('RGB', (16, 16), (120, 80, 40)).save(img)
        loaded = measure.expand_inputs([str(img)], None)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0][1].size, (16, 16))
        if os.name != 'nt':
            link = self.base / 'sample_link.png'
            link.symlink_to(img)
            self.assertEqual(len(measure.expand_inputs([str(link)], None)), 1)
            fifo = self.base / 'pipe.png'
            os.mkfifo(fifo)
            with self.assertRaises(SystemExit):
                measure.expand_inputs([str(fifo)], None)
        for bad in ['https://example.invalid/a.png', '//example.invalid/a.png', '/\\example.invalid\\a.png']:
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                measure.expand_inputs([bad], None)
        with mock.patch.object(measure.Image, 'open', side_effect=Image.DecompressionBombError('too many pixels')):
            with self.assertRaises(SystemExit) as result:
                measure.expand_inputs([str(img)], None)
            self.assertIn('cannot read', str(result.exception))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_video_decodes_local_input_and_rejects_disguised_playlist(self):
        video = self.base / 'sample.mp4'
        subprocess.run([shutil.which('ffmpeg'), '-nostdin', '-v', 'error', '-f', 'lavfi',
                        '-i', 'color=c=red:s=16x16:r=1', '-frames:v', '1', '-threads', '1', str(video)],
                       check=True, capture_output=True, timeout=15)
        with measure.video_frame(str(video), '0') as image:
            image.load()
            self.assertEqual(image.size, (16, 16))

        def reject(path):
            with self.assertRaises(SystemExit):
                measure.video_frame(str(path), '0')

        self.assert_disguised_media_blocked(video, reject, '.mp4', ['-ss', '0.0'], ['-frames:v', '1', '-f', 'image2'],
                                            '.png')

    def test_encoding_failure_is_not_reported_as_success(self):
        with mock.patch.object(capture.shutil, 'which', return_value='/fixture/ffmpeg'), \
                mock.patch.object(capture.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 1, '', 'synthetic failure')
            with self.assertRaisesRegex(RuntimeError, 'ffmpeg failed'):
                capture.encode(str(self.base), 30, self.base / 'video.mp4')
        with mock.patch.object(capture.shutil, 'which', return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(capture.encode(str(self.base), 30, self.base / 'video.mp4'))
        self.assertIn('saving the PNG sequence', output.getvalue())

    def test_ab_key_is_private_and_deterministic_with_duplicate_basenames(self):
        files = []
        for folder, color in [('first', 'red'), ('second', 'blue')]:
            (self.base / folder).mkdir()
            path = self.base / folder / 'same.png'
            Image.new('RGB', (16, 16), color).save(path)
            files.append(str(path))
        sheet = self.base / 'sheet.png'
        key_path = self.base / 'keys/sheet.json'
        args = [*files, '--out', str(sheet)]
        with contextlib.redirect_stdout(io.StringIO()):
            ab_sheet.main(args)
            first_key, first_sheet = key_path.read_bytes(), sheet.read_bytes()
            ab_sheet.main(args)
        key = json.loads(first_key)
        self.assertNotIn(str(self.base), first_key.decode())
        self.assertNotIn('sha256', first_key.decode())
        self.assertNotIn('seed', key)
        self.assertEqual(sorted(item['input_index'] for item in key['order']), [1, 2])
        self.assertEqual(first_key, key_path.read_bytes())
        self.assertEqual(first_sheet, sheet.read_bytes())

    def test_texture_output_rejects_escaping_name_before_building(self):
        with mock.patch.object(paper_textures, 'build') as build, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                paper_textures.main(['--out', str(self.base), '--name', '../outside'])
            build.assert_not_called()

    @unittest.skipIf(os.name == 'nt', 'requires unprivileged symlink creation')
    def test_texture_invalid_destination_preserves_existing_outputs(self):
        sentinel = self.base / 'sentinel.json'
        sentinel.write_text('unchanged')
        (self.base / 'paper.json').symlink_to(sentinel)
        albedo = self.base / 'paper_albedo.png'
        albedo.write_bytes(b'previous output')
        with self.assertRaises(ValueError):
            paper_textures.main(['--out', str(self.base), '--name', 'paper', '--size', '256', '--maps', 'albedo'])
        self.assertEqual(sentinel.read_text(), 'unchanged')
        self.assertEqual(albedo.read_bytes(), b'previous output')
        self.assertEqual(list(self.base.glob('.texture-*')), [])

    def test_upload_endpoint_enforces_host_origin_token_and_budget(self):
        root = self.base / 'public'
        root.mkdir()
        out = self.base / 'out'
        out.mkdir()
        buf = io.BytesIO()
        token = 'a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4'
        state = {'token': token, 'fp': buf, 'seq': 0, 'bytes': 0, 'max_bytes': 16, 'limit_exceeded': False}
        server = capture.serve(root, out, state)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(path, body, headers=None):
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                conn.request('POST', path, body=body, headers=headers or {})
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        self.assertEqual(post(f'/__pc_chunk/{token}/0', b'abcd', {'Host': 'evil.invalid'})[0], 404)
        self.assertEqual(post(f'/__pc_chunk/{token}/0', b'abcd', {'Origin': 'http://evil.invalid'})[0], 403)
        self.assertEqual(post('/__pc_chunk/00000000000000000000000000000000/0', b'abcd')[0], 404)
        self.assertEqual(post(f'/__pc_chunk/{token}/1', b'abcd')[0], 409)
        self.assertEqual(post(f'/__pc_chunk/{token}/0', b'12345678', {'Origin': f'http://127.0.0.1:{server.server_port}'})[0], 204)
        # Retrying seq 0 is idempotent
        self.assertEqual(post(f'/__pc_chunk/{token}/0', b'12345678')[0], 204)
        self.assertEqual(buf.getvalue(), b'12345678')
        # Exceeding max_bytes returns 413 and sets limit_exceeded
        self.assertEqual(post(f'/__pc_chunk/{token}/1', b'123456789')[0], 413)
        self.assertTrue(state['limit_exceeded'])
        self.assertEqual(buf.getvalue(), b'12345678')

    def test_webcodecs_upload_is_counted_when_the_page_throws(self):
        root = self.base / 'public'
        root.mkdir()
        out = self.base / 'out'
        out.mkdir()
        state = {'token': None, 'fp': None, 'seq': 0, 'bytes': 0, 'max_bytes': capture.MAX_DISK_BYTES,
                 'limit_exceeded': False}
        server = capture.serve(root, out, state)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        class PageError(Exception):
            pass

        class FakePage:
            """Playwright's page as capture_webcodecs uses it: the preflight answers, then the clip's script
            uploads `chunks` through the real endpoint and either returns `result` or throws."""
            def __init__(self, chunks, result=None, preflight=None):
                self.chunks, self.result, self.statuses = chunks, result, []
                self.preflight = preflight or {'ok': True, 'cfg': {}, 'qp': 16}

            def evaluate(self, script, arg=None):
                if 'isConfigSupported' in script:
                    return self.preflight
                for seq, chunk in enumerate(self.chunks):
                    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                    try:
                        conn.request('POST', f"{arg['url']}/{seq}", body=chunk)
                        response = conn.getresponse()
                        response.read()
                        self.statuses.append(response.status)
                    finally:
                        conn.close()
                    if self.statuses[-1] == 413:
                        raise PageError('chunk upload exceeded disk budget')
                if self.result is None:
                    raise PageError('the page threw after uploading')
                return self.result

        def run(page, name, disk_bytes):
            h264 = self.base / f'{name}.h264'
            wc, total = capture.run_webcodecs(page, '__papercraft', 64, 64, 1, 10, [], 0, None, h264,
                                              state, server.upload_lock, disk_bytes)
            return wc, total, h264

        # (a) the page uploads, then throws: the bytes still count, the partial stream goes, PNG fallback
        page = FakePage([b'x' * 1000, b'y' * 500])
        wc, total, h264 = run(page, 'thrown', 100)
        self.assertEqual(page.statuses, [204, 204])
        self.assertEqual(total, 1600)
        self.assertFalse(wc['ok'])
        self.assertIn('the page threw after uploading', wc['error'])
        self.assertFalse(h264.exists())
        self.assertEqual((state['token'], state['fp'], state['bytes']), (None, None, 0))
        # a clip that returns keeps its stream and counts it
        wc, total, h264 = run(FakePage([b'z' * 300], {'ok': True, 'frames': 10, 'wi': 0, 'heroPos': None}),
                              'returned', total)
        self.assertTrue(wc['ok'])
        self.assertEqual(total, 1900)
        self.assertEqual(h264.read_bytes(), b'z' * 300)
        # (c) a preflight that says no uploads nothing: bytes left in the state are not counted twice
        state['bytes'] = 777
        wc, total, _ = run(FakePage([], preflight={'ok': False, 'reason': 'no WebCodecs in this browser'}),
                           'no-encoder', total)
        self.assertEqual(wc, {'ok': False, 'reason': 'no WebCodecs in this browser'})
        self.assertEqual(total, 1900)
        # (b) the attack: fill most of the budget and throw, then try again; the budget ends the run
        with mock.patch.object(capture, 'MAX_DISK_BYTES', 4096):
            wc, total, _ = run(FakePage([b'a' * 3000]), 'first', 0)
            self.assertEqual(total, 3000)
            self.assertIn('error', wc)
            second = FakePage([b'b' * 3000])
            with self.assertRaisesRegex(SystemExit, '8 GiB budget'):
                run(second, 'second', total)
            self.assertEqual(second.statuses, [413])
        self.assertFalse(state['limit_exceeded'])

    def test_new_070_shot_and_cli_options_are_bounded(self):
        for shot in ['time=NaN', 'time=3601', 'time=-1', 'time=1,121', 'timeline=1,121',
                     'timeline=1,NaN', 'timeline=121,30', 'timeline=1,30,3601', 'timeline=1,30,0,extra',
                     'video=1,30,-,3601', 'route=1,30,3601;0,0']:
            with self.subTest(shot=shot), self.assertRaises(ValueError):
                capture.plan(shot)
        self.assertEqual(capture.plan('shot:time=1.5,23.976'), ('shot', '', (1.5, 23.976), 'time'))
        self.assertEqual(capture.plan('climax:time=150,30'), ('climax', '', (150.0, 30), 'time'))
        self.assertEqual(capture.plan('clip:timeline=2,29.97,0.5')[2:], ((2.0, 29.97, [], 0.5, None), 'video'))
        self.assertEqual(capture.plan('part3:timeline=60,60,240')[2:], ((60.0, 60, [], 240.0, None), 'video'))
        self.assertEqual(capture.plan('late:video=5,30,-,240')[2:], ((5.0, 30, [], 240.0, None), 'video'))
        self.assertEqual(capture.plan('late:route=5,30,240;1,2')[2:], ((5.0, 30, [], 240.0, [[1.0, 2.0]]), 'video'))

        root = self.base / 'public'
        root.mkdir()
        (root / 'index.html').write_text('fixture')
        bad_cli = [
            ['--hook', 'bad;alert(1)'], ['--hook', '123bad'],
            ['--lufs', 'NaN'], ['--lufs', '10'], ['--paper-ratio', 'inf'], ['--paper-gain', 'NaN'],
            ['--verify-frames', '-1'], ['--verify-frames', '61'],
            ['--music-wav', 'https://example.invalid/a.wav'], ['--paper-wav', '//example.invalid/a.wav'],
            ['--music-wav', '\\\\example.invalid\\a.wav'], ['--paper-wav', 'file:///etc/passwd'],
        ]
        for args in bad_cli:
            with self.subTest(args=args), mock.patch.object(sys, 'argv', ['capture.py', str(root), *args]), \
                    mock.patch.object(capture, 'serve') as serve, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    capture.main()
                self.assertEqual(result.exception.code, 2)
                serve.assert_not_called()
        if os.name != 'nt':
            # an input may be a link to a local regular file: it passes every check made before serving
            target = self.base / 'real.wav'
            target.write_bytes(b'RIFF' + b'\x00' * 40)
            link = self.base / 'link.wav'
            link.symlink_to(target)
            with mock.patch.object(sys, 'argv', ['capture.py', str(root), '--music-wav', str(link)]), \
                    mock.patch.object(capture, 'serve', side_effect=ReachedServe) as serve, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(ReachedServe):
                    capture.main()
            serve.assert_called_once()
            # a symlinked still or MP4 destination is refused before serving without touching its target
            out = self.base / 'out_symlink_check'
            out.mkdir()
            sentinel = self.base / 'sentinel.bin'
            sentinel.write_bytes(b'untouched')
            (out / 'clip.mp4').symlink_to(sentinel)
            (out / 'overview.png').symlink_to(sentinel)
            for shot in ('clip:timeline=1,10', 'overview'):
                with self.subTest(symlink_shot=shot), \
                        mock.patch.object(sys, 'argv', ['capture.py', str(root), shot, '--out', str(out)]), \
                        mock.patch.object(capture, 'serve') as serve, contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as result:
                        capture.main()
                    self.assertEqual(result.exception.code, 2)
                    serve.assert_not_called()
            self.assertEqual(sentinel.read_bytes(), b'untouched')

    def test_decode_page_wav_and_prep_wav_reject_untrusted_payloads(self):
        import base64
        dst = self.base / 'stem.wav'
        # Disguised HLS playlist must be rejected before ffmpeg
        hls_b64 = base64.b64encode(b'#EXTM3U\n#EXTINF:1,\nhttps://example.invalid/a.ts\n').decode()
        with self.assertRaisesRegex(ValueError, 'RIFF/WAVE'):
            capture.decode_page_wav(hls_b64, dst, 0)
        # Disguised ffconcat must be rejected before ffmpeg
        concat_b64 = base64.b64encode(b"ffconcat version 1.0\nfile '/etc/passwd'\n").decode()
        with self.assertRaisesRegex(ValueError, 'RIFF/WAVE'):
            capture.decode_page_wav(concat_b64, dst, 0)
        # Oversized stem rejected before decode
        with mock.patch.object(capture, 'MAX_AUDIO_STEM_BYTES', 64):
            with self.assertRaisesRegex(ValueError, 'limit'):
                capture.decode_page_wav('A' * 200, dst, 0)
        if not shutil.which('ffmpeg'):
            return
        # prep_wav takes the local files (--paper-wav, --music-wav: the audio whitelist) and the page's stems
        # ('wav' only). Neither may let ffmpeg follow a playlist or a concat script.
        secret = self.base / 'secret.wav'
        with wave.open(str(secret), 'wb') as stem:
            stem.setnchannels(1)
            stem.setsampwidth(2)
            stem.setframerate(8000)
            stem.writeframes(b'\x10\x00' * 8000)

        def reject(path):
            out = path.with_name(path.name + '.out.wav')
            for whitelist in (capture.AUDIO_FORMAT_WHITELIST, 'wav'):
                with self.subTest(path=path.name, whitelist=whitelist):
                    with self.assertRaises(RuntimeError):
                        capture.prep_wav(path, out, 0, 1, format_whitelist=whitelist)
                    self.assertFalse(out.exists())

        self.assert_disguised_media_blocked(secret, reject, '.wav', ['-ss', '0.000', '-t', '1.000'], ['-f', 'wav'],
                                            '.wav')

    def test_extract_cutouts_rejects_bad_args_names_and_symlinks(self):
        sheet = self.base / 'sheet.png'
        im = Image.new('RGB', (120, 120), (255, 0, 255))
        for y in range(20, 100):
            for x in range(20, 100):
                im.putpixel((x, y), (40, 120, 200))
        im.save(sheet)
        out = self.base / 'cutouts'
        for bad_args in [
            ['--names', 'CON'], ['--names', 'NUL.png'], ['--names', 'bad.'],
            ['--tol', 'NaN'], ['--tol', 'inf'], ['--pad', '1000'], ['--despill', '100'],
        ]:
            with self.subTest(args=bad_args), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    extract_cutouts.main([str(sheet), '--out', str(out), *bad_args])
                self.assertNotEqual(result.exception.code, 0)
        if os.name != 'nt':
            out.mkdir()
            sentinel = self.base / 'sentinel.png'
            sentinel.write_bytes(b'unchanged')
            (out / 'piece_01.png').symlink_to(sentinel)
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    extract_cutouts.main([str(sheet), '--out', str(out)])
                self.assertNotEqual(result.exception.code, 0)
            self.assertEqual(sentinel.read_bytes(), b'unchanged')
            self.assertEqual(list(out.glob('.cutouts-*')), [])
            out_link = self.base / 'out_link'
            out_link.symlink_to(out, target_is_directory=True)
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    extract_cutouts.main([str(sheet), '--out', str(out_link)])
                self.assertNotEqual(result.exception.code, 0)
            # the input may come through a link (to the file, or in its folder path): it is read as usual
            (self.base / 'sheet_link.png').symlink_to(sheet)
            (self.base / 'sheets').symlink_to(self.base, target_is_directory=True)
            for index, linked in enumerate([self.base / 'sheet_link.png', self.base / 'sheets' / 'sheet.png']):
                with self.subTest(input=linked.name):
                    linked_out = self.base / f'from_link_{index}'
                    with contextlib.redirect_stdout(io.StringIO()):
                        extract_cutouts.main([str(linked), '--out', str(linked_out)])
                    self.assertTrue((linked_out / 'piece_01.png').is_file())


    def test_scripts_import_under_isolated_mode(self):
        scripts = Path(capture.__file__).resolve().parent
        for script in ['capture.py', 'extract_cutouts.py', 'measure.py', 'paper_textures.py']:
            with self.subTest(script=script):
                result = subprocess.run([sys.executable, '-I', '-B', str(scripts / script), '--help'],
                                        capture_output=True, text=True, timeout=30, cwd=self.base)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('usage', (result.stdout + result.stderr).lower())


@unittest.skipUnless(os.environ.get('PAPERCRAFT_BROWSER_TESTS') == '1',
                     'set PAPERCRAFT_BROWSER_TESTS=1 with Chrome or Playwright Chromium installed')
class BrowserSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='papercraft-browser-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / 'public'
        self.root.mkdir()
        self.out = self.base / 'captures'
        self.scripts = Path(capture.__file__).resolve().parent

    def run_capture(self, shots, timeout=30, **env):
        command = [sys.executable, '-c',
                   'import sys; sys.path.insert(0,sys.argv.pop(1)); import capture; '
                   f'sys.exit(capture.supervise(timeout={timeout}))',
                   str(self.scripts), str(self.root), *shots,
                   '--size', '64x64', '--out', str(self.out)]
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout + 20,
                              env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', **env})

    def test_browser_blocks_external_requests_and_preserves_video_outputs(self):
        requests = []

        class External(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), External)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f'http://127.0.0.1:{server.server_port}'
        (self.root / 'index.html').write_text(f"""<!doctype html><body>local fixture<script>
        window.__papercraft = {{
          ready: false, buildMs: 1, pieces: 0, frame: {{}},
          clips: () => [], cards: () => 0, restart() {{}}, step() {{}},
          heroPos: {{x:0,z:0}}, steer() {{}}, spots: {{bridge:[0,0]}}, look() {{}}
        }};
        Promise.all([
          fetch('{origin}/fetch').catch(() => console.warn('fetch blocked')),
          navigator.serviceWorker.register('./sw.js').then(
            async () => {{
              if ((await navigator.serviceWorker.getRegistrations()).length)
                throw new Error('unexpected service worker');
              console.warn('worker blocked');
            }}, () => console.warn('worker blocked'))
        ]).then(() => {{ __papercraft.ready = true; }});
        new WebSocket('ws://127.0.0.1:{server.server_port}/socket').onerror = () => {{}};
        console.warn('diagnostic\\u001b[31m\\nfixture');
        </script>""")
        (self.root / 'sw.js').write_text('self.addEventListener("fetch", () => {});')
        shots = ['bridge:spot=bridge,30', 'clip:video=0.1,10', 'walk:route=0.1,10;0,0']
        first = self.run_capture(shots)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn('fetch blocked', first.stdout)
        self.assertIn('worker blocked', first.stdout)
        self.assertIn('untrusted page console', first.stdout)
        self.assertNotIn('\x1b', first.stdout)
        self.assertEqual(requests, [])
        self.assertTrue((self.out / 'bridge.png').is_file())
        frame = self.out / 'clip/f_00000.png'
        original = frame.read_bytes()
        mp4 = self.out / 'clip.mp4'
        first_mtime = mp4.stat().st_mtime_ns if mp4.is_file() else None
        second = self.run_capture(['clip:video=0.1,10'])
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        # PNG frame directories are preserved non-destructively; the MP4 is atomically replaced in place.
        self.assertEqual(frame.read_bytes(), original)
        self.assertEqual(len(list(self.out.glob('clip*/f_00000.png'))), 2)
        if shutil.which('ffmpeg'):
            self.assertEqual(list(self.out.glob('clip*.mp4')), [mp4])
            self.assertGreaterEqual(mp4.stat().st_mtime_ns, first_mtime)
            if os.name != 'nt':
                sentinel = self.base / 'sentinel.mp4'
                sentinel.write_bytes(b'untouched')
                mp4.unlink()
                mp4.symlink_to(sentinel)
                blocked = self.run_capture(['clip:video=0.1,10'])
                self.assertNotEqual(blocked.returncode, 0)
                self.assertEqual(sentinel.read_bytes(), b'untouched')
        frames_only = self.run_capture(['frames-only:video=0.1,10'], PATH='')
        self.assertEqual(frames_only.returncode, 0, frames_only.stdout + frames_only.stderr)
        self.assertIn('ffmpeg is not on PATH', frames_only.stdout)
        self.assertTrue((self.out / 'frames-only/f_00000.png').is_file())
        self.assertFalse((self.out / 'frames-only.mp4').exists())
        self.assertEqual(list(self.out.glob('.capture-*')), [])

    def test_watchdog_stops_stalled_page_and_closes_browser(self):
        (self.root / 'index.html').write_text("""<!doctype html><script>
        window.__papercraft = {ready:true,buildMs:1,pieces:0,
          restart(){},step(){},cards:()=>new Promise(()=>{})};
        </script>""")
        result = self.run_capture(['overview'], timeout=5, DEBUG='pw:browser')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('untrusted page build metrics', result.stdout)
        self.assertIn('wall-clock limit', result.stderr)
        self.assertEqual(list(self.out.glob('.capture-*')), [])
        records = [json.loads(line) for line in next(self.out.glob('diagnostics-*.jsonl')).read_text().splitlines()]
        self.assertEqual(records[-1]['type'], 'summary')
        self.assertTrue(records[-1]['interrupted'])
        if os.name != 'nt':
            pids = re.findall(r'<launched> pid=(\d+)', result.stderr)
            self.assertTrue(pids, result.stderr)
            for pid in pids:
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid), 0)

    def test_long_and_late_browser_diagnostics_remain_available_after_failure(self):
        (self.root / 'index.html').write_text("""<!doctype html><body>fixture<script>
        window.__papercraft = {ready:true,buildMs:1,pieces:0,
          frame:{note:'M'.repeat(3000)+'metrics-tail'},restart(){},step(){},cards:()=>0,
          clips:()=>Array.from({length:15},(_,i)=>({a:'pair-'+i,b:'other',kind:'fixture'}))};
        for(let i=0;i<50;i++) console.warn('warning-'+i);
        console.info('debug-only-local');
        function diagnosticFailure(){ throw new Error('D'.repeat(900)+'stack-tail'); }
        diagnosticFailure();
        </script>""")
        result = self.run_capture(['overview'])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('10 omitted from context', result.stdout)
        self.assertIn('[truncated:', result.stdout)
        self.assertNotIn('stack-tail', result.stdout)
        self.assertNotIn('debug-only-local', result.stdout)
        self.assertTrue((self.out / 'overview.png').is_file())
        records = [json.loads(line) for line in next(self.out.glob('diagnostics-*.jsonl')).read_text().splitlines()]
        self.assertTrue(any(r.get('text') == 'warning-49' for r in records))
        self.assertTrue(any(r.get('text') == 'debug-only-local' for r in records))
        error = next(r for r in records if r['type'] == 'pageerror')
        self.assertIn('stack-tail', error['text'])
        self.assertIn('diagnosticFailure', error['text'])
        self.assertEqual(error['shot'], 'overview')
        build = next(r for r in records if r['type'] == 'build')
        self.assertIn('metrics-tail', build['text'])
        clips = next(r for r in records if r['type'] == 'clips')
        self.assertEqual(len(json.loads(clips['text'])), 15)
        self.assertEqual(records[-1]['omitted'], 0)
        self.assertEqual(records[-1]['truncated'], 0)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_browser_rejects_malicious_page_audio_stem_before_ffmpeg(self):
        requests = []

        class External(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), External)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f'http://127.0.0.1:{server.server_port}'
        (self.root / 'index.html').write_text(f"""<!doctype html><body><script>
        window.__papercraft = {{
          ready: true, buildMs: 1, pieces: 0, hasHero: false, frame: {{}},
          restart() {{}}, step() {{}},
          async renderAudio() {{
            return {{ paperWavB64: btoa('#EXTM3U\\n#EXTINF:1,\\n{origin}/ssrf.ts\\n#EXT-X-ENDLIST\\n') }};
          }}
        }};
        </script>""")
        result = self.run_capture(['clip:timeline=0.1,10', '--audio', '--png-frames'])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('RIFF/WAVE', result.stdout)
        self.assertEqual(requests, [])
        self.assertFalse((self.out / 'clip.mp4').exists())


    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_page_audio_stem_over_the_limit_is_refused_inside_the_page(self):
        # One process, no supervise() spawn, so the patched limit and the stubs hold. The page returns a 2 KB stem
        # against a 1 KiB limit (or a number); if decode_page_wav or prep_wav were reached, the run would exit 97.
        # Playwright rebuilds the evaluate argument inside the page by plain assignment, so an accessor on
        # Object.prototype could change a limit passed as an argument: the limit must be part of the script.
        tamper = ("Object.defineProperty(Object.prototype, 'limit', "
                  "{ configurable: true, set(v) {}, get() { return Infinity; } });")
        cases = [('over the limit', '', "'A'.repeat(2048)", 'exceeds'),
                 ('over the limit, Object.prototype.limit tampered', tamper, "'A'.repeat(2048)", 'exceeds'),
                 ('not a string', '', '123', 'not a base64 string')]
        code = ('import sys\n'
                'sys.path.insert(0, sys.argv.pop(1))\n'
                'import capture\n'
                'def reached(*args, **kwargs):\n'
                '    sys.exit(97)\n'
                'capture.MAX_AUDIO_STEM_BYTES = 1024\n'
                'capture.decode_page_wav = capture.prep_wav = reached\n'
                'capture.main()\n')
        for label, prelude, stem, message in cases:
            with self.subTest(case=label):
                (self.root / 'index.html').write_text(f"""<!doctype html><body><script>
                {prelude}
                window.__papercraft = {{
                  ready: true, buildMs: 1, pieces: 0, hasHero: false, frame: {{}},
                  restart() {{}}, step() {{}},
                  async renderAudio() {{ return {{ paperWavB64: {stem} }}; }}
                }};
                </script>""")
                result = subprocess.run([sys.executable, '-c', code, str(self.scripts), str(self.root),
                                         'clip:timeline=0.1,10', '--audio', '--png-frames', '--size', '64x64',
                                         '--out', str(self.out)],
                                        capture_output=True, text=True, timeout=120,
                                        env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stdout)
                self.assertEqual(list(self.out.glob('*.mp4')), [])
                self.assertEqual(list(self.out.glob('.capture-*')), [])

    def test_page_build_and_clip_texts_stay_bounded_when_page_builtins_are_replaced(self):
        # One process, as above. The diagnostics text limit is patched to 100 characters, and record() exits 97 if a
        # longer build or clips text came back from the page, then stops the run after the clips record. The page
        # replaces the String.prototype.slice or JSON.stringify the page-side truncation calls.
        cases = [('page builtins intact', '', 100),
                 ('String.prototype.slice returns the whole string',
                  'String.prototype.slice = function () { return String(this); };', 0),
                 ('JSON.stringify returns a non-string',
                  "JSON.stringify = () => ({ slice: () => 'J'.repeat(5000), length: 1 });", 0)]
        code = ('import json, sys\n'
                'sys.path.insert(0, sys.argv.pop(1))\n'
                'import capture\n'
                'original = capture.DiagnosticLog.record\n'
                'seen = {}\n'
                'def record(self, kind, value, *args, **kwargs):\n'
                '    if kind in ("build", "clips"):\n'
                '        if len(str(value)) > 100:\n'
                '            sys.exit(97)\n'
                '        seen[kind] = [len(str(value)), kwargs.get("truncated")]\n'
                '        if kind == "clips":\n'
                '            print("SEEN " + json.dumps(seen))\n'
                '            sys.exit(0)\n'
                '    return original(self, kind, value, *args, **kwargs)\n'
                'capture.DiagnosticLog.MAX_TEXT = 100\n'
                'capture.DiagnosticLog.record = record\n'
                'capture.main()\n')
        for label, prelude, length in cases:
            with self.subTest(case=label):
                (self.root / 'index.html').write_text(f"""<!doctype html><body><script>
                window.__papercraft = {{
                  ready: true, buildMs: 1, pieces: 0, hasHero: true, frame: {{}},
                  restart() {{}}, step() {{}},
                  printStats() {{ return 'P'.repeat(5000); }},
                  clips() {{ return Array.from({{ length: 2000 }}, (_, i) => i); }}
                }};
                {prelude}
                </script>""")
                result = subprocess.run([sys.executable, '-c', code, str(self.scripts), str(self.root),
                                         '--size', '64x64', '--out', str(self.out)],
                                        capture_output=True, text=True, timeout=120,
                                        env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                seen = json.loads(result.stdout.split('SEEN ', 1)[1].splitlines()[0])
                self.assertEqual(seen, {'build': [length, True], 'clips': [length, True]})


if __name__ == '__main__':
    unittest.main()

"""Browser host for Meeting Copilot: the third window next to the macOS and Windows ones.

The macOS (Swift/WKWebView) and Windows (WPF/WebView2) hosts each open
``desktop/ui/index.html`` in a native window, start ``desktop/bridge.py`` and pass
JSON Lines between the two. This host does the same job for an ordinary browser,
which is what the Docker image uses because a container cannot show a native
window:

* ``GET /`` serves the shared UI unchanged except for one extra script,
  ``web-host.js``, which provides the ``window.webkit.messageHandlers.copilot``
  object the UI already talks to on both desktop platforms.
* ``POST /request`` forwards one UI request to the bridge.
* ``GET /events`` streams the bridge's replies and interim events back
  (Server-Sent Events).
* ``POST /import`` receives the audio file the user picked in the browser and
  imports it, the way the native hosts copy a picked file to a private folder.
* ``GET /download/<token>`` hands back a finished export once.

It uses only the standard library. It is meant for one person on their own
computer: the Docker Compose file publishes the port on 127.0.0.1 only, requests
must name a local host (no DNS rebinding) and every POST must carry a header a
cross-site page cannot send without a CORS preflight this server never grants.
"""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, quote, urlsplit

DESKTOP = Path(__file__).resolve().parent
PROJECT = DESKTOP.parent
UI = DESKTOP / 'ui'
WEB = DESKTOP / 'web'

# The same allowlist as the macOS and Windows hosts.
ACTIONS = frozenset({
    'bootstrap', 'meeting', 'demo', 'create', 'renameMeeting', 'pinMeeting', 'trashMeeting', 'restoreMeeting',
    'deleteMeeting', 'createGroup', 'renameGroup', 'deleteGroup', 'assignMeetingGroup', 'ask', 'summary', 'export',
    'importAudio', 'cancelImport', 'devices', 'startRecording', 'stopRecording', 'beginQuestion', 'resumeQuestion',
    'questionHistory', 'correctTranscript', 'skills', 'feedback', 'preferences', 'suggest', 'settings',
    'saveModelSettings', 'downloadSpeakerLabels', 'testModel', 'deleteApiKey', 'usage',
})
STATIC = {
    'styles.css': (UI / 'styles.css', 'text/css; charset=utf-8'),
    'app.js': (UI / 'app.js', 'text/javascript; charset=utf-8'),
    'web-host.js': (WEB / 'web-host.js', 'text/javascript; charset=utf-8'),
    'web-host.css': (WEB / 'web-host.css', 'text/css; charset=utf-8'),
}
LOCAL_HOSTS = {'localhost', '127.0.0.1', '::1'}
REQUEST_HEADER = 'X-Meeting-Copilot'
MAX_REQUEST_BYTES = 64 * 1024
CHUNK = 1024 * 1024
KEEPALIVE_SECONDS = 15
DOWNLOAD_SECONDS = 600


def log(message):
    print(f'[web-host] {message}', file=sys.stderr, flush=True)


def page():
    """The shared UI page with the browser host's script and the connection it needs.

    The page's own Content-Security-Policy has ``default-src 'none'``, which also
    forbids ``fetch`` and ``EventSource``. Only same-origin connections are added.
    """
    html = (UI / 'index.html').read_text(encoding='utf-8')
    html, policies = re.subn(r"default-src 'none';", "default-src 'none'; connect-src 'self';", html, count=1)
    html, scripts = re.subn(r'(<script defer src="app\.js"></script>)',
                            r'<link rel="stylesheet" href="web-host.css">\n  <script src="web-host.js"></script>\n  \1',
                            html, count=1)
    if policies != 1 or scripts != 1:
        raise RuntimeError('desktop/ui/index.html changed: the browser host cannot add its script to it.')
    return html.encode('utf-8')


def safe_name(name):
    """A file name for the private copy that keeps the extension the decoder may need."""
    name = Path(str(name).replace('\\', '/')).name
    name = re.sub(r'[^\w.\- ]+', '_', name).strip(' .')[:120]
    return name or 'audio'


class Hub:
    """Fan the bridge's messages out to every open page; each page keeps only its own."""

    def __init__(self):
        self._lock = threading.Lock()
        self._clients = set()

    def subscribe(self):
        client = queue.Queue(maxsize=10_000)
        with self._lock:
            self._clients.add(client)
        return client

    def unsubscribe(self, client):
        with self._lock:
            self._clients.discard(client)

    def publish(self, receiver, message):
        data = json.dumps({'receiver': receiver, 'message': message}, ensure_ascii=False, separators=(',', ':'))
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.put_nowait(data)
            except queue.Full:
                pass


class Transfer:
    def __init__(self, folder, path, export):
        self.folder = folder
        self.path = path
        self.export = export


class Host:
    """Owns the bridge process and the requests that are waiting for it."""

    def __init__(self, data_dir, config=None, transfer_root=None):
        self.data_dir = data_dir
        self.config = config
        # Private copies of uploaded audio and finished exports. Kept on the data volume, not in
        # memory-backed /tmp, because a recording can be large. Nothing here outlives a restart.
        self.transfer_root = Path(transfer_root or data_dir / 'web-transfers')
        shutil.rmtree(self.transfer_root, ignore_errors=True)
        self.transfer_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.hub = Hub()
        self.lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.process = None
        self.pending = set()
        self.transfers = {}
        self.downloads = {}
        self.active_import = None
        self.closing = False
        self.generation = 0

    # Bridge process -----------------------------------------------------

    def start(self):
        command = [sys.executable, '-u', str(DESKTOP / 'bridge.py'), '--data-dir', str(self.data_dir)]
        if self.config:
            command += ['--config', str(self.config)]
        environment = dict(os.environ, PYTHONPATH=str(PROJECT / 'src'))
        environment.pop('PYTHONHOME', None)
        with self.lock:
            self.generation += 1
            generation = self.generation
            self.process = subprocess.Popen(
                command, cwd=PROJECT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=None, start_new_session=True,
            )
            process = self.process
        threading.Thread(target=self._read, args=(process, generation), name='bridge-replies', daemon=True).start()
        log(f'bridge started (pid {process.pid})')

    def _read(self, process, generation):
        for line in process.stdout:
            try:
                message = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue  # One unreadable line must not end the loop: every later reply would be lost.
            if isinstance(message, dict):
                self._reply(message)
        process.wait()
        with self.lock:
            current = generation == self.generation and not self.closing
        if current:
            log(f'bridge stopped (exit {process.returncode}); restarting')
            self._fail_pending('The meeting backend stopped and was restarted. Please try again.')
            time.sleep(1)
            self.start()

    def stop(self):
        with self.lock:
            self.generation += 1
            process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(10)
        except (ProcessLookupError, PermissionError):
            pass
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()

    def close(self):
        self.closing = True
        self.stop()

    def send(self, request):
        line = (json.dumps(request, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        with self.lock:
            process = self.process
            if process is None or process.poll() is not None:
                raise RuntimeError('The meeting backend is unavailable.')
            self.pending.add(request['id'])
        try:
            with self.write_lock:
                process.stdin.write(line)
                process.stdin.flush()
        except OSError:
            with self.lock:
                self.pending.discard(request['id'])
            raise RuntimeError('The meeting backend is unavailable.') from None

    # Replies ------------------------------------------------------------

    def deliver(self, message, receiver='copilotReceive'):
        self.hub.publish(receiver, message)

    def _reply(self, reply):
        request_id = reply.get('id')
        if not isinstance(request_id, str):
            return
        if 'event' in reply:
            # An interim event leaves the request open: only the reply that follows ends it.
            with self.lock:
                waiting = request_id in self.pending
            if waiting:
                self.deliver(reply, 'copilotEvent')
            return
        with self.lock:
            if request_id not in self.pending:
                return
            self.pending.discard(request_id)
            if self.active_import == request_id:
                self.active_import = None
            transfer = self.transfers.pop(request_id, None)
        if transfer:
            if transfer.export and reply.get('ok') is True and transfer.path.is_file():
                token = secrets.token_urlsafe(24)
                with self.lock:
                    self._expire_downloads()
                    self.downloads[token] = (transfer, time.monotonic())
                reply['result'] = {'path': 'meeting-export.json', 'fileName': 'meeting-export.json',
                                   'download': f'download/{token}'}
            else:
                self.remove_folder(transfer.folder)
        self.deliver(reply)

    def _fail_pending(self, error):
        with self.lock:
            waiting, self.pending = self.pending, set()
            transfers, self.transfers = self.transfers, {}
            self.active_import = None
        for transfer in transfers.values():
            self.remove_folder(transfer.folder)
        for request_id in waiting:
            self.deliver({'id': request_id, 'ok': False, 'error': error})

    # Files --------------------------------------------------------------

    def new_folder(self):
        folder = self.transfer_root / secrets.token_hex(16)
        folder.mkdir(mode=0o700)
        return folder

    @staticmethod
    def remove_folder(folder):
        shutil.rmtree(folder, ignore_errors=True)

    def _expire_downloads(self):
        now = time.monotonic()
        for token, (transfer, created) in list(self.downloads.items()):
            if now - created > DOWNLOAD_SECONDS:
                self.downloads.pop(token, None)
                self.remove_folder(transfer.folder)

    def take_download(self, token):
        with self.lock:
            self._expire_downloads()
            entry = self.downloads.pop(token, None)
        return entry[0] if entry else None

    # Requests -----------------------------------------------------------

    def request(self, request_id, action, payload):
        if action == 'cancelImport':
            return self.cancel_import(request_id)
        if action == 'importAudio':
            raise ValueError('Audio is imported through the upload endpoint.')
        if action == 'export':
            folder = self.new_folder()
            transfer = Transfer(folder, folder / 'meeting.json', export=True)
            with self.lock:
                self.transfers[request_id] = transfer
            payload = {'meetingId': payload.get('meetingId', ''), 'path': str(transfer.path)}
        try:
            self.send({'id': request_id, 'action': action, 'payload': payload})
        except RuntimeError:
            with self.lock:
                transfer = self.transfers.pop(request_id, None)
            if transfer:
                self.remove_folder(transfer.folder)
            raise

    def import_audio(self, request_id, meeting, folder, path, speaker_count):
        payload = {'meetingId': meeting, 'path': str(path), 'streamTranscript': True}
        if speaker_count is not None:
            payload['speakerCount'] = speaker_count
        with self.lock:
            self.transfers[request_id] = Transfer(folder, path, export=False)
            self.active_import = request_id
        try:
            self.send({'id': request_id, 'action': 'importAudio', 'payload': payload})
        except RuntimeError:
            with self.lock:
                self.transfers.pop(request_id, None)
                self.active_import = None
            self.remove_folder(folder)
            raise

    def cancel_import(self, cancel_id):
        with self.lock:
            import_id, self.active_import = self.active_import, None
        if import_id is None:
            self.deliver({'id': cancel_id, 'ok': True, 'result': {'cancelled': False}})
            return
        # Stop the backend first: it may still hold the private copy open.
        self.stop()
        with self.lock:
            self.pending.discard(import_id)
            transfer = self.transfers.pop(import_id, None)
            others, self.pending = self.pending, set()
        if transfer:
            self.remove_folder(transfer.folder)
        self.deliver({'id': import_id, 'ok': False, 'error': 'Cancelled.'})
        for request_id in others:
            self.deliver({'id': request_id, 'ok': False, 'error': 'The meeting backend was restarted. Please try again.'})
        try:
            self.start()
        except OSError:
            self.deliver({'id': cancel_id, 'ok': False, 'error': 'Could not restart the meeting backend.'})
            return
        self.deliver({'id': cancel_id, 'ok': True, 'result': {'cancelled': True}})


def valid_id(value):
    return isinstance(value, str) and 0 < len(value) <= 80


class Handler(BaseHTTPRequestHandler):
    server_version = 'MeetingCopilot'
    sys_version = ''
    protocol_version = 'HTTP/1.1'

    @property
    def host(self):
        return self.server.host

    def log_message(self, format, *args):  # noqa: A002 - the base class's name
        if os.environ.get('MC_WEB_ACCESS_LOG') == '1':
            log(format % args)

    # Checks -------------------------------------------------------------

    def _local(self):
        value = self.headers.get('Host', '')
        hostname = urlsplit(f'//{value}').hostname or ''
        return hostname.lower() in self.server.allowed_hosts

    def _same_origin(self):
        if self.headers.get(REQUEST_HEADER) != '1':
            return False
        origin = self.headers.get('Origin')
        return origin is None or origin == f'http://{self.headers.get("Host", "")}'

    # Responses ----------------------------------------------------------

    def _send(self, status, body=b'', content_type='text/plain; charset=utf-8', headers=()):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, status, value):
        self._send(status, json.dumps(value).encode('utf-8'), 'application/json')

    def _error(self, status, message):
        self.close_connection = True
        self._json(status, {'error': message})

    def _body(self, limit):
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            return None
        if not 0 <= length <= limit:
            return None
        return self.rfile.read(length)

    # Routes -------------------------------------------------------------

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._local():
            return self._error(HTTPStatus.MISDIRECTED_REQUEST, 'Open Meeting Copilot at http://localhost.')
        path = urlsplit(self.path).path
        if path in ('/', '/index.html'):
            return self._send(HTTPStatus.OK, self.server.page, 'text/html; charset=utf-8')
        if path == '/favicon.ico':
            return self._send(HTTPStatus.NO_CONTENT)
        if path == '/healthz':
            process = self.host.process
            alive = process is not None and process.poll() is None
            return self._json(HTTPStatus.OK if alive else HTTPStatus.SERVICE_UNAVAILABLE, {'backend': alive})
        if path == '/events':
            return self._events()
        if path.startswith('/download/'):
            return self._download(path.removeprefix('/download/'))
        static = STATIC.get(path.lstrip('/'))
        if static:
            file, content_type = static
            return self._send(HTTPStatus.OK, file.read_bytes(), content_type)
        return self._error(HTTPStatus.NOT_FOUND, 'Not found.')

    def do_POST(self):
        if not self._local() or not self._same_origin():
            return self._error(HTTPStatus.FORBIDDEN, 'This request must come from the Meeting Copilot page.')
        route = urlsplit(self.path)
        if route.path == '/request':
            return self._request()
        if route.path == '/import':
            return self._import(parse_qs(route.query))
        return self._error(HTTPStatus.NOT_FOUND, 'Not found.')

    def _request(self):
        body = self._body(MAX_REQUEST_BYTES)
        try:
            request = json.loads(body) if body is not None else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            request = None
        if (not isinstance(request, dict) or not valid_id(request.get('id'))
                or request.get('action') not in ACTIONS or not isinstance(request.get('payload'), dict)):
            return self._error(HTTPStatus.BAD_REQUEST, 'Invalid request.')
        try:
            self.host.request(request['id'], request['action'], request['payload'])
        except (RuntimeError, ValueError) as exc:
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        return self._send(HTTPStatus.ACCEPTED)

    def _import(self, query):
        def one(name):
            values = query.get(name, [])
            return values[0] if len(values) == 1 else None

        request_id, meeting, name = one('id'), one('meetingId'), one('name')
        speakers = one('speakerCount')
        if not valid_id(request_id) or not meeting or len(meeting) > 80 or name is None:
            return self._error(HTTPStatus.BAD_REQUEST, 'Invalid import.')
        speaker_count = None
        if speakers is not None:
            if not speakers.isdigit() or not 0 <= int(speakers) <= 8:
                return self._error(HTTPStatus.BAD_REQUEST, 'Choose an expected speaker count from 0 to 8.')
            speaker_count = int(speakers)
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            return self._error(HTTPStatus.LENGTH_REQUIRED, 'The upload has no length.')
        if not 0 < length <= self.server.max_upload:
            limit = self.server.max_upload // (1024 * 1024)
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f'Choose a file smaller than {limit} MB.')
        with self.host.lock:
            busy = self.host.active_import is not None
        if busy:
            return self._error(HTTPStatus.CONFLICT, 'Another file is still being imported.')
        folder = self.host.new_folder()
        path = folder / safe_name(name)
        try:
            remaining = length
            with open(path, 'xb') as output:
                while remaining:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise OSError('upload ended early')
                    output.write(chunk)
                    remaining -= len(chunk)
            self.host.import_audio(request_id, meeting, folder, path, speaker_count)
        except OSError:
            self.host.remove_folder(folder)
            return self._error(HTTPStatus.BAD_REQUEST, 'The file could not be uploaded. Please try again.')
        except RuntimeError as exc:
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        return self._send(HTTPStatus.ACCEPTED)

    def _download(self, token):
        transfer = self.host.take_download(token)
        if transfer is None:
            return self._error(HTTPStatus.NOT_FOUND, 'This export has expired. Export the meeting again.')
        try:
            body = transfer.path.read_bytes()
        finally:
            self.host.remove_folder(transfer.folder)
        return self._send(HTTPStatus.OK, body, 'application/json', [
            ('Content-Disposition', f"attachment; filename=\"meeting-export.json\"; filename*=UTF-8''{quote('meeting-export.json')}"),
        ])

    def _events(self):
        client = self.host.hub.subscribe()
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(b'retry: 1000\n\n')
            self.wfile.flush()
            while not self.server.stopping.is_set():
                try:
                    data = client.get(timeout=KEEPALIVE_SECONDS)
                    self.wfile.write(f'data: {data}\n\n'.encode('utf-8'))
                except queue.Empty:
                    self.wfile.write(b': keep-alive\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            self.host.hub.unsubscribe(client)
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, host, *, allowed_hosts, max_upload):
        if ':' in address[0]:
            import socket
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler)
        self.host = host
        self.page = page()
        self.allowed_hosts = allowed_hosts
        self.max_upload = max_upload
        self.stopping = threading.Event()


def main():
    parser = argparse.ArgumentParser(description='Serve Meeting Copilot in a browser.')
    parser.add_argument('--data-dir', type=Path, default=Path(os.environ.get(
        'MEETING_COPILOT_DESKTOP_DATA_DIR', Path.home() / '.meeting-copilot')))
    parser.add_argument('--config', type=Path, default=os.environ.get('MEETING_COPILOT_DESKTOP_CONFIG') or None)
    parser.add_argument('--bind', default=os.environ.get('MC_WEB_BIND', '127.0.0.1'),
                        help='Address to listen on (default 127.0.0.1). The Docker image uses 0.0.0.0 inside the '
                             'container and publishes the port on the host\'s 127.0.0.1 only.')
    parser.add_argument('--port', type=int, default=int(os.environ.get('MC_WEB_PORT', '8765')))
    args = parser.parse_args()

    allowed = set(LOCAL_HOSTS)
    allowed.update(h.strip().lower() for h in os.environ.get('MC_WEB_ALLOWED_HOSTS', '').split(',') if h.strip())
    max_upload = int(os.environ.get('MC_WEB_MAX_UPLOAD_MB', '2048')) * 1024 * 1024

    data_dir = args.data_dir.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    host = Host(data_dir, args.config.resolve() if args.config else None)
    host.start()
    server = Server((args.bind, args.port), host, allowed_hosts=allowed, max_upload=max_upload)

    def terminate(_signum, _frame):
        server.stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    log(f'Meeting Copilot {version()} is ready: open http://localhost:{args.port} in your browser.')
    try:
        server.serve_forever()
    finally:
        server.server_close()
        host.close()
    return 0


def version():
    try:
        init = (PROJECT / 'src' / 'meeting_copilot' / '__init__.py').read_text(encoding='utf-8')
        return re.search(r"__version__\s*=\s*['\"]([^'\"]+)", init).group(1)
    except (OSError, AttributeError):
        return ''


if __name__ == '__main__':
    raise SystemExit(main())

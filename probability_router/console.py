"""Authenticated single-user Web control plane for the local Switchyard gateway."""
import argparse
import hmac
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

from . import catalog, runtime_config
from .advisor_log import read_logs
from .config_transaction import atomic
from .core import strict_json
from .loopback import ThreadingLoopbackServer
from .metrics import recent
from .privacy import sanitize
from .privacy_store import PrivacyError
from .supervisor import Supervisor
from .workspace import Conflict, Workspace, private_dir

ROOT = Path(__file__).resolve().parents[1]
UI = Path(__file__).with_name('console_ui')
MAX_BODY = 1024 * 1024
ASSETS = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
          '/style.css': ('style.css', 'text/css')}


def require_confirmation(body):
    if body.get('confirm') is not True:
        raise catalog.Invalid('请先确认本次操作。')


class Store:
    def __init__(self, root=ROOT, gateway_port=4000, backend_port=4001, supervisor=None):
        self.root = Path(root).resolve()
        self.gateway_port = gateway_port
        self.workspace = Workspace(self.root, {gateway_port, backend_port})
        self.supervisor = supervisor or Supervisor(self.root, gateway_port, backend_port)
        self.lock = threading.RLock()
        self.startup_error = None

    def capabilities(self):
        folder = self.root / '.runtime/bin'
        def built(name):
            p = folder / name
            return p.is_file() and p.resolve() == p and os.access(p, os.X_OK)
        script = self.root / 'bin/run-decision-model.sh'
        installed = False
        if script.is_file() and not script.is_symlink() and (self.root / '.runtime/startlux-venv/bin/python').is_file():
            try:
                installed = subprocess.run(['/bin/bash', script, '--check'], cwd=self.root,
                    env={'PATH': '/usr/bin:/bin', 'HOME': str(self.workspace.runtime)}, timeout=5,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                pass
        return {'backend': built('switchyard-server-fidelity'), 'policy': built('switchyard-stage-policy'),
                'decision_installed': installed}

    def state(self):
        with self.lock:
            state = self.workspace.read()
            saved = state['saved']
            health = self.supervisor.health()
            live = health['config_revision'] if health else None
            logs, usage = recent(self.root)
            return {**catalog.public(saved['doc']), 'revision': saved['revision'], 'runtimeRevision': live,
                    'health': health, 'applied': bool(health and health['ready'] and live == saved['revision']),
                    'gateway_url': f'http://127.0.0.1:{self.gateway_port}/v1', 'capabilities': self.capabilities(),
                    'can_rollback': state['previous'] is not None, 'logs': logs, 'usage': usage,
                    'startup_error': self.startup_error}

    def export(self):
        with self.lock:
            return catalog.public(self.workspace.read()['saved']['doc'], export=True)

    def import_config(self, body):
        require_confirmation(body)
        saved = self.workspace.checked(body)['saved']['doc']
        document = body.get('document')
        if not isinstance(document, dict) or document.get('schema_version') != 2:
            raise catalog.Invalid('请选择由 Switchyard 导出的版本 2 配置。')
        value = {k: v for k, v in document.items() if k != 'schema_version'}
        return catalog.public(catalog.validate(value, saved, self.workspace.blocked, importing=True))

    def discover(self, body):
        require_confirmation(body)
        old = self.workspace.checked(body)['saved']['doc']['providers']
        p = catalog.provider(body.get('provider'), {v['id']: v for v in old}, self.workspace.blocked)
        return catalog.discover(p)

    def test(self, body):
        require_confirmation(body)
        saved = self.workspace.checked(body)['saved']
        health = self.supervisor.health()
        if not health or not health['ready'] or health['config_revision'] != saved['revision']:
            raise catalog.Invalid('请先应用当前配置，再测试模型。')
        doc = saved['doc']
        modes = runtime_config.ROUTES if doc['deployment']['edition'] == 'full' else runtime_config.LITE_ROUTES
        valid = {c['route'] for c in doc['config']['candidates'] if c['enabled']}
        model = body.get('model')
        if not isinstance(model, str) or model not in valid | set(modes) | {runtime_config.DEFAULT_ALIAS}:
            raise catalog.Invalid('请先启用对应模型或选择当前版本的模式。')
        # A single fixed, tool-free request. The service response never reaches the admin UI.
        request = {'model': model, 'messages': [{'role': 'user', 'content': 'Reply with exactly OK.'}],
                   'stream': False, 'max_tokens': 512}
        conn = http.client.HTTPConnection('127.0.0.1', self.gateway_port, timeout=85)
        started = time.monotonic()
        code, ok = None, False
        message = '连接中断或超时，请查看运行日志。'
        try:
            conn.request('POST', '/v1/chat/completions', json.dumps(request).encode(),
                         {'Content-Type': 'application/json', 'Connection': 'close'})
            response = conn.getresponse()
            code = response.status
            message = '调用失败，请检查模型权限、组别、协议和运行日志。'
            if code == 200:
                data = strict_json(response.read(262145))
                choice = data['choices'][0]
                text = choice['message'].get('content')
                ok = (isinstance(text, str) and text.strip().rstrip('.。').upper() == 'OK'
                      and choice.get('finish_reason') == 'stop' and 'error' not in data)
                message = '已收到完整的 OK 回复。' if ok else '回复未正常结束或内容与预期不符。'
        except (ValueError, KeyError, IndexError, AttributeError, TypeError, OSError, http.client.HTTPException):
            if code == 200:
                message = '返回内容不符合 Chat Completions 响应格式。'
        finally:
            conn.close()
        return {'ok': ok, 'http': code, 'model': model, 'message': message,
                'elapsed_ms': round((time.monotonic() - started) * 1000)}

    def privacy_test(self, body):
        require_confirmation(body)
        text = body.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 12000:
            raise catalog.Invalid('请输入 1–12000 字的测试文本。')
        settings = runtime_config.validate_privacy(body.get('settings', {}))
        settings['enabled'] = True
        messages, metadata = sanitize([{'role': 'user', 'content': text}], settings,
            space=settings['default_space'], root=self.root)
        return {'messages': messages, 'metadata': metadata}

    def action(self, path, body):
        if path == '/api/privacy/test':
            return self.privacy_test(body)
        if path == '/api/discover':
            return self.discover(body)
        with self.lock:
            if path == '/api/preview':
                return self.workspace.preview(body)[0]
            if path == '/api/import':
                return self.import_config(body)
            if path == '/api/save':
                return self.workspace.save(body)
            require_confirmation(body)
            if path == '/api/apply':
                result = self.workspace.deploy(self.supervisor, body)
                self.startup_error = None
                return result
            if path == '/api/stop':
                result = self.workspace.stop(self.supervisor, body)
                self.startup_error = None
                return result
            if path == '/api/rollback':
                return self.workspace.rollback(body)
            if path == '/api/test':
                return self.test(body)
            raise catalog.Invalid('未知操作。')


class Console(ThreadingLoopbackServer):
    def __init__(self, address, store, token=None):
        if address[0] != '127.0.0.1':
            raise ValueError('console_requires_ipv4_loopback')
        self.store = store
        self.token = token or secrets.token_urlsafe(32)
        self._ticket = None
        self._ticket_lock = threading.Lock()
        super().__init__(address, Handler)
        self.authority = f'127.0.0.1:{self.server_port}'
        self.origin = 'http://' + self.authority
        self.store.workspace.blocked.add(self.server_port)

    def open_link(self):
        """Give the browser launcher a single-use fragment, not a reusable credential."""
        with self._ticket_lock:
            self._ticket = (secrets.token_urlsafe(32), time.monotonic() + 90)
            return self.origin + '/#open=' + self._ticket[0]

    def redeem(self, ticket):
        with self._ticket_lock:
            if (not self._ticket or time.monotonic() >= self._ticket[1] or
                    not hmac.compare_digest(ticket.encode(), self._ticket[0].encode())):
                return False
            self._ticket = None
            return True

    def handle_error(self, request, client_address):
        # Neither request/response content nor exception strings belong in logs.
        print('Console request interrupted.', file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(6)

    def send(self, status, data, kind='application/json; charset=utf-8'):
        raw = data if isinstance(data, bytes) else json.dumps(data, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(raw)

    def header_is(self, name, expected):
        values = self.headers.get_all(name, [])
        return len(values) == 1 and hmac.compare_digest(values[0].encode(), expected.encode())

    def authorized(self):
        return (self.header_is('Host', self.server.authority) and
                self.header_is('Authorization', 'Bearer ' + self.server.token))

    def do_GET(self):
        if not self.header_is('Host', self.server.authority):
            return self.send(403, {'error': 'invalid_host'})
        if '?' in self.path or '#' in self.path:
            return self.send(400, {'error': 'invalid_path'})
        if self.path in ASSETS:
            file, kind = ASSETS[self.path]
            return self.send(200, (UI / file).read_bytes(), kind + '; charset=utf-8')
        if not self.authorized():
            return self.send(401, {'error': 'login_required', 'message': '请使用本机控制台访问码。'})
        try:
            if self.path == '/api/advisor/logs':
                return self.send(200, read_logs(self.server.store.root))
            if self.path == '/api/state':
                return self.send(200, self.server.store.state())
            if self.path == '/api/export':
                return self.send(200, self.server.store.export())
            return self.send(404, {'error': 'not_found'})
        except (ValueError, OSError, TypeError, AttributeError, KeyError):
            return self.send(503, {'error': 'config_unavailable', 'message': '配置不可读。请检查本地文件格式、属主和权限。'})

    def do_POST(self):
        if self.path == '/api/unlock':
            tickets = self.headers.get_all('X-Open-Ticket', [])
            if (self.header_is('Host', self.server.authority) and self.header_is('Origin', self.server.origin)
                    and len(tickets) == 1 and self.server.redeem(tickets[0])):
                return self.send(200, {'access': self.server.token})
            return self.send(403, {'error': 'link_expired'})
        if (not self.authorized() or not self.header_is('Origin', self.server.origin) or
                not self.header_is('X-Console-Token', self.server.token)):
            return self.send(403, {'error': 'not_authorized'})
        if self.path not in ('/api/preview', '/api/save', '/api/rollback', '/api/apply', '/api/stop',
                             '/api/test', '/api/discover', '/api/import', '/api/privacy/test'):
            return self.send(404, {'error': 'not_found'})
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
            return self.send(400, {'error': 'invalid_length'})
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            return self.send(400, {'error': 'invalid_content_type'})
        try:
            n = int(self.headers['Content-Length'])
            if not 0 < n <= MAX_BODY:
                return self.send(413, {'error': 'request_too_large'})
            raw = self.rfile.read(n)
            if len(raw) != n:
                raise ValueError('incomplete_body')
            body = strict_json(raw)
            if not isinstance(body, dict):
                raise ValueError('invalid_body')
            return self.send(200, self.server.store.action(self.path, body))
        except Conflict as e:
            return self.send(409, {'error': 'conflict', 'message': str(e)})
        except catalog.Invalid as e:
            return self.send(400, {'error': 'invalid_config', 'message': str(e)})
        except PrivacyError as e:
            return self.send(400, {'error': e.code, 'message': '本地脱敏未完成，请检查文本和映射空间。'})
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
            return self.send(400, {'error': 'invalid_config', 'message': '配置无效，请检查字段、范围和模型是否重复。'})
        except RuntimeError as e:
            return self.send(503, {'error': 'activation_failed', 'message': str(e)})
        except (OSError, subprocess.SubprocessError):
            return self.send(503, {'error': 'operation_failed', 'message': '操作未完成，请检查安装、磁盘和权限。'})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=4010, help='Local console port')
    parser.add_argument('--gateway-port', type=int, default=4000)
    parser.add_argument('--backend-port', type=int, default=4001)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--no-autostart', '--web-only', action='store_true', help='Start only the console')
    args = parser.parse_args(argv)
    ports = (args.port, args.gateway_port, args.backend_port)
    if len(set(ports)) != 3 or not all(1024 <= p <= 65535 for p in ports):
        parser.error('Use three different loopback ports in the range 1024–65535.')
    os.umask(0o077)
    store = Store(ROOT, args.gateway_port, args.backend_port)
    try:
        lock = store.workspace.acquire()
    except OSError:
        parser.error('Cannot lock this workspace. Check permissions or close the other console first.')
    with lock:
        try:
            server = Console(('127.0.0.1', args.port), store)
        except OSError:
            parser.error('Console port unavailable. Choose --port, --gateway-port and --backend-port.')
        def shutdown(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, shutdown)
        try:
            private_dir(ROOT, 'logs')
            atomic(store.workspace.directory / 'access.token', (server.token + '\n').encode())
            if not args.no_autostart:
                try:
                    store.workspace.deploy(store.supervisor)
                except (RuntimeError, OSError, ValueError, KeyError, TypeError):
                    store.startup_error = '上次运行配置未能启动，请检查组件和端口后重新应用。'
            print('Switchyard: ' + server.origin, flush=True)
            print('Local access code: .runtime/console/access.token (owner only)', flush=True)
            if sys.stdout.isatty():
                print('Open privately: ' + server.origin + '/#access=' + server.token, flush=True)
            if not args.no_browser:
                import webbrowser
                webbrowser.open_new_tab(server.open_link())
            server.serve_forever(poll_interval=.2)
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            store.supervisor.close()


if __name__ == '__main__':
    main()

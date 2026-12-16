"""Console-owned local processes. No PID files, process discovery or service manager."""
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path


_HOST = '127.0.0.1'
_FLAGS = ('ready', 'backend_ready', 'policy_ready', 'decision_ready')
_POLICY_SAMPLE = b'{"model":"switchyard-policy","messages":[{"role":"user","content":"ping"}]}\n'


class _Failure(RuntimeError):
    """Only literal, public error messages may cross the console boundary."""


@dataclass(frozen=True)
class _Plan:
    revision: str
    edition: str
    decision_port: int
    managed: bool
    directory: Path
    transcript: bool
    env: dict = field(repr=False)


@dataclass
class _Running:
    plan: _Plan
    gateway: subprocess.Popen
    backend: subprocess.Popen
    decision: subprocess.Popen | None


def _alive(child):
    return child is not None and child.poll() is None


def _stop(*children):
    # Only signal unreaped Popen handles created here; never a PID obtained from a port.
    for child in children:
        if _alive(child):
            child.terminate()
    for child in children:
        if _alive(child):
            try:
                child.wait(timeout=.45)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=.5)


def _free(port):
    try:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((_HOST, port))
            sock.listen(1)
    except OSError:
        raise _Failure('本机服务端口已被占用或不可用，请先检查端口设置。') from None


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Failure('等待本机服务就绪超时。')
    return left


def _probe(port, deadline):
    """Bounded direct loopback request: no proxies, redirects or response logging."""
    timeout = min(2.5, _remaining(deadline))
    connection = http.client.HTTPConnection(_HOST, port, timeout=timeout)
    timer = None
    try:
        connection.connect()
        sock = connection.sock

        def interrupt():
            # The socket timeout alone would restart for every partial read.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(min(timeout, _remaining(deadline)), interrupt)
        timer.daemon = True
        timer.start()
        connection.request('GET', '/health', headers={'Connection': 'close'})
        response = connection.getresponse()
        if response.status in (200, 503):
            data = response.read(65537)
            if len(data) <= 65536:
                payload = json.loads(data)
                if isinstance(payload, dict):
                    return response.status, payload
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        pass
    finally:
        if timer is not None:
            timer.cancel()
        connection.close()
    return 0, {}


def _decision_ok(plan, deadline):
    status, data = _probe(plan.decision_port, deadline)
    if plan.managed:
        return (status == 200 and data.get('status') == 'ok' and
                data.get('model') == 'startlux-2b-instant-local')
    return status == 200 and (data.get('status') == 'ok' or data.get('ready') is True)


class Supervisor:
    def __init__(self, root, gateway_port=4000, backend_port=4001):
        if (gateway_port == backend_port or any(type(p) is not int or not 1024 <= p <= 65535
                                                for p in (gateway_port, backend_port))):
            raise ValueError('网关与后端需要两个不同的本机端口。')
        self.root = Path(root).resolve()
        self.gateway_port = gateway_port
        self.backend_port = backend_port
        self._server = self.root / '.runtime/bin/switchyard-server-fidelity'
        self._policy = self.root / '.runtime/bin/switchyard-stage-policy'
        self._script = self.root / 'bin/run-decision-model.sh'
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._active = None

    def _plan(self, spec):
        try:
            revision, edition = spec['revision'], spec['edition']
            if (not re.fullmatch(r'[0-9a-fA-F]{64}', revision) or edition not in ('lite', 'full')
                    or type(spec['managed_decision']) is not bool):
                raise ValueError
            match = re.fullmatch(r'http://127\.0\.0\.1:([1-9][0-9]{3,4})', spec['decision_endpoint'])
            port = int(match[1]) if match else 0
            if not 1024 <= port <= 65535 or (edition == 'full' and port in (self.gateway_port, self.backend_port)):
                raise ValueError
            env = spec['env']
            if not isinstance(env, dict) or any(not re.fullmatch(r'SY_PROVIDER_[0-9]{3}', k)
                                                or type(v) is not str or '\x00' in v for k, v in env.items()):
                raise ValueError
            directory = self.root / '.runtime/deployments' / revision
            for key, name in (('routes', 'routes.toml'), ('pools', 'candidate-pools.toml'), ('runtime', 'runtime.json')):
                path = Path(spec[key])
                if not path.is_absolute() or path.resolve(strict=True) != directory / name or not path.is_file():
                    raise ValueError
            runtime = json.loads((directory / 'runtime.json').read_text(encoding='utf-8'))
            transcript = runtime.get('advisor_transcript_enabled', False)
            if type(transcript) is not bool:
                raise ValueError
            return _Plan(revision, edition, port, edition == 'full' and spec['managed_decision'],
                         directory, transcript, env.copy())
        except (AttributeError, KeyError, ValueError, OSError, TypeError, RuntimeError, OverflowError):
            raise ValueError('部署配置无效或文件不完整，请重新保存。') from None

    def _spawn(self, args, credentials=None, *, stdin=subprocess.DEVNULL):
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(self.root / '.runtime'),
               'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
        if credentials:
            env.update(credentials)
        return subprocess.Popen(args, cwd=self.root, env=env, umask=0o077,
                                stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _check(self, args, deadline, error, credentials=None, *, sample=None):
        _remaining(deadline)
        child = self._spawn(args, credentials, stdin=subprocess.PIPE if sample else subprocess.DEVNULL)
        try:
            child.communicate(input=sample, timeout=min(5, _remaining(deadline)))
            if child.returncode != 0:
                raise _Failure(error)
        except subprocess.TimeoutExpired:
            raise _Failure(error) from None
        finally:
            _stop(child)
            if child.stdin:
                child.stdin.close()

    def _preflight(self, plan, deadline):
        old = self._active
        if not old or not _alive(old.gateway):
            _free(self.gateway_port)
        if not old or not _alive(old.backend):
            _free(self.backend_port)
        for binary in (self._server, self._policy):
            if not binary.is_file() or binary.resolve() != binary or not os.access(binary, os.X_OK):
                raise _Failure('缺少可执行的本机后端或规则引擎，请先完成安装。')
        gateway = self.root / 'probability_router/gateway.py'
        if not gateway.is_file() or gateway.resolve() != gateway:
            raise _Failure('缺少本机网关模块，请检查安装。')
        for name in ('logs/decisions.jsonl', '.runtime/synergy-advisor.json', '.runtime/synergy-advisor-transcript.jsonl'):
            path = self.root / name
            if path.resolve() != path:
                raise _Failure('日志或运行目录不安全。')
        self._check([self._server, '--config', plan.directory / 'routes.toml', '--dry-run'], deadline,
                    '后端配置预检失败，请检查路由和凭据设置。', plan.env)
        self._check([self._policy, '/v1/chat/completions', 'efficient'], deadline,
                    '本机规则引擎预检失败，请检查安装。', sample=_POLICY_SAMPLE)
        if plan.edition == 'lite':
            return None
        same_model = old and _alive(old.decision) and old.plan.decision_port == plan.decision_port
        if not plan.managed:
            if same_model:
                raise _Failure('外接决策服务不能使用本实例正在托管的端口。')
            if not _decision_ok(plan, deadline):
                raise _Failure('外接决策服务未就绪，请检查本机地址和服务状态。')
            return None
        if not same_model:
            _free(plan.decision_port)
        if not self._script.is_file() or self._script.resolve() != self._script:
            raise _Failure('缺少本机决策模型启动脚本。')
        self._check(['/bin/bash', self._script, '--check'], deadline, '本机决策模型未安装或许可检查失败。')
        if same_model:
            if not _decision_ok(plan, deadline):
                raise _Failure('本机决策模型尚未就绪。')
            return old.decision
        # Bring a cold model up before interrupting the current gateway.
        child = self._spawn(['/bin/bash', self._script, str(plan.decision_port)])
        try:
            while _alive(child) and not self._closed.is_set():
                if _decision_ok(plan, deadline) and _alive(child):
                    return child
                self._closed.wait(min(.2, _remaining(deadline)))
            raise _Failure('本机决策模型启动失败，请检查安装与端口。')
        except BaseException:
            _stop(child)
            raise

    def _summary(self, running, deadline):
        if not running or not _alive(running.gateway):
            return None
        plan = running.plan
        status, data = _probe(self.gateway_port, deadline)
        if (data.get('config_revision') != plan.revision or data.get('edition') != plan.edition
                or any(type(data.get(k)) is not bool for k in _FLAGS) or not _alive(running.gateway)):
            return None
        backend = data['backend_ready'] and _alive(running.backend)
        policy = backend and data['policy_ready'] and self._policy.is_file() and os.access(self._policy, os.X_OK)
        decision = (plan.edition == 'full' and data['decision_ready'] and
                    (not plan.managed or _alive(running.decision)))
        ready = status == 200 and data['ready'] and policy and (plan.edition == 'lite' or decision)
        return {'config_revision': plan.revision, 'edition': plan.edition, 'ready': ready,
                'backend_ready': backend, 'policy_ready': policy, 'decision_ready': decision}

    def _start(self, plan, decision, deadline):
        _remaining(deadline)
        _free(self.gateway_port)
        _free(self.backend_port)
        backend = self._spawn([self._server, '--config', plan.directory / 'routes.toml',
                               '--host', _HOST, '--port', str(self.backend_port)], plan.env)
        gateway = None
        try:
            args = [sys.executable, '-B', '-m', 'probability_router.gateway',
                    '--port', str(self.gateway_port), '--backend', f'http://{_HOST}:{self.backend_port}',
                    '--edition', plan.edition, '--decision-endpoint', f'http://{_HOST}:{plan.decision_port}',
                    '--deployment-revision', plan.revision, '--pools', plan.directory / 'candidate-pools.toml',
                    '--runtime-config', plan.directory / 'runtime.json', '--decision-log', self.root / 'logs/decisions.jsonl',
                    '--advisor-state', self.root / '.runtime/synergy-advisor.json']
            if plan.transcript:
                args.extend(['--advisor-transcript', self.root / '.runtime/synergy-advisor-transcript.jsonl'])
            gateway = self._spawn(args)
            running = _Running(plan, gateway, backend, decision)
            while _alive(gateway) and _alive(backend) and not self._closed.is_set():
                if plan.managed and not _alive(decision):
                    break
                summary = self._summary(running, deadline)
                if summary and summary['ready']:
                    status, data = _probe(self.backend_port, deadline)
                    if status == 200 and data.get('status') == 'ok' and _alive(backend) and _alive(gateway):
                        return running, summary
                self._closed.wait(min(.1, _remaining(deadline)))
            raise _Failure('本机网关或后端启动失败，请检查配置和端口。')
        except BaseException:
            _stop(gateway, backend)
            raise

    def health(self):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._summary(self._active, time.monotonic() + 2.5)
        except Exception:
            return None
        finally:
            self._lock.release()

    def apply(self, spec):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError('本机服务正在检查或切换，请稍后重试。')
        try:
            if self._closed.is_set():
                raise RuntimeError('服务管理器已关闭。')
            plan = self._plan(spec)
            try:
                return self._apply(plan)
            except _Failure as error:
                raise RuntimeError(str(error)) from None
            except Exception:
                raise RuntimeError('本机服务无法启动，请检查安装与端口。') from None
        finally:
            self._lock.release()

    def _apply(self, plan):
        old = self._active
        deadline = time.monotonic() + (85 if plan.managed else 15)
        switch_by = deadline - (5 if old else 2)
        if old and old.plan == plan:
            summary = self._summary(old, switch_by)
            if summary and summary['ready']:
                return summary
        decision = self._preflight(plan, switch_by)
        previous = old.decision if old else None
        self._active = None
        try:
            if old:
                _stop(old.gateway, old.backend)
            self._active, summary = self._start(plan, decision, switch_by)
        except BaseException as error:
            if decision is not previous:
                _stop(decision)
            if not old or self._closed.is_set() or not isinstance(error, Exception):
                _stop(previous)
                raise
            try:
                self._active, _ = self._start(old.plan, previous, deadline - 1)
            except Exception:
                _stop(previous)
                raise _Failure('切换失败，原版本未能恢复，请检查端口和安装后重新应用。') from None
            raise _Failure('切换失败，已恢复原运行版本。') from None
        if previous is not decision:
            _stop(previous)
        return summary

    def stop(self):
        """Release owned listeners without disarming a later console apply."""
        with self._lock:
            if self._active:
                old, self._active = self._active, None
                _stop(old.gateway, old.backend, old.decision)

    def close(self):
        self._closed.set()
        self.stop()

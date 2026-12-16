"""Local control-plane state. One atomic document owns saved, previous and live settings."""
from __future__ import annotations

import copy
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat

from . import catalog
from .config_transaction import atomic
from .core import strict_json

EMPTY_REVISION = '0' * 64


class Conflict(ValueError):
    pass


def private_dir(parent, name):
    path = parent / name
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or path.resolve() != path or info.st_mode & 0o022):
        raise OSError('unsafe_workspace_directory')
    if info.st_mode & 0o077:
        path.chmod(0o700)
    return path


def encode(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + '\n').encode()


def differences(before, after, path=''):
    if isinstance(before, dict) and isinstance(after, dict):
        return [change for key in sorted(before.keys() | after.keys())
                for change in differences(before.get(key), after.get(key), path + '/' + key)]
    if isinstance(before, list) and isinstance(after, list) and all(isinstance(x, dict) and 'id' in x for x in before + after):
        left, right = ({x['id']: x for x in items} for items in (before, after))
        changes = differences(left, right, path)
        if not changes and list(left) != list(right):
            return [{'path': path + '/order', 'before': list(left), 'after': list(right)}]
        return changes
    return [] if before == after else [{'path': path, 'before': before, 'after': after}]


class Workspace:
    """Same-owner 0600 storage, never exposed wholesale to the web client."""
    def __init__(self, root, blocked_ports):
        self.root = Path(root).resolve()
        self.runtime = private_dir(self.root, '.runtime')
        self.directory = private_dir(self.runtime, 'console')
        self.path = self.directory / 'workspace.json'
        self.blocked = set(blocked_ports)

    def acquire(self):
        # A second console on a different port must not control this project.
        fd = os.open(self.directory / 'instance.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise OSError('unsafe_instance_lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
        return os.fdopen(fd, 'rb')

    def read(self, expected=None):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            state = {'version': 2, 'saved': {'revision': EMPTY_REVISION, 'doc': catalog.empty()},
                     'previous': None, 'active': None}
        else:
            with os.fdopen(fd, 'rb') as f:
                info = os.fstat(f.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077
                        or info.st_uid != os.getuid() or info.st_size > 4 * 1024 * 1024):
                    raise OSError('unsafe_workspace')
                state = strict_json(f.read())
            if (not isinstance(state, dict) or state.get('version') != 2 or not state.get('saved')
                    or set(state) != {'version', 'saved', 'previous', 'active'}):
                raise OSError('invalid_workspace')
            for label in ('saved', 'previous', 'active'):
                snapshot = state[label]
                if snapshot is None:
                    continue
                if (not isinstance(snapshot, dict) or not isinstance(snapshot.get('revision'), str)
                        or not re.fullmatch('[a-f0-9]{64}', snapshot['revision'])):
                    raise OSError('invalid_revision')
                snapshot['doc'] = catalog.validate(snapshot['doc'], catalog.empty(), set())
        if expected is not None and expected != state['saved']['revision']:
            raise Conflict('配置已更新，请刷新后重试。')
        return state

    def checked(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get('revision'), str):
            raise catalog.Invalid('请求缺少配置版本。')
        return self.read(payload['revision'])

    def preview(self, payload):
        state = self.checked(payload)
        before = state['saved']['doc']
        doc = catalog.validate({k: v for k, v in payload.items() if k != 'revision'}, before, self.blocked)
        changes = differences(catalog.public(before), catalog.public(doc))
        known = {p['id']: p['api_key'] for p in before['providers']}
        for p in doc['providers']:
            if p['api_key'] and known.get(p['id']) and p['api_key'] != known[p['id']]:
                changes.append({'path': '/providers/' + p['id'] + '/has_key', 'before': '已设置', 'after': '已替换'})
        warnings = []
        active = [c for c in doc['config']['candidates'] if c['enabled']]
        if not active:
            warnings.append('可先保存连接。应用前请启用至少一个模型。')
        else:
            for tier, name in [('efficient', '低成本组'), ('capable', '高级组')]:
                if not any(c['tier'] == tier for c in active):
                    warnings.append(name + '暂无启用模型，依赖该组的请求可能失败。')
            if not any(c['tool_calls'] for c in active):
                warnings.append('尚未启用工具调用。若要接入代码助手，请为支持工具的模型勾选此能力。')
        if doc['config']['policy'].get('auto_cross_tier_fallback'):
            warnings.append('自动跨组回退可能将完整请求交给另一组服务商。')
        rt = doc['runtime']
        if doc['deployment']['edition'] == 'full':
            if rt['advisor_enabled']:
                warnings.append('顾问会收到本地脱敏后的摘录，可能仍含业务信息。')
            if rt['synergy_cross_tier_fallback']:
                warnings.append('协同回退可将完整请求交给高级组执行。')
            if rt['advisor_transcript_enabled']:
                warnings.append('已选择在本机保存顾问摘录及回复。')
        if active:
            try:
                catalog.check_ready(doc)
            except catalog.Invalid as e:
                warnings.append(str(e))
        if len(active) > doc['config']['policy']['max_total_attempts']:
            warnings.append('候选数超过尝试次数上限，排在末尾的模型可能不会被尝试。')
        return {'valid': True, 'changes': changes, 'warnings': warnings}, doc, state

    def save(self, payload):
        preview, doc, state = self.preview(payload)
        if preview['changes']:
            state['previous'] = state['saved'] if state['saved']['revision'] != EMPTY_REVISION else None
            state['saved'] = {'revision': secrets.token_hex(32), 'doc': doc}
            atomic(self.path, encode(state))
        return {'revision': state['saved']['revision'], 'message': '配置已保存。'}

    def rollback(self, payload):
        state = self.checked(payload)
        if not state['previous']:
            raise catalog.Invalid('暂无上一份配置。')
        previous = state['previous']
        state['previous'] = state['saved']
        state['saved'] = {'revision': secrets.token_hex(32), 'doc': previous['doc']}
        atomic(self.path, encode(state))
        return {'revision': state['saved']['revision'], 'message': '已恢复上一份保存的配置，应用后生效。'}

    def prepare(self, snapshot):
        revision = snapshot['revision']
        if not re.fullmatch('[a-f0-9]{64}', revision):
            raise catalog.Invalid('版本无效。')
        doc = catalog.validate(snapshot['doc'], catalog.empty(), self.blocked)
        routes, pool, env = catalog.compile_routes(doc)
        directory = private_dir(private_dir(self.runtime, 'deployments'), revision)
        files = {'routes': directory / 'routes.toml', 'pools': directory / 'candidate-pools.toml',
                 'runtime': directory / 'runtime.json'}
        for name, data in (('routes', routes), ('pools', pool), ('runtime', encode(doc['runtime']))):
            atomic(files[name], data)
        return {**files, **doc['deployment'], 'env': env, 'revision': revision}

    def deploy(self, supervisor, payload=None):
        state = self.checked(payload) if payload is not None else self.read()
        snapshot = state['saved'] if payload is not None else state['active']
        if snapshot is None:
            return None
        spec = self.prepare(snapshot)
        health = supervisor.apply(spec)
        if not health or not health.get('ready') or health.get('config_revision') != snapshot['revision']:
            raise RuntimeError('未能核对运行版本，请检查端口和组件状态。')
        if payload is not None and state['active'] != snapshot:
            previous = state['active']
            state['active'] = copy.deepcopy(snapshot)
            try:
                atomic(self.path, encode(state))
            except OSError:
                if previous:
                    supervisor.apply(self.prepare(previous))
                else:
                    supervisor.stop()
                raise
        return {'applied': True, 'revision': snapshot['revision'], 'health': health, 'message': '运行版本已核对。'}

    def stop(self, supervisor, payload):
        state = self.checked(payload)
        state['active'] = None
        atomic(self.path, encode(state))
        supervisor.stop()
        return {'message': '网关已停止，控制台与保存的配置仍可使用。'}

"""Validate Web-managed upstreams, discover models, and compile a concrete routing table."""
from __future__ import annotations

import copy
import http.client
import ipaddress
import json
import re
import socket
import threading
import tomllib
from urllib.parse import urlsplit

from . import pools, runtime_config

PROTOCOLS = ('openai_chat', 'openai_responses', 'anthropic_messages')
PRESETS = ('opencode_go', 'codex', 'openai', 'responses', 'anthropic', 'custom')
ID = re.compile(r'[a-z][a-z0-9_-]{0,39}')
MODEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_./:@+ -]{0,127}')
RESERVED = {*runtime_config.ROUTES, runtime_config.DEFAULT_ALIAS}
FIELDS = ('id', 'name', 'format', 'base_url', 'preset')
POLICY = {'default_tier': 'efficient', 'max_total_attempts': 4, 'total_deadline_seconds': 120,
          'allow_cross_tier_downgrade': False, 'retry_after_output_started': False,
          'auto_cross_tier_fallback': False}
DEFAULT_DEPLOYMENT = {'edition': 'lite', 'decision_endpoint': 'http://127.0.0.1:8321',
                      'managed_decision': False}
GO_HEADERS = {'user-agent': 'switchyard-local/2.0', 'x-opencode-session': 'switchyard-local'}


class Invalid(ValueError):
    """An actionable public error. Only constant messages belong here."""


def empty():
    return {'providers': [], 'config': {'schema_version': 1, 'policy': dict(POLICY), 'candidates': []},
            'runtime': runtime_config.validate({}), 'deployment': dict(DEFAULT_DEPLOYMENT)}


def public(document, *, export=False):
    result = {name: copy.deepcopy(document[name]) for name in ('config', 'runtime', 'deployment')}
    result['providers'] = []
    for p in document['providers']:
        row = {k: p[k] for k in FIELDS}
        if not export:
            row['has_key'] = bool(p.get('api_key'))
        result['providers'].append(row)
    if export:
        result['schema_version'] = 2
    return result


def _slug(value):
    if not isinstance(value, str) or not ID.fullmatch(value) or value in ('prototype', 'constructor'):
        raise Invalid('标识须以小写字母开头，最多 40 位，支持小写字母、数字、下划线和短横线。')
    return value


def endpoint(value, blocked, *, decision=False):
    if not isinstance(value, str) or len(value) > 512 or not re.fullmatch(r'https?://[A-Za-z0-9._:/~-]+', value):
        raise Invalid('请填写 API 根地址，地址中不能带账号、密钥、参数或片段。')
    try:
        url = urlsplit(value.rstrip('/'))
        host, port = url.hostname, url.port
    except ValueError:
        raise Invalid('服务地址或端口格式有误。') from None
    if not host or url.netloc.endswith(':') or '..' in url.path or '//' in url.path or '/./' in url.path:
        raise Invalid('请检查服务地址的主机名和路径。')
    if re.search(r'(?i)(?:/|^)(?:sk-|gh[pousr]_|hf_|eyJ)[A-Za-z0-9_.-]{12,}', url.path):
        raise Invalid('请把密钥移到 API Key 字段，地址中只填写公开的服务路径。')
    if host in ('127.0.0.1', 'localhost'):
        if url.scheme != 'http' or not port or port < 1024 or port in blocked:
            raise Invalid('本机服务请使用 HTTP 和独立的 1024–65535 端口，避开网关、后端和控制台。')
        host = '127.0.0.1'
    else:
        if decision or url.scheme != 'https' or port == 0:
            raise Invalid('外部服务必须使用 HTTPS，决策服务仅支持本机 HTTP。')
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            if (not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part) for part in host.split('.'))
                    or '.' not in host or host.endswith(('.local', '.internal', '.localhost'))
                    or not host.rsplit('.', 1)[-1].isalpha()):
                raise Invalid('请输入有效的公网域名或本机回环地址。') from None
        else:
            if not addr.is_global or addr.is_multicast:
                raise Invalid('服务地址需为公网 HTTPS 或本机回环地址。')
    if decision and url.path:
        raise Invalid('决策服务地址只填写协议、主机和端口。')
    if url.path.endswith(('/chat/completions', '/responses', '/messages', '/models')):
        raise Invalid('请输入 API 根地址（通常以 /v1 结尾），不含具体接口名。')
    return f'{url.scheme}://{host}' + (f':{port}' if port else '') + url.path


def provider(row, old, blocked, *, importing=False):
    allowed = set(FIELDS) if importing else {*FIELDS, 'api_key', 'has_key', 'clear_key'}
    if not isinstance(row, dict) or set(row) - allowed:
        raise Invalid('服务商字段无效。导入时仅接受无密钥的配置。')
    ident = _slug(row.get('id'))
    name = row.get('name')
    if not isinstance(name, str) or not name.strip() or len(name) > 80 or not name.isprintable():
        raise Invalid('服务商名称须为 1–80 字的单行文本。')
    fmt, preset = row.get('format'), row.get('preset', 'custom')
    if fmt not in PROTOCOLS or preset not in PRESETS:
        raise Invalid('请选择支持的服务商类型和接口协议。')
    base = endpoint(row.get('base_url'), blocked)
    key = row.get('api_key', '')
    clear = row.get('clear_key', False)
    if type(clear) is not bool or not isinstance(key, str) or not re.fullmatch(r'[!-~]{0,4096}', key) or (clear and key):
        raise Invalid('密钥格式无效：只填写单行原始密钥，清除与替换只能选择一项。')
    saved = old.get(ident)
    if not key and not clear and saved and saved.get('api_key'):
        if (base, fmt) == (saved['base_url'], saved['format']):
            key = saved['api_key']
        elif not importing:
            raise Invalid('地址或协议已改变。请重新填写密钥，或明确清除旧密钥。')
    return {'id': ident, 'name': name.strip(), 'base_url': base, 'format': fmt, 'preset': preset, 'api_key': key}


def validate(payload, previous, blocked, *, importing=False):
    if not isinstance(payload, dict) or set(payload) != {'config', 'runtime', 'providers', 'deployment'}:
        raise Invalid('配置必须包含服务商、候选池、运行参数和部署方式。')
    deployment = payload['deployment']
    if (not isinstance(deployment, dict) or set(deployment) != set(DEFAULT_DEPLOYMENT)
            or deployment.get('edition') not in ('lite', 'full') or type(deployment.get('managed_decision')) is not bool):
        raise Invalid('请检查 Lite / Full 和决策服务设置。')
    address = endpoint(deployment.get('decision_endpoint'), blocked, decision=True)
    deployment = {**deployment, 'decision_endpoint': address}
    old = {p['id']: p for p in previous['providers']}
    if not isinstance(payload['providers'], list) or len(payload['providers']) > 32:
        raise Invalid('最多配置 32 个服务商。')
    providers = [provider(p, old, blocked, importing=importing) for p in payload['providers']]
    ids = {p['id'] for p in providers}
    if len(ids) != len(providers):
        raise Invalid('服务商标识重复。')
    if deployment['edition'] == 'full' and any(urlsplit(p['base_url']).netloc == urlsplit(address).netloc for p in providers):
        raise Invalid('决策服务和模型提供方必须使用不同端口。')
    runtime = runtime_config.validate(payload['runtime'])
    if deployment['edition'] == 'lite' and runtime['default_route'] not in runtime_config.LITE_ROUTES:
        raise Invalid('Lite 请选策略路由、低成本组或高级组作为默认模式。')
    if runtime['advisor_privacy']['enabled'] is not True:
        raise Invalid('顾问摘录必须启用本地脱敏。')
    config = copy.deepcopy(payload['config'])
    # An empty saved workspace is useful during onboarding; never deploy it.
    pools.validate(config, allow_empty=True)
    if config['policy']['total_deadline_seconds'] > 285:
        raise Invalid('首输出前的总预算不能超过 285 秒。')
    names, pairs, capable = set(RESERVED), set(), set()
    for c in config['candidates']:
        cid = _slug(c['id'])
        if cid in names or c['route'] != 'direct-' + cid or c['route'] in names:
            raise Invalid('模型标识重复、占用模式名，或与直通入口不匹配。')
        names.update((cid, c['route']))
        if c['channel'] not in ids:
            raise Invalid('有模型引用了未知服务商。请先移除对应模型或重新绑定。')
        if not all(MODEL.fullmatch(c[k]) and c[k] == c[k].strip() for k in ('model','reference_price_model')):
            raise Invalid('请检查模型 ID 和参考计价 ID。')
        pair = (c['channel'], c['model'])
        if pair in pairs:
            raise Invalid('同一服务商的模型只能添加一次。')
        pairs.add(pair)
        if c['enabled'] and c['tier'] == 'capable':
            capable.add(cid)
    if set(runtime['advisor_prefer'] or ()) - capable:
        raise Invalid('顾问优先顺序只能包含已启用的高级组模型。')
    doc = {'providers': providers, 'deployment': deployment, 'config': config, 'runtime': runtime}
    # Catch accidental paste into a public name, path or model ID before preview or export.
    exposed = json.dumps(public(doc, export=True), ensure_ascii=False, allow_nan=False)
    if any(len(p['api_key']) >= 12 and p['api_key'] in exposed for p in providers):
        raise Invalid('在可导出字段中检测到密钥。请只在 API Key 一栏填写。')
    return doc


def check_ready(doc):
    tiers = {c['tier'] for c in doc['config']['candidates'] if c['enabled']}
    if not tiers:
        raise Invalid('请先添加并启用至少一个模型。')
    default = doc['runtime']['default_route']
    policy = doc['config']['policy']
    if default in ('switchyard-efficient', 'switchyard-capable') and default.removeprefix('switchyard-') not in tiers:
        raise Invalid('选中的默认组没有启用的模型。')
    if default == 'switchyard-synergy' and 'efficient' not in tiers:
        raise Invalid('协同模式需要启用低成本组执行模型。')
    if default == 'switchyard-policy' and policy['default_tier'] not in tiers and not policy.get('auto_cross_tier_fallback'):
        raise Invalid('策略路由默认组没有启用的模型。请调整默认分层或增加模型。')


def _literal(v):
    return json.dumps(v, ensure_ascii=False, allow_nan=False)


def _fields(values):
    return [f'{k} = {_literal(v)}' for k, v in sorted(values.items())]


def compile_routes(doc):
    """Create only active passthrough routes; no endpoint can pick a second tier."""
    check_ready(doc)
    config = doc['config']
    candidates = [c for c in config['candidates'] if c['enabled']]
    lines, env = ['schema_version = 1'], {}
    for idx, p in enumerate(doc['providers']):
        if not any(c['channel'] == p['id'] for c in candidates):
            continue
        client = {'base_url': p['base_url'], 'format': p['format'], 'max_retries': 0}
        if p['api_key']:
            ref = f'SY_PROVIDER_{idx:03d}'
            env[ref] = p['api_key']
            client['api_key_env'] = ref
        lines += ['', f"[llm_clients.{p['id']}]", *_fields(client)]
        if p['preset'] == 'opencode_go':
            lines.append('extra_headers = { ' + ', '.join(_fields(GO_HEADERS)) + ' }')
    for c in candidates:
        lines += ['', f"[targets.{c['id']}]", *_fields({'id': c['model'], 'llm_client': c['channel']}),
                  '', f"[routes.{c['id']}]", *_fields({'id': c['route'], 'type': 'passthrough', 'target': c['id']})]
    routes = '\n'.join(lines) + '\n'
    pool = ['schema_version = 1', '', '[policy]', *_fields(config['policy'])]
    for c in config['candidates']:
        pool += ['', '[[candidates]]', *_fields(c)]
    pool = '\n'.join(pool) + '\n'
    if tomllib.loads(pool) != config or len(tomllib.loads(routes)['routes']) != len(candidates):
        raise Invalid('生成的模型配置未通过一致性检查。')
    return routes.encode(), pool.encode(), env


def discover(p):
    """One explicit metadata GET, with no ambient cookies, proxies, or redirects."""
    url = urlsplit(p['base_url'])
    headers = {'Accept': 'application/json', 'Connection': 'close'}
    if p['preset'] == 'opencode_go':
        headers.update(GO_HEADERS)
    if p['format'] == 'anthropic_messages':
        headers['anthropic-version'] = '2023-06-01'
        if p['api_key']:
            headers['x-api-key'] = p['api_key']
    elif p['api_key']:
        headers['Authorization'] = 'Bearer ' + p['api_key']
    path = url.path or ('/v1' if p['format'] == 'anthropic_messages' else '')
    connection = (http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection)(
        url.hostname, url.port, timeout=8)
    timer = None
    try:
        if url.scheme == 'https':
            infos = socket.getaddrinfo(url.hostname, url.port or 443, type=socket.SOCK_STREAM)
            if not infos or any(not ipaddress.ip_address(row[4][0]).is_global or
                                ipaddress.ip_address(row[4][0]).is_multicast for row in infos):
                raise Invalid('该地址未解析为公网服务。')
            # Connect to the validated address and verify TLS against the original hostname.
            ip = infos[0][4][0]
            connection._create_connection = lambda addr, *args, **kw: socket.create_connection((ip, addr[1]), *args, **kw)
        connection.connect()
        sock = connection.sock
        def expire():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        timer = threading.Timer(8, expire)
        timer.daemon = True
        timer.start()
        connection.request('GET', path + '/models', headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            reason = {401: '请检查密钥', 403: '请检查权限', 404: '可手动输入模型 ID', 429: '请稍后重试'}.get(response.status, '请检查接口地址')
            raise Invalid(f'获取目录失败（HTTP {response.status}），{reason}。')
        data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise Invalid('模型目录过大，请手动输入模型 ID。')
        document = json.loads(data)
    except Invalid:
        raise
    except (ValueError, OSError, http.client.HTTPException, RecursionError):
        raise Invalid('无法读取服务商模型目录，请核对地址或手动输入模型 ID。') from None
    finally:
        if timer is not None:
            timer.cancel()
        connection.close()
    rows = document.get('data') if isinstance(document, dict) else None
    if not isinstance(rows, list):
        raise Invalid('接口没有返回兼容的模型目录，请手动输入模型 ID。')
    names = [row.get('id') for row in rows if isinstance(row, dict)]
    ids = sorted({s for s in names if isinstance(s, str) and MODEL.fullmatch(s)
                  and not (p['api_key'] and p['api_key'] in s)})[:1000]
    return {'models': ids, 'message': f'已获取 {len(ids)} 个模型。' if ids else '目录为空，可手动输入模型 ID。'}

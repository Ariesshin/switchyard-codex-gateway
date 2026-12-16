"""Standard-library checks shared by setup, the supervisor's probe and launch."""
from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import platform
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / '.runtime'
VENV = RUNTIME / 'startlux-venv'
RECEIPT = RUNTIME / 'startlux-personal-evaluation.json'
HUB = 'https://huggingface.co'

# SHA-256 of json.dumps(settings['model'], sort_keys=True). A release update
# must review the public origins, commits, file hashes and licenses together.
MODEL_LOCK = 'f82c37711d8898e5d3b16e0f192767ff9d95885e572d4db116887352b235d34c'


def load_settings(path: Path = ROOT / 'decision-model.toml', port: int | None = None) -> dict:
    with path.open('rb') as source:
        settings = tomllib.load(source)
    if set(settings) != {'model', 'server', 'memory'}:
        raise ValueError('Expected only [model], [server] and [memory] in decision-model.toml')
    if hashlib.sha256(json.dumps(settings['model'], sort_keys=True).encode()).hexdigest() != MODEL_LOCK:
        raise ValueError('StartLux model lock changed; restore the published decision-model.toml')
    server, memory = settings['server'], settings['memory']
    if port is not None:
        server['port'] = port
    if server['host'] != '127.0.0.1':
        raise ValueError('Decision model must bind to 127.0.0.1')
    for section, limits in (
        (server, {'port': (1024, 65535), 'max_context_tokens': (256, 4096), 'max_inflight': (1, 1),
                  'max_images': (1, 2), 'max_image_pixels': (65536, 262144)}),
        (memory, {'cache_mib': (0, 256), 'metal_limit_mib': (1024, 4096)}),
    ):
        for key, (lower, upper) in limits.items():
            value = section[key]
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(f'Invalid {key}: expected an integer in {lower}..{upper}')
    if type(memory['text_only']) is not bool:
        raise ValueError('text_only must be true or false')
    return settings


def require_host() -> None:
    if (sys.platform != 'darwin' or platform.machine() != 'arm64'
            or int(platform.mac_ver()[0].split('.')[0] or '0') < 14):
        raise SystemExit('Managed StartLux requires macOS 14+ on Apple Silicon (native arm64 Python). '
                         'Use Lite or Full with an external loopback System One service; see docs/decision.md.')
    if RUNTIME.is_symlink() or VENV.is_symlink():
        raise SystemExit('Expected project-local .runtime and startlux-venv directories')


def require_venv() -> None:
    if Path(sys.prefix).resolve() != VENV or sys.prefix == sys.base_prefix:
        raise SystemExit('Use the project .runtime/startlux-venv via bin/setup-decision-model.sh')


def configure_hub(*, offline: bool) -> None:
    # Set before importing the Hub client, MLX or transformers. The public
    # download never requires a user token. Serving does not use the network.
    for key in ('HF_TOKEN', 'HUGGING_FACE_HUB_TOKEN', 'HF_TOKEN_PATH', 'HF_HUB_CACHE',
                'HUGGINGFACE_HUB_CACHE', 'HF_XET_CACHE'):
        os.environ.pop(key, None)
    os.environ.update(HF_ENDPOINT=HUB, HF_HOME=str(RUNTIME / 'huggingface'),
                      HF_HUB_DISABLE_IMPLICIT_TOKEN='1', HF_HUB_DISABLE_TELEMETRY='1', DO_NOT_TRACK='1')
    if offline:
        os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')


def verify_engine(model: dict) -> None:
    require_venv()
    try:
        engine = metadata.distribution('startlux-decide')
        origin = json.loads(engine.read_text('direct_url.json') or '{}')
        vcs = origin.get('vcs_info', {})
        if (engine.version != model['engine_version'] or origin.get('url') != model['engine_repository']
                or vcs.get('vcs') != 'git' or vcs.get('commit_id') != model['engine_revision']
                or not os.access(VENV / 'bin/startlux-decide', os.X_OK)):
            raise ValueError('StartLux engine does not match the pinned public Git install')
        for line in (ROOT / 'requirements-decision.txt').read_text(encoding='utf-8').splitlines():
            if line and not line.startswith('#'):
                name, version = line.split('==')
                if metadata.version(name) != version:
                    raise ValueError(f'Expected {name}=={version} in startlux-venv')
    except metadata.PackageNotFoundError as exc:
        raise ValueError(f'Missing dependency in startlux-venv: {exc.name}') from None


def receipt(model: dict) -> str:
    return json.dumps({'accepted': '--personal-evaluation', 'use': 'personal-noncommercial',
                       'license': model['license'], 'model': model['repository'],
                       'revision': model['revision'], 'model_lock': MODEL_LOCK}, sort_keys=True) + '\n'


def require_consent(model: dict) -> None:
    if (RECEIPT.is_symlink() or not RECEIPT.is_file()
            or RECEIPT.read_text(encoding='utf-8') != receipt(model)):
        raise ValueError('Missing or stale personal non-commercial evaluation receipt (CC BY-NC 4.0)')


def model_directory(model: dict) -> Path:
    folder = ROOT / model['folder']
    if folder.resolve() != folder or (folder / '.cache').is_symlink():
        raise ValueError('Expected a project-local model directory, not a symlink')
    if folder.exists():
        allowed = {model['weight_file'], *model['metadata_sha256'], '.cache', '.DS_Store'}
        # MLX can pick up additional weight shards from the same directory.
        for item in folder.iterdir():
            if item.name not in allowed or item.is_symlink():
                raise ValueError('Unexpected file or symlink in the pinned model directory')
    return folder


def verify_model(model: dict, *, full: bool) -> Path:
    folder = model_directory(model)
    weight = folder / model['weight_file']
    if not weight.is_file() or weight.stat().st_size != model['weight_bytes']:
        raise ValueError('Pinned weight file missing or incomplete')
    hashes = dict(model['metadata_sha256'])
    if full:
        hashes[model['weight_file']] = model['weight_sha256']
    for name, digest in hashes.items():
        with (folder / name).open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                raise ValueError(f'Pinned SHA-256 mismatch for {name}')
    return folder

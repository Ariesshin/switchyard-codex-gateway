"""Bounded project-local StartLux launcher retaining text and image decisions.

The upstream MLX backend implements bidirectional attention and checks it on
load. Keep its weights, tokenizer, quantization and probability readout unchanged.
This adapter caps cache, prompt size and visual work. Full image support is the
default; dropping the vision tower requires explicit text_only configuration.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .settings import (ROOT, configure_hub, load_settings, require_consent,
                       require_host, verify_engine, verify_model)


def install_bounded_backend(memory: dict, max_context_tokens: int = 2048) -> None:
    import mlx.core as mx
    import mlx_vlm.utils as utils
    import startlux_decide.backends.mlx as backend_module

    backend_module.CACHE_LIMIT_BYTES = memory['cache_mib'] * 1024 * 1024
    base = backend_module.MLXBackend
    original_loader = utils.load_model

    class BoundedMLXBackend(base):
        def _load(self):
            mx.set_memory_limit(memory['metal_limit_mib'] * 1024 * 1024)

            def text_loader(folder, **kwargs):
                model = original_loader(folder, **{**kwargs, 'lazy': True})
                if not hasattr(model, 'language_model'):
                    raise RuntimeError('Unsupported model layout; refusing to silently change backend')
                # Text-only is opt-in. Default retains original image weights and
                # processor; it must not silently classify image tasks without seeing them.
                if memory.get('text_only', False):
                    if hasattr(model, 'vision_tower'):
                        model.vision_tower = None
                    mx.eval(model.language_model.parameters())
                else:
                    mx.eval(model.parameters())
                return model

            # Startup occurs on upstream's single MLX thread in this isolated
            # process. Restore the loader before accepting any HTTP requests.
            utils.load_model = text_loader
            try:
                super()._load()
            finally:
                utils.load_model = original_loader
            if memory.get('text_only', False) and (self.vision is not None or self.reads_images):
                raise RuntimeError('Text-only backend unexpectedly retained image support')
            if not memory.get('text_only', False) and (self.vision is None or not self.reads_images):
                raise RuntimeError('Image support was requested but could not be loaded')
            mx.clear_cache()

        def _inputs(self, prompt, media):
            from startlux_decide.backends.base import BackendRequestError
            if media is not None and memory.get('text_only', False):
                raise BackendRequestError('Project runtime is explicitly configured as text-only')
            image_tokens = sum(media.tokens) if media is not None else 0
            if len(self.tokenizer.encode(prompt, add_special_tokens=False)) + image_tokens > max_context_tokens:
                raise BackendRequestError('Decision prompt exceeds bounded context; no silent truncation')
            return super()._inputs(prompt, media)

        def describe(self):
            info = super().describe()
            info['project_text_only'] = memory.get('text_only', False)
            info['cache_limit_mib'] = memory['cache_mib']
            info['metal_limit_mib'] = memory['metal_limit_mib']
            info['metal_active_mib'] = round(mx.get_active_memory() / 1024**2, 2)
            info['metal_peak_mib'] = round(mx.get_peak_memory() / 1024**2, 2)
            return info

    backend_module.MLXBackend = BoundedMLXBackend


def validate_request(body, max_images: int) -> None:
    questions = body.get('questions') if isinstance(body, dict) else None
    if not isinstance(questions, dict) or not 1 <= len(questions) <= 3:
        raise ValueError('Decision runtime accepts 1 to 3 questions')
    if len(json.dumps(body.get('state'), ensure_ascii=False).encode()) > 65536:
        raise ValueError('Decision state exceeds bounded size')
    images = body.get('images', [])
    if not isinstance(images, list) or len(images) > max_images:
        raise ValueError(f'Decision runtime accepts at most {max_images} images')


def install_request_bounds(port: int, max_images: int) -> None:
    from aiohttp import web
    import startlux_decide.server as server
    server.MAX_BODY = 16 * 1024 * 1024
    from PIL import Image
    import warnings
    Image.MAX_IMAGE_PIXELS = 4_194_304
    warnings.filterwarnings('error', category=Image.DecompressionBombWarning)
    original_create = server.create_app

    @web.middleware
    async def bound_questions(request, handler):
        if 'Origin' in request.headers or request.host not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            return web.json_response({'error': 'Local service requests only'}, status=403)
        if request.method == 'POST' and request.path in ('/v1/systemone', '/v1/decisions'):
            try:
                body = await request.json()
            except (ValueError, RecursionError):
                return web.json_response({'error': 'Invalid decision JSON'}, status=422)
            try:
                validate_request(body, max_images)
            except (UnicodeError, RecursionError):
                return web.json_response({'error': 'Invalid decision state'}, status=422)
            except ValueError as exc:
                return web.json_response({'error': str(exc)}, status=422)
        return await handler(request)

    def create_bounded(*args, **kwargs):
        app = original_create(*args, **kwargs)
        # Preserve upstream envelope and early in-flight limit, then bound work.
        app.middlewares.append(bound_questions)
        return app
    server.create_app = create_bounded


def serve_args(settings: dict, folder: Path) -> list[str]:
    server = settings['server']
    args = ['serve', '--model', str(folder), '--backend', 'mlx',
            '--host', server['host'], '--port', str(server['port']),
            '--name', 'startlux-2b-instant-local', '--think-mode', 'never',
            '--max-inflight', str(server['max_inflight']),
            '--max-images', str(server['max_images']), '--max-pixels', str(server['max_image_pixels']),
            '--max-model-len', str(server['max_context_tokens'])]
    if settings['memory']['text_only']:
        args.append('--no-images')
    return args


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', type=Path, default=ROOT / 'decision-model.toml')
    parser.add_argument('--port', type=int, help='Override the loopback port')
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument('--check', action='store_true', help='Validate configuration only')
    checks.add_argument('--check-installed', action='store_true', help='Probe installation without loading MLX')
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config, args.port)
        model, server, memory = settings['model'], settings['server'], settings['memory']
        if args.check:
            print(json.dumps({'config_valid': True, 'model': model['repository'], 'license': model['license'],
                              'server': server, 'memory': memory}))
            return 0
        require_host()
        require_consent(model)
        verify_engine(model)
        folder = verify_model(model, full=not args.check_installed)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit(f'StartLux preflight failed: {exc}. See docs/decision.md.') from None
    if args.check_installed:
        print(json.dumps({'installed': True, 'model': model['repository'], 'revision': model['revision'],
                          'license': model['license'], 'personal_evaluation': True}))
        return 0
    configure_hub(offline=True)
    install_bounded_backend(memory, server['max_context_tokens'])
    install_request_bounds(server['port'], 0 if memory['text_only'] else server['max_images'])
    from startlux_decide.cli import main as upstream_main
    return upstream_main(serve_args(settings, folder))


if __name__ == '__main__':
    raise SystemExit(main())

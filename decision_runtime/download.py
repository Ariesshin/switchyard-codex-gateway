"""Install one public StartLux snapshot after explicit personal-use consent."""
import shutil
import sys
import tempfile
from pathlib import Path

from .settings import (HUB, RECEIPT, configure_hub, load_settings, model_directory,
                       receipt, require_host, verify_engine, verify_model)


def main(argv=None):
    if (sys.argv[1:] if argv is None else argv) != ['--personal-evaluation']:
        raise SystemExit('Download requires explicit --personal-evaluation for personal non-commercial '
                         'use under CC BY-NC 4.0. See docs/decision.md.')
    require_host()
    model = load_settings()['model']
    verify_engine(model)
    destination = model_directory(model)
    destination.mkdir(parents=True, exist_ok=True)
    if not (destination / model['weight_file']).exists() and shutil.disk_usage(destination).free < 5 * 1024**3:
        raise SystemExit('Need at least 5 GiB free space for model download')
    configure_hub(offline=False)
    from huggingface_hub import snapshot_download
    snapshot_download(model['repository'], revision=model['revision'], endpoint=HUB,
                      local_dir=str(destination), token=False, max_workers=2,
                      allow_patterns=[model['weight_file'], *model['metadata_sha256']])
    verify_model(model, full=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=RECEIPT.parent, delete=False) as temp:
        temp.write(receipt(model))
    Path(temp.name).replace(RECEIPT)
    print('StartLux model verified (SHA-256); recorded personal non-commercial evaluation consent.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(f'StartLux setup failed: {exc}') from None

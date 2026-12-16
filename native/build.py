"""Build either native executable from the same locked crates.io workspace."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile


NATIVE = Path(__file__).resolve().parent
ROOT = NATIVE.parent
RUNTIME = ROOT / '.runtime'
TARGET = RUNTIME / 'target'
BIN = RUNTIME / 'bin'
CARGO_HOME = Path(os.environ.get('CARGO_HOME') or Path.home() / '.cargo').resolve()
VERSION = '0.2.0'
# Workspace members have no checksum entry in Cargo.lock. Pin their original
# crates.io archive checksums here; Cargo checks the rest with --locked.
ARCHIVES = {
    'switchyard-server': '95946e3df637143dcdd2a34c153bcaa57b7d4bc3dee53ed6c5497ddd996e16bc',
    'switchyard-llm-client': 'a7cebbe6f1d8e77feabf7c78cdf07598e737c17d95cde9597b1fcc44d9eb4c7a',
    'switchyard-translation': 'e40cc4f9517e2fa6ecf11c5ffaace82d04689d088ed3095631609e46d2a3f940',
}


def configure():
    if sys.version_info < (3, 11):
        raise SystemExit('Python 3.11 or later is required.')
    rust_bin = os.environ.get('SWITCHYARD_RUST_BIN')
    if not rust_bin and not shutil.which('cargo'):
        if (CARGO_HOME / 'bin/cargo').is_file():
            rust_bin = CARGO_HOME / 'bin'
        else:
            rustup = Path(os.environ.get('RUSTUP_HOME') or Path.home() / '.rustup')
            candidates = list(rustup.glob('toolchains/1.96.1-*/bin/cargo'))
            if len(candidates) == 1:
                rust_bin = candidates[0].parent
    if rust_bin:
        os.environ['PATH'] = str(Path(rust_bin).resolve()) + os.pathsep + os.environ['PATH']
    if not all(shutil.which(cmd) for cmd in ('cargo', 'rustc', 'patch')):
        raise SystemExit('Install Rust 1.96.1+ and patch, then retry (see docs/native.md).')

    for directory in (RUNTIME, TARGET, BIN, RUNTIME / 'native-tmp'):
        if directory.is_symlink():
            raise SystemExit(f'Refusing symlink at {directory.relative_to(ROOT)}')
        directory.mkdir(mode=0o700, exist_ok=True)
    os.environ['TMPDIR'] = str(RUNTIME / 'native-tmp')
    os.environ['CARGO_HOME'] = str(CARGO_HOME)
    os.environ['CARGO_TARGET_DIR'] = str(TARGET)
    if not os.environ.get('CARGO_ENCODED_RUSTFLAGS') and not os.environ.get('RUSTFLAGS'):
        # Do not embed absolute checkout and registry paths in release panic strings.
        os.environ['CARGO_ENCODED_RUSTFLAGS'] = '\x1f'.join([
            f'--remap-path-prefix={ROOT}=.',
            f'--remap-path-prefix={CARGO_HOME}=cargo',
        ])


def archive(name, checksum):
    cache = CARGO_HOME / 'registry/cache'
    pattern = f'*/{name}-{VERSION}.crate'
    if not any(cache.glob(pattern)):
        # Let Cargo use its configured registry, proxy, CA and offline policy.
        subprocess.run(['cargo', 'info', '--quiet', '--registry', 'crates-io',
                        f'{name}@{VERSION}'], cwd=ROOT, stdout=subprocess.DEVNULL, check=True)
    for path in cache.glob(pattern):
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() == checksum:
            return data
    raise SystemExit(f'Missing archive or SHA-256 mismatch for {name} {VERSION} in CARGO_HOME.')


def prepare(work):
    for name, checksum in ARCHIVES.items():
        data = archive(name, checksum)
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as crate:
            for member in crate:
                path = Path(member.name)
                if not member.isfile() or path.parts[0] != f'{name}-{VERSION}' or '..' in path.parts:
                    raise SystemExit(f'Unexpected archive member in {name} {VERSION}')
                dest = work / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(crate.extractfile(member).read())
    translator = work / f'switchyard-translation-{VERSION}'
    for crate, suffix in [('switchyard-translation', 'fidelity'), ('switchyard-llm-client', 'no-redirects')]:
        patch = ROOT / 'patches' / f'{crate}-{VERSION}-{suffix}.patch'
        with patch.open('rb') as stream:
            subprocess.run(['patch', '-s', '-f', '-F', '0', '-p1'], cwd=work / f'{crate}-{VERSION}', stdin=stream, check=True)
    regression = (ROOT / 'scripts/fidelity-regression.rs').read_bytes()
    with (translator / 'tests/stream_translation.rs').open('ab') as tests:
        tests.write(b'\n' + regression)
    for name in ('Cargo.toml', 'Cargo.lock'):
        shutil.copyfile(NATIVE / name, work / name)
    shutil.copyfile(ROOT / 'scripts/stage-policy.rs', work / 'stage-policy.rs')


def fingerprint(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise SystemExit('Unexpected symlink in staged native sources.')
        if path.is_file():
            digest.update(bytes(path.relative_to(root)) + b'\0')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def workspace():
    # Always patch a fresh verified copy, never reapply to a modified tree.
    # Stable paths allow Cargo to reuse previously built workspace members.
    with tempfile.TemporaryDirectory(dir=RUNTIME, prefix='native-stage-') as tmp:
        staged = Path(tmp)
        prepare(staged)
        key = fingerprint(staged)
        work = RUNTIME / f'native-{key[:16]}'
        if not work.exists():
            try:
                staged.rename(work)
            except OSError:
                if not work.exists():
                    raise
        if work.is_symlink() or fingerprint(work) != key:
            raise SystemExit(f'Unexpected changes to .runtime/{work.name}; inspect before rebuilding.')
        return work


def build(kind):
    configure()
    work = workspace()
    cargo = ['--release', '--locked', '--quiet']
    if kind == 'fidelity':
        package = 'switchyard-server'
        output = BIN / 'switchyard-server-fidelity'
        subprocess.run(['cargo', 'test', *cargo, '-p', 'switchyard-translation'], cwd=work, check=True)
    else:
        package = 'switchyard-stage-policy'
        output = BIN / package
    subprocess.run(['cargo', 'build', *cargo, '-p', package, '--bin', package], cwd=work, check=True)
    binary = TARGET / 'release' / package
    if kind == 'fidelity':
        version = subprocess.check_output([binary, '--version'], env={}, text=True).strip()
        if version != f'switchyard-server {VERSION}':
            raise SystemExit('Unexpected native server version.')
    else:
        request = b'{"model":"switchyard-policy","messages":[{"role":"user","content":"hello"}]}'
        result = json.loads(subprocess.check_output(
            [binary, '/v1/chat/completions', 'efficient'], input=request, env={}))
        if (result['tier'], result['source']) != ('efficient', 'fall_open'):
            raise SystemExit('Native stage policy smoke test failed.')
    with tempfile.TemporaryDirectory(dir=BIN) as tmp:
        new = Path(tmp) / output.name
        shutil.copyfile(binary, new)
        new.chmod(0o700)
        new.replace(output)
    print(f'Built {output.relative_to(ROOT)}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind', choices=('fidelity', 'stage'))
    try:
        build(parser.parse_args().kind)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f'{Path(error.cmd[0]).name} failed (status {error.returncode}).') from None

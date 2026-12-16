#!/usr/bin/env python3
"""Run all public test suites in separate interpreters, with no model download."""
import os
from pathlib import Path
import re
import subprocess
import sys


def main():
    root = Path(__file__).resolve().parents[1]
    for name in ('switchyard-server-fidelity', 'switchyard-stage-policy'):
        if not os.access(root / '.runtime/bin' / name, os.X_OK):
            raise SystemExit('Run ./install.sh --lite before the full test suite.')
    tests = sorted((root / 'scripts').glob('test-*.py'))
    errors = total = 0
    for test in tests:
        if test.resolve() == Path(__file__).resolve():
            continue
        result = subprocess.run([sys.executable, '-B', test], cwd=root, timeout=240,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        count = re.search(r'^Ran (\d+) tests? in ', result.stdout, re.MULTILINE)
        if count:
            total += int(count[1])
        if result.returncode or not count:
            errors += 1
            print(f'{test.name}: failed or no test summary', result.stdout, sep='\n', flush=True)
        else:
            print(f'{test.name}: {count[1]} · {result.stdout.strip().splitlines()[-1]}', flush=True)
    print(f'{total} tests, {errors} failing suites')
    return int(errors > 0)


if __name__ == '__main__':
    sys.exit(main())

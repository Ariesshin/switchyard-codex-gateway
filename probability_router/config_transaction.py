"""Durable replacement of a single private file, in its own directory."""
import os
from pathlib import Path
import tempfile


def atomic(path, data):
    path = Path(path).absolute()
    parent = path.parent
    if parent.resolve() != parent or path.is_symlink():
        raise OSError('unsafe_destination')
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if tmp.resolve().parent != parent or tmp.is_symlink() or path.is_symlink():
            raise OSError('unsafe_replacement')
        os.replace(tmp, path)
        directory = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if tmp.is_file() and tmp.resolve().parent == parent and not tmp.is_symlink():
            tmp.unlink()

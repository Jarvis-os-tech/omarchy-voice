"""No-replace file operations and a private trash outside the build workspace."""
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import stat
import tempfile


def capabilities():
    from linux import Capability, FILE, text
    return {
        'file.copy': Capability('Copy without overwriting', 2, 'both paths and SHA-256', FILE, {'to': FILE}),
        'file.trash': Capability('Move a matching revision to private trash', 2, 'both paths and SHA-256', FILE,
                                 {'sha256': text('[a-f0-9]{64}')}),
        'file.restore': Capability('Restore a trashed file without overwriting', 2, 'both paths and SHA-256', FILE),
        'file.trash_list': Capability('List restorable workspace filenames', 0, 'private trash entries'),
    }


@contextmanager
def _directory(path, create=False):
    from linux import ActionError, require
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    except NotADirectoryError:
        raise ActionError('unsafe_directory') from None
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700, 'unsafe_directory')
        # Keep the checked directory pinned even if its name is replaced.
        yield Path('/proc/self/fd') / str(fd)
    finally:
        os.close(fd)


def _path(directory, name):
    from linux import FILE, require, valid
    # An absolute name would otherwise discard the pinned directory.
    require(valid(name, FILE), 'invalid_filename')
    return directory / name


def _restorable(platform, trash, workspace):
    from linux import ActionError, FILE, valid
    names = []
    with os.scandir(trash) as entries:
        for entry in entries:
            platform.check()
            if not valid(entry.name, FILE) or not entry.is_file(follow_symlinks=False):
                continue
            if workspace and os.path.lexists(workspace / entry.name):
                continue
            try:
                state = platform.file_state(Path(entry.path))
            except (ActionError, OSError, UnicodeError):
                continue  # Not a safe, readable workspace file.
            if state['exists']:
                names.append(entry.name)
    return sorted(names)


def observe(platform, cap, target, p):
    platform.check()
    trash = platform.workspace.parent / 'trash'
    if cap == 'file.trash_list':
        with _directory(trash) as source, _directory(platform.workspace) as workspace:
            return {'matches': _restorable(platform, source, workspace) if source else []}
    with _directory(trash if cap == 'file.restore' else platform.workspace) as source:
        return platform.file_state(_path(source, target)) if source else {'exists': False}


@contextmanager
def _stage(directory, text):
    with tempfile.NamedTemporaryFile(dir=directory, prefix='.stage-', delete=False) as tmp:
        try:
            tmp.write(text.encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            yield Path(tmp.name)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def apply(platform, cap, target, p, before):
    from linux import CONTENT, require, valid
    platform.check()
    require(cap in ('file.copy', 'file.trash', 'file.restore'), 'unsupported_capability')
    require(before['exists'], 'missing_file')
    if cap == 'file.trash':
        require(before['sha256'] == p['sha256'], 'stale_revision')
    copy = cap == 'file.copy'
    if copy:
        require(valid(before['text'], CONTENT), 'invalid_text')
    trash = platform.workspace.parent / 'trash'
    with _directory(platform.workspace, create=cap == 'file.restore') as workspace, \
            (nullcontext() if copy else _directory(trash, create=cap == 'file.trash')) as bin_dir:
        require(workspace and (copy or bin_dir), 'stale_revision')
        source = _path(bin_dir if cap == 'file.restore' else workspace, target)
        dest = _path(bin_dir if cap == 'file.trash' else workspace, p['to'] if copy else target)
        require(not os.path.lexists(dest), 'destination_exists')
        with (_stage(workspace, before['text']) if copy else nullcontext(source)) as staged:
            require(platform.file_state(source) == before, 'stale_revision')
            platform.begin()
            platform.publish(staged, dest)
        platform.check()
        if copy:
            require(platform.file_state(source) == before, 'stale_revision')
        else:
            require(not os.path.lexists(source), 'source_remains')
        require(platform.file_state(dest) == before, 'file_verification_failed')
        return {'name': dest.name, 'sha256': before['sha256'], 'exists': cap != 'file.trash'}

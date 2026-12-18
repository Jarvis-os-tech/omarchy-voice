"""Private Markdown vault. No mounted database or external writer."""
import fcntl
import hashlib
import json
import os
import shutil
import stat
import uuid
from pathlib import Path

CATEGORIES = ('episodic', 'semantic', 'procedural', 'personal', 'prospective', 'reflective')
FOLDERS = (*(c.title() for c in CATEGORIES), 'Daily', 'Entities', 'Relationships', 'Context',
           'Graph', 'Trash', 'System/Lifecycle', 'System/Transactions', 'System/Policies',
           'System/Schema', 'Templates')


class IntegrityError(Exception):
    pass


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise IntegrityError('expected a private owner-only directory')


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def note(metadata, body):
    # JSON flow values are a safe subset of YAML. Never execute YAML constructors.
    props = ''.join(f'{key}: {encode(value)}\n' for key, value in metadata.items())
    return f'---\nschema_version: 1\n{props}---\n{body}'.encode()


def parse(data):
    try:
        header, body = data.decode().split('\n---\n', 1)
        lines = header.split('\n')
        props = {k: json.loads(v) for k, v in (line.split(': ', 1) for line in lines[1:])}
        if lines[0] != '---' or len(props) != len(lines) - 1 or props.pop('schema_version') != 1:
            raise ValueError
        return props, body
    except (KeyError, ValueError, RecursionError) as exc:
        raise IntegrityError('invalid Markdown schema') from exc


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, data):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Vault:
    def __init__(self, root, *, recover=False):
        self.root = Path(root).expanduser().absolute()
        if self.root.resolve() != self.root:
            raise IntegrityError('vault path must not use symlinks')
        private_dir(self.root)
        self.lock = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        self.failed = False
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            marker = self.root / 'System/Schema/v1.md'
            if not marker.exists() and any(self.root.iterdir()):
                raise IntegrityError('refusing to claim a nonempty directory')
            for name in FOLDERS:
                self.folder(name)
            schema = note({'format': 'oma-memory'}, '# Managed by OMA Memory\n')
            if not marker.exists():
                save(marker, schema)
                sync_dir(marker.parent)
            current = self.read('System/Schema/v1.md')
            if current not in (schema, note({'format': 'jarvis-memory'}, '# Managed by JARVIS Memory\n')):
                raise IntegrityError('unknown vault format')
            self.transactions = self.root / 'System/Transactions'
            for tx in self.transactions.iterdir():
                if (len(tx.name) != 32 or any(c not in '0123456789abcdef' for c in tx.name)
                        or tx.is_symlink() or not tx.is_dir()
                        or any(p.is_symlink() or not p.is_file() or
                               (p.name not in ('prepared', 'commit') and not p.name.isdecimal())
                               for p in tx.iterdir())):
                    raise IntegrityError('unrecognized transaction; refusing automatic repair')
                if not recover:
                    raise IntegrityError('unfinished transaction: stop service and run recover')
                private_dir(tx)
                if (tx / 'commit').exists():
                    self._install(tx)
                else:
                    # Before the decision no files have changed; after it is retired all are durable.
                    shutil.rmtree(tx)
                    sync_dir(self.transactions)
            if current != schema:
                self.commit({'System/Schema/v1.md': schema})
        except BaseException:
            self.close()
            raise

    def close(self):
        os.close(self.lock)

    def folder(self, name):
        path = self.root
        for component in Path(name).parts:
            if component in ('/', '..'):
                raise IntegrityError('invalid folder')
            path /= component
            if not path.exists():
                private_dir(path)
                sync_dir(path.parent)
            else:
                private_dir(path)
        return path

    def _target(self, name):
        rel = Path(name)
        if (rel.is_absolute() or '..' in rel.parts or rel.suffix != '.md'
                or rel.parts[0] not in FOLDERS and name != 'System/Schema/v1.md'):
            raise IntegrityError('invalid note path')
        target = self.folder(rel.parent) / rel.name
        if target.is_symlink():
            raise IntegrityError('linked note')
        if target.exists():
            info = target.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise IntegrityError('unsafe note permissions')
        return target

    def read(self, name):
        return self._target(name).read_bytes()

    def notes(self, folder):
        for base, dirs, files in self.folder(folder).walk(on_error=self._raise):
            if any((base / d).is_symlink() for d in dirs):
                raise IntegrityError('linked directory')
            for file in files:
                if file.endswith('.md'):
                    yield str((base / file).relative_to(self.root))

    @staticmethod
    def _raise(exc):
        raise exc

    def commit(self, changes):
        """Path -> bytes or None. The durable decision precedes any visible installation."""
        if self.failed:
            raise IntegrityError('vault needs recovery')
        tx = self.transactions / uuid.uuid4().hex
        try:
            tx.mkdir(mode=0o700)
            sync_dir(self.transactions)
            manifest = {}
            for i, (name, payload) in enumerate(changes.items()):
                self._target(name)
                if payload is None:
                    manifest[name] = None
                else:
                    save(tx / str(i), payload)
                    manifest[name] = digest(payload)
            save(tx / 'prepared', encode(manifest).encode())
            sync_dir(tx)
            (tx / 'prepared').rename(tx / 'commit')
            sync_dir(tx)
            self._install(tx)
        except BaseException:
            self.failed = True
            raise

    def _install(self, tx):
        manifest = json.loads((tx / 'commit').read_bytes())
        targets = {}
        for i, (name, checksum) in enumerate(manifest.items()):
            target = self._target(name)
            source = tx / str(i)
            if checksum is not None:
                if source.is_symlink() or digest((source if source.exists() else target).read_bytes()) != checksum:
                    raise IntegrityError('transaction checksum mismatch')
            targets[target] = source if checksum is not None else None
        for target, source in targets.items():
            if source is not None and source.exists():
                os.replace(source, target)
        for folder in {p.parent for p, s in targets.items() if s is not None}:
            sync_dir(folder)
        for target, source in targets.items():
            if source is None:
                target.unlink(missing_ok=True)
                sync_dir(target.parent)
        (tx / 'commit').unlink()
        sync_dir(tx)
        tx.rmdir()
        sync_dir(self.transactions)

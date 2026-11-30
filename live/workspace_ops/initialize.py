"""Initialize the local Compose volumes. Existing installations retain their credentials."""

import os
import re
import secrets
import tempfile
from pathlib import Path
from urllib.parse import quote


ROOT = Path('/run/workspace')


def material(path, value=None, *, uid=1000):
    candidate = value if value is not None else secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent) as tmp:
        tmp.write(candidate + '\n')
        tmp.flush()
        os.fchown(tmp.fileno(), uid, uid)
        os.fchmod(tmp.fileno(), 0o400)
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            pass
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected a regular credential file.')
    stored = path.read_text(encoding='utf-8').strip()
    if value is None and not re.fullmatch(r'[A-Za-z0-9_-]{43}', stored):
        raise ValueError('Invalid credential in an existing workspace volume.')
    return stored


def main():
    os.umask(0o077)
    # The database, API and observer receive separate, read-only secret volumes.
    db_password = material(ROOT / 'db' / 'password', uid=999)
    dsn = 'postgresql://a6workspace:' + quote(db_password, safe='') + '@db:5432/a6workspace'
    if material(ROOT / 'api' / 'db.dsn', dsn) != dsn:
        raise ValueError('The database credential volumes belong to different installations.')
    material(ROOT / 'api' / 'admin.password')
    material(ROOT / 'observer' / 'token')
    config = ROOT / 'config'
    os.chown(config, 1000, 1000)
    config.chmod(0o750)


if __name__ == '__main__':
    main()

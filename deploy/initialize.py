"""Initialize a local workspace, retaining credentials when its volumes are reused."""

import os
import re
import secrets
import tempfile
from pathlib import Path
from urllib.parse import quote

ROOT = Path('/run/workspace')


def material(path, value=None, *, uid=1000):
    """Create once, returning the winning value even if another initializer won the race."""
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
    return path.read_text(encoding='utf-8').rstrip('\r\n')


def generated(path, *, uid=1000):
    stored = material(path, uid=uid)
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', stored):
        raise ValueError('Invalid credential in an existing workspace volume.')
    return stored


def admin_password():
    from app.security import validate_password

    target = ROOT / 'api' / 'admin.password'
    source = os.environ.get('WORKSPACE_BOOTSTRAP_PASSWORD_FILE')
    value = None
    if source and not target.exists():
        with Path(source).open('rb') as seed:
            raw = seed.read(515)
        if len(raw) > 514:
            raise ValueError('Bootstrap password file exceeds the maximum length.')
        value = validate_password(raw.decode('utf-8').rstrip('\r\n'))
    validate_password(material(target, value))


def main():
    os.umask(0o077)
    db_password = generated(ROOT / 'db' / 'password', uid=999)
    dsn = 'postgresql://a6workspace:' + quote(db_password, safe='') + '@db:5432/a6workspace'
    for service in ('api', 'collector'):
        if material(ROOT / service / 'db.dsn', dsn) != dsn:
            raise ValueError('The database credential volumes belong to different installations.')
    admin_password()
    generated(ROOT / 'observer' / 'token')
    portfolio = ROOT / 'state' / 'portfolio'
    portfolio.mkdir(mode=0o700, exist_ok=True)
    os.chown(portfolio, 1000, 1000)
    config = ROOT / 'config'
    os.chown(config, 1000, 1000)
    config.chmod(0o750)


if __name__ == '__main__':
    main()

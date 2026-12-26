"""Owner credentials for first-run Compose installs. Only digests survive sign-in."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

DIRECTORY = "NOUS_BROWSER_SETUP_DIR"


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class OwnerFiles:
    def __init__(self, root: Path):
        self.root = root
        self.key = root / "key"
        self.login = root / "login.json"

    def check(self):
        info = self.root.lstat()
        if self.root.is_symlink() or not self.root.is_dir() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("The owner volume must be private.")

    @contextmanager
    def locked(self):
        # Serialize sign-in with the separate host reset process.
        import fcntl

        self.check()
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def _write(self, record):
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False, mode="w") as f:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, self.login)

    def read(self):
        self.check()
        for path in (self.login, self.key):
            info = path.lstat()
            if path.is_symlink() or not path.is_file() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError("Private owner files required.")
        record = json.loads(self.login.read_bytes())
        if not isinstance(record, dict) or not all(
            isinstance(record.get(k), str) for k in ("installation", "password", "session")
        ):
            raise ValueError("Invalid owner record.")
        if not hmac.compare_digest(record["key"], digest(self.key.read_text())):
            raise ValueError("The key does not match this installation.")
        return record

    def claim(self, installation):
        with self.locked():
            if any(self.root.iterdir()):
                raise FileExistsError("Owner volume in use.")
            key = base64.b64encode(secrets.token_bytes(32)).decode()
            with os.fdopen(os.open(self.key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
            password, session = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
            self._write(
                dict(installation=installation, key=digest(key), password=digest(password), session=digest(session))
            )
            return password, session

    def sign_in(self, installation, password):
        with self.locked():
            record = self.read()
            if record["installation"] != installation or not hmac.compare_digest(record["password"], digest(password)):
                return None
            session = secrets.token_urlsafe(32)
            self._write(dict(record, session=digest(session)))
            return session

    def authorized(self, installation, session, *, logout=False):
        if not session:
            return False
        try:
            with self.locked():
                record = self.read()
                if record["installation"] != installation or not hmac.compare_digest(
                    record["session"], digest(session)
                ):
                    return False
                if logout:
                    self._write(dict(record, session=""))
                return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def reset(self):
        if os.geteuid() != 0:
            raise PermissionError("Run reset as root in the API container.")
        with self.locked():
            password = secrets.token_urlsafe(24)
            self._write(dict(self.read(), password=digest(password), session=""))
            return password


def main():
    if sys.argv[1:] == ["wait"]:
        # Compose can report a healthy dashboard throughout setup. Other
        # containers wait for the normal API before starting their workers.
        from urllib.request import urlopen

        while True:
            try:
                with urlopen("http://nous:8000/health", timeout=5) as response:
                    if json.load(response).get("status") == "healthy":
                        return
            except (OSError, ValueError):
                pass
            time.sleep(5)
    if sys.argv[1:] != ["reset"]:
        raise SystemExit("Usage: python -m nous.owner_login reset")
    try:
        password = OwnerFiles(Path(os.environ[DIRECTORY])).reset()
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("Reset requires root and the original browser owner volume.") from None
    print("Save this new owner password. All browser sessions have ended.")
    print(password)


if __name__ == "__main__":
    main()

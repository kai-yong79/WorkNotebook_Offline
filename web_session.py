from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from tempfile import gettempdir
from time import time
import os
import re
import secrets
import shutil

from storage import DataPaths, LOCK, WEB_PATHS, setup

WEB_MODE = os.getenv("VERCEL") == "1" or os.getenv("WORKNOTEBOOK_WEB") == "1"
WEB_COOKIE = "__Host-worknotebook"
SESSION_AGE = 3 * 60 * 60
MAX_SESSIONS = 48
SESSION_ID = ContextVar("web_session_id", default="")
SESSION_NAME = re.compile(r"[a-f0-9]{64}\Z")


class WebCapacityError(Exception):
    pass


@contextmanager
def web_session(value):
    root = Path(gettempdir()) / "worknotebook-web-v1"
    with LOCK:
        root.mkdir(exist_ok=True)
        identifier = value if value and SESSION_NAME.fullmatch(value) else secrets.token_hex(32)
        folder = root / identifier
        now = time()
        for candidate in root.iterdir():
            if (candidate.is_dir() and not candidate.is_symlink() and SESSION_NAME.fullmatch(candidate.name)
                    and now - candidate.stat().st_mtime >= SESSION_AGE):
                shutil.rmtree(candidate)
        if not folder.exists():
            if sum(1 for entry in root.iterdir() if SESSION_NAME.fullmatch(entry.name)) >= MAX_SESSIONS:
                raise WebCapacityError
            folder.mkdir()
        os.utime(folder, None)
        paths = DataPaths(folder / "notebook.sqlite3", folder / "uploads", folder / "backups", folder / "work")
        path_token = WEB_PATHS.set(paths)
        session_token = SESSION_ID.set(identifier)
        try:
            if not paths.database.exists():
                setup()
        except BaseException:
            SESSION_ID.reset(session_token)
            WEB_PATHS.reset(path_token)
            raise
    try:
        yield identifier
    finally:
        SESSION_ID.reset(session_token)
        WEB_PATHS.reset(path_token)


def csrf_token(local_token):
    session = SESSION_ID.get()
    return sha256(("worknotebook-csrf:" + session).encode("ascii")).hexdigest() if session else local_token

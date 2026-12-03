from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import gettempdir
from time import time
import json
import os
import re
import secrets
import shutil

from storage import DataPaths, LOCK, WEB_PATHS, db, next_receipt_id, remember_file, setup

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


def sample_pdf(receipts):
    import pymupdf

    with pymupdf.open() as document:
        page = document.new_page(width=570, height=280)
        for index, (title, amount) in enumerate(receipts):
            x = 20 + 275 * index
            page.draw_rect(pymupdf.Rect(x, 35, x + 250, 205), color=(.09, .33, .23))
            for y, text in ((62, "DEMO RECEIPT"), (101, title), (156, f"TOTAL KRW {amount:,}")):
                page.insert_text((x + 18, y), text, fontsize=17)
        return document.tobytes()


def create_example():
    today = date.today()
    day = today.isoformat()
    end = (today + timedelta(days=4)).isoformat()
    with db() as connection:
        marker = connection.execute("SELECT 1 FROM notes WHERE title=? AND category=?",
                                    ("인수인계 자료 정리", "웹 체험 예시")).fetchone()
        if marker:
            return False
        connection.execute("INSERT INTO notes(day,title,body,category) VALUES(?,?,?,?)",
                           (day, "인수인계 자료 정리", "월별 점검표의 최신 위치와 확인 절차를 기록합니다.", "웹 체험 예시"))
        connection.execute("INSERT INTO events(title,start_day,end_day,start_time,end_time,repeat,repeat_until,memo) "
                           "VALUES(?,?,?,?,?,'','','')", ("업무 자료 점검", day, day, "10:00", "11:00"))
        connection.execute("INSERT INTO deadlines(title,start_day,end_day,color,memo) VALUES(?,?,?,'green',?)",
                           ("월간 정리 제출", day, end, "웹에서 색깔 막대에 표시되는 예시입니다."))
        for title, filename, sample, verified in (
            ("예시 · 사무용품 영수증", "example-receipt.pdf", [("OFFICE SUPPLIES", 12500)], 1),
            ("예시 · 한 쪽에 영수증 두 장", "example-two-receipts.pdf", [("TRANSIT", 4500), ("STATIONERY", 8000)], 0),
        ):
            digest = remember_file(connection, sample_pdf(sample))
            number = next_receipt_id(connection, "receipt")
            fields = json.dumps([{"name": "결제금액", "value": "12500"}]) if verified else "[]"
            connection.execute("INSERT INTO receipts(id,title,added_day,category,memo,fields,file_digest,file_name,ocr_text,"
                               "status,verified,document_day) VALUES(?,?,?,?,?,?,?,?,?,'new',?,?)",
                               (number, title, day, "시연", "익명 예시", fields, digest, filename, "", verified, day if verified else ""))
    return True

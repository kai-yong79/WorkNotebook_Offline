from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from uuid import uuid4
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile
import json
import os
import re
import shutil
import sqlite3

from receipt_fields import decoded_fields, saved_receipt_day

ROOT = Path(__file__).resolve().parent
DATABASE = ROOT / "data" / "notebook.sqlite3"
UPLOADS = ROOT / "uploads"
BACKUPS = ROOT / "backups"
WORK = ROOT / ".work"
LOCK = RLock()
MAX_FILE = 30 * 1024 * 1024
MAX_BACKUP = 1024 * 1024 * 1024
WEB_FILE_LIMIT = 2_000_000
WEB_ATTACHMENT_LIMIT = 3_000_000
WEB_BACKUP_LIMIT = 3_750_000
WEB_DB_PAGES = 160
BACKUP_FORMAT = "personal-work-notebook/1"
HASH = re.compile(r"[a-f0-9]{64}\Z")
SCHEMA = """
PRAGMA application_id=1464757826;
PRAGMA user_version=1;
CREATE TABLE IF NOT EXISTS files (
    digest TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK(size >= 0)
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL, category TEXT NOT NULL,
    file_digest TEXT REFERENCES files(digest), file_name TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, start_day TEXT NOT NULL,
    end_day TEXT NOT NULL, start_time TEXT NOT NULL, end_time TEXT NOT NULL,
    repeat TEXT NOT NULL, repeat_until TEXT NOT NULL, memo TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, added_day TEXT NOT NULL,
    category TEXT NOT NULL, memo TEXT NOT NULL, fields TEXT NOT NULL,
    file_digest TEXT NOT NULL REFERENCES files(digest), file_name TEXT NOT NULL,
    ocr_text TEXT NOT NULL, status TEXT NOT NULL, verified INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS notes_day ON notes(day DESC, id DESC);
CREATE INDEX IF NOT EXISTS receipts_day ON receipts(added_day DESC, id DESC);
"""
MIGRATION_V2 = """
ALTER TABLE receipts ADD COLUMN document_day TEXT NOT NULL DEFAULT '';
CREATE INDEX receipts_document_day ON receipts(document_day DESC, added_day DESC, id DESC);
PRAGMA user_version=2;
"""
MIGRATION_V3 = """
CREATE TABLE receipt_templates (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, file_name TEXT NOT NULL,
    file_digest TEXT NOT NULL REFERENCES files(digest),
    sheet TEXT NOT NULL, header_row INTEGER NOT NULL, start_row INTEGER NOT NULL,
    end_row INTEGER NOT NULL, mode TEXT NOT NULL, mapping TEXT NOT NULL,
    ready INTEGER NOT NULL CHECK(ready IN (0,1))
);
ALTER TABLE receipts ADD COLUMN deleted_at TEXT NOT NULL DEFAULT '';
ALTER TABLE receipts ADD COLUMN template_id INTEGER REFERENCES receipt_templates(id);
CREATE INDEX receipts_visible_dates ON receipts(deleted_at, document_day DESC, added_day DESC, id DESC);
PRAGMA user_version=3;
"""
MIGRATION_V4 = """
CREATE TABLE deadlines (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    start_day TEXT NOT NULL,
    end_day TEXT NOT NULL,
    color TEXT NOT NULL CHECK(color IN ('green','blue','purple','orange','pink')),
    memo TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT '',
    CHECK(start_day <= end_day)
);
CREATE INDEX deadlines_dates ON deadlines(start_day,end_day,id);
CREATE INDEX deadlines_open ON deadlines(completed_at,end_day,start_day,id);
PRAGMA user_version=4;
"""
MIGRATION_V5 = """
ALTER TABLE receipts ADD COLUMN source_page INTEGER NOT NULL DEFAULT 0;
ALTER TABLE receipts ADD COLUMN source_box TEXT NOT NULL DEFAULT '';
CREATE UNIQUE INDEX receipts_source_box ON receipts(file_digest,source_page,source_box) WHERE source_page > 0;
CREATE TABLE receipt_sequence (kind TEXT PRIMARY KEY, last_id INTEGER NOT NULL);
INSERT INTO receipt_sequence SELECT 'receipt', COALESCE(MAX(id), 0) FROM receipts;
INSERT INTO receipt_sequence SELECT 'template', COALESCE(MAX(id), 0) FROM receipt_templates;
PRAGMA user_version=5;
"""
SCHEMA_VERSION = 5


class InputError(ValueError):
    pass


@dataclass(frozen=True)
class DataPaths:
    database: Path
    uploads: Path
    backups: Path
    work: Path


WEB_PATHS: ContextVar[DataPaths | None] = ContextVar("web_paths", default=None)


def data_paths():
    return WEB_PATHS.get() or DataPaths(DATABASE, UPLOADS, BACKUPS, WORK)


def setup():
    paths = data_paths()
    for folder in (paths.database.parent, paths.uploads, paths.backups, paths.work / "tmp"):
        folder.mkdir(parents=True, exist_ok=True)
    with db() as connection:
        application_id = connection.execute("PRAGMA application_id").fetchone()[0]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if (application_id, version) != (0, 0) and not (
                application_id == 1464757826 and 1 <= version <= SCHEMA_VERSION):
            raise RuntimeError("지원하지 않는 업무수첩 데이터베이스입니다.")
        if application_id == 0:
            if schema_entries(connection):
                raise RuntimeError("업무수첩 데이터베이스 구조를 확인할 수 없습니다.")
            connection.executescript("BEGIN;\n" + SCHEMA + "\nCOMMIT;")
            version = 1
        if version < SCHEMA_VERSION:
            check_database(connection, reference_schema(version), version=version)
            migrate_database(connection, version)


def reference_schema(version):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(SCHEMA)
        if version >= 2:
            connection.executescript(MIGRATION_V2)
        if version >= 3:
            connection.executescript(MIGRATION_V3)
        if version >= 4:
            connection.executescript(MIGRATION_V4)
        if version >= 5:
            connection.executescript(MIGRATION_V5)
        return schema_entries(connection)


def migrate_receipts(connection):
    with connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + MIGRATION_V2)
        rows = connection.execute("SELECT id,fields FROM receipts").fetchall()
        for record_id, fields in rows:
            day = saved_receipt_day(decoded_fields(fields))
            if day:
                connection.execute("UPDATE receipts SET document_day=? WHERE id=?", (day, record_id))


def migrate_database(connection, version):
    if version == 1:
        migrate_receipts(connection)
    if version < 3:
        connection.executescript("BEGIN IMMEDIATE;\n" + MIGRATION_V3 + "\nCOMMIT;")
    if version < 4:
        connection.executescript("BEGIN IMMEDIATE;\n" + MIGRATION_V4 + "\nCOMMIT;")
    if version < 5:
        connection.executescript("BEGIN IMMEDIATE;\n" + MIGRATION_V5 + "\nCOMMIT;")


@contextmanager
def db():
    with LOCK, closing(sqlite3.connect(data_paths().database, timeout=10)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        if WEB_PATHS.get():
            connection.execute(f"PRAGMA max_page_count={WEB_DB_PAGES}")
        yield connection


def uploaded(upload):
    limit = WEB_FILE_LIMIT if WEB_PATHS.get() else MAX_FILE
    content = upload.file.read(limit + 1)
    if not content or len(content) > limit:
        raise InputError("첨부 파일은 비어 있지 않고 2MB 이하여야 합니다." if WEB_PATHS.get()
                         else "첨부 파일은 비어 있지 않고 30MB 이하여야 합니다.")
    filename = str(upload.filename or "").replace("\\", "/").split("/")[-1]
    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).strip()[:240]
    return content, filename or "첨부"


def remember_file(connection, content):
    paths = data_paths()
    digest = sha256(content).hexdigest()
    destination = paths.uploads / digest
    if destination.exists():
        if destination.stat().st_size != len(content) or file_hash(destination) != digest:
            raise InputError("기존 첨부가 손상되었습니다. 검증된 백업에서 복원해 주세요.")
    else:
        if WEB_PATHS.get():
            size = sum(path.stat().st_size for path in paths.uploads.iterdir())
            if size + len(content) > WEB_ATTACHMENT_LIMIT:
                raise InputError("웹에서 첨부 파일은 합계 3MB까지 보관할 수 있습니다.")
        temporary = paths.work / "tmp" / f"{uuid4().hex}.upload"
        try:
            temporary.write_bytes(content)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    connection.execute("INSERT OR IGNORE INTO files VALUES (?, ?)", (digest, len(content)))
    return digest


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib_stream(stream)


def hashlib_stream(stream):
    hasher = sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        hasher.update(block)
    return hasher.hexdigest()


def file_entries(connection):
    templates = ""
    if connection.execute("PRAGMA user_version").fetchone()[0] >= 3:
        templates = " UNION SELECT file_digest FROM receipt_templates"
    return [(row[0], row[1]) for row in connection.execute(
        "SELECT digest,size FROM files WHERE digest IN "
        "(SELECT file_digest FROM notes WHERE file_digest IS NOT NULL "
        f"UNION SELECT file_digest FROM receipts{templates}) ORDER BY digest"
    )]


def discard_unused_file(connection, digest):
    return connection.execute(
        "DELETE FROM files WHERE digest=? AND NOT EXISTS(SELECT 1 FROM notes WHERE file_digest=files.digest) "
        "AND NOT EXISTS(SELECT 1 FROM receipts WHERE file_digest=files.digest) "
        "AND NOT EXISTS(SELECT 1 FROM receipt_templates WHERE file_digest=files.digest)", (digest,)
    ).rowcount == 1


def next_receipt_id(connection, kind):
    return connection.execute("UPDATE receipt_sequence SET last_id=last_id+1 WHERE kind=? RETURNING last_id",
                              (kind,)).fetchone()[0]


def schema_entries(connection):
    return list(map(tuple, connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name"
    )))


def check_database(connection, expected_schema, *, version=SCHEMA_VERSION):
    if (connection.execute("PRAGMA application_id").fetchone()[0] != 1464757826
            or connection.execute("PRAGMA user_version").fetchone()[0] != version
            or schema_entries(connection) != expected_schema
            or connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or connection.execute("PRAGMA foreign_key_check").fetchone()):
        raise InputError("업무수첩 데이터베이스 구조나 무결성을 확인할 수 없습니다.")
    for digest, size in file_entries(connection):
        if not isinstance(digest, str) or not HASH.fullmatch(digest) or not 0 < size <= MAX_FILE:
            raise InputError("백업의 첨부 목록이 올바르지 않습니다.")


def manifest_item(name, path):
    return {"path": name, "size": path.stat().st_size, "sha256": file_hash(path)}


def make_backup():
    paths = data_paths()
    with LOCK, TemporaryDirectory(dir=paths.work / "tmp") as directory:
        if WEB_PATHS.get() and any(paths.backups.iterdir()):
            raise InputError("다른 백업을 처리하고 있습니다. 잠시 후 다시 시도해 주세요.")
        snapshot = Path(directory) / "notebook.sqlite3"
        with db() as source, closing(sqlite3.connect(snapshot)) as copy:
            source.backup(copy)
            expected = schema_entries(source)
            check_database(copy, expected)
            attachments = file_entries(copy)
        sources = [("notebook.sqlite3", snapshot)]
        for digest, size in attachments:
            path = paths.uploads / digest
            if not path.is_file() or path.stat().st_size != size or file_hash(path) != digest:
                raise InputError("첨부가 누락되었거나 손상되어 백업을 만들 수 없습니다.")
            sources.append((f"uploads/{digest}", path))
        limit = WEB_BACKUP_LIMIT - 50_000 if WEB_PATHS.get() else MAX_BACKUP
        if sum(path.stat().st_size for _, path in sources) > limit:
            raise InputError("백업 대상이 웹의 저장 한도를 초과합니다." if WEB_PATHS.get() else "백업 대상 자료가 1GB를 초과합니다.")
        manifest = {"format": BACKUP_FORMAT, "files": [manifest_item(name, path) for name, path in sources]}
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        destination = paths.backups / f"notebook_{stamp}_{uuid4().hex[:6]}.zip"
        temporary = Path(directory) / "backup.zip"
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
            for name, path in sources:
                archive.write(path, name)
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        with ZipFile(temporary) as archive:
            verify_archive(archive)
        os.replace(temporary, destination)
        return destination


def verify_archive(archive, unpack=None):
    members = archive.infolist()
    names = [item.filename for item in members]
    entry_limit = WEB_BACKUP_LIMIT if WEB_PATHS.get() else MAX_BACKUP + 8 * 1024 * 1024
    if (len(names) != len(set(names)) or "manifest.json" not in names
            or sum(item.file_size for item in members) > entry_limit
            or archive.getinfo("manifest.json").file_size > min(entry_limit, 8 * 1024 * 1024)):
        raise InputError("백업 파일 목록 또는 용량이 올바르지 않습니다.")
    try:
        manifest = json.loads(archive.read("manifest.json"))
        entries = manifest["files"]
        if manifest["format"] != BACKUP_FORMAT or not isinstance(entries, list):
            raise ValueError
        expected_names = ["manifest.json", *(entry["path"] for entry in entries)]
        if sorted(names) != sorted(expected_names) or "notebook.sqlite3" not in names:
            raise ValueError
        for entry in entries:
            name = entry["path"]
            digest = entry["sha256"]
            if (not HASH.fullmatch(digest) or
                    (name != "notebook.sqlite3" and name != f"uploads/{digest}") or
                    archive.getinfo(name).file_size != entry["size"]):
                raise ValueError
            with archive.open(name) as stream:
                if unpack is None:
                    actual = hashlib_stream(stream)
                else:
                    destination = unpack / name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with destination.open("xb") as output:
                        shutil.copyfileobj(stream, output, length=1024 * 1024)
                    actual = file_hash(destination)
            if actual != digest:
                raise ValueError
    except (BadZipFile, KeyError, TypeError, ValueError, RuntimeError, NotImplementedError) as exc:
        raise InputError("백업 목록, 파일 크기 또는 SHA-256 검증에 실패했습니다.") from exc
    return {entry["path"] for entry in entries}


def restore_backup(stream):
    paths = data_paths()
    with LOCK, TemporaryDirectory(dir=paths.work / "tmp") as directory:
        stage = Path(directory)
        stream.seek(0, 2)
        limit = WEB_BACKUP_LIMIT if WEB_PATHS.get() else MAX_BACKUP + 8 * 1024 * 1024
        if not 0 < stream.tell() <= limit:
            raise InputError("백업 ZIP이 비어 있거나 허용 용량을 초과합니다.")
        stream.seek(0)
        try:
            with ZipFile(stream) as archive:
                names = verify_archive(archive, stage)
        except BadZipFile as exc:
            raise InputError("업무수첩 백업 ZIP을 선택해 주세요.") from exc
        added = []
        with closing(sqlite3.connect(stage / "notebook.sqlite3")) as source, db() as destination:
            source.execute("PRAGMA trusted_schema=OFF")
            try:
                version = source.execute("PRAGMA user_version").fetchone()[0]
                if not 1 <= version <= SCHEMA_VERSION:
                    raise InputError("이 버전에서 복원할 수 없는 업무수첩 백업입니다.")
                expected = reference_schema(version) if version < SCHEMA_VERSION else schema_entries(destination)
                check_database(source, expected, version=version)
                entries = file_entries(source)
                if (names != {"notebook.sqlite3", *(f"uploads/{digest}" for digest, _ in entries)}
                        or any((stage / "uploads" / digest).stat().st_size != size for digest, size in entries)):
                    raise InputError("업무기록의 첨부와 백업 목록이 일치하지 않습니다.")
                if WEB_PATHS.get() and (sum(size for _, size in entries) > WEB_ATTACHMENT_LIMIT
                                        or any(size > WEB_FILE_LIMIT for _, size in entries)
                                        or (stage / "notebook.sqlite3").stat().st_size > WEB_DB_PAGES * 4096):
                    raise InputError("웹의 저장 한도를 초과한 백업입니다. Windows 업무수첩에서 복원해 주세요.")
                if WEB_PATHS.get():
                    current_size = sum(path.stat().st_size for path in paths.uploads.iterdir())
                    new_size = sum(size for digest, size in entries if not (paths.uploads / digest).exists())
                    if current_size + new_size > WEB_ATTACHMENT_LIMIT:
                        raise InputError("현재 첨부와 복원할 첨부의 합계가 웹의 저장 한도를 초과합니다.")
                if version < SCHEMA_VERSION:
                    migrate_database(source, version)
                    check_database(source, schema_entries(destination))
            except sqlite3.DatabaseError as exc:
                raise InputError("백업의 데이터베이스를 열 수 없습니다.") from exc
            previous = make_backup()
            try:
                for digest, size in entries:
                    path = paths.uploads / digest
                    if not path.exists():
                        os.replace(stage / "uploads" / digest, path)
                        added.append(path)
                    elif path.stat().st_size != size or file_hash(path) != digest:
                        raise InputError("같은 이름의 손상된 첨부가 있어 복원할 수 없습니다.")
                source.backup(destination)
            except BaseException:
                for path in added:
                    path.unlink(missing_ok=True)
                raise
        return previous.name

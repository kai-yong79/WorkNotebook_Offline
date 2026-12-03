from calendar import monthrange
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from hmac import compare_digest
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qsl, quote, urlencode
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware

from calendar_view import REPEATS, adjacent_month, make_calendar, month_of, occurrences
from deadline_view import COLORS, FILTERS, calendar_periods, deadline_view, intersecting, timeline_parts
from ocr import RESULT_PREFIX, pdf_pages, region_rect
from receipt_fields import FIELD_LIMIT, decoded_fields, has_detail, saved_receipt_day, suggestions
from receipt_report import EXCEL_TYPE, ORDER, PAGE_SIZE, ReceiptFilter, make_excel, parse_document_day
from receipt_templates import (
    ALIASES, MAX_HEADER, MAX_SHEET_ROW, bindings, configure_bindings, fill_workbook, infer_layout,
    open_template, prepare_rows, propose_bindings, review_slots, sheet_plan, suggested_range, template_book,
)
from storage import (
    InputError, LOCK as STORAGE_LOCK, ROOT, data_paths, db, discard_unused_file, next_receipt_id,
    uploaded, remember_file, setup,
)
from storage import make_backup, restore_backup
from web_demo import (
    SESSION_AGE, WEB_COOKIE, WEB_MODE, WebCapacityError, create_example, csrf_token, web_session,
)

LOG = logging.getLogger("notebook")
TOKEN = secrets.token_urlsafe(32)
OCR_LOCK = Lock()
MAX_SPLIT_REGIONS = 12


@asynccontextmanager
async def lifespan(_app):
    if not WEB_MODE:
        setup()
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
hosts = ["127.0.0.1", "localhost"]
if WEB_MODE:
    hosts.append("*.vercel.app")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")


@app.middleware("http")
async def headers(request, call_next):
    if WEB_MODE and not request.url.path.startswith("/static/"):
        existing = request.cookies.get(WEB_COOKIE)
        try:
            with web_session(existing) as session:
                response = await call_next(request)
                if session != existing:
                    response.set_cookie(WEB_COOKIE, session, max_age=SESSION_AGE, secure=True, httponly=True, samesite="lax")
        except WebCapacityError:
            response = page(request, "error.html", status_code=503,
                            message="웹 체험에 접속한 사용자가 많습니다. 잠시 후 다시 열어 주세요.")
        except sqlite3.Error as error:
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                raise
            response = page(request, "error.html", status_code=507,
                            message="웹 체험의 저장 공간이 가득 찼습니다. 기록을 정리해 주세요.")
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
        "frame-src 'self'; frame-ancestors 'self'; form-action 'self'; base-uri 'none'"
    )
    return response


def page(request, template, *, status_code=200, **values):
    return templates.TemplateResponse(
        request=request, name=template, status_code=status_code,
        context={"csrf": csrf_token(TOKEN), "web_demo": WEB_MODE,
                 "notice": request.query_params.get("notice", "")[:240], **values},
    )


def redirect(url, notice=""):
    if notice:
        divider = "&" if "?" in url else "?"
        url += divider + "notice=" + quote(notice)
    return RedirectResponse(url, status_code=303)


def protect(csrf):
    if not compare_digest(csrf.encode(), csrf_token(TOKEN).encode()):
        raise HTTPException(403, "화면을 새로고침한 뒤 다시 저장해 주세요.")


def row_or_404(connection, sql, record_id):
    result = connection.execute(sql, (record_id,)).fetchone()
    if result is None:
        raise HTTPException(404, "요청한 기록을 찾을 수 없습니다.")
    return result


def checked(value, title, maximum, *, required=False):
    value = value.strip()
    if (required and not value) or len(value) > maximum:
        raise InputError(f"{title}은(는) {'1~' if required else '최대 '}{maximum}자까지 입력할 수 있습니다.")
    return value


def checked_date(value, title):
    try:
        result = date.fromisoformat(value)
        if not 1901 <= result.year <= 9998 or result.isoformat() != value:
            raise ValueError
        return result
    except ValueError as error:
        raise InputError(f"{title} 날짜를 확인해 주세요.") from error


@app.exception_handler(HTTPException)
async def http_error(request, error):
    return page(request, "error.html", status_code=error.status_code, message=error.detail)


@app.exception_handler(InputError)
async def input_error(request, error):
    return page(request, "error.html", status_code=400, message=str(error))


@app.exception_handler(RequestValidationError)
async def validation_error(request, _error):
    return page(request, "error.html", status_code=400, message="입력값 또는 첨부 파일을 확인해 주세요.")


@app.get("/")
def dashboard(request: Request):
    today = date.today()
    month = today.replace(day=1)
    with db() as connection:
        notes = connection.execute("SELECT * FROM notes ORDER BY day DESC, id DESC LIMIT 5").fetchall()
        events = connection.execute("SELECT * FROM events ORDER BY start_day, id").fetchall()
        pending = connection.execute("SELECT COUNT(*) FROM receipts WHERE verified=0 AND deleted_at=''").fetchone()[0]
        due_tasks = connection.execute("SELECT * FROM deadlines WHERE completed_at='' ORDER BY end_day,start_day,id "
                                       "LIMIT 4").fetchall()
        weeks = make_calendar(events, month)
        periods = calendar_periods(connection, weeks, today)
    now = datetime.now()
    upcoming = [
        (start, end, event) for start, end, event in occurrences(events, today, today + timedelta(days=60))
        if end > today or not event["end_time"] or time.fromisoformat(event["end_time"]) >= now.time()
    ][:5]
    return page(request, "dashboard.html", active="home", today=today, notes=notes, month=month,
                weeks=weeks, periods=periods, upcoming=upcoming, pending=pending,
                due_tasks=[deadline_view(row, today) for row in due_tasks])


@app.get("/ladder")
def ladder(request: Request):
    return page(request, "ladder.html", active="home")


if WEB_MODE:
    @app.post("/web-example")
    def web_example(csrf: str = Form("")):
        protect(csrf)
        created = create_example()
        return redirect("/", "웹 체험 예시를 넣었습니다." if created else "웹 체험 예시가 이미 있습니다.")


@app.get("/notes")
def notes_list(request: Request, q: str = "", category: str = "", p: int = 1):
    q, category = q.strip()[:150], category.strip()[:80]
    pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    filters = (
        "WHERE (?='' OR category=?) AND "
        "(title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\' OR day LIKE ? ESCAPE '\\')"
    )
    args = (category, category, pattern, pattern, pattern, pattern)
    with db() as connection:
        categories = connection.execute("SELECT DISTINCT category FROM notes WHERE category<>'' ORDER BY category").fetchall()
        total = connection.execute(f"SELECT COUNT(*) FROM notes {filters}", args).fetchone()[0]
        pages = max(1, (total + 19) // 20)
        p = max(1, min(p, pages))
        notes = connection.execute(
            f"SELECT * FROM notes {filters} ORDER BY day DESC,id DESC LIMIT 20 OFFSET ?", (*args, (p - 1) * 20)
        ).fetchall()
    query = f"q={quote(q)}&category={quote(category)}"
    return page(request, "notes.html", active="notes", notes=notes, categories=categories, p=p,
                pages=pages, total=total, q=q, category=category, query=query)


@app.get("/notes/new")
def new_note(request: Request):
    return note_editor(request, {"day": date.today().isoformat()})


@app.get("/notes/{note_id}")
def edit_note(request: Request, note_id: int):
    with db() as connection:
        note = row_or_404(connection, "SELECT * FROM notes WHERE id=?", note_id)
    return note_editor(request, dict(note))


def note_editor(request, note):
    with db() as connection:
        categories = connection.execute("SELECT DISTINCT category FROM notes WHERE category<>'' ORDER BY category").fetchall()
    return page(request, "note.html", active="notes", note=note, categories=categories)


@app.post("/notes/save")
def save_note(csrf: str = Form(""), note_id: int = Form(0), title: str = Form(""), body: str = Form(""),
              day: str = Form(""), category: str = Form(""), detach: str = Form(""),
              attachment: UploadFile | None = File(None), origin: str = Form("")):
    protect(csrf)
    day = checked_date(day or date.today().isoformat(), "기록").isoformat()
    values = (day, checked(title, "제목", 160), checked(body, "업무 내용", 30000, required=True),
              checked(category, "업무 분류", 80))
    with db() as connection:
        digest, filename = None, None
        if note_id:
            previous = row_or_404(connection, "SELECT * FROM notes WHERE id=?", note_id)
            if not detach:
                digest, filename = previous["file_digest"], previous["file_name"]
        if attachment and attachment.filename:
            content, filename = uploaded(attachment)
            digest = remember_file(connection, content)
        if note_id:
            connection.execute("UPDATE notes SET day=?,title=?,body=?,category=?,file_digest=?,file_name=? WHERE id=?",
                               (*values, digest, filename, note_id))
        else:
            connection.execute("INSERT INTO notes(day,title,body,category,file_digest,file_name) VALUES(?,?,?,?,?,?)",
                               (*values, digest, filename))
    return redirect("/" if origin == "dashboard" else "/notes", "업무기록을 저장했습니다.")


@app.post("/notes/{note_id}/delete")
def delete_note(note_id: int, csrf: str = Form("")):
    protect(csrf)
    with db() as connection:
        row_or_404(connection, "SELECT id FROM notes WHERE id=?", note_id)
        connection.execute("DELETE FROM notes WHERE id=?", (note_id,))
    return redirect("/notes", "업무기록을 삭제했습니다.")


@app.get("/notes/{note_id}/attachment")
def note_file(note_id: int):
    with db() as connection:
        note = row_or_404(connection, "SELECT file_digest,file_name FROM notes WHERE id=?", note_id)
    if not note["file_digest"]:
        raise HTTPException(404, "이 기록에는 첨부가 없습니다.")
    return serve_file(note["file_digest"], note["file_name"])


@app.get("/schedule")
def schedule(request: Request, month: str = ""):
    selected = month_of(month)
    today = date.today()
    with db() as connection:
        events = connection.execute("SELECT * FROM events ORDER BY start_day,id").fetchall()
        weeks = make_calendar(events, selected)
        periods = calendar_periods(connection, weeks, today)
    last = selected.replace(day=monthrange(selected.year, selected.month)[1])
    rows = occurrences(events, selected, last)
    return page(request, "schedule.html", active="schedule", month=selected, weeks=weeks, periods=periods, rows=rows,
                today=today, prev=adjacent_month(selected, -1), next=adjacent_month(selected, 1))


def deadlines_url(month="", state=""):
    query = urlencode({key: value for key, value in {"month": month, "state": state}.items() if value})
    return "/schedule/deadlines" + ("?" + query if query else "")


@app.get("/schedule/deadlines")
def deadlines(request: Request, month: str = "", state: str = ""):
    if state not in FILTERS:
        raise InputError("업무 마감의 상태를 확인해 주세요.")
    selected = month_of(month)
    today = date.today()
    month_value = selected.isoformat()[:7]
    last_day = monthrange(selected.year, selected.month)[1]
    last = selected.replace(day=last_day)
    days = [selected.replace(day=day) for day in range(1, last_day + 1)]
    with db() as connection:
        tasks = intersecting(connection, selected, last, today, state)
        late = []
        if today.replace(day=1) == selected and state != "done":
            preceding = connection.execute("SELECT * FROM deadlines WHERE completed_at='' AND end_day<? "
                                           "ORDER BY end_day,id", (selected.isoformat(),))
            late = [deadline_view(row, today) for row in preceding]
    for task in tasks:
        task["parts"] = timeline_parts(task, selected, last)
    prev = adjacent_month(selected, -1)
    following = adjacent_month(selected, 1)
    return page(request, "deadlines.html", active="deadlines", month=selected, month_value=month_value,
                days=days, today=today, tasks=tasks, late=late, state=state,
                filters={key: (label, deadlines_url(month_value, key)) for key, label in FILTERS.items()},
                prev=deadlines_url(prev, state) if prev else "",
                next=deadlines_url(following, state) if following else "",
                current=deadlines_url(today.isoformat()[:7], state))


@app.get("/schedule/deadlines/new")
def new_deadline(request: Request, day: str = ""):
    first = checked_date(day or date.today().isoformat(), "시작").isoformat()
    return deadline_editor(request, {"start_day": first, "end_day": first, "color": "green"})


@app.get("/schedule/deadlines/{task_id}")
def edit_deadline(request: Request, task_id: int):
    with db() as connection:
        task = row_or_404(connection, "SELECT * FROM deadlines WHERE id=?", task_id)
    return deadline_editor(request, task)


def deadline_editor(request, task):
    return page(request, "deadline.html", active="deadlines", task=task, colors=COLORS,
                back=deadlines_url(task["start_day"][:7]))


@app.post("/schedule/deadlines/save")
def save_deadline(csrf: str = Form(""), task_id: int = Form(0), title: str = Form(""),
                  start_day: str = Form(""), end_day: str = Form(""), color: str = Form("green"),
                  memo: str = Form(""), completed: str = Form("")):
    protect(csrf)
    first = checked_date(start_day, "시작")
    last = checked_date(end_day, "마감")
    if last < first:
        raise InputError("마감일은 시작일과 같거나 그 이후여야 합니다.")
    if color not in COLORS:
        raise InputError("업무 마감 색상을 선택해 주세요.")
    values = (checked(title, "업무 제목", 160, required=True), first.isoformat(), last.isoformat(),
              color, checked(memo, "메모", 5000))
    with db() as connection:
        previous = row_or_404(connection, "SELECT completed_at FROM deadlines WHERE id=?", task_id) if task_id else None
        recorded = (previous["completed_at"] if previous else "") or datetime.now().isoformat(timespec="seconds")
        finished = recorded if completed == "yes" else ""
        if task_id:
            connection.execute("UPDATE deadlines SET title=?,start_day=?,end_day=?,color=?,memo=?,completed_at=? WHERE id=?",
                               (*values, finished, task_id))
        else:
            connection.execute("INSERT INTO deadlines(title,start_day,end_day,color,memo,completed_at) VALUES (?,?,?,?,?,?)",
                               (*values, finished))
    return redirect(deadlines_url(first.isoformat()[:7]), "업무 마감을 저장했습니다.")


@app.post("/schedule/deadlines/{task_id}/status")
def set_deadline_status(task_id: int, csrf: str = Form(""), completed: str = Form(""),
                        month: str = Form(""), state: str = Form("")):
    protect(csrf)
    if completed not in ("yes", "no") or state not in FILTERS:
        raise InputError("업무 마감의 상태를 확인해 주세요.")
    with db() as connection:
        task = row_or_404(connection, "SELECT start_day,completed_at FROM deadlines WHERE id=?", task_id)
        finish = (task["completed_at"] or datetime.now().isoformat(timespec="seconds")) if completed == "yes" else ""
        connection.execute("UPDATE deadlines SET completed_at=? WHERE id=?", (finish, task_id))
    target = month_of(month).isoformat()[:7] if month else task["start_day"][:7]
    return redirect(deadlines_url(target, state), "완료로 표시했습니다." if finish else "미완료로 바꿨습니다.")


@app.post("/schedule/deadlines/{task_id}/delete")
def delete_deadline(task_id: int, csrf: str = Form("")):
    protect(csrf)
    with db() as connection:
        task = row_or_404(connection, "SELECT start_day FROM deadlines WHERE id=?", task_id)
        connection.execute("DELETE FROM deadlines WHERE id=?", (task_id,))
    return redirect(deadlines_url(task["start_day"][:7]), "업무 마감을 삭제했습니다.")


@app.get("/schedule/new")
def new_event(request: Request, day: str = ""):
    day = checked_date(day or date.today().isoformat(), "시작").isoformat()
    return event_editor(request, {"start_day": day, "end_day": day})


@app.get("/schedule/{event_id}")
def edit_event(request: Request, event_id: int):
    with db() as connection:
        event = row_or_404(connection, "SELECT * FROM events WHERE id=?", event_id)
    return event_editor(request, dict(event))


def event_editor(request, event):
    return page(request, "event.html", active="schedule", event=event, repeats=REPEATS)


@app.post("/schedule/save")
def save_event(csrf: str = Form(""), event_id: int = Form(0), title: str = Form(""),
               start_day: str = Form(""), end_day: str = Form(""),
               start_time: str = Form(""), end_time: str = Form(""), repeat: str = Form(""),
               repeat_until: str = Form(""), memo: str = Form("")):
    protect(csrf)
    start = checked_date(start_day, "시작")
    end = checked_date(end_day or start_day, "종료")
    if end < start or (end - start).days > 366:
        raise InputError("종료일은 시작일과 같거나 그 이후여야 하며 일정은 최대 367일입니다.")
    if start_time or end_time:
        if not (re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", start_time)
                and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", end_time)
                and (start < end or start_time < end_time)):
            raise InputError("시작·종료 시각을 모두 입력하고 시각 순서를 확인해 주세요.")
    if repeat not in REPEATS:
        raise InputError("반복 주기를 확인해 주세요.")
    repeat_until = repeat_until if repeat else ""
    if repeat_until and checked_date(repeat_until, "반복 종료") < start:
        raise InputError("반복 종료일은 첫 시작일과 같거나 그 이후여야 합니다.")
    values = (checked(title, "일정 제목", 160, required=True), start.isoformat(), end.isoformat(),
              start_time, end_time, repeat, repeat_until, checked(memo, "일정 메모", 3000))
    with db() as connection:
        if event_id:
            row_or_404(connection, "SELECT id FROM events WHERE id=?", event_id)
            connection.execute("UPDATE events SET title=?,start_day=?,end_day=?,start_time=?,end_time=?,repeat=?,"
                               "repeat_until=?,memo=? WHERE id=?", (*values, event_id))
        else:
            connection.execute("INSERT INTO events(title,start_day,end_day,start_time,end_time,repeat,repeat_until,memo) "
                               "VALUES(?,?,?,?,?,?,?,?)", values)
    return redirect(f"/schedule?month={start.isoformat()[:7]}", "일정을 저장했습니다.")


@app.post("/schedule/{event_id}/delete")
def delete_event(event_id: int, csrf: str = Form("")):
    protect(csrf)
    with db() as connection:
        event = row_or_404(connection, "SELECT start_day FROM events WHERE id=?", event_id)
        connection.execute("DELETE FROM events WHERE id=?", (event_id,))
    return redirect(f"/schedule?month={event['start_day'][:7]}", "일정을 삭제했습니다.")


@app.get("/receipts")
def receipts(request: Request, p: int = 1):
    selection = ReceiptFilter.from_query(request.query_params)
    filters, args = selection.where()
    with db() as connection:
        total = connection.execute(f"SELECT COUNT(*) FROM receipts {filters}", args).fetchone()[0]
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        p = min(max(1, p), pages)
        rows = connection.execute(f"SELECT * FROM receipts {filters} {ORDER} LIMIT ? OFFSET ?",
                                  (*args, PAGE_SIZE, (p - 1) * PAGE_SIZE)).fetchall()
        kind_status = "<>" if selection.trash else "="
        kinds = connection.execute(f"SELECT DISTINCT category FROM receipts WHERE category<>'' AND deleted_at{kind_status}'' "
                                   "ORDER BY category").fetchall()
        templates = ready_templates(connection)
        export_where, export_args = selection.where(verified_only=True)
        export_total = connection.execute(f"SELECT COUNT(*) FROM receipts {export_where}", export_args).fetchone()[0]
    anchor = month_of(selection.month)
    return page(request, "receipts.html", active="receipts", receipts=rows, selection=selection,
                kinds=kinds, total=total, export_total=export_total, p=p, pages=pages, query=selection.query(),
                today_month=date.today().strftime("%Y-%m"), prev=adjacent_month(anchor, -1),
                next=adjacent_month(anchor, 1), templates=templates)


@app.get("/receipts/export.xlsx")
def export_receipts(request: Request):
    selection = ReceiptFilter.from_query(request.query_params)
    filters, args = selection.where(verified_only=True)
    with db() as connection:
        rows = connection.execute(f"SELECT * FROM receipts {filters} {ORDER}", args).fetchall()
    name = f"영수증_{selection.month or date.today().isoformat()}.xlsx"
    return workbook_response(make_excel(rows), name)


def workbook_response(content, name):
    headers = {"Content-Disposition": "attachment; filename=\"receipts.xlsx\"; filename*=UTF-8''" + quote(name)}
    return Response(content, media_type=EXCEL_TYPE, headers=headers)


def ready_templates(connection):
    return connection.execute("SELECT id,title FROM receipt_templates WHERE ready=1 ORDER BY title,id").fetchall()


def remove_unlinked_upload(digest):
    try:
        (data_paths().uploads / digest).unlink(missing_ok=True)
    except OSError:
        LOG.warning("Could not remove a no-longer-linked upload", exc_info=True)
        return False
    return True


@app.get("/receipts/templates")
def list_templates(request: Request):
    return template_index(request)


def template_index(request, *, upload_error="", draft_title="", copy_from=0):
    with db() as connection:
        items = connection.execute("SELECT * FROM receipt_templates ORDER BY title,id").fetchall()
    return page(request, "receipt_templates.html", active="receipts", items=items, upload_error=upload_error,
                draft_title=draft_title, copy_from=copy_from, status_code=400 if upload_error else 200)


@app.post("/receipts/templates/upload")
def upload_template(request: Request, csrf: str = Form(""), title: str = Form(""), copy_from: int = Form(0),
                    document: UploadFile = File(...)):
    protect(csrf)
    try:
        content, filename = uploaded(document)
        if Path(filename).suffix.lower() != ".xlsx":
            raise InputError("엑셀 양식은 XLSX 파일을 선택해 주세요.")
        label = checked(title, "양식 이름", 120) or Path(filename).stem[:120]
        book = open_template(content)
        try:
            with db() as connection:
                previous = (row_or_404(connection, "SELECT * FROM receipt_templates WHERE id=? AND ready=1", copy_from)
                            if copy_from else None)
                sheet, header = infer_layout(book, previous)
                _, start, end = suggested_range(book[sheet], header)
                proposed = propose_bindings(book[sheet], header, start, previous)
                digest = remember_file(connection, content)
                template_id = next_receipt_id(connection, "template")
                connection.execute(
                    "INSERT INTO receipt_templates(id,title,file_name,file_digest,sheet,header_row,start_row,end_row,mode,mapping,ready)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                    (template_id, label, filename, digest, sheet, header, start, end, previous["mode"] if previous else "receipt",
                     json.dumps(proposed, ensure_ascii=False)),
                )
            notice = ("일부 셀의 서식 정보가 없어 기본 서식으로 읽었습니다. 머리글과 항목 연결을 확인해 주세요."
                      if book.template_used_default_style else "머리글과 영수증 항목 연결을 확인해 주세요.")
        finally:
            book.close()
    except InputError as error:
        return template_index(request, upload_error=str(error), draft_title=title[:120], copy_from=copy_from)
    return redirect(f"/receipts/templates/{template_id}", notice)


@app.get("/receipts/templates/{template_id}")
def edit_template(request: Request, template_id: int, sheet: str = "", header_row: int = 0, start_row: int = 0):
    return template_editor(request, template_id, sheet, header_row, start_row)


def template_editor(request, template_id, sheet="", header_row=0, start_row=0, *, draft=None, error=""):
    from openpyxl.utils import get_column_letter

    with db() as connection:
        item = row_or_404(connection, "SELECT * FROM receipt_templates WHERE id=?", template_id)
        recent_fields = connection.execute("SELECT fields FROM receipts WHERE deleted_at='' AND verified=1 "
                                           "ORDER BY id DESC LIMIT 100").fetchall()
    try:
        book = template_book(item)
    except InputError as problem:
        return page(request, "receipt_template.html", active="receipts", item=item, unavailable=str(problem), status_code=400)
    try:
        worksheets = [worksheet.title for worksheet in book.worksheets]
        active_sheet = sheet or item["sheet"]
        header = header_row or item["header_row"]
        if active_sheet not in worksheets or not 1 <= header <= MAX_HEADER or not 0 <= start_row <= MAX_SHEET_ROW:
            if draft:
                active_sheet, header, start_row = item["sheet"], item["header_row"], 0
                draft = None
            else:
                raise InputError("시트, 머리글 행과 입력 시작행을 확인해 주세요.")
        same_header = active_sheet == item["sheet"] and header == item["header_row"]
        start_candidate = start_row or (item["start_row"] if same_header else 0)
        end_candidate = draft["end"] if draft else (item["end_row"] if same_header else 0)
        bottom, start, end = suggested_range(book[active_sheet], header, start_candidate, end_candidate)
        if start > MAX_SHEET_ROW:
            raise InputError("시트, 머리글 행과 입력 시작행을 확인해 주세요.")
        keep_empty = item["ready"] or not same_header or item["start_row"] > bottom
        columns = propose_bindings(book[active_sheet], header, start, item, allow_saved_position=same_header,
                                   keep_empty=keep_empty)
        if draft and len(columns) == len(draft["fields"]):
            for column, source in zip(columns, draft["fields"]):
                column["source"] = source[:60]
        for column in columns:
            column["letter"] = get_column_letter(column["col"])
    finally:
        book.close()
    names = set(ALIASES)
    names.update(field["name"] for row in recent_fields for field in decoded_fields(row["fields"]))
    return page(request, "receipt_template.html", active="receipts", item=item, worksheets=worksheets,
                active_sheet=active_sheet, header=header, header_end=bottom, start=start,
                columns=columns, fields=sorted(names), end=end, form_error=error,
                form_title=draft["title"] if draft else item["title"], form_mode=draft["mode"] if draft else item["mode"],
                status_code=400 if error else 200)


@app.post("/receipts/templates/{template_id}/save")
def save_template(request: Request, template_id: int, csrf: str = Form(""), title: str = Form(""), sheet: str = Form(...),
                  header_row: int = Form(...), start_row: int = Form(...), end_row: int | None = Form(None),
                  mode: str = Form(...), source_fields: list[str] = Form(default=[])):
    protect(csrf)
    try:
        if mode not in {"receipt", "item"}:
            raise InputError("한 행에 영수증 또는 품목을 넣을지 지정해 주세요.")
        with db() as connection:
            item = row_or_404(connection, "SELECT * FROM receipt_templates WHERE id=?", template_id)
            book = template_book(item)
            try:
                if sheet not in [worksheet.title for worksheet in book.worksheets]:
                    raise InputError("값을 입력할 시트를 선택해 주세요.")
                mapping = configure_bindings(book[sheet], header_row, start_row, end_row or 0, source_fields)
            finally:
                book.close()
            connection.execute("UPDATE receipt_templates SET title=?,sheet=?,header_row=?,start_row=?,end_row=?,"
                               "mode=?,mapping=?,ready=1 WHERE id=?",
                               (checked(title, "양식 이름", 120, required=True), sheet, header_row, start_row,
                                end_row or 0, mode, json.dumps(mapping, ensure_ascii=False), template_id))
    except InputError as error:
        draft = {"title": title[:120], "mode": mode, "fields": source_fields, "end": end_row or 0}
        return template_editor(request, template_id, sheet, header_row, start_row, draft=draft, error=str(error))
    return redirect("/receipts/templates", "양식 연결을 저장했습니다.")


@app.post("/receipts/templates/{template_id}/delete")
def delete_receipt_template(template_id: int, csrf: str = Form("")):
    protect(csrf)
    with STORAGE_LOCK:
        with db() as connection:
            item = row_or_404(connection, "SELECT file_digest FROM receipt_templates WHERE id=?", template_id)
            digest = item["file_digest"]
            connection.execute("UPDATE receipts SET template_id=NULL WHERE template_id=?", (template_id,))
            connection.execute("DELETE FROM receipt_templates WHERE id=?", (template_id,))
            unlinked = discard_unused_file(connection, digest)
        removed = not unlinked or remove_unlinked_upload(digest)
    notice = "엑셀 양식을 삭제했습니다." if removed else "양식은 삭제했지만 첨부 파일을 정리하지 못했습니다."
    return redirect("/receipts/templates", notice)


def template_output(template_id, scope, receipt_id):
    try:
        query = dict(parse_qsl(scope[:2500], max_num_fields=20))
    except ValueError as error:
        raise InputError("영수증 조회 조건을 확인해 주세요.") from error
    selection = ReceiptFilter.from_query(query)
    filters, args = selection.where(verified_only=True)
    if receipt_id:
        filters += " AND id=?"
        args.append(receipt_id)
    with db() as connection:
        template = row_or_404(connection, "SELECT * FROM receipt_templates WHERE id=? AND ready=1", template_id)
        records = connection.execute(f"SELECT * FROM receipts {filters} {ORDER}", args).fetchall()
    rows, skipped = prepare_rows(template, records)
    return template, rows, skipped, selection


@app.get("/receipts/template-preview")
def preview_template(request: Request, template_id: int, scope: str = "", receipt_id: int = 0):
    item, rows, skipped, selection = template_output(template_id, scope, receipt_id)
    book = template_book(item)
    try:
        plan = sheet_plan(book, item, rows)
    finally:
        book.close()
    query = urlencode({"template_id": template_id, "scope": selection.query(), "receipt_id": receipt_id})
    return page(request, "receipt_template_preview.html", active="receipts", item=item, columns=bindings(item),
                rows=list(zip(plan.positions[:10], rows[:10])), total=len(rows), skipped=skipped,
                clears_existing=bool(plan.input_cells), total_addresses=sorted(plan.totals), query=query)


@app.get("/receipts/template.xlsx")
def export_template(template_id: int, scope: str = "", receipt_id: int = 0):
    item, rows, _, _ = template_output(template_id, scope, receipt_id)
    book = template_book(item)
    try:
        data = fill_workbook(book, item, rows)
    finally:
        book.close()
    return workbook_response(data, f"{item['title']}_{date.today().isoformat()}.xlsx")


@app.post("/receipts/upload")
def upload_receipt(csrf: str = Form(""), document: UploadFile = File(...), template_id: int = Form(0)):
    protect(csrf)
    content, filename = uploaded(document)
    if Path(filename).suffix.lower() != ".pdf" or not content.startswith(b"%PDF-"):
        raise InputError("영수증은 PDF 파일을 선택해 주세요.")
    try:
        pdf_pages(content)
    except Exception as error:
        raise InputError("손상되거나 암호가 있는 PDF 또는 12쪽을 넘는 PDF는 등록할 수 없습니다.") from error
    with db() as connection:
        if template_id:
            row_or_404(connection, "SELECT id FROM receipt_templates WHERE id=? AND ready=1", template_id)
        digest = remember_file(connection, content)
        existing = connection.execute("SELECT id,deleted_at FROM receipts WHERE file_digest=? "
                                      "ORDER BY deleted_at <> '', source_page, id LIMIT 1", (digest,)).fetchone()
        if existing:
            if existing["deleted_at"]:
                return redirect(f"/receipts/{existing['id']}", "같은 PDF가 휴지통에 있습니다. 필요하면 복원하세요.")
            return redirect(f"/receipts/{existing['id']}", "같은 PDF가 이미 등록되어 기존 기록을 열었습니다.")
        new_id = next_receipt_id(connection, "receipt")
        connection.execute(
            "INSERT INTO receipts(id,title,added_day,category,memo,fields,file_digest,file_name,ocr_text,status,verified,template_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,0,?)",
            (new_id, Path(filename).stem[:160], date.today().isoformat(), "", "", "[]", digest, filename, "", "new", template_id or None),
        )
    return redirect(f"/receipts/{new_id}", "영수증 원본을 등록했습니다.")


@app.get("/receipts/{receipt_id}")
def review_receipt(request: Request, receipt_id: int, sheet: int = 0):
    with db() as connection:
        item = row_or_404(connection, "SELECT * FROM receipts WHERE id=?", receipt_id)
        categories = connection.execute("SELECT DISTINCT category FROM receipts WHERE category<>'' AND deleted_at='' "
                                        "ORDER BY category").fetchall()
        templates = ready_templates(connection)
        template = (connection.execute("SELECT * FROM receipt_templates WHERE ready=1 AND id=?",
                                       (item["template_id"],)).fetchone() if item["template_id"] else None)
        related = (connection.execute("SELECT id,title,source_page,verified FROM receipts WHERE file_digest=? "
                                      "AND deleted_at='' ORDER BY source_page,id", (item["file_digest"],)).fetchall()
                   if item["source_page"] else [])
    if item["deleted_at"]:
        return page(request, "receipt_deleted.html", active="receipts", item=item)
    with receipt_document(item["file_digest"]) as document:
        sheets = document.page_count
    days, types, candidate_fields = suggestions(item["ocr_text"])
    saved_fields = decoded_fields(item["fields"])
    needs_details = not has_detail(saved_fields)
    filled_fields = candidate_fields if needs_details else []
    auto_day = days[0] if needs_details and not item["document_day"] and len(days) == 1 else ""
    auto_category = types[0] if needs_details and not item["category"] and len(types) == 1 else ""
    filled = bool(filled_fields or auto_day or auto_category)
    fields = review_slots(template, filled_fields or saved_fields) if template else filled_fields or saved_fields
    return page(request, "receipt.html", active="receipts", item=item, fields=fields, templates=templates,
                categories=categories, sheet=max(1, min(item["source_page"] or sheet, sheets)), sheets=sheets,
                related=related,
                candidate_days=[] if auto_day else days, candidate_types=[] if auto_category else types,
                candidate_fields=[] if filled_fields else candidate_fields, filled=filled,
                draft_day=item["document_day"] or auto_day, draft_category=item["category"] or auto_category)


@app.get("/receipts/{receipt_id}/original")
def receipt_file(receipt_id: int):
    with db() as connection:
        item = row_or_404(connection, "SELECT file_digest,file_name FROM receipts WHERE id=?", receipt_id)
    return serve_file(item["file_digest"], item["file_name"], pdf=True)


def receipt_document(digest):
    import pymupdf

    path = data_paths().uploads / digest
    try:
        return pymupdf.open(stream=path.read_bytes(), filetype="pdf")
    except (OSError, RuntimeError) as error:
        raise HTTPException(404, "보관된 PDF 원본을 열 수 없습니다.") from error


@app.get("/receipts/{receipt_id}/preview/{sheet}")
def receipt_preview(receipt_id: int, sheet: int, full: bool = False):
    import pymupdf

    with db() as connection:
        item = row_or_404(connection, "SELECT file_digest,source_page,source_box FROM receipts WHERE id=?", receipt_id)
    with receipt_document(item["file_digest"]) as document:
        if not 1 <= sheet <= document.page_count:
            raise HTTPException(404, "요청한 PDF 쪽을 찾을 수 없습니다.")
        sheet_page = document[sheet - 1]
        clip = (region_rect(sheet_page, tuple(map(int, item["source_box"].split(","))))
                if not full and item["source_page"] == sheet else sheet_page.rect)
        scale = min(2.5, 1400 / max(clip.width, clip.height))
        preview = sheet_page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip)
        return Response(preview.tobytes("png"), media_type="image/png")


@app.get("/receipts/{receipt_id}/split")
def receipt_split_editor(request: Request, receipt_id: int, sheet: int = 0):
    with db() as connection:
        item = row_or_404(connection, "SELECT * FROM receipts WHERE id=? AND deleted_at=''", receipt_id)
        with receipt_document(item["file_digest"]) as document:
            sheets = document.page_count
        sheet = max(1, min(sheet or item["source_page"], sheets))
        existing = connection.execute("SELECT id,source_box,deleted_at FROM receipts WHERE file_digest=? "
                                      "AND source_page=? ORDER BY id", (item["file_digest"], sheet)).fetchall()
    return page(request, "receipt_split.html", active="receipts", item=item, sheet=sheet, sheets=sheets,
                existing=existing, limit=MAX_SPLIT_REGIONS, minimum=1 if item["source_page"] else 2)


def parse_receipt_regions(left, top, right, bottom):
    if not (len(left) == len(top) == len(right) == len(bottom) <= MAX_SPLIT_REGIONS):
        raise InputError("한 번에 나눌 영수증 영역 수를 확인해 주세요.")
    regions = []
    for percentages in zip(left, top, right, bottom):
        if not all(0 <= value <= 100 for value in percentages):
            raise InputError("영수증 영역의 위치는 0~100%에서 지정해 주세요.")
        x0, y0, x1, y1 = (round(value * 10) for value in percentages)
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000 and x1 - x0 >= 20 and y1 - y0 >= 20):
            raise InputError("영수증마다 가로와 세로가 2% 이상인 영역을 선택해 주세요.")
        regions.append(f"{x0},{y0},{x1},{y1}")
    if len(set(regions)) != len(regions):
        raise InputError("같은 영역을 두 번 선택했습니다.")
    return regions


@app.post("/receipts/{receipt_id}/split")
def split_receipts(receipt_id: int, sheet: int = Form(...), csrf: str = Form(""),
                   left: list[float] = Form(default=[]), top: list[float] = Form(default=[]),
                   right: list[float] = Form(default=[]), bottom: list[float] = Form(default=[]),
                   source_box: str = Form("")):
    protect(csrf)
    regions = parse_receipt_regions(left, top, right, bottom)
    with db() as connection:
        item = row_or_404(connection, "SELECT * FROM receipts WHERE id=? AND deleted_at=''", receipt_id)
        if item["source_box"] != source_box:
            return redirect(f"/receipts/{receipt_id}/split?sheet={sheet}", "페이지를 다시 불러왔습니다. 저장된 영역을 확인해 주세요.")
        first_split = not item["source_page"]
        if len(regions) < (2 if first_split else 1):
            raise InputError("처음 나눌 때는 영수증 영역을 두 개 이상 선택해 주세요." if first_split
                             else "추가할 영수증 영역을 선택해 주세요.")
        with receipt_document(item["file_digest"]) as document:
            if not 1 <= sheet <= document.page_count:
                raise InputError("나눌 PDF 쪽을 확인해 주세요.")
        records = connection.execute("SELECT source_box FROM receipts WHERE file_digest=? AND source_page=?",
                                     (item["file_digest"], sheet)).fetchall()
        if set(regions).intersection(record["source_box"] for record in records):
            raise InputError("이미 저장했거나 휴지통에 있는 영역입니다. 다른 영역을 선택해 주세요.")
        target = receipt_id
        if first_split:
            connection.execute("UPDATE receipts SET source_page=?,source_box=?,ocr_text='',status='new',verified=0 WHERE id=?",
                               (sheet, regions[0], receipt_id))
        for number, box in enumerate(regions[1:] if first_split else regions, start=len(records) + (2 if first_split else 1)):
            title = f"{Path(item['file_name']).stem[:137]} · {sheet}쪽 영수증 {number}"
            new_id = next_receipt_id(connection, "receipt")
            connection.execute(
                "INSERT INTO receipts(id,title,added_day,category,memo,fields,file_digest,file_name,ocr_text,status,verified,"
                "template_id,source_page,source_box) VALUES(?,?,?, '', '', '[]', ?, ?, '', 'new', 0, ?, ?, ?)",
                (new_id, title, item["added_day"], item["file_digest"], item["file_name"], item["template_id"], sheet, box),
            )
            if not first_split and target == receipt_id:
                target = new_id
    return redirect(f"/receipts/{target}", f"영수증 영역 {len(regions)}개를 저장했습니다. 각 영역을 따로 검수해 주세요.")


def serve_file(digest, filename, *, pdf=False):
    path = data_paths().uploads / digest
    if not path.is_file():
        raise HTTPException(404, "첨부 파일이 없습니다. 검증된 백업을 확인해 주세요.")
    return FileResponse(path, filename=filename, media_type="application/pdf" if pdf else "application/octet-stream",
                        content_disposition_type="inline" if pdf else "attachment")


@app.post("/receipts/{receipt_id}/analyze")
def analyze_receipt(receipt_id: int, csrf: str = Form("")):
    protect(csrf)
    if WEB_MODE:
        return redirect(f"/receipts/{receipt_id}", "PaddleOCR는 Windows 실행본에서 사용할 수 있습니다.")
    return workflow_ocr(receipt_id)


def workflow_ocr(receipt_id):
    url = f"/receipts/{receipt_id}"
    if not OCR_LOCK.acquire(blocking=False):
        return redirect(url, "다른 영수증을 분석하고 있습니다. 잠시 후 다시 시도해 주세요.")
    try:
        with db() as connection:
            item = row_or_404(connection, "SELECT file_digest,source_page,source_box FROM receipts WHERE id=? AND deleted_at=''", receipt_id)
        message = perform_ocr(data_paths().uploads / item["file_digest"], item["source_page"], item["source_box"])
        with db() as connection:
            current = row_or_404(connection, "SELECT file_digest,source_page,source_box FROM receipts WHERE id=? AND deleted_at=''", receipt_id)
            if tuple(current) != tuple(item):
                return redirect(url, "영수증 영역이 변경되었습니다. 현재 영역을 다시 읽어 주세요.")
            if message.get("text"):
                connection.execute("UPDATE receipts SET ocr_text=?,status='read' WHERE id=? AND deleted_at=''",
                                   (message["text"], receipt_id))
            else:
                connection.execute("UPDATE receipts SET status=? WHERE id=? AND deleted_at=''",
                                   ("failed" if message.get("error") else "empty", receipt_id))
        if message.get("error"):
            LOG.warning("PaddleOCR failed: %s", message["error"])
            return redirect(url, "PaddleOCR를 완료하지 못했습니다. 다시 시도하거나 원본을 보고 기록하세요.")
        if not message["text"]:
            return redirect(url, "읽어낸 글자가 없습니다. 원본을 보고 직접 기록할 수 있습니다.")
        return redirect(url, "인식 결과와 채워진 항목을 원본과 대조해 주세요.")
    finally:
        OCR_LOCK.release()


def perform_ocr(path, page_number=0, source_box=""):
    if not path.is_file():
        return {"error": "original missing"}
    try:
        command = [sys.executable, "-B", str(ROOT / "ocr.py"), str(path)]
        if page_number:
            command.extend((str(page_number), source_box))
        result = subprocess.run(
            command, cwd=ROOT,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=300,
            encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in reversed(result.stdout.splitlines()):
            if line.startswith(RESULT_PREFIX):
                return json.loads(line[len(RESULT_PREFIX):])
        return {"error": (result.stderr.strip() or f"worker exit code {result.returncode}")[-600:]}
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:
        return {"error": type(error).__name__}


@app.post("/receipts/{receipt_id}/save")
def save_receipt(receipt_id: int, csrf: str = Form(""), title: str = Form(""),
                 category: str = Form(""), memo: str = Form(""), verify: str = Form(""),
                 document_day: str = Form(""), document_day_input: str = Form(""),
                 field_name: list[str] = Form(default=[]), field_value: list[str] = Form(default=[]),
                 template_id: int | None = Form(None), source_box: str | None = Form(None)):
    protect(csrf)
    if len(field_name) != len(field_value) or len(field_name) > FIELD_LIMIT:
        raise InputError(f"저장할 영수증 항목은 최대 {FIELD_LIMIT}개입니다.")
    fields = []
    for label, value in zip(field_name, field_value):
        label, value = checked(label, "항목 이름", 60), checked(value, "항목 값", 1000)
        if value and not label:
            raise InputError("값을 적은 항목에 이름을 입력해 주세요.")
        if label or value:
            fields.append({"name": label, "value": value})
    with db() as connection:
        previous = row_or_404(connection, "SELECT * FROM receipts WHERE id=? AND deleted_at=''", receipt_id)
        if source_box is not None and source_box != (previous["source_box"] or "0"):
            raise InputError("영수증 영역이 변경되었습니다. 검수 화면을 새로 열고 다시 저장해 주세요.")
        if template_id is None:
            template_id = previous["template_id"]
        elif template_id:
            row_or_404(connection, "SELECT id FROM receipt_templates WHERE id=? AND ready=1", template_id)
        if not document_day_input and not document_day:
            document_day = previous["document_day"] or saved_receipt_day(fields)
        elif document_day:
            document_day = parse_document_day(document_day).isoformat()
        connection.execute("UPDATE receipts SET title=?,category=?,memo=?,fields=?,verified=?,document_day=?,template_id=? WHERE id=?",
                           (checked(title, "영수증 제목", 160) or previous["title"], checked(category, "분류", 80),
                            checked(memo, "메모", 12000), json.dumps(fields, ensure_ascii=False), int(verify == "yes"),
                            document_day, template_id or None, receipt_id))
    return redirect(f"/receipts/{receipt_id}", "영수증을 확인했습니다." if verify == "yes" else "영수증 메모를 저장했습니다.")


@app.post("/receipts/{receipt_id}/delete")
def delete_receipt(receipt_id: int, csrf: str = Form("")):
    protect(csrf)
    with db() as connection:
        row_or_404(connection, "SELECT id FROM receipts WHERE id=?", receipt_id)
        connection.execute("UPDATE receipts SET deleted_at=? WHERE id=? AND deleted_at=''",
                           (datetime.now().isoformat(timespec="seconds"), receipt_id))
    return redirect("/receipts", "영수증을 휴지통으로 옮겼습니다.")


@app.post("/receipts/{receipt_id}/restore")
def restore_receipt(receipt_id: int, csrf: str = Form("")):
    protect(csrf)
    with db() as connection:
        row_or_404(connection, "SELECT id FROM receipts WHERE id=?", receipt_id)
        connection.execute("UPDATE receipts SET deleted_at='' WHERE id=?", (receipt_id,))
    return redirect(f"/receipts/{receipt_id}", "영수증을 복원했습니다.")


@app.post("/receipts/{receipt_id}/purge")
def purge_receipt(receipt_id: int, csrf: str = Form("")):
    protect(csrf)
    if not OCR_LOCK.acquire(blocking=False):
        return redirect(f"/receipts/{receipt_id}", "영수증 글자를 읽고 있습니다. 분석이 끝난 뒤 삭제해 주세요.")
    try:
        with STORAGE_LOCK:
            with db() as connection:
                item = row_or_404(connection, "SELECT file_digest FROM receipts WHERE id=? AND deleted_at<>''", receipt_id)
                digest = item["file_digest"]
                connection.execute("DELETE FROM receipts WHERE id=?", (receipt_id,))
                unlinked = discard_unused_file(connection, digest)
            removed = not unlinked or remove_unlinked_upload(digest)
    finally:
        OCR_LOCK.release()
    notice = "영수증을 영구 삭제했습니다." if removed else "영수증은 삭제했지만 PDF 파일을 정리하지 못했습니다."
    return redirect("/receipts?trash=1", notice)


@app.get("/settings")
def settings(request: Request):
    return page(request, "settings.html", active="settings")


@app.post("/settings/backup")
def backup(csrf: str = Form("")):
    protect(csrf)
    archive = make_backup()
    cleanup = BackgroundTask(archive.unlink, missing_ok=True) if WEB_MODE else None
    return FileResponse(archive, filename=archive.name, media_type="application/zip", background=cleanup)


@app.post("/settings/restore")
def restore(csrf: str = Form(""), confirm: str = Form(""), archive: UploadFile = File(...)):
    protect(csrf)
    if confirm != "yes":
        raise InputError("현재 기록을 교체한다는 내용을 확인해 주세요.")
    if not OCR_LOCK.acquire(blocking=False):
        raise InputError("영수증 분석이 끝난 뒤 다시 복원해 주세요.")
    try:
        previous = restore_backup(archive.file)
    finally:
        OCR_LOCK.release()
    if WEB_MODE:
        (data_paths().backups / previous).unlink(missing_ok=True)
        return redirect("/settings", "웹 체험 자료를 복원했습니다.")
    return redirect("/settings", f"복원했습니다. 복원 직전 백업은 {previous}입니다.")

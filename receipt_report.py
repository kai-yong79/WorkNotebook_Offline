from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from urllib.parse import urlencode
import calendar
import re

from receipt_fields import decoded_fields, field_key, has_detail, monetary_field, suggestions
from storage import InputError

PAGE_SIZE = 20
ORDER = "ORDER BY document_day DESC, added_day DESC, id DESC"
EXCEL_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
WON = re.compile(r"\s*(-?)\s*(?:₩|KRW\s*)?(\d{1,15}|\d{1,3}(?:,\d{3}){1,4})\s*(?:원|KRW)?\s*\Z", re.I)
EXCEL_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
SHEET_INVALID = re.compile(r"[\[\]:*?/\\\x00-\x1f\ufffe\uffff]")
COMMON_HEADERS = ("영수증 날짜", "영수증 종류", "제목", "메모", "원본 파일", "등록일")
RAW_CHUNK = 30000


def parse_document_day(value):
    try:
        result = date.fromisoformat(value)
        if value != result.isoformat() or not 1901 <= result.year <= 9998:
            raise ValueError
    except ValueError as exc:
        raise InputError("날짜는 YYYY-MM-DD 형식으로 입력해 주세요.") from exc
    return result


@dataclass(frozen=True)
class ReceiptFilter:
    q: str = ""
    category: str = ""
    month: str = ""
    from_day: str = ""
    to_day: str = ""
    no_date: bool = False
    pending: bool = False
    trash: bool = False

    @classmethod
    def from_query(cls, params):
        month = params.get("month", "").strip()
        first = params.get("from_day", "").strip()
        last = params.get("to_day", "").strip()
        no_date = params.get("no_date") == "1"
        if month:
            parse_document_day(month + "-01")
        if first:
            parse_document_day(first)
        if last:
            parse_document_day(last)
        if first and last and first > last:
            raise InputError("시작일을 종료일 이전으로 지정해 주세요.")
        if first or last:
            month = ""
        if no_date:
            month = first = last = ""
        return cls(params.get("q", "").strip()[:150], params.get("category", "").strip()[:80],
                   month, first, last, no_date, params.get("pending") == "1", params.get("trash") == "1")

    def query(self, **override):
        params = {"q": self.q, "category": self.category, "month": self.month, "from_day": self.from_day,
                  "to_day": self.to_day, "no_date": "1" if self.no_date else "", "pending": "1" if self.pending else "",
                  "trash": "1" if self.trash else ""}
        params.update(override)
        return urlencode({key: val for key, val in params.items() if val})

    def where(self, *, verified_only=False):
        visibility = "deleted_at <> ''" if self.trash and not verified_only else "deleted_at = ''"
        conditions, args = [visibility], []
        if self.trash and verified_only:
            conditions.append("0")
        if self.q:
            word = self.q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            keys = ("title", "category", "memo", "fields", "file_name", "document_day")
            conditions.append("(" + " OR ".join(f"{key} LIKE ? ESCAPE '\\'" for key in keys) + ")")
            args.extend([f"%{word}%"] * len(keys))
        if self.category:
            conditions.append("category = ?")
            args.append(self.category)
        if self.no_date:
            conditions.append("document_day = ''")
        elif self.month:
            first = parse_document_day(self.month + "-01")
            last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
            conditions.append("document_day BETWEEN ? AND ?")
            args.extend((first.isoformat(), last.isoformat()))
        elif self.from_day or self.to_day:
            conditions.append("document_day <> ''")
            if self.from_day:
                conditions.append("document_day >= ?")
                args.append(self.from_day)
            if self.to_day:
                conditions.append("document_day <= ?")
                args.append(self.to_day)
        if self.pending:
            conditions.append("verified = 0")
        if verified_only:
            conditions.append("verified = 1")
        return ("WHERE " + " AND ".join(conditions) if conditions else ""), args


def text_cell(value):
    return EXCEL_CONTROL.sub("", str(value))[:32767]


def custom_value(name, values):
    if len(values) == 1 and monetary_field(name) and (match := WON.fullmatch(values[0])):
        sign, digits = match.groups()
        return int(sign + digits.replace(",", ""))
    return "\n".join(values)


def reference_fields(text):
    days, types, fields = suggestions(text)
    details = defaultdict(list)
    if days:
        details["영수증 날짜"].extend(days)
    if types:
        details["영수증 종류"].extend(types)
    for field in fields:
        details[field["name"]].append(field["value"])
    return {f"{name} (인식 후보)": "\n".join(values) for name, values in details.items()}


def tab_name(category, used):
    base = SHEET_INVALID.sub(" ", category).strip(" '") or "미분류"
    if base.casefold() == "history":
        base = "영수증 " + base
    for index in range(1, len(used) + 2):
        suffix = f" ({index})" if index > 1 else ""
        result = base[:31 - len(suffix)].rstrip(" '") + suffix
        if result.casefold() not in used:
            used.add(result.casefold())
            return result


def write_typed(cell, value):
    if isinstance(value, str):
        cell.value = text_cell(value)
        cell.data_type = "s"
    else:
        cell.value = value
        if isinstance(value, date):
            cell.number_format = "yyyy-mm-dd"
        elif isinstance(value, int):
            cell.number_format = "#,##0;[Red]-#,##0"


def receipt_sheet(sheet, rows):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    names = {}
    grouped_fields = []
    reference_names = {}
    chunk_count = 0
    for row in rows:
        values = defaultdict(list)
        confirmed = decoded_fields(row["fields"])
        for field in confirmed:
            key = field_key(field["name"])
            if not key:
                continue
            names.setdefault(key, field["name"])
            values[key].append(field["value"])
        text = row["ocr_text"] if "ocr_text" in row.keys() else ""
        details = reference_fields(text) if text and not has_detail(confirmed) else {}
        for label in details:
            reference_names.setdefault(label, None)
        raw = [text[offset:offset + RAW_CHUNK] for offset in range(0, len(text), RAW_CHUNK)]
        chunk_count = max(chunk_count, len(raw))
        grouped_fields.append((values, details, raw))
    if len(names) + len(COMMON_HEADERS) + len(reference_names) + chunk_count > 16384:
        raise InputError("종류 안의 항목 수가 Excel 한도를 넘습니다. 조회 기간을 줄여 주세요.")
    raw_headers = ["PaddleOCR 인식 원문 (참고)"
                   + (f" {number}" if number > 1 else "") for number in range(1, chunk_count + 1)]
    base_names = {field_key(label) for label in (*COMMON_HEADERS, *reference_names, *raw_headers)}
    labels = [f"{name} (항목)" if field_key(name) in base_names else name for name in names.values()]
    for column, label in enumerate([*COMMON_HEADERS, *labels, *reference_names, *raw_headers], 1):
        cell = sheet.cell(1, column)
        write_typed(cell, label)
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="245942")
        sheet.column_dimensions[get_column_letter(column)].width = (
            (17, 18, 27, 39, 28, 17)[column - 1] if column <= len(COMMON_HEADERS)
            else 54 if label in raw_headers else max(16, min(30, len(label) * 2 + 4))
        )
    for row_number, (row, (fields, references, raw)) in enumerate(zip(rows, grouped_fields), 2):
        document_day = date.fromisoformat(row["document_day"]) if row["document_day"] else None
        values = [document_day, row["category"] or "미분류", row["title"], row["memo"], row["file_name"],
                  date.fromisoformat(row["added_day"])]
        values.extend(custom_value(names[key], fields[key]) if key in fields else None for key in names)
        values.extend(references.get(label) for label in reference_names)
        values.extend(raw)
        if raw and not any(value and any(part.strip() for part in value) for value in fields.values()):
            sheet.row_dimensions[row_number].height = min(138, 19 * max(2, raw[0].count("\n") + 1))
        for column, value in enumerate(values, 1):
            if value is not None:
                cell = sheet.cell(row_number, column)
                write_typed(cell, value)
                cell.alignment = Alignment(vertical="top", wrap_text=isinstance(value, str) and len(value) > 20)
    sheet.auto_filter.ref = sheet.dimensions
    sheet.freeze_panes = "C2"


def make_excel(rows):
    from openpyxl import Workbook

    groups = {}
    for row in rows:
        groups.setdefault(row["category"], []).append(row)
    if not groups:
        raise InputError("이 조회 조건에 엑셀로 내려받을 검수 완료 영수증이 없습니다.")
    book = Workbook()
    book.remove(book.active)
    used = set()
    for category, group in groups.items():
        if len(group) > 1048575:
            raise InputError("영수증 건수가 Excel 한도를 넘습니다. 조회 기간을 줄여 주세요.")
        receipt_sheet(book.create_sheet(tab_name(category, used)), group)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()

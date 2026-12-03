from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO
from zipfile import BadZipFile, ZipFile
import json
import logging
import re

from openpyxl.cell.cell import Cell, MergedCell
from openpyxl.reader.excel import ExcelReader
from openpyxl.styles.cell_style import StyleArray
from openpyxl.utils import get_column_letter
from openpyxl.utils.indexed_list import IndexedList

from receipt_fields import FIELD_LIMIT, decoded_fields, field_key
from receipt_report import custom_value, write_typed
from storage import InputError, data_paths

LOG = logging.getLogger("notebook")
TEMPLATE_LIMIT = 10 * 1024 * 1024
MAX_HEADER = 100
MAX_COLUMNS = 128
MAX_DATA_ROWS = 5000
MAX_SHEET_ROW = 1048576
TOTAL_LABELS = {"합계", "소계", "총계", "total"}
AGGREGATE_FORMULA = re.compile(r"\b(?:SUM|SUBTOTAL|AGGREGATE)\s*\(", re.I)
FORMULA_RANGE = re.compile(r"\$?[A-Z]{1,3}\$?([0-9]+)\s*:\s*\$?[A-Z]{1,3}\$?([0-9]+)", re.I)
LOCAL_RANGE = re.compile(r"(?P<left>\$?[A-Z]{1,3})(?P<abs_left>\$?)(?P<first>\d+)"
                         r"(?P<gap>\s*:\s*)(?P<right>\$?[A-Z]{1,3})(?P<abs_right>\$?)(?P<last>\d+)", re.I)
SINGLE_SUM = re.compile(r"(=\s*SUM\s*\(\s*)([^()]+?)(\s*\)\s*)\Z", re.I)
CORE = {
    "영수증 날짜": "document_day", "영수증 종류": "category", "제목": "title", "메모": "memo",
    "원본 파일": "file_name", "등록일": "added_day",
}
ALIASES = {
    "영수증 날짜": ("사용일", "사용일자", "사용 날짜", "거래일", "거래일자", "거래일시", "결제일", "결제일자", "승인일", "승인일자", "이용일", "이용일자", "구매일", "구매일자", "급유일시", "주유일시", "급유일", "주유일", "일자", "날짜", "date", "receipt date", "거래 날짜"),
    "영수증 종류": ("종류", "분류", "카테고리", "category"),
    "제목": ("영수증 제목", "title"),
    "메모": ("비고", "적요", "memo"),
    "원본 파일": ("파일명", "영수증 파일", "원본 파일명"),
    "등록일": ("등록일자", "입력일"),
    "결제금액": ("결제액", "승인금액", "승인액", "거래금액", "지출금액", "지출액", "사용금액", "사용금액(원)", "주유금액", "결제합계", "총결제금액", "총액", "총금액", "합계금액", "합계", "total", "grand total", "total amount"),
    "가맹점": ("상호", "상호명", "가맹점명", "업체명", "구매처", "거래처", "사용처", "판매처", "merchant"),
    "품목": ("품명", "품목명", "상품", "상품명", "메뉴", "물품명", "item", "description"),
    "수량": ("qty", "quantity"),
    "단가": ("unit price",),
    "금액": ("판매금액", "amount"),
    "공급가액": ("공급금액", "공급액", "subtotal"),
    "부가세": ("부가가치세", "세액", "tax"),
    "승인번호": ("카드승인번호", "결제승인번호"),
    "사업자등록번호": ("사업자번호", "사업자 등록 번호"),
    "차량번호": (),
    "유종": ("유종(油種)", "급유 종류"),
    "주유량": ("주유량(ℓ)", "주유량(L)", "급유량"),
    "소속": (),
    "성명": ("이름",),
}
CANONICAL = {field_key(word): name for name, alternatives in ALIASES.items() for word in (name, *alternatives)}
LINE_FIELDS = {"품목", "수량", "단가", "금액"}
INDEXED_ITEM = re.compile(r"^(.+?)\s+([1-9]\d*)$")


def canonical_label(name):
    return CANONICAL.get(field_key(name), name.strip())


class _WorksheetStyles(IndexedList):
    used_default = False

    def __getitem__(self, index):
        if isinstance(index, int) and not 0 <= index < len(self):
            self.used_default = True
            index = 0
        return super().__getitem__(index)


class _TemplateReader(ExcelReader):
    def read_worksheets(self):
        # Some XLSX files refer to a style that is missing from their own style table.
        original = self.wb._cell_styles
        if not original:
            original.append(StyleArray())
        worksheet_styles = _WorksheetStyles(original)
        self.wb._cell_styles = worksheet_styles
        try:
            super().read_worksheets()
        finally:
            self.wb._cell_styles = original
        self.wb.template_used_default_style = worksheet_styles.used_default


def open_template(contents):
    from openpyxl.utils.exceptions import InvalidFileException

    if not 0 < len(contents) <= TEMPLATE_LIMIT:
        raise InputError("엑셀 양식은 10MB 이하의 XLSX 파일이어야 합니다.")
    try:
        with ZipFile(BytesIO(contents)) as archive:
            members = archive.infolist()
            filenames = [entry.filename.casefold() for entry in members]
            if (len(filenames) != len(set(filenames)) or len(filenames) > 4000
                    or sum(entry.file_size for entry in members) > 64 * 1024 * 1024
                    or "[content_types].xml" not in filenames):
                raise InputError("XLSX 양식의 구조나 파일 용량을 확인해 주세요.")
            if any(name.startswith(("xl/externallinks/", "xl/embeddings/", "xl/activex/"))
                   or "vbaproject" in name for name in filenames):
                raise InputError("매크로·외부 통합문서 연결·포함 개체가 있는 양식은 열 수 없습니다.")
        reader = _TemplateReader(BytesIO(contents), keep_links=False)
        try:
            reader.read()
            return reader.wb
        finally:
            reader.archive.close()
    except InputError:
        raise
    except (BadZipFile, InvalidFileException, KeyError, IndexError, AttributeError, OverflowError,
            ValueError, RuntimeError, TypeError, OSError, SyntaxError) as error:
        LOG.warning("Receipt template workbook could not be read (%s)", type(error).__name__)
        raise InputError("XLSX 양식을 읽을 수 없습니다. Excel 또는 한셀에서 다른 이름으로 새 XLSX 파일을 저장해 다시 올려 주세요.") from error


def header_end(sheet, row):
    if not 1 <= row <= MAX_HEADER:
        raise InputError(f"머리글은 1~{MAX_HEADER}행에서 지정해 주세요.")
    return max((span.max_row for span in sheet.merged_cells.ranges
                if span.min_row == row and span.min_col <= MAX_COLUMNS), default=row)


def headers_at(sheet, row):
    bottom = min(header_end(sheet, row), MAX_HEADER)
    headers = []
    for col in range(1, min(sheet.max_column, MAX_COLUMNS) + 1):
        for level in range(bottom, row - 1, -1):
            cell = sheet.cell(level, col)
            if isinstance(cell.value, str) and cell.data_type == "s" and cell.value.strip():
                headers.append((col, " ".join(cell.value.split())[:160]))
                break
    return headers


def infer_layout(book, previous=None):
    reference = {field_key(item["header"]) for item in mapping_entries(previous)}
    scan = [sheet.title for sheet in book.worksheets]
    if not scan:
        raise InputError("값을 입력할 수 있는 워크시트가 없습니다.")
    if book.active is not None and book.active.title in scan:
        scan.remove(book.active.title)
        scan.insert(0, book.active.title)
    if previous and previous["sheet"] in scan:
        scan.remove(previous["sheet"])
        scan.insert(0, previous["sheet"])
    result = (scan[0], 1)
    best = -1
    for name in scan:
        sheet = book[name]
        for row in range(1, min(MAX_HEADER, sheet.max_row, 40) + 1):
            headers = headers_at(sheet, row)
            recognized = sum(field_key(label) in CANONICAL for _, label in headers)
            matching = sum(field_key(label) in reference for _, label in headers)
            score = 100 * matching + 15 * recognized + (min(len(headers), 12) if len(headers) > 1 else 0)
            if score > best:
                best = score
                result = (name, row)
    return result


def mapping_entries(template):
    return json.loads(template["mapping"]) if template is not None else []


def bindings(template):
    return [item for item in mapping_entries(template) if item["source"]]


def template_book(template):
    try:
        return open_template((data_paths().uploads / template["file_digest"]).read_bytes())
    except OSError as error:
        raise InputError("저장된 양식 파일을 열 수 없습니다.") from error


def propose_bindings(sheet, header_row, start_row, previous, *, allow_saved_position=False, keep_empty=True):
    headers = headers_at(sheet, header_row)
    counts = Counter(field_key(label) for _, label in headers)
    old = defaultdict(list)
    for item in mapping_entries(previous):
        if keep_empty or item["source"]:
            old[field_key(item["header"])].append(item)
    result = []
    for col, label in headers:
        key = field_key(label)
        cell = sheet.cell(start_row, col)
        source = CANONICAL.get(key, "")
        matches = old[key]
        if counts[key] == 1 and len(matches) == 1:
            source = matches[0]["source"]
        elif allow_saved_position:
            source = next((item["source"] for item in matches if item["col"] == col), source)
        if cell.data_type == "f" or isinstance(cell, MergedCell):
            source = ""
        result.append({"col": col, "header": label, "source": source})
    return result


def configure_bindings(sheet, header_row, start_row, end_row, source_fields):
    headers = headers_at(sheet, header_row)
    bottom = header_end(sheet, header_row)
    if not bottom < start_row <= MAX_SHEET_ROW:
        raise InputError(f"머리글은 {bottom}행까지입니다. 입력 시작행을 {bottom + 1}행 이후로 지정해 주세요.")
    if end_row and not start_row <= end_row <= MAX_SHEET_ROW:
        raise InputError("마지막 입력행은 시작행과 같거나 뒤여야 합니다.")
    footer = total_row(sheet, bottom)
    if footer and (start_row >= footer or end_row >= footer):
        raise InputError(f"{footer}행에 합계가 있습니다. 입력 범위는 그 위에 지정해 주세요.")
    if len(headers) != len(source_fields):
        raise InputError("머리글을 다시 불러온 뒤 항목을 연결해 주세요.")
    result = []
    for (col, label), source in zip(headers, source_fields):
        source = source.strip()
        if len(source) > 60:
            raise InputError("영수증 항목 이름은 60자까지 입력할 수 있습니다.")
        if source:
            cell = sheet.cell(start_row, col)
            if cell.data_type == "f":
                raise InputError(f"{cell.coordinate}는 양식의 수식 칸입니다. 해당 열 연결을 비워 주세요.")
        result.append({"col": col, "header": label, "source": source})
    if not any(item["source"] for item in result):
        raise InputError("채울 열에 영수증 항목을 하나 이상 연결해 주세요.")
    return result


def lookup(fields, source):
    exact = {field["value"] for field in fields if field_key(field["name"]) == field_key(source) and field["value"].strip()}
    if exact:
        return next(iter(exact)) if len(exact) == 1 else ""
    label = canonical_label(source)
    matches = {field["value"] for field in fields if canonical_label(field["name"]) == label and field["value"].strip()}
    return next(iter(matches)) if len(matches) == 1 else ""


def item_groups(fields):
    groups = defaultdict(list)
    for field in fields:
        matched = INDEXED_ITEM.fullmatch(field["name"])
        if matched and canonical_label(matched[1]) in LINE_FIELDS:
            groups[int(matched[2])].append({"name": canonical_label(matched[1]), "value": field["value"]})
    if groups:
        return [groups[number] for number in sorted(groups) if lookup(groups[number], "품목")]
    item = [field for field in fields if canonical_label(field["name"]) in LINE_FIELDS]
    return [item] if lookup(item, "품목") else []


def export_value(receipt, fields, items, source, header):
    label = canonical_label(source)
    if label in CORE:
        value = receipt[CORE[label]]
        if value and CORE[label] in ("document_day", "added_day"):
            return date.fromisoformat(value)
        return value or None
    if items is not None and label in LINE_FIELDS:
        value = lookup(items, source)
    else:
        value = lookup(fields, source)
        if not value and label == "품목" and items is None:
            value = "\n".join(lookup(group, "품목") for group in item_groups(fields))
    if not value:
        return None
    if label == "수량" and re.fullmatch(r"\d{1,12}", value):
        return int(value)
    if label == "주유량":
        numeric = re.fullmatch(r"(\d{1,9}(?:\.\d{1,6})?)\s*(l|ℓ|리터)?", value.strip(), re.I)
        if numeric and (not numeric[2] or re.search(r"\(\s*(?:l|ℓ|리터)\s*\)", header, re.I)):
            return Decimal(numeric[1])
    return custom_value(label, [value])


def prepare_rows(template, receipts):
    active_bindings = bindings(template)
    if not active_bindings:
        raise InputError("양식에서 입력할 열을 연결해 주세요.")
    result = []
    skipped = 0
    for receipt in receipts:
        previous_count = len(result)
        fields = decoded_fields(receipt["fields"])
        groups = item_groups(fields) if template["mode"] == "item" else [None]
        for group in groups:
            row = [export_value(receipt, fields, group, item["source"], item["header"]) for item in active_bindings]
            if any(value is not None for value in row):
                result.append(row)
            if len(result) > MAX_DATA_ROWS:
                raise InputError(f"한 번에 {MAX_DATA_ROWS:,}행까지 작성할 수 있습니다. 조회 기간을 줄여 주세요.")
        if len(result) == previous_count:
            skipped += 1
    if not result:
        raise InputError("현재 조회에서 이 양식에 채울 수 있는 확인 완료 자료가 없습니다.")
    return result, skipped


def review_slots(template, fields):
    output = list(fields)
    for item in bindings(template):
        label = canonical_label(item["source"])
        if len(output) >= FIELD_LIMIT:
            break
        names = {canonical_label(field["name"]) for field in output}
        if label in CORE or label in names or (template["mode"] == "item" and label in LINE_FIELDS):
            continue
        output.append({"name": item["source"], "value": ""})
    return output


def is_total_cell(cell):
    if not isinstance(cell.value, str):
        return False
    if cell.data_type != "f":
        return field_key(cell.value) in TOTAL_LABELS
    return bool(AGGREGATE_FORMULA.search(cell.value) and any(
        max(int(first), int(last)) < cell.row for first, last in FORMULA_RANGE.findall(cell.value)
    ))


def total_row(sheet, after):
    return min((cell.row for cell in sheet._cells.values() if cell.row > after and is_total_cell(cell)), default=0)


def suggested_range(sheet, header, start=0, end=0):
    bottom = header_end(sheet, header)
    footer = total_row(sheet, bottom)
    start = max(bottom + 1, start)
    if footer:
        end = min(end, footer - 1) if end else footer - 1
    return bottom, start, end


@dataclass
class SheetPlan:
    sheet: object
    positions: list[int]
    original_last_row: int
    original_last_col: int
    totals: dict[str, str]
    input_cells: list[Cell]


def rows_available(sheet, first, last, columns, count):
    if not count:
        return []
    formula_rows = {
        cell.row for cell in sheet._cells.values()
        if first <= cell.row <= last and cell.column in columns and cell.data_type == "f"
    }
    merged = [(span.min_row, span.max_row) for span in sheet.merged_cells.ranges
              if span.max_row >= first and span.min_row <= last
              and any(span.min_col <= col <= span.max_col for col in columns)]
    positions = []
    for number in range(first, last + 1):
        if number not in formula_rows and not any(low <= number <= high for low, high in merged):
            positions.append(number)
            if len(positions) == count:
                break
    return positions


def rebuild_totals(sheet, footer, first_body, positions, active_bindings, rows):
    if not footer:
        return {}
    written = defaultdict(list)
    for number, values in zip(positions, rows):
        for mapping, value in zip(active_bindings, values):
            if value is not None:
                written[mapping["col"]].append(number)

    changes = {}
    for col, numbers in written.items():
        cell = sheet.cell(footer, col)
        match = SINGLE_SUM.fullmatch(cell.value) if cell.data_type == "f" and isinstance(cell.value, str) else None
        if not match:
            continue
        start, reference, end = match.groups()
        parts = LOCAL_RANGE.fullmatch(reference)
        letter = get_column_letter(col)
        if not parts or any(parts[name].lstrip("$").upper() != letter for name in ("left", "right")):
            continue
        low, high = int(parts["first"]), int(parts["last"])
        if not first_body <= low <= high < footer:
            continue
        spans = []
        for number in numbers:
            if spans and number == spans[-1][1] + 1:
                spans[-1] = (spans[-1][0], number)
            else:
                spans.append((number, number))
        references = ",".join(f"{parts['left']}{parts['abs_left']}{new_low}{parts['gap']}"
                              f"{parts['right']}{parts['abs_right']}{new_high}" for new_low, new_high in spans)
        formula = f"{start}{references}{end}"
        if formula != cell.value:
            changes[cell.coordinate] = formula
    return changes


def sheet_plan(book, template, rows):
    if template["sheet"] not in [sheet.title for sheet in book.worksheets]:
        raise InputError("양식에 저장한 시트가 없습니다. 연결을 다시 지정해 주세요.")
    sheet = book[template["sheet"]]
    active_bindings = bindings(template)
    labels = dict(headers_at(sheet, template["header_row"]))
    if not active_bindings or not labels:
        raise InputError("양식에서 입력할 열을 연결해 주세요.")
    if any(labels.get(item["col"]) != item["header"] for item in active_bindings):
        raise InputError("양식 머리글이 바뀌었습니다. 항목 연결을 다시 확인해 주세요.")
    bottom, first, end = suggested_range(sheet, template["header_row"], template["start_row"], template["end_row"])
    footer = total_row(sheet, bottom)
    original_last_row = sheet.max_row
    original_last_col = min(sheet.max_column, MAX_COLUMNS)
    positions = rows_available(sheet, first, end or MAX_SHEET_ROW,
                               {item["col"] for item in active_bindings}, len(rows))
    if len(positions) < len(rows):
        raise InputError(f"수식·병합 행을 보호하면 이 양식에 {len(positions):,}개 행을 쓸 수 있습니다. "
                         f"{len(rows):,}개 행을 쓰려면 조회 범위를 줄이거나 입력행이 더 있는 양식을 사용해 주세요.")
    # Clear the entire table body above a recognized footer, independent of the chosen first output row.
    clear_first = bottom + 1 if footer else first
    clear_last = footer - 1 if footer else (end or original_last_row)
    table_first, table_last = min(labels), max(labels)
    input_cells = [
        cell for cell in sheet._cells.values() if not isinstance(cell, MergedCell)
        and clear_first <= cell.row <= clear_last and table_first <= cell.column <= table_last
        and cell.data_type != "f" and (cell.value is not None or cell.hyperlink is not None)
    ]
    totals = rebuild_totals(sheet, footer, bottom + 1, positions, active_bindings, rows)
    return SheetPlan(sheet, positions, original_last_row, original_last_col, totals, input_cells)


def copy_row_style(sheet, original, target, columns):
    from openpyxl.formula.translate import Translator

    if sheet.row_dimensions[original].height is not None:
        sheet.row_dimensions[target].height = sheet.row_dimensions[original].height
    for col in range(1, columns + 1):
        source = sheet.cell(original, col)
        cell = sheet.cell(target, col)
        if source.has_style:
            cell._style = copy(source._style)
        if source.data_type == "f":
            cell.value = Translator(source.value, origin=source.coordinate).translate_formula(cell.coordinate)


def fill_workbook(book, template, rows):
    plan = sheet_plan(book, template, rows)
    sheet = plan.sheet
    active_bindings = bindings(template)
    style_row = max(header_end(sheet, template["header_row"]) + 1, template["start_row"])
    for cell in plan.input_cells:
        cell.value = None
        cell.hyperlink = None
        cell.comment = None
    for index, values in zip(plan.positions, rows):
        if index > plan.original_last_row and index != style_row:
            copy_row_style(sheet, style_row, index, plan.original_last_col)
        for mapping, value in zip(active_bindings, values):
            if value is None:
                continue
            cell = sheet.cell(index, mapping["col"])
            fmt = cell.number_format
            write_typed(cell, value)
            if fmt != "General":
                cell.number_format = fmt
    for address, formula in plan.totals.items():
        sheet[address] = formula
    if plan.totals and book.calculation is not None:
        book.calculation.fullCalcOnLoad = True
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()

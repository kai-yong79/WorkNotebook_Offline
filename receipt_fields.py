from datetime import date
import json
import re

DATE_PATTERN = re.compile(
    r"(?<!\d)(?P<year>(?:19|20|21)\d{2})\s*(?:[./-]|년)\s*"
    r"(?P<month>\d{1,2})\s*(?:[./-]|월)\s*(?P<day>\d{1,2})(?!\d)\s*일?"
)
COMPACT_DATE = re.compile(r"(?P<year>(?:19|20|21)\d{2})(?P<month>\d{2})(?P<day>\d{2})\Z")
DAY_LABELS = {
    "날짜", "일자", "결제일", "결제일시", "승인일", "승인일시", "구매일", "거래일",
    "거래일자", "거래일시", "이용일", "이용일자", "사용일", "영수증일", "영수증날짜",
    "영수증일자", "발행일", "발급일", "주유일", "date", "paymentdate",
    "transactiondate", "receiptdate",
}
TYPE_MARKERS = {
    "교통": r"승차권|승차일|철도|열차번호|택시|ktx|(?:train|bus|taxi)\s+fare",
    "주차": r"주차요금|주차장|출차시간|입차시간|parking\s+fee",
    "숙박": r"객실료|숙박료|체크인|check[\s-]*in|room\s+rate",
    "유류": r"주유량|주유소|유종|휘발유|diesel|fuel\s+receipt",
    "물품": r"사무용품|복사용지|문구점|상품영수증",
    "식비": r"음식점|식당|식사비|식대|restaurant",
}
TYPE_MARKERS = {name: re.compile(pattern, re.I) for name, pattern in TYPE_MARKERS.items()}
FIELD_LABEL = re.compile(
    r"^(결제\s*금액|승인\s*금액|거래\s*금액|결제\s*합계|공급\s*가액|"
    r"부가세|부가가치세|총\s*(?:결제\s*)?금액|합계\s*금액|합계|금액|소계|청구\s*금액|받을\s*금액|"
    r"카드\s*승인\s*번호|승인\s*번호|거래\s*번호|사업자\s*(?:등록\s*)?번호|"
    r"영수증\s*번호|주문\s*번호|결제\s*수단|카드사|대표자|"
    r"가맹점(?:명)?|상호(?:명)?|사용처|판매처|공급자|품목(?:명)?|상품명|품명|수량|단가|"
    r"출발지|도착지|출발역|도착역|열차\s*번호|승차권\s*번호|객실(?:료|번호)|"
    r"입차\s*시간|출차\s*시간|주차요금|이용요금|할인\s*금액|주유량|유종|"
    r"grand\s*total|total\s*amount|total|subtotal|tax|merchant|item|quantity|unit\s*price|amount|"
    r"payment\s*method|order\s*number|description)"
    r"(?=$|[\s:：=\d₩-])\s*(?:[:：=]\s*)?(.*)$",
    re.I,
)
GENERIC_LABEL = re.compile(r"^([A-Za-z가-힣][A-Za-z가-힣0-9 /·()._-]{0,38})\s*[:：]\s*(\S.{0,199})$")
PAGE_MARKER = re.compile(r"\[\d+쪽\]\Z")
FIELD_LIMIT = 30
TABLE_HEADINGS = {
    "품목": "품목", "품명": "품목", "품목명": "품목", "상품": "품목", "상품명": "품목", "메뉴": "품목",
    "item": "품목", "description": "품목", "수량": "수량", "qty": "수량", "quantity": "수량",
    "단가": "단가", "unitprice": "단가", "금액": "금액", "판매금액": "금액", "amount": "금액",
}
TABLE_NUMBER = re.compile(r"[-+]?\s*(?:₩|KRW\s*)?\d[\d,]*(?:\.\d+)?\s*(?:원|개|병|장|KRW)?", re.I)
DIGIT_SPACING = re.compile(r"(?<=\d)[ \u00a0\u202f]+(?=\d)")
AMOUNT_FIELDS = {
    "결제금액", "승인금액", "거래금액", "공급가액", "부가세", "부가가치세", "총금액", "결제합계",
    "총결제금액", "합계금액", "합계", "금액", "소계", "단가", "객실료", "주차요금", "이용요금",
    "청구금액", "받을금액", "할인금액", "total", "grandtotal", "totalamount", "subtotal",
    "tax", "unitprice", "amount", "paymentamount",
}


def field_key(name):
    return re.sub(r"[\s._-]+", "", name).casefold()


def parsed_day(match):
    try:
        return date(*(int(match[name]) for name in ("year", "month", "day"))).isoformat()
    except ValueError:
        return ""


def dates_in_text(text):
    return list(dict.fromkeys(day for match in DATE_PATTERN.finditer(text) if (day := parsed_day(match))))


def saved_receipt_day(fields):
    candidates = set()
    for field in fields:
        if field_key(field["name"]) not in DAY_LABELS:
            continue
        value = field["value"].strip()
        compact = COMPACT_DATE.fullmatch(value)
        candidates.update(dates_in_text(value))
        if compact and (day := parsed_day(compact)):
            candidates.add(day)
    return next(iter(candidates)) if len(candidates) == 1 else ""


def decoded_fields(value):
    try:
        items = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and
            isinstance(item.get("name"), str) and isinstance(item.get("value"), str)]

def has_detail(fields):
    return any(field["name"].strip() and field["value"].strip() for field in fields)


def monetary_field(name):
    key = field_key(name)
    return key in AMOUNT_FIELDS or re.sub(r"\d+$", "", key) in {"단가", "금액"}


def table_headers(line):
    cells = line.split("\t") if "\t" in line else line.split()
    headers = [TABLE_HEADINGS.get(field_key(cell)) for cell in cells]
    if (2 <= len(headers) <= 4 and headers[0] == "품목" and None not in headers
            and len(set(headers)) == len(headers)):
        return headers
    return []


def table_values(line, headers):
    cells = line.split("\t") if "\t" in line else line.rsplit(maxsplit=len(headers) - 1)
    cells = [cell.strip() for cell in cells]
    if len(cells) == len(headers):
        cells[1:] = [DIGIT_SPACING.sub("", cell) for cell in cells[1:]]
    if (len(cells) == len(headers) and cells[0] and not TABLE_NUMBER.fullmatch(cells[0])
            and not FIELD_LABEL.match(cells[0])
            and all(TABLE_NUMBER.fullmatch(cell) for cell in cells[1:])):
        return cells
    return []


def reported_field(lines, index):
    line = lines[index]
    match = FIELD_LABEL.match(line)
    if not match:
        generic = GENERIC_LABEL.match(line)
        return generic.groups() if generic else ("", "")
    name, value = match.groups()
    if not value and index + 1 < len(lines):
        following = lines[index + 1]
        if (not FIELD_LABEL.match(following) and not GENERIC_LABEL.match(following)
                and not PAGE_MARKER.match(following) and len(following) <= 120):
            value = following
    if monetary_field(name):
        value = DIGIT_SPACING.sub("", value.strip())
        if not TABLE_NUMBER.fullmatch(value):
            return "", ""
    return name, value


def suggestions(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    possible_types = [name for name, pattern in TYPE_MARKERS.items() if pattern.search(text)]
    fields = {}
    items = []
    headers = []
    number = 0
    for index, line in enumerate(lines):
        if new_headers := table_headers(line):
            headers = new_headers
            continue
        if headers:
            if cells := table_values(line, headers):
                number += 1
                for name, value in zip(headers, cells):
                    label = f"{name} {number}"
                    if len(items) < FIELD_LIMIT:
                        items.append({"name": label, "value": value[:1000]})
                continue
            headers = []
        name, value = reported_field(lines, index)
        name = " ".join(name.split())
        value = value.strip()
        if value and field_key(name) not in DAY_LABELS:
            fields.setdefault((field_key(name), value), {"name": name, "value": value[:1000]})
    summary = sorted(fields.values(), key=lambda item: not monetary_field(item["name"]))
    return dates_in_text(text)[:8], possible_types, [*summary, *items][:FIELD_LIMIT]

from pathlib import Path
from tempfile import TemporaryDirectory
from io import BytesIO
from importlib.metadata import version
import argparse
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from launch import configure


def check_excel():
    from openpyxl import load_workbook
    from receipt_report import make_excel

    rows = [
        {"document_day": "2026-01-02", "category": "물품", "title": "검증용 영수증",
         "memo": "", "file_name": "test.pdf", "added_day": "2026-01-03",
         "fields": '[{"name": "결제금액", "value": "12,500원"}]'},
    ]
    book = load_workbook(BytesIO(make_excel(rows)), read_only=True)
    try:
        sheet = book["물품"]
        assert sheet["G2"].value == 12500
        assert sheet["A2"].value.date().isoformat() == "2026-01-02"
    finally:
        book.close()


def check_template():
    from openpyxl import Workbook, load_workbook
    from receipt_templates import fill_workbook, open_template

    original = Workbook()
    sheet = original.active
    sheet["A1"] = "지출액"
    sheet["B2"] = "=A2*2"
    stream = BytesIO()
    original.save(stream)
    original.close()
    template = {
        "sheet": sheet.title, "header_row": 1, "start_row": 2, "end_row": 2,
        "mapping": '[{"col": 1, "header": "지출액", "source": "결제금액"}]',
    }
    book = open_template(stream.getvalue())
    try:
        contents = fill_workbook(book, template, [[12500]])
    finally:
        book.close()
    checked = load_workbook(BytesIO(contents), read_only=True)
    try:
        assert checked.active["A2"].value == 12500 and checked.active["B2"].value == "=A2*2"
    finally:
        checked.close()


def check_ocr(work):
    import pymupdf
    from app import perform_ocr

    with TemporaryDirectory(dir=work / "tmp") as directory:
        sample = Path(directory) / "test.pdf"
        with pymupdf.open() as document:
            sheet = document.new_page(width=400, height=300)
            sheet.insert_text((45, 95), "RECEIPT", fontsize=28)
            sheet.insert_text((45, 155), "TOTAL 12500", fontsize=28)
            document.save(sample)
        result = perform_ocr(sample)
        if "12500" not in result.get("text", "").replace(" ", ""):
            raise RuntimeError(result.get("error") or "시험 금액을 PaddleOCR가 읽지 못했습니다.")


def main():
    opts = argparse.ArgumentParser()
    opts.add_argument("--ocr", action="store_true", help="내장 모델의 익명 PDF 실제 인식도 시험합니다.")
    args = opts.parse_args()
    work = configure()
    if not Path(sys.executable).resolve().is_relative_to(ROOT / "runtime" / "python"):
        raise RuntimeError("업무수첩에 포함된 Python으로 실행해 주세요.")
    libraries = ("fastapi", "uvicorn", "jinja2", "python-multipart", "pymupdf", "paddleocr",
                 "paddlepaddle", "numpy", "openpyxl", "et-xmlfile")
    for library in libraries:
        print(f"{library} {version(library)}")
    from app import app
    from ocr import verify_models

    assert app is not None
    verify_models()
    check_excel()
    check_template()
    print("XLSX_TEMPLATE_OK")
    if args.ocr:
        check_ocr(work)
        print("PADDLE_OCR_OK")
    print("WORKNOTEBOOK_OFFLINE_OK")


if __name__ == "__main__":
    main()

from hashlib import file_digest
from pathlib import Path
import json
import os
import sys

ROOT = Path(__file__).resolve().parent
MAX_PAGES = 12
RESULT_PREFIX = "NOTEBOOK_OCR_RESULT="


def pdf_pages(content):
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as document:
        if (not document.is_pdf or document.is_encrypted
                or not 1 <= document.page_count <= MAX_PAGES):
            raise ValueError("암호가 없고 1~12쪽인 PDF를 선택해 주세요.")
        for page in document:
            page.get_displaylist()
        return document.page_count


def verify_models():
    directory = Path("models")
    manifest = json.loads((directory / "model_manifest.json").read_text(encoding="utf-8"))
    expected = {"PP-OCRv5_server_det", "korean_PP-OCRv5_mobile_rec"}
    if {model["name"] for model in manifest["models"]} != expected:
        raise ValueError("PaddleOCR 모델 목록을 확인할 수 없습니다.")
    for model in manifest["models"]:
        names = {item["path"] for item in model["files"]}
        if not {"inference.json", "inference.yml", "inference.pdiparams"} <= names:
            raise ValueError("PaddleOCR 필수 모델 파일이 빠졌습니다.")
        for item in model["files"]:
            if Path(item["path"]).name != item["path"]:
                raise ValueError("PaddleOCR 모델 파일 경로가 올바르지 않습니다.")
            path = directory / model["name"] / item["path"]
            with path.open("rb") as stream:
                if path.stat().st_size != item["size"] or file_digest(stream, "sha256").hexdigest() != item["sha256"]:
                    raise ValueError("PaddleOCR 모델 검증에 실패했습니다.")


def recognized_lines(result):
    texts = [str(value).strip() for value in result.get("rec_texts", ())]
    boxes = result.get("rec_boxes")
    if boxes is None or len(boxes) != len(texts) or any(len(box) != 4 for box in boxes):
        return [value for value in texts if value]
    positioned = []
    for (left, top, right, bottom), value in zip(boxes, texts):
        if value:
            positioned.append((float(left), float(right), float(top + bottom) / 2,
                               max(float(bottom - top), 1), value))
    rows = []
    for box in sorted(positioned, key=lambda item: (item[2], item[0])):
        left, right, center, height, _ = box
        row = rows[-1] if rows else []
        if (row and abs(center - row[0][2]) <= 0.45 * min(height, row[0][3])
                and all(min(right, other[1]) <= max(left, other[0]) for other in row)):
            row.append(box)
        else:
            rows.append([box])
    return ["\t".join(part[4] for part in sorted(row)) for row in rows]


def region_rect(page, coordinates):
    import pymupdf

    view = page.rect
    left, top, right, bottom = coordinates
    return pymupdf.Rect(view.x0 + view.width * left / 1000, view.y0 + view.height * top / 1000,
                        view.x0 + view.width * right / 1000, view.y0 + view.height * bottom / 1000)


def run(path, page_number=0, coordinates=None):
    import numpy
    import pymupdf
    from paddleocr import PaddleOCR

    verify_models()
    engine = PaddleOCR(
        text_detection_model_name="PP-OCRv5_server_det",
        text_detection_model_dir="models/PP-OCRv5_server_det",
        text_recognition_model_name="korean_PP-OCRv5_mobile_rec",
        text_recognition_model_dir="models/korean_PP-OCRv5_mobile_rec",
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        text_det_limit_side_len=1280,
        text_det_limit_type="max",
        device="cpu",
        cpu_threads=2,
        enable_mkldnn=False,
    )
    pages = []
    with pymupdf.open(stream=path.read_bytes(), filetype="pdf") as document:
        selected_pages = [document[page_number - 1]] if page_number else document
        for page in selected_pages:
            clip = region_rect(page, coordinates) if coordinates else page.rect
            scale = min(4 if coordinates else 2.5, 1500 / max(clip.width, clip.height))
            pixels = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, clip=clip)
            # Paddle's ndarray contract is BGR and avoids native image-path decoding.
            rgb = numpy.frombuffer(pixels.samples, dtype=numpy.uint8).reshape(pixels.height, pixels.width, 3)
            image = numpy.ascontiguousarray(rgb[:, :, ::-1])
            lines = []
            for result in engine.predict(image):
                lines.extend(recognized_lines(result))
            if lines:
                pages.append(f"[{page.number + 1}쪽]\n" + "\n".join(lines))
    return "\n\n".join(pages)[:80000]


def block_network(event, _args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname"}:
        raise PermissionError("PaddleOCR는 로컬 모델만 사용합니다.")


def contain_paddle_user_paths():
    local = ROOT / ".work" / "cache" / "paddle_user"
    local.mkdir(parents=True, exist_ok=True)
    original = os.path.expanduser

    def local_expanduser(path):
        raw = os.fspath(path)
        decoded = os.fsdecode(raw)
        if decoded == "~" or decoded.startswith(("~/", "~\\")):
            result = str(local / decoded[2:])
            return os.fsencode(result) if isinstance(raw, bytes) else result
        return original(path)

    os.path.expanduser = local_expanduser


if __name__ == "__main__":
    os.chdir(ROOT)
    contain_paddle_user_paths()
    sys.addaudithook(block_network)
    try:
        page_number = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        coordinates = tuple(map(int, sys.argv[3].split(","))) if page_number else None
        message = {"text": run(Path(sys.argv[1]), page_number, coordinates)}
    except Exception as error:
        message = {"error": f"{type(error).__name__}: {error}"[:500]}
    print(RESULT_PREFIX + json.dumps(message, ensure_ascii=True))

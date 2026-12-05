"""OS에 맞는 OCR 엔진을 자동으로 골라 쓰는 공용 모듈.

pptx-mcp와 pdf-mcp가 같은 파일을 각자 폴더에 하나씩 둔다 (서버를 따로 설치할 수 있도록).

선택 순서 — 설치되어 있고 동작하는 첫 엔진을 쓴다:
    macOS   : vision   → rapidocr → tesseract
    Windows : windows  → rapidocr → tesseract
    Linux 등: rapidocr → tesseract

    vision    macOS 내장 Vision (pyobjc-framework-Vision)
    windows   Windows 10/11 내장 Windows.Media.Ocr (winrt-*) + 한국어 OCR 언어 팩
    rapidocr  PaddleOCR 모델을 ONNX로 돌리는 pip 전용 엔진 (rapidocr, onnxruntime).
              처음 쓸 때 모델을 내려받으므로 인터넷이 한 번 필요하다
    tesseract Tesseract 프로그램 + kor/eng 언어 데이터 (pytesseract)

환경변수 OCR_BACKEND=vision|windows|rapidocr|tesseract 로 엔진을 강제할 수 있다 (auto 또는 비우면 자동).
Tesseract 실행 파일이 PATH에 없으면 TESSERACT_CMD 에 전체 경로를 준다.
모든 엔진은 한국어+영어를 읽도록 설정한다. 엔진 준비는 처음 OCR할 때 한 번만 한다.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import io
import os
import shutil
import sys
import threading
from typing import Callable

ORDER = {
    "darwin": ("vision", "rapidocr", "tesseract"),
    "win32": ("windows", "rapidocr", "tesseract"),
}
DEFAULT_ORDER = ("rapidocr", "tesseract")

ENGINE_HINT = {
    "vision": "pip install pyobjc-framework-Vision (macOS 전용)",
    "windows": (
        "pip install -r requirements.txt 후, 관리자 PowerShell에서 "
        "Add-WindowsCapability -Online -Name \"Language.OCR~~~ko-KR~0.0.1.0\""
    ),
    "rapidocr": "pip install rapidocr onnxruntime (처음 OCR할 때 모델을 내려받으므로 인터넷 필요)",
    "tesseract": "Tesseract와 한국어 데이터 설치 (예: apt install tesseract-ocr tesseract-ocr-kor) + pip install pytesseract",
}

RAPIDOCR_MIN_EDGE = 2400  # RapidOCR은 작은 한글을 놓치므로 긴 변을 이만큼 키워서 읽는다 (최대 3배)

_lock = threading.Lock()
_selected: tuple[str, Callable] | None = None
_failures: dict[str, str] = {}
_done = False


def order_for(platform: str | None = None) -> tuple[str, ...]:
    """이 OS에서 시도할 엔진 순서. OCR_BACKEND가 지정되어 있으면 그 엔진 하나만."""
    forced = os.environ.get("OCR_BACKEND", "").strip().lower()
    if forced and forced != "auto":
        return (forced,)
    return ORDER.get(platform or sys.platform, DEFAULT_ORDER)


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _join_lines(items: list[tuple[float, float, float, str]]) -> str:
    """(세로 중심, 높이, 왼쪽 x, 글자) 조각들을 위→아래, 왼쪽→오른쪽 줄로 묶는다. y는 아래로 커진다."""
    lines: list[list[tuple[float, str]]] = []
    line_y = line_h = 0.0
    for cy, h, x, text in sorted(items, key=lambda b: b[0]):
        if lines and abs(line_y - cy) < max(line_h, h) * 0.5:
            lines[-1].append((x, text))
        else:
            lines.append([(x, text)])
            line_y, line_h = cy, h
    return "\n".join(" ".join(t for _, t in sorted(line)) for line in lines).strip()


def _load_vision() -> Callable:
    import objc
    import Vision
    from Foundation import NSData

    def run(img) -> str:
        png = _png(img)
        with objc.autorelease_pool():
            data = NSData.dataWithBytes_length_(png, len(png))
            handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
            request = Vision.VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
            request.setRecognitionLanguages_(["ko-KR", "en-US"])
            request.setUsesLanguageCorrection_(True)
            ok, err = handler.performRequests_error_([request], None)
            if not ok:
                raise RuntimeError(str(err))
            items = []
            for obs in request.results() or []:
                candidates = obs.topCandidates_(1)
                if not candidates:
                    continue
                box = obs.boundingBox()  # 왼쪽 아래가 원점인 0~1 좌표
                items.append((
                    1 - (box.origin.y + box.size.height / 2),
                    box.size.height,
                    box.origin.x,
                    str(candidates[0].string()),
                ))
        return _join_lines(items)

    return run


def _load_windows() -> Callable:
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapDecoder, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    engine = None
    for tag in ("ko", "ko-KR"):
        lang = Language(tag)
        if OcrEngine.is_language_supported(lang):
            engine = OcrEngine.try_create_from_language(lang)
            break
    if engine is None:
        raise RuntimeError("한국어 OCR 언어 팩이 없습니다")
    max_edge = OcrEngine.max_image_dimension

    async def recognize(png: bytes) -> str:
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(png)
        await writer.store_async()
        writer.detach_stream()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        if bitmap.bitmap_pixel_format != BitmapPixelFormat.BGRA8:
            bitmap = SoftwareBitmap.convert(bitmap, BitmapPixelFormat.BGRA8)
        result = await engine.recognize_async(bitmap)
        return "\n".join(line.text for line in result.lines).strip()

    def run(img) -> str:
        if max(img.size) > max_edge:
            img = img.copy()
            img.thumbnail((max_edge, max_edge))
        png = _png(img)
        # WinRT 비동기 호출은 이벤트 루프가 없는 별도 스레드에서 돌린다 (서버의 루프와 섞이지 않도록).
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            return pool.submit(asyncio.run, recognize(png)).result()

    return run


def _load_rapidocr() -> Callable:
    from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

    engine = RapidOCR(params={
        "Rec.lang_type": LangRec.KOREAN,
        "Rec.ocr_version": OCRVersion.PPOCRV5,
        "Rec.model_type": ModelType.MOBILE,
        "Global.log_level": "error",
    })

    def run(img) -> str:
        img = img.convert("RGB")
        w, h = img.size
        scale = min(3.0, RAPIDOCR_MIN_EDGE / max(w, h))
        if scale > 1.05:
            img = img.resize((int(w * scale), int(h * scale)))
        result = engine(img)
        if result.boxes is None or result.txts is None:
            return ""
        items = []
        for box, text in zip(result.boxes, result.txts):
            ys = [p[1] for p in box]
            xs = [p[0] for p in box]
            items.append(((min(ys) + max(ys)) / 2, max(ys) - min(ys), min(xs), str(text)))
        return _join_lines(items)

    return run


def _load_tesseract() -> Callable:
    import pytesseract

    cmd = os.environ.get("TESSERACT_CMD") or shutil.which("tesseract")
    if not cmd and sys.platform == "win32":
        default = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        cmd = default if os.path.exists(default) else None
    if not cmd:
        raise RuntimeError("tesseract 실행 파일을 찾지 못했습니다 (PATH 또는 TESSERACT_CMD)")
    pytesseract.pytesseract.tesseract_cmd = cmd

    installed = set(pytesseract.get_languages(config=""))
    langs = [l for l in ("kor", "eng") if l in installed]
    if "kor" not in langs:
        raise RuntimeError("tesseract 한국어 데이터(kor)가 없습니다 (예: apt install tesseract-ocr-kor)")
    lang = "+".join(langs)

    def run(img) -> str:
        text = pytesseract.image_to_string(img, lang=lang)
        return "\n".join(l.strip() for l in text.splitlines() if l.strip())

    return run


LOADERS: dict[str, Callable[[], Callable]] = {
    "vision": _load_vision,
    "windows": _load_windows,
    "rapidocr": _load_rapidocr,
    "tesseract": _load_tesseract,
}


def _select() -> tuple[str, Callable] | None:
    """순서대로 엔진을 준비해 보고, 처음 성공한 것을 기억한다."""
    global _selected, _done
    with _lock:
        if _done:
            return _selected
        for name in order_for():
            loader = LOADERS.get(name)
            if loader is None:
                _failures[name] = f"알 수 없는 엔진 (가능: {', '.join(LOADERS)})"
                continue
            try:
                _selected = (name, loader())
                break
            except ImportError as exc:
                _failures[name] = f"패키지 없음 ({exc.name or exc})"
            except Exception as exc:
                _failures[name] = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        _done = True
        return _selected


def available() -> bool:
    return _select() is not None


def backend_name() -> str | None:
    chosen = _select()
    return chosen[0] if chosen else None


def status() -> str:
    """사용자에게 보여줄 한 줄: 쓰는 엔진, 또는 못 쓰는 이유와 설치 방법."""
    chosen = _select()
    if chosen:
        return f"OCR 엔진: {chosen[0]}"
    tried = "; ".join(f"{k}: {v}" for k, v in _failures.items())
    # 이 OS의 1순위 엔진(또는 강제한 엔진)을 설치하는 방법을 알려준다.
    first = order_for()[0]
    hint = ENGINE_HINT.get(first, "OCR_BACKEND 값을 확인하세요")
    return f"OCR 엔진을 쓸 수 없습니다 ({tried}). 설치: {hint}"


def recognize(img) -> str:
    """PIL 이미지에서 글자를 읽는다. 엔진이 없으면 RuntimeError."""
    chosen = _select()
    if chosen is None:
        raise RuntimeError(status())
    return chosen[1](img)

"""PDF 내용 추출 MCP 서버

로컬에서만 동작하는 stdio 방식 MCP 서버입니다.
파일 내용은 이 프로세스가 실행되는 PC를 벗어나지 않고,
AI에게는 이 서버가 반환하기로 한 텍스트만 전달됩니다.

실행:
    python pdf_mcp_server.py

AI 앱 설정 예 (claude_desktop_config.json 등):
    {
      "mcpServers": {
        "pdf": {
          "command": "/path/to/.venv/bin/python",
          "args": ["/path/to/pdf_mcp_server.py"],
          "env": {"PDF_ALLOWED_DIRS": "/Users/me/Downloads"}
        }
      }
    }
"""

from __future__ import annotations

import difflib
import hashlib
import io
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError

try:
    from mcp.server.mcpserver import Image, MCPServer as _Server  # mcp >= 2.0
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _Server, Image  # mcp < 2.0

try:
    from PIL import Image as PILImage

    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

# OCR은 macOS Vision 프레임워크를 쓴다. 없으면 OCR 없이 텍스트 레이어만 읽는다.
try:
    import objc
    import pypdfium2 as pdfium
    import Vision
    from Foundation import NSData

    OCR_AVAILABLE = True
except ImportError:
    OCR_AVAILABLE = False

mcp = _Server("pdf-reader", version="1.3.0")

MAX_FILE_MB = 200
MAX_PAGES_PER_CALL = 50
MAX_OCR_PAGES_PER_CALL = 20
MAX_CHARS_PER_PAGE = 6000
DEFAULT_MAX_CHARS = 30000  # 한 번의 read_pdf 응답 전체 글자 수 한도
MAX_SEARCH_HITS = 50
FP_PAGES = 30  # list_pdf가 동일·유사 판정에 쓰는 앞쪽 페이지 수
SKETCH_SIZE = 256  # 유사도 추정용 단어 해시 개수
SIMILAR_THRESHOLD = 0.6
INDEX_TIME_BUDGET = 20.0  # list_pdf가 새 파일 분석에 쓰는 최대 초. 넘으면 다음 호출에서 이어서
SEARCH_TIME_BUDGET = 40.0  # 폴더 검색이 아직 안 읽은 파일을 읽는 데 쓰는 최대 초
INDEX_PATH = Path(__file__).resolve().parent / ".cache" / "pdf_index.json"
MAX_IMAGES_RETURNED = 6
MAX_IMAGE_EDGE = 1568  # AI에게 보여줄 때 긴 변 최대 픽셀. 저장 파일은 원본 크기
DEFAULT_IMAGE_DIR = "~/Downloads/pdf_images"
OCR_SCALE = 3.0  # 72dpi 기준 배율. 3.0 ≈ 216dpi
OCR_LANGUAGES = ["ko-KR", "en-US"]

_pdfium_lock = threading.Lock()  # pdfium은 스레드 안전하지 않다.
_index_lock = threading.Lock()
_cache_lock = threading.Lock()
_text_cache: dict[str, list[str]] = {}  # 파일 키 → 페이지별 텍스트 (서버가 떠 있는 동안만, 메모리에만)
_text_cache_chars = 0


def _allowed_dirs() -> list[Path]:
    """PDF_ALLOWED_DIRS 환경변수로 접근 가능 디렉터리를 제한한다.

    설정하지 않으면 홈 디렉터리 전체가 허용된다. 사내에서 쓸 때는
    반드시 지정해서 서버가 읽을 수 있는 범위를 좁히는 것을 권장한다.
    """
    raw = os.environ.get("PDF_ALLOWED_DIRS", "")
    if not raw:
        return [Path.home()]
    return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def _resolve(path_str: str) -> Path:
    """경로를 검증하고 해석한다. 허용 범위 밖이면 예외를 던진다."""
    path = Path(path_str).expanduser()
    if not path.is_absolute():
        for base in _allowed_dirs():
            candidate = (base / path).resolve()
            if candidate.exists():
                path = candidate
                break
        else:
            path = path.resolve()
    else:
        path = path.resolve()

    allowed = _allowed_dirs()
    if not any(path == base or base in path.parents for base in allowed):
        raise ValueError(
            f"허용되지 않은 경로입니다: {path}\n"
            f"허용 범위: {', '.join(str(b) for b in allowed)}"
        )
    return path


def _open(path: str) -> PdfReader:
    """경로 검증 후 PDF를 연다. 실패 사유는 사용자에게 보여줄 문장으로 ValueError에 담는다."""
    file_path = _resolve(path)
    if not file_path.is_file():
        raise ValueError(f"파일이 없습니다: {file_path}")

    size_mb = file_path.stat().st_size / 1_048_576
    if size_mb > MAX_FILE_MB:
        raise ValueError(f"파일이 너무 큽니다 ({size_mb:.0f} MB > {MAX_FILE_MB} MB).")

    try:
        reader = PdfReader(str(file_path))
    except (PdfReadError, OSError) as exc:
        raise ValueError(f"PDF 파일로 열 수 없습니다: {file_path}\n손상된 파일일 수 있습니다. ({exc})")

    if reader.is_encrypted:
        # 열기 암호 없이 권한 제한만 걸린 PDF는 빈 암호로 풀린다.
        try:
            ok = reader.decrypt("")
        except Exception:
            ok = 0
        if not ok:
            raise ValueError(f"암호가 걸린 PDF라 열 수 없습니다: {file_path}")
    return reader


def _clean(text: str) -> str:
    """짝 없는 서러게이트 문자를 �로 바꾼다. 일부 PDF 폰트에서 나오며, 그대로 두면
    응답 JSON 인코딩이 실패해 서버 연결이 끊긴다."""
    return text.encode("utf-8", "replace").decode("utf-8") if text else text


def _page_text(reader: PdfReader, index: int) -> str:
    try:
        return _clean((reader.pages[index].extract_text() or "").strip())
    except Exception as exc:
        return f"(텍스트 추출 실패: {exc})"


def _search_pattern(needle: str) -> re.Pattern:
    """소문자 검색어의 정규식. 4글자 이하 영문·숫자 검색어(DFT, SSN 등)는 단어 단위로만 찾아
    'listlessness' 속 'ssn' 같은 잡음을 막는다. 긴 검색어와 한글은 부분 일치."""
    pat = re.escape(needle)
    if len(needle) <= 4:
        if needle[0].isascii() and needle[0].isalnum():
            pat = r"(?<![0-9a-z])" + pat
        if needle[-1].isascii() and needle[-1].isalnum():
            pat += r"(?![0-9a-z])"
    return re.compile(pat)


def _pdf_files(base: Path) -> list[Path]:
    """폴더의 PDF 파일을 최신 수정순으로."""
    return sorted(
        (p for p in base.iterdir() if p.suffix.lower() == ".pdf" and p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _file_key(path: Path) -> str:
    """파일이 바뀌면 달라지는 키. 캐시가 낡은 내용을 돌려주지 않게 한다."""
    st = path.stat()
    return f"{path}|{st.st_mtime_ns}|{st.st_size}"


def _doc_pages(path: Path) -> list[str]:
    """문서 전체의 페이지별 텍스트. 같은 파일을 다시 읽지 않도록 메모리에 기억한다."""
    global _text_cache_chars
    key = _file_key(path)
    with _cache_lock:
        if key in _text_cache:
            return _text_cache[key]
    reader = _open(str(path))
    pages = [_page_text(reader, i) for i in range(len(reader.pages))]
    size = sum(map(len, pages))
    with _cache_lock:
        if _text_cache_chars + size > 50_000_000:
            _text_cache.clear()
            _text_cache_chars = 0
        _text_cache[key] = pages
        _text_cache_chars += size
    return pages


def _sketch(words: list[str]) -> list[int]:
    """단어 집합의 bottom-k 해시 스케치. 내용 없이 두 문서의 단어 겹침(자카드)을 추정할 수 있다."""
    hashes = {
        int.from_bytes(hashlib.blake2b(w.encode("utf-8", "replace"), digest_size=8).digest(), "big")
        for w in words
    }
    return sorted(hashes)[:SKETCH_SIZE]


def _similarity(a: list[int], b: list[int]) -> float:
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    union = sorted(sa | sb)[:SKETCH_SIZE]
    return sum(1 for h in union if h in sa and h in sb) / len(union)


def _fingerprint(path: Path) -> dict:
    """list_pdf용 요약: 페이지 수, 첫 줄 제목, 앞 FP_PAGES쪽 텍스트의 해시와 스케치."""
    reader = _open(str(path))
    total = len(reader.pages)
    text = "\n".join(_page_text(reader, i) for i in range(min(total, FP_PAGES)))
    words = text.lower().split()
    title = next((l.strip() for l in text.splitlines() if l.strip()), "")
    if not title:
        meta = reader.metadata or {}
        title = _clean(str(meta.get("/Title") or "").strip())
    return {
        "pages": total,
        "title": title[:60],
        "digest": hashlib.sha1(" ".join(words).encode("utf-8", "replace")).hexdigest() if words else "",
        "sketch": _sketch(words),
        "nwords": len(words),
        "partial": total > FP_PAGES,
    }


def _load_index() -> dict:
    try:
        return json.loads(INDEX_PATH.read_text())
    except Exception:
        return {}


def _save_index(index: dict) -> None:
    try:
        INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = INDEX_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(index, ensure_ascii=False))
        tmp.replace(INDEX_PATH)
    except Exception:
        pass  # 캐시 저장 실패는 다음 호출이 조금 느려질 뿐이다.


def _vision_ocr(png: bytes) -> str:
    """PNG 이미지에서 macOS Vision으로 글자를 인식해 위→아래, 왼쪽→오른쪽 순서로 돌려준다."""
    with objc.autorelease_pool():
        data = NSData.dataWithBytes_length_(png, len(png))
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setRecognitionLanguages_(OCR_LANGUAGES)
        request.setUsesLanguageCorrection_(True)
        ok, err = handler.performRequests_error_([request], None)
        if not ok:
            raise RuntimeError(str(err))

        # boundingBox는 왼쪽 아래가 원점인 0~1 좌표다.
        boxes = []
        for obs in request.results() or []:
            candidates = obs.topCandidates_(1)
            if not candidates:
                continue
            box = obs.boundingBox()
            boxes.append((
                box.origin.y + box.size.height / 2,
                box.size.height,
                box.origin.x,
                str(candidates[0].string()),
            ))

    # 세로 중심이 가까운 조각은 같은 줄로 묶는다.
    lines: list[list[tuple[float, str]]] = []
    line_y = line_h = 0.0
    for cy, h, x, text in sorted(boxes, key=lambda b: -b[0]):
        if lines and abs(line_y - cy) < max(line_h, h) * 0.5:
            lines[-1].append((x, text))
        else:
            lines.append([(x, text)])
            line_y, line_h = cy, h
    return "\n".join(" ".join(t for _, t in sorted(line)) for line in lines).strip()


def _ocr_page(file_path: Path, index: int) -> str:
    """페이지를 이미지로 렌더링한 뒤 OCR한다."""
    with _pdfium_lock:
        doc = pdfium.PdfDocument(str(file_path))
        try:
            image = doc[index].render(scale=OCR_SCALE).to_pil()
        finally:
            doc.close()
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return _vision_ocr(buf.getvalue())


def _outline_lines(reader: PdfReader, items, depth: int = 0) -> list[str]:
    """북마크(목차)를 들여쓰기된 줄 목록으로 펼친다."""
    lines: list[str] = []
    for item in items:
        if isinstance(item, list):
            lines.extend(_outline_lines(reader, item, depth + 1))
            continue
        try:
            page = reader.get_destination_page_number(item) + 1
            where = f" (p.{page})"
        except Exception:
            where = ""
        lines.append(f"{'  ' * depth}- {_clean(str(item.title))}{where}")
    return lines


@mcp.tool()
def list_pdf(directory: str = "~/Downloads") -> str:
    """디렉터리에서 PDF 파일 목록을 찾는다. 파일을 열지 않고도 고를 수 있게
    페이지 수·첫 줄, 그리고 내용이 같거나 비슷한 다른 파일을 함께 보여준다.

    분석 결과는 서버 폴더의 .cache 에 해시로 저장되어, 새로 생기거나 바뀐 파일만 다시 분석한다.
    처음 한 번은 시간이 걸릴 수 있으며, 시간 한도를 넘으면 나머지는 다음 호출에서 이어서 분석한다.

    Args:
        directory: 검색할 디렉터리 경로. 기본값은 다운로드 폴더.

    Returns:
        파일명, 페이지 수, 크기, 수정일, 첫 줄, 동일/유사 파일 표시.
        "내용 동일" 파일은 다시 읽을 필요가 없고, "유사" 파일은 diff_pdf로 차이만 보면 된다.
    """
    try:
        base = _resolve(directory)
    except ValueError as exc:
        return str(exc)
    if not base.is_dir():
        return f"디렉터리가 아닙니다: {base}"

    files = _pdf_files(base)
    if not files:
        return f"{base} 에 PDF 파일이 없습니다."

    started = time.monotonic()
    with _index_lock:
        index = _load_index()
        recs: list[dict | None] = []
        pending = 0
        changed = False
        live = set()
        for p in files:
            key = _file_key(p)
            live.add(key)
            rec = index.get(key)
            if rec is None:
                if time.monotonic() - started < INDEX_TIME_BUDGET:
                    try:
                        rec = _fingerprint(p)
                    except ValueError as exc:
                        rec = {"error": str(exc).splitlines()[0]}
                    except Exception as exc:
                        rec = {"error": f"분석 실패 ({exc})"}
                    index[key] = rec
                    changed = True
                else:
                    pending += 1
            recs.append(rec)
        if changed:
            # 이 폴더에서 지워졌거나 바뀐 파일의 옛 항목은 버린다.
            prefix = f"{base}/"
            for key in list(index):
                if key.startswith(prefix) and key not in live:
                    del index[key]
            _save_index(index)

    lines = [f"{base} 의 PDF 파일 {len(files)}개:", ""]
    for i, (p, rec) in enumerate(zip(files, recs)):
        stat = p.stat()
        size_mb = stat.st_size / 1_048_576
        mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
        if rec is None:
            lines.append(f"- {p.name} ({size_mb:.1f} MB, 수정 {mtime}) — (분석 대기)")
            continue
        if "error" in rec:
            lines.append(f"- {p.name} ({size_mb:.1f} MB, 수정 {mtime}) — {rec['error']}")
            continue
        title = rec["title"] if rec["nwords"] else "(텍스트 없음 — 스캔 PDF, read_pdf가 자동 OCR)"
        line = f"- {p.name} ({rec['pages']}쪽, {size_mb:.1f} MB, 수정 {mtime}) — {title}"

        # 자기보다 위(더 최신)에 있는 파일과만 비교해 한쪽에만 표시한다.
        earlier = [(files[j], o) for j, o in enumerate(recs[:i]) if o and "error" not in o and o["nwords"]]
        basis = f" (앞 {FP_PAGES}쪽 기준)" if rec.get("partial") else ""
        same = next(
            (f.name for f, o in earlier if rec["digest"] and o["digest"] == rec["digest"] and o["pages"] == rec["pages"]),
            None,
        )
        if same:
            line += f"\n    ↳ 내용 동일{basis}: {same}"
        elif rec["nwords"]:
            best, best_name = 0.0, ""
            for f, o in earlier:
                if min(o["nwords"], rec["nwords"]) / max(o["nwords"], rec["nwords"]) < 0.5:
                    continue
                score = _similarity(rec["sketch"], o["sketch"])
                if score > best:
                    best, best_name = score, f.name
            if best >= SIMILAR_THRESHOLD:
                line += f"\n    ↳ 유사 ({best:.0%}){basis}: {best_name} — diff_pdf로 차이만 확인 가능"
        lines.append(line)

    if pending:
        lines.append(
            f"\n※ 시간 한도({INDEX_TIME_BUDGET:.0f}초)로 {pending}개 파일은 아직 분석하지 못했습니다. "
            "다시 호출하면 이어서 분석합니다 (분석 결과는 저장되어 다음부터 빠름)."
        )
    return "\n".join(lines)


@mcp.tool()
def pdf_outline(path: str) -> str:
    """PDF의 정보와 목차(북마크)만 빠르게 추출한다. 큰 파일을 먼저 훑어볼 때 쓴다.

    Args:
        path: PDF 파일 경로.

    Returns:
        제목·작성자 등 메타데이터, 페이지 수, 북마크 목차.
        북마크가 없으면 각 페이지 첫 줄을 대신 보여준다.
    """
    try:
        reader = _open(path)
    except ValueError as exc:
        return str(exc)

    file_path = _resolve(path)
    total = len(reader.pages)
    lines = [f"파일: {file_path.name}", f"페이지 {total}쪽"]

    meta = reader.metadata or {}
    for key, label in (("/Title", "제목"), ("/Author", "작성자"), ("/Subject", "주제")):
        value = _clean(str(meta.get(key) or "").strip())
        if value:
            lines.append(f"{label}: {value}")
    lines.append("")

    try:
        outline = _outline_lines(reader, reader.outline)
    except Exception:
        outline = []

    if outline:
        lines.append("[목차]")
        lines.extend(outline)
    else:
        lines.append("[목차 없음 — 페이지별 첫 줄]")
        for i in range(min(total, MAX_PAGES_PER_CALL)):
            first = next((l.strip() for l in _page_text(reader, i).splitlines() if l.strip()), "")
            lines.append(f"p.{i + 1}: {first[:80] or '(텍스트 없음)'}")
        if total > MAX_PAGES_PER_CALL:
            lines.append(f"... (이하 {total - MAX_PAGES_PER_CALL}쪽 생략)")
    return "\n".join(lines)


def _read_pages(
    path: str, start: int, end: int, force_ocr: bool, auto_ocr: bool, max_chars: int = DEFAULT_MAX_CHARS
) -> str:
    """read_pdf / ocr_pdf 공통 본체.

    force_ocr: 모든 페이지를 OCR한다.
    auto_ocr: 텍스트 레이어가 비어 있는 페이지만 OCR한다.
    max_chars: 응답 전체 글자 수 한도. 넘으면 그 페이지 앞에서 멈추고 이어 읽을 위치를 알려준다. 0이면 무제한.
    """
    try:
        reader = _open(path)
    except ValueError as exc:
        return str(exc)

    file_path = _resolve(path)
    total = len(reader.pages)
    first = max(1, start)
    if first > total:
        return f"페이지가 {total}쪽뿐입니다."
    last = total if end <= 0 else min(end, total)
    limit = MAX_OCR_PAGES_PER_CALL if force_ocr else MAX_PAGES_PER_CALL
    truncated = last - first + 1 > limit
    if truncated:
        last = first + limit - 1

    out: list[str] = []
    used = 0
    budget_stop = None
    empty_pages = 0
    ocr_pages = 0
    ocr_skipped = 0
    for i in range(first - 1, last):
        text = "" if force_ocr else _page_text(reader, i)
        label = ""
        if not text and (force_ocr or auto_ocr) and OCR_AVAILABLE:
            if ocr_pages < MAX_OCR_PAGES_PER_CALL:
                try:
                    text = _ocr_page(file_path, i)
                    label = " (OCR)"
                except Exception as exc:
                    text = f"(OCR 실패: {exc})"
                ocr_pages += 1
            else:
                ocr_skipped += 1
        if len(text) > MAX_CHARS_PER_PAGE:
            text = text[:MAX_CHARS_PER_PAGE] + "\n...(이하 생략)"
        block = f"## p.{i + 1}{label}\n{text or '(텍스트 없음)'}\n"
        if max_chars > 0 and out and used + len(block) > max_chars:
            budget_stop = i + 1
            break
        if not text:
            empty_pages += 1
        out.append(block)
        used += len(block)

    shown_last = budget_stop - 1 if budget_stop else last
    out.insert(0, f"# {file_path.name}\n페이지 {first}-{shown_last} / 전체 {total}쪽\n")

    if empty_pages == shown_last - first + 1:
        if OCR_AVAILABLE and (force_ocr or auto_ocr) and not ocr_skipped:
            out.append("※ OCR로도 글자를 찾지 못했습니다. 그림만 있는 페이지일 수 있습니다.")
        elif not OCR_AVAILABLE:
            out.append("※ 추출된 텍스트가 없습니다. OCR 모듈이 설치되지 않아 이미지 속 글자는 읽지 못했습니다.")
    if ocr_skipped:
        out.append(
            f"※ OCR은 한 번에 {MAX_OCR_PAGES_PER_CALL}쪽까지만 합니다. "
            f"텍스트 없는 페이지 {ocr_skipped}쪽은 건너뛰었으니 범위를 나눠 다시 읽으세요."
        )
    if budget_stop:
        out.append(
            f"※ 응답 한도 max_chars={max_chars}에 도달해 p.{shown_last}까지만 담았습니다. "
            f"start={budget_stop} 로 이어서 읽으세요."
        )
    elif truncated:
        out.append(f"※ 한 번에 {limit}쪽까지만 읽습니다. start={last + 1} 로 이어서 읽으세요.")
    return "\n".join(out).rstrip()


@mcp.tool()
def read_pdf(
    path: str, start: int = 1, end: int = 0, ocr: bool = True, max_chars: int = DEFAULT_MAX_CHARS
) -> str:
    """PDF의 페이지 내용을 텍스트로 추출한다. 요약·분석의 입력으로 쓴다.

    텍스트 레이어가 없는 페이지(스캔 이미지 등)는 자동으로 OCR한다 (한국어·영어).
    OCR한 페이지는 제목에 (OCR) 표시가 붙는다.

    Args:
        path: PDF 파일 경로.
        start: 시작 페이지 번호 (1부터).
        end: 끝 페이지 번호. 0이면 끝까지. 한 번에 최대 50쪽 (OCR은 20쪽).
        ocr: 텍스트 없는 페이지를 OCR할지 여부. 기본 True.
        max_chars: 응답 전체 글자 수 한도 (기본 30000). 넘으면 페이지 단위로 멈추고
            이어 읽을 start를 알려준다. 0이면 무제한.

    Returns:
        페이지별 텍스트.
    """
    return _read_pages(path, start, end, force_ocr=False, auto_ocr=ocr, max_chars=max_chars)


@mcp.tool()
def ocr_pdf(path: str, start: int = 1, end: int = 0, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """텍스트 레이어를 무시하고 페이지를 이미지로 렌더링해 OCR한다 (한국어·영어).

    read_pdf 결과가 깨져 있거나, 그림·도표 속 글자까지 읽어야 할 때 쓴다.
    페이지당 수 초가 걸릴 수 있다.

    Args:
        path: PDF 파일 경로.
        start: 시작 페이지 번호 (1부터).
        end: 끝 페이지 번호. 0이면 끝까지. 한 번에 최대 20쪽.
        max_chars: 응답 전체 글자 수 한도 (기본 30000). 0이면 무제한.

    Returns:
        페이지별 OCR 텍스트.
    """
    if not OCR_AVAILABLE:
        return "OCR 모듈(pyobjc-framework-Vision, pypdfium2, pillow)이 설치되지 않았습니다."
    return _read_pages(path, start, end, force_ocr=True, auto_ocr=False, max_chars=max_chars)


@mcp.tool()
def search_pdf(query: str, path: str = "~/Downloads") -> str:
    """PDF 파일(또는 폴더의 모든 PDF)에서 문구를 찾아 파일·페이지 번호와 문맥만 보여준다.

    어느 문서·어느 페이지에 있는지 모를 때, 전부 읽는 대신 먼저 쓴다.
    내용이 똑같은 사본 파일은 한 번만 검색한다. 스캔 PDF(텍스트 없음)는 검색되지 않는다.
    폴더 검색은 처음에 시간이 걸릴 수 있고, 시간 한도를 넘으면 나머지 파일을 알려준다
    (같은 검색을 다시 호출하면 이미 읽은 파일은 기억해 두었으므로 이어서 검색한다).

    Args:
        query: 찾을 문구 (대소문자·공백 차이 무시).
        path: PDF 파일 또는 폴더 경로. 기본값은 다운로드 폴더.

    Returns:
        페이지당 한 줄 "파일 · p.n: …첫 문맥… (+n회 더)" 목록.
    """
    needle = " ".join(query.lower().split())
    if not needle:
        return "검색어가 비어 있습니다."
    pattern = _search_pattern(needle)
    try:
        target = _resolve(path)
    except ValueError as exc:
        return str(exc)
    if target.is_dir():
        files = _pdf_files(target)
    elif target.is_file():
        files = [target]
    else:
        return f"파일이나 폴더가 없습니다: {target}"
    if not files:
        return f"{target} 에 PDF 파일이 없습니다."
    single = len(files) == 1 and target.is_file()

    started = time.monotonic()
    hits: list[str] = []
    seen: dict[str, str] = {}
    copies: list[str] = []
    scanned: list[str] = []
    failed: list[str] = []
    not_reached: list[str] = []
    for p in files:
        with _cache_lock:
            cached = _file_key(p) in _text_cache
        if not cached and not single and time.monotonic() - started > SEARCH_TIME_BUDGET:
            not_reached.append(p.name)
            continue
        try:
            pages = _doc_pages(p)
        except ValueError as exc:
            if single:
                return str(exc)
            failed.append(p.name)
            continue

        flat = [" ".join(t.split()) for t in pages]
        if not any(flat):
            scanned.append(p.name)
            continue
        digest = hashlib.sha1("\n".join(flat).encode("utf-8", "replace")).hexdigest()
        if digest in seen:
            copies.append(f"{p.name} = {seen[digest]}")
            continue
        seen[digest] = p.name

        label = "" if single else f"{p.name} · "
        # 페이지당 한 줄: 첫 위치의 문맥과 등장 횟수만 보여준다.
        for i, text in enumerate(flat, 1):
            lower = text.lower()
            found = pattern.search(lower)
            if not found:
                continue
            pos = found.start()
            count = len(pattern.findall(lower))
            lo, hi = max(0, pos - 60), min(len(text), pos + len(needle) + 60)
            more = f" (+{count - 1}회 더)" if count > 1 else ""
            hits.append(f"- {label}p.{i}: …{text[lo:hi]}…{more}")
            if len(hits) >= MAX_SEARCH_HITS:
                break
        if len(hits) >= MAX_SEARCH_HITS:
            break

    head = f"'{query}' 검색 결과: 페이지 {len(hits)}곳"
    if len(hits) >= MAX_SEARCH_HITS:
        head += f" (최대 {MAX_SEARCH_HITS}곳까지만 표시 — 파일을 지정하면 좁힐 수 있음)"
    out = [head]
    out += hits or ["(없음)"]
    if copies:
        out.append("\n내용이 같은 사본이라 건너뜀: " + "; ".join(copies))
    if scanned:
        out.append(f"텍스트 없는 스캔 PDF {len(scanned)}개는 검색 못 함 (ocr_pdf로 읽어야 함): " + ", ".join(scanned))
    if failed:
        out.append("열 수 없어 건너뜀: " + ", ".join(failed))
    if not_reached:
        out.append(
            f"※ 시간 한도({SEARCH_TIME_BUDGET:.0f}초)로 {len(not_reached)}개 파일은 아직 검색하지 못했습니다. "
            "같은 검색을 다시 호출하면 이어서 검색합니다."
        )
    return "\n".join(out)


def _doc_lines(pages: list[str]) -> list[tuple[int, str]]:
    """비교용 (페이지, 줄) 목록. 공백을 정리하고 빈 줄·쪽번호만 있는 줄은 뺀다."""
    out: list[tuple[int, str]] = []
    for page_no, text in enumerate(pages, 1):
        for line in text.splitlines():
            line = " ".join(line.split())
            if line and not line.isdigit():
                out.append((page_no, line))
    return out


@mcp.tool()
def diff_pdf(path_a: str, path_b: str, max_chars: int = 20000) -> str:
    """두 PDF(예: 이전 버전과 수정본, 원본과 서명본)의 텍스트를 비교해 바뀐 줄만 보여준다.

    비슷한 두 파일을 둘 다 읽는 것보다 훨씬 적은 분량이다. 줄 단위 비교라서
    문단이 다시 배치(줄바꿈 위치 변경)된 경우 실제보다 변경이 많아 보일 수 있다.
    스캔 PDF(텍스트 없음)는 비교할 수 없다.

    Args:
        path_a: 기준 파일 (이전 버전).
        path_b: 비교 파일 (새 버전).
        max_chars: 응답 전체 글자 수 한도. 넘으면 남은 변경 개수만 알려준다.

    Returns:
        변경 위치(양쪽 페이지)별로 - 이전 / + 새 줄.
    """
    try:
        file_a, file_b = _resolve(path_a), _resolve(path_b)
        for f in (file_a, file_b):
            if not f.is_file():
                raise ValueError(f"파일이 없습니다: {f}")
        pages_a, pages_b = _doc_pages(file_a), _doc_pages(file_b)
    except ValueError as exc:
        return str(exc)

    la, lb = _doc_lines(pages_a), _doc_lines(pages_b)
    head = f"# diff: {file_a.name} ({len(pages_a)}쪽) → {file_b.name} ({len(pages_b)}쪽)"
    if not la or not lb:
        scanned = file_a.name if not la else file_b.name
        return f"{head}\n\n{scanned} 에 텍스트가 없어(스캔 PDF) 비교할 수 없습니다. ocr_pdf로 읽어 비교하세요."

    matcher = difflib.SequenceMatcher(None, [l for _, l in la], [l for _, l in lb], autojunk=False)
    ops = [op for op in matcher.get_opcodes() if op[0] != "equal"]
    same_lines = sum(i2 - i1 for tag, i1, i2, _, _ in matcher.get_opcodes() if tag == "equal")
    overlap = 2 * same_lines / (len(la) + len(lb))

    if not ops:
        return f"{head}\n\n두 파일의 텍스트가 같습니다 (공백·쪽번호 차이 무시)."
    if overlap < 0.3:
        return (
            f"{head}\n\n같은 줄이 {overlap:.0%}뿐이라 두 문서가 대부분 다릅니다. "
            "diff보다 각각 read_pdf로 읽는 편이 적습니다."
        )

    out = [f"{head} · 같은 줄 {overlap:.0%} · 변경 {len(ops)}곳", ""]
    used = sum(map(len, out))
    for n, (tag, i1, i2, j1, j2) in enumerate(ops):
        page_a = la[min(i1, len(la) - 1)][0]
        page_b = lb[min(j1, len(lb) - 1)][0]
        kind = {"replace": "수정", "delete": "삭제", "insert": "추가"}[tag]
        block = [f"## {kind}: A p.{page_a} → B p.{page_b}"]
        block += [f"- {l}" for _, l in la[i1:i2]]
        block += [f"+ {l}" for _, l in lb[j1:j2]]
        text = "\n".join(block) + "\n"
        if used + len(text) > max_chars and n > 0:
            out.append(f"※ 응답 한도 max_chars={max_chars}에 도달 — 남은 변경 {len(ops) - n}곳. max_chars를 늘려 다시 호출하세요.")
            break
        out.append(text)
        used += len(text)
    return "\n".join(out).rstrip()


def _save_image(pil, data: bytes, name: str, dest: Path) -> Path:
    """원본이 JPEG/PNG면 바이트 그대로, 그 밖의 형식(JPEG2000 등)은 PNG로 바꿔 저장한다."""
    ext = Path(name).suffix.lower()
    if ext in (".jpg", ".jpeg", ".png") and pil.mode != "CMYK":
        path = dest.with_suffix(".jpg" if ext == ".jpeg" else ext)
        path.write_bytes(data)
        return path
    if pil.mode not in ("RGB", "RGBA", "L", "LA", "P", "1"):
        pil = pil.convert("RGB")
    path = dest.with_suffix(".png")
    pil.save(path, format="PNG")
    return path


def _preview(pil) -> Image:
    """AI에게 보여줄 축소본을 만든다. 투명도가 없으면 JPEG로 용량을 줄인다."""
    img = pil.copy()
    img.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
    buf = io.BytesIO()
    if img.mode in ("RGBA", "LA", "P"):
        img.save(buf, format="PNG")
        return Image(data=buf.getvalue(), format="png")
    img.convert("RGB").save(buf, format="JPEG", quality=85)
    return Image(data=buf.getvalue(), format="jpeg")


@mcp.tool()
def extract_pdf_images(
    path: str,
    start: int = 1,
    end: int = 0,
    min_size: int = 100,
    save_dir: str = "",
    show: bool = True,
) -> list[str | Image]:
    """PDF에 들어 있는 그림(사진·도표 이미지)을 파일로 저장하고, 앞쪽 몇 개는 이미지로 보여준다.

    여러 페이지에 반복되는 로고·배너는 한 번만 저장한다. 벡터로 그린 도표는 PDF 안에서
    이미지가 아니므로 추출되지 않는다.

    Args:
        path: PDF 파일 경로.
        start: 시작 페이지 번호 (1부터).
        end: 끝 페이지 번호. 0이면 끝까지. 한 번에 최대 50쪽.
        min_size: 긴 변이 이 픽셀보다 작은 이미지(아이콘 등)는 건너뛴다.
        save_dir: 저장할 폴더. 비우면 ~/Downloads/pdf_images/<파일명>/ . 허용 범위 안이어야 한다.
        show: True면 저장한 이미지 중 앞의 6개를 결과에 이미지로 담는다.

    Returns:
        저장 목록(페이지·크기·파일 경로)과 미리보기 이미지.
    """
    if not PIL_AVAILABLE:
        return ["이미지 처리 모듈(pillow)이 설치되지 않았습니다."]
    try:
        reader = _open(path)
        file_path = _resolve(path)
        out_dir = _resolve(save_dir or f"{DEFAULT_IMAGE_DIR}/{file_path.stem}")
    except ValueError as exc:
        return [str(exc)]

    total = len(reader.pages)
    first = max(1, start)
    if first > total:
        return [f"페이지가 {total}쪽뿐입니다."]
    last = total if end <= 0 else min(end, total)
    truncated = last - first + 1 > MAX_PAGES_PER_CALL
    if truncated:
        last = first + MAX_PAGES_PER_CALL - 1

    # digest -> {"path", "size", "pages", "pil"}
    saved: dict[str, dict] = {}
    skipped_small = 0
    errors: list[str] = []
    for i in range(first - 1, last):
        try:
            images = list(reader.pages[i].images)
        except Exception as exc:
            errors.append(f"p.{i + 1}: 이미지 목록을 읽지 못함 ({exc})")
            continue
        for k, im in enumerate(images):
            try:
                pil = im.image
            except Exception as exc:
                errors.append(f"p.{i + 1} #{k}: 디코딩 실패 ({exc})")
                continue
            if pil is None or max(pil.size) < min_size:
                skipped_small += 1
                continue
            digest = hashlib.sha1(im.data).hexdigest()
            if digest in saved:
                saved[digest]["pages"].append(i + 1)
                continue
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                dest = _save_image(pil, im.data, im.name, out_dir / f"p{i + 1:03d}_{k}")
            except Exception as exc:
                errors.append(f"p.{i + 1} #{k}: 저장 실패 ({exc})")
                continue
            saved[digest] = {"path": dest, "size": pil.size, "pages": [i + 1], "pil": pil}

    head = [f"# {file_path.name} — 페이지 {first}-{last} / 전체 {total}쪽"]
    if not saved:
        head.append("추출된 이미지가 없습니다. 도표가 벡터로 그려진 PDF일 수 있습니다.")
    else:
        head.append(f"이미지 {len(saved)}개 저장: {out_dir}")
        head.append("")
        for rec in saved.values():
            w, h = rec["size"]
            pages = rec["pages"]
            where = f"p.{pages[0]}" if len(pages) == 1 else f"p.{pages[0]} 외 {len(pages) - 1}쪽에 반복"
            head.append(f"- {rec['path'].name} ({w}×{h}, {where})")
    if skipped_small:
        head.append(f"\n작은 이미지 {skipped_small}개는 건너뜀 (긴 변 < {min_size}px).")
    if errors:
        head.append("\n문제:\n" + "\n".join(f"- {e}" for e in errors))
    if truncated:
        head.append(f"\n※ 한 번에 {MAX_PAGES_PER_CALL}쪽까지만 봅니다. start={last + 1} 로 이어서 추출하세요.")

    result: list[str | Image] = ["\n".join(head)]
    if show and saved:
        # 여러 페이지에 반복되는 이미지(배너·로고)는 미리보기에서 뺀다.
        shown = [r for r in saved.values() if len(r["pages"]) == 1][:MAX_IMAGES_RETURNED]
        for rec in shown:
            result.append(f"[{rec['path'].name} · p.{rec['pages'][0]}]")
            result.append(_preview(rec["pil"]))
        rest = len(saved) - len(shown)
        if rest > 0:
            result.append(f"(나머지 {rest}개는 파일로만 저장했습니다. 범위를 좁혀 다시 호출하면 볼 수 있습니다.)")
    return result


@mcp.prompt()
def summarize_pdf(path: str) -> str:
    """PDF를 업무용으로 요약하는 프롬프트 템플릿."""
    return (
        f"pdf_outline 으로 '{path}' 의 구조를 먼저 보고, read_pdf 로 내용을 읽은 뒤 "
        "다음 형식으로 정리해줘.\n\n"
        "1. 한 줄 요약\n"
        "2. 핵심 내용 3~5개 (각 1줄, 근거 페이지 표시)\n"
        "3. 결정사항 / 액션 아이템 (있으면, 담당·기한 포함)\n"
        "4. 수치·근거가 제시된 부분\n"
        "5. 불명확하거나 확인이 필요한 부분\n\n"
        "원문에 없는 내용은 추측하지 말고 '불명확'으로 표시해줘."
    )


if __name__ == "__main__":
    mcp.run()

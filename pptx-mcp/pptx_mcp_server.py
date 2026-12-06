"""PPTX 내용 추출 MCP 서버

로컬에서만 동작하는 stdio 방식 MCP 서버입니다.
파일 내용은 이 프로세스가 실행되는 PC를 벗어나지 않고,
AI에게는 이 서버가 반환하기로 한 텍스트만 전달됩니다.

실행:
    python pptx_mcp_server.py

AI 앱 설정 예 (claude_desktop_config.json 등):
    {
      "mcpServers": {
        "pptx": {
          "command": "python",
          "args": ["C:\\\\path\\\\to\\\\pptx_mcp_server.py"],
          "env": {"PPTX_ALLOWED_DIRS": "C:\\\\Users\\\\me\\\\Downloads"}
        }
      }
    }
"""

from __future__ import annotations

import difflib
import hashlib
import io
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from pptx import Presentation
from pptx.exc import PackageNotFoundError

try:
    from mcp.server.mcpserver import MCPServer as _Server  # mcp >= 2.0
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _Server  # mcp < 2.0

# 그림 속 글자 OCR 엔진은 OS에 맞게 자동으로 고른다 (같은 폴더의 ocr_backends.py).
# 엔진이 하나도 없으면 OCR 기능만 꺼진다.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from PIL import Image as PILImage

    import ocr_backends

    OCR_IMPORTED = True
except ImportError:
    OCR_IMPORTED = False

mcp = _Server("pptx-reader", version="1.4.1")

MAX_FILE_MB = 100
MAX_CHARS_PER_SLIDE = 4000
DEFAULT_MAX_CHARS = 30000  # 한 번의 read_pptx 응답 전체 글자 수 한도
MAX_SEARCH_HITS = 50
SIMILAR_THRESHOLD = 0.6  # list_pptx에서 "비슷한 파일"로 표시할 줄 단위 겹침 비율
MAX_OCR_IMAGES_PER_CALL = 40
OCR_MIN_EDGE = 100  # 긴 변이 이보다 작은 그림(아이콘 등)은 OCR하지 않는다

_ocr_cache: dict[str, str] = {}  # 그림 바이트 해시 → OCR 결과. 같은 그림을 다시 읽지 않는다.


def _allowed_dirs() -> list[Path]:
    """PPTX_ALLOWED_DIRS 환경변수로 접근 가능 디렉터리를 제한한다 (여러 개는 OS 경로 구분자로).

    설정하지 않았거나 비어 있으면 빈 목록을 돌려주고, 이때는 어떤 파일도 읽지 않는다
    (홈 폴더 전체를 암묵적으로 허용하지 않는다).
    """
    raw = os.environ.get("PPTX_ALLOWED_DIRS", "")
    return [Path(p.strip()).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


_NO_ALLOWED_DIRS = (
    "PPTX_ALLOWED_DIRS 환경변수가 설정되지 않아 어떤 파일도 읽지 않습니다.\n"
    "읽을 폴더를 지정한 뒤 서버를 다시 시작하세요 (여러 개는 '" + os.pathsep + "'로 구분). 예:\n"
    "  claude mcp add pptx -s user -e PPTX_ALLOWED_DIRS=/Users/<you>/Downloads -- "
    "/path/to/.venv/bin/python /path/to/pptx_mcp_server.py"
)


def _is_allowed(path: Path, allowed: list[Path]) -> bool:
    """realpath로 해석된 path가 허용 폴더 안(또는 그 자체)인지."""
    return any(path == base or base in path.parents for base in allowed)


def _resolve(path_str: str) -> Path:
    """경로를 검증하고 해석한다. 허용 범위 밖이면 예외를 던진다."""
    if not _allowed_dirs():
        raise ValueError(_NO_ALLOWED_DIRS)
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
    if not _is_allowed(path, allowed):
        raise ValueError(
            f"허용되지 않은 경로입니다: {path}\n"
            f"허용 범위: {', '.join(str(b) for b in allowed)}"
        )
    return path


def _open(path: str):
    """경로 검증 후 PPTX를 연다. 실패 사유는 사용자에게 보여줄 문장으로 ValueError에 담는다."""
    file_path = _resolve(path)
    if not file_path.is_file():
        raise ValueError(f"파일이 없습니다: {file_path}")

    size_mb = file_path.stat().st_size / 1_048_576
    if size_mb > MAX_FILE_MB:
        raise ValueError(f"파일이 너무 큽니다 ({size_mb:.0f} MB > {MAX_FILE_MB} MB).")

    try:
        return file_path, Presentation(str(file_path))
    except PackageNotFoundError:
        raise ValueError(
            f"PPTX 파일로 열 수 없습니다: {file_path}\n"
            "DRM이 걸려 있거나 손상된 파일일 수 있습니다."
        )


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


def _pptx_files(base: Path) -> list[Path]:
    """폴더의 PPTX 파일을 최신 수정순으로. Office 임시 파일(~$)은 뺀다.

    폴더 안의 심볼릭 링크가 허용 범위 밖을 가리키면 _resolve와 같은 기준(realpath)으로
    걸러내고, 목록에도 이름을 내보이지 않는다.
    """
    allowed = _allowed_dirs()
    return sorted(
        # 확장자는 대소문자 무시 (macOS·Linux의 glob은 Deck.PPTX를 놓친다)
        (p for p in base.iterdir()
         if p.suffix.lower() == ".pptx" and not p.name.startswith("~$") and p.is_file()
         and _is_allowed(p.resolve(), allowed)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


class _ReversedRange(ValueError):
    """'5-3'처럼 끝이 시작보다 작은 범위."""


def _parse_slides(spec: str, total: int) -> list[int]:
    """'2,5,7' / '3-6' / '1,4-5' 형식을 슬라이드 번호 목록으로 바꾼다. 범위 밖 번호는 버린다.

    범위는 1..total로 자르고, 이미 고른 번호는 "다음 미선택 번호" 포인터(경로 압축)로 건너뛴다.
    그래서 범위가 크거나 같은 범위가 수십만 번 반복돼도 일은 O(조각 수 + total)이다.
    순서는 처음 나온 순서 그대로. 끝이 시작보다 작으면 _ReversedRange를 던진다.
    """
    picked: list[int] = []  # 처음 나온 순서대로, 중복 없이 (최대 total개)
    nxt: dict[int, int] = {}  # 고른 번호 n → n 이후 아직 안 고른 번호 후보

    def first_free(n: int) -> int:
        root = n
        while root in nxt:
            root = nxt[root]
        while n in nxt and nxt[n] != root:  # 경로 압축
            nxt[n], n = root, nxt[n]
        return root

    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            lo, _, hi = part.partition("-")
            a = int(lo) if lo else 1
            b = int(hi) if hi else total
            if lo and hi and b < a:
                raise _ReversedRange(part)
            a, b = max(a, 1), min(b, total)
        else:
            a = b = int(part)
            if not 1 <= a <= total:
                continue
        n = first_free(a)
        while n <= b:
            picked.append(n)
            nxt[n] = n + 1
            n = first_free(n + 1)
    return picked


def _short(text: str, limit: int = 80) -> str:
    """사용자 인자를 메시지에 되돌려 보여줄 때 길이를 제한한다."""
    return text if len(text) <= limit else text[:limit] + "…"


def _wanted_slides(slides: str, total: int) -> list[int] | str:
    """slides 인자를 번호 목록으로. 잘못된 형식·거꾸로 된 범위·없는 번호면 안내 문장(str)."""
    try:
        wanted = _parse_slides(slides, total)
    except _ReversedRange as exc:
        return (f"slides 범위가 거꾸로 되어 있습니다: '{_short(str(exc))}'. "
                f"작은 번호를 앞에 쓰세요 (예: \"3-6\"). 전체 {total}장입니다.")
    except ValueError:
        return f"slides 형식이 잘못됐습니다: '{_short(slides)}'. 예: \"2,5,7\" 또는 \"3-6\""
    if not wanted:
        return f"지정한 슬라이드가 없습니다. 전체 {total}장입니다."
    return wanted


def _ocr_ready() -> bool:
    return OCR_IMPORTED and ocr_backends.available()


def _ocr_status() -> str:
    """OCR을 못 쓸 때 보여줄 이유와 설치 방법."""
    if not OCR_IMPORTED:
        return "OCR을 쓸 수 없습니다: pillow가 설치되지 않았습니다 (pip install -r requirements.txt)."
    return ocr_backends.status()


def _pictures(shapes):
    """그룹 안까지 포함해 그림 도형을 순서대로 낸다."""
    for shape in shapes:
        if shape.shape_type == 6 and hasattr(shape, "shapes"):  # GROUP
            yield from _pictures(shape.shapes)
            continue
        try:
            shape.image
        except Exception:
            continue
        yield shape


def _ocr_picture(shape) -> str | None:
    """그림 도형을 OCR한다. 슬라이드에서 잘라낸(crop) 부분은 빼고 읽는다.

    너무 작은 그림이나 열 수 없는 형식(EMF/WMF 등)이면 None.
    """
    blob = shape.image.blob
    try:
        crop = (shape.crop_left, shape.crop_top, shape.crop_right, shape.crop_bottom)
    except Exception:
        crop = (0.0, 0.0, 0.0, 0.0)
    key = hashlib.sha1(blob + repr(crop).encode()).hexdigest()
    if key in _ocr_cache:
        return _ocr_cache[key]

    try:
        img = PILImage.open(io.BytesIO(blob))
        img.load()
    except Exception:
        return None
    w, h = img.size
    if any(crop):
        l, t, r, b = (max(0.0, min(1.0, c)) for c in crop)
        img = img.crop((int(w * l), int(h * t), int(w * (1 - r)), int(h * (1 - b))))
        w, h = img.size
    if max(w, h) < OCR_MIN_EDGE or min(w, h) < 8:
        return None
    if img.mode not in ("RGB", "RGBA", "L", "LA"):
        img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
    if img.mode in ("RGBA", "LA"):
        # 투명 배경은 흰색으로 깐다. 검은 글자가 검은 배경에 묻히지 않도록.
        bg = PILImage.new("RGB", img.size, "white")
        bg.paste(img, mask=img.getchannel("A"))
        img = bg
    text = ocr_backends.recognize(img)
    if len(_ocr_cache) > 500:
        _ocr_cache.clear()
    _ocr_cache[key] = text
    return text


def _shape_text(shape, ocr: bool = False) -> str:
    """도형에서 텍스트를 뽑는다. 표와 그룹 도형도 처리한다. ocr=True면 그림 속 글자도 읽는다."""
    parts: list[str] = []

    if shape.shape_type == 6 and hasattr(shape, "shapes"):  # GROUP
        for inner in shape.shapes:
            inner_text = _shape_text(inner, ocr)
            if inner_text:
                parts.append(inner_text)
        return "\n".join(parts)

    if ocr and _ocr_ready():
        try:
            shape.image
            is_picture = True
        except Exception:
            is_picture = False
        if is_picture:
            try:
                text = _ocr_picture(shape)
            except Exception as exc:
                text = f"(OCR 실패: {exc})"
            if text:
                parts.append("[그림 OCR]\n" + text)

    if getattr(shape, "has_table", False):
        rows: list[str] = []
        for row in shape.table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            rows.append(" | ".join(cells))
        if rows:
            parts.append("[표]\n" + "\n".join(rows))

    if getattr(shape, "has_chart", False):
        try:
            cats = [str(c) for c in shape.chart.plots[0].categories]
            parts.append(f"[차트] 범주: {', '.join(cats[:12])}")
        except Exception:
            parts.append("[차트]")

    if shape.has_text_frame:
        text = shape.text_frame.text.strip()
        if text:
            parts.append(text)

    return "\n".join(parts)


def _title_shape(slide):
    """제목으로 쓸 도형과, 그 도형 전체가 제목인지(제목 placeholder) 여부를 돌려준다."""
    title = slide.shapes.title
    if title is not None and title.text.strip():
        return title, True
    for shape in slide.shapes:
        if shape.has_text_frame and shape.text_frame.text.strip():
            return shape, False
    return None, False


def _slide_title(slide) -> str:
    """슬라이드 제목을 찾는다. 제목 placeholder가 없으면 첫 텍스트를 쓴다."""
    shape, whole = _title_shape(slide)
    if shape is not None:
        text = shape.text_frame.text.strip()
        return text.replace("\n", " ") if whole else text.split("\n")[0][:80]

    # 텍스트 프레임이 없고 표만 있는 슬라이드: 표의 머리글로 대신한다.
    for shape in slide.shapes:
        if getattr(shape, "has_table", False):
            header = [c.text.strip() for c in shape.table.rows[0].cells if c.text.strip()]
            if header:
                return "[표] " + " / ".join(header)[:80]

    return "(제목 없음)"


def _slide_body(slide, ocr: bool = False) -> str:
    """제목을 뺀 본문. 제목으로 쓴 텍스트는 본문에 다시 넣지 않는다. ocr=True면 그림 속 글자 포함."""
    title_shape, whole = _title_shape(slide)
    title_id = title_shape.shape_id if title_shape is not None else None

    body: list[str] = []
    for shape in slide.shapes:
        if title_id is not None and shape.shape_id == title_id:
            if whole:
                continue
            # 첫 텍스트를 제목으로 빌려 쓴 경우: 첫 줄만 빼고 나머지는 본문에 둔다.
            lines = shape.text_frame.text.strip().split("\n")
            if len(lines[0]) > 80:  # 제목에서 잘린 부분이 있으면 첫 줄도 남긴다.
                body.append(lines[0])
            rest = "\n".join(lines[1:]).strip()
            if rest:
                body.append(rest)
            continue
        text = _shape_text(shape, ocr)
        if text:
            body.append(text)
    return "\n".join(body).strip()


def _slide_notes(slide) -> str:
    if not slide.has_notes_slide:
        return ""
    return slide.notes_slide.notes_text_frame.text.strip()


def _slide_lines(slide) -> list[str]:
    """비교·검색용: 제목 + 본문을 공백 정리한 줄 목록으로."""
    lines = [_slide_title(slide)]
    lines += [" ".join(l.split()) for l in _slide_body(slide).splitlines()]
    return [l for l in lines if l]


def _clip(text: str) -> str:
    if len(text) > MAX_CHARS_PER_SLIDE:
        return text[:MAX_CHARS_PER_SLIDE] + "\n...(이하 생략)"
    return text


@mcp.tool()
def list_pptx(directory: str = "~/Downloads") -> str:
    """디렉터리에서 PPTX 파일 목록을 찾는다. 파일을 열지 않고도 고를 수 있게
    슬라이드 수·첫 제목, 그리고 내용이 같거나 비슷한 다른 파일을 함께 보여준다.

    Args:
        directory: 검색할 디렉터리 경로. 기본값은 다운로드 폴더.

    Returns:
        파일명, 크기, 수정일, 슬라이드 수, 첫 제목, 동일/유사 파일 표시.
        "내용 동일" 파일은 다시 읽을 필요가 없고, "유사" 파일은 diff_pptx로 차이만 보면 된다.
    """
    try:
        base = _resolve(directory)
    except ValueError as exc:
        return str(exc)
    if not base.is_dir():
        return f"디렉터리가 아닙니다: {base}"

    files = _pptx_files(base)
    if not files:
        return f"{base} 에 PPTX 파일이 없습니다."

    # 파일별 요약과 비교용 지문(전체 텍스트 해시, 줄 집합)을 만든다.
    info: list[dict] = []
    for p in files:
        rec = {"path": p, "slides": None, "title": "", "digest": None, "lines": set()}
        try:
            prs = Presentation(str(p))
            all_lines: list[str] = []
            for slide in prs.slides:
                all_lines += _slide_lines(slide)
            rec["slides"] = len(prs.slides)
            rec["title"] = _slide_title(prs.slides[0]) if len(prs.slides) else "(빈 파일)"
            rec["digest"] = hashlib.sha1("\n".join(all_lines).encode()).hexdigest()
            rec["lines"] = set(all_lines)
        except Exception:
            rec["title"] = "(열 수 없음 — DRM 또는 손상)"
        info.append(rec)

    lines = [f"{base} 의 PPTX 파일 {len(files)}개:", ""]
    for i, rec in enumerate(info):
        stat = rec["path"].stat()
        size_mb = stat.st_size / 1_048_576
        mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
        n = f"{rec['slides']}장" if rec["slides"] is not None else "?장"
        line = f"- {rec['path'].name} ({n}, {size_mb:.1f} MB, 수정 {mtime}) — {rec['title'][:60]}"

        # 자기보다 위(더 최신)에 있는 파일과만 비교해 한쪽에만 표시한다.
        same = [o["path"].name for o in info[:i] if rec["digest"] and o["digest"] == rec["digest"]]
        if same:
            line += f"\n    ↳ 내용 동일: {same[0]}"
        elif rec["lines"]:
            best, best_name = 0.0, ""
            for o in info[:i]:
                if not o["lines"] or o["digest"] == rec["digest"]:
                    continue
                score = len(rec["lines"] & o["lines"]) / len(rec["lines"] | o["lines"])
                if score > best:
                    best, best_name = score, o["path"].name
            if best >= SIMILAR_THRESHOLD:
                line += f"\n    ↳ 유사 ({best:.0%}): {best_name} — diff_pptx로 차이만 확인 가능"
        lines.append(line)
    return "\n".join(lines)


@mcp.tool()
def pptx_outline(path: str) -> str:
    """PPTX의 목차만 빠르게 추출한다. 큰 파일을 먼저 훑어볼 때 쓴다.

    Args:
        path: PPTX 파일 경로.

    Returns:
        슬라이드 번호와 제목 목록. 노트가 있는 슬라이드는 [노트] 표시.
    """
    try:
        file_path, prs = _open(path)
    except ValueError as exc:
        return str(exc)

    lines = [f"파일: {file_path.name}", f"슬라이드 {len(prs.slides)}장", ""]
    for i, slide in enumerate(prs.slides, 1):
        mark = " [노트]" if _slide_notes(slide) else ""
        lines.append(f"{i}. {_slide_title(slide)}{mark}")
    return "\n".join(lines)


@mcp.tool()
def read_pptx(
    path: str,
    start: int = 1,
    end: int = 0,
    include_notes: bool = False,
    slides: str = "",
    ocr: bool = False,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """PPTX의 슬라이드 내용을 텍스트로 추출한다. 요약·분석의 입력으로 쓴다.

    필요한 슬라이드만 읽으면 토큰을 아낄 수 있다: 먼저 pptx_outline이나 search_pptx로
    슬라이드 번호를 찾고 slides로 지정한다.

    Args:
        path: PPTX 파일 경로.
        start: 시작 슬라이드 번호 (1부터). slides를 주면 무시.
        end: 끝 슬라이드 번호. 0이면 끝까지. slides를 주면 무시.
        include_notes: 발표자 노트 포함 여부. 기본 False (노트만 필요하면 pptx_notes).
        slides: 읽을 슬라이드 목록. 예: "2,5,7" 또는 "3-6" 또는 "1,4-5".
        ocr: 그림(스크린샷·붙여넣은 도표 등) 속 글자도 OCR해 제자리에 넣을지 여부.
            기본 False. 결과 끝에 그림이 있는 슬라이드 번호가 표시되니 필요할 때만 켠다.
        max_chars: 응답 전체 글자 수 한도 (기본 30000). 넘으면 슬라이드 단위로 멈추고
            이어 읽을 slides를 알려준다. 0이면 무제한.

    Returns:
        슬라이드별 제목, 본문, 표, (선택) 그림 OCR, (선택) 노트를 담은 텍스트.
    """
    try:
        file_path, prs = _open(path)
    except ValueError as exc:
        return str(exc)

    total = len(prs.slides)
    if slides.strip():
        wanted = _wanted_slides(slides, total)
        if isinstance(wanted, str):
            return wanted
        scope = f"슬라이드 {_short(slides)} / 전체 {total}장"
    else:
        first = max(1, start)
        if first > total:
            return f"슬라이드가 {total}장뿐입니다."
        if 0 < end < first:
            return (f"끝 슬라이드 end({end})가 시작 슬라이드 start({first})보다 작습니다. "
                    f"start ≤ end로 지정하세요 (end=0이면 끝까지). 전체 {total}장입니다.")
        last = total if end <= 0 else min(end, total)
        wanted = list(range(first, last + 1))
        scope = f"슬라이드 {first}-{last} / 전체 {total}장"

    out = [f"# {file_path.name}", scope, ""]
    slide_list = list(prs.slides)
    notes_hidden = 0
    picture_slides: list[int] = []
    use_ocr = ocr and _ocr_ready()
    used = 0
    rest: list[int] = []
    for n, i in enumerate(wanted):
        slide = slide_list[i - 1]
        block = [f"## 슬라이드 {i}: {_slide_title(slide)}"]
        body = _slide_body(slide, use_ocr)
        if body:
            block.append(_clip(body))
        notes = _slide_notes(slide)
        if notes and include_notes:
            block.append(f"[발표자 노트] {notes}")
        text = "\n".join(block) + "\n"
        if max_chars > 0 and n > 0 and used + len(text) > max_chars:
            rest = wanted[n:]
            break
        out.append(text)
        used += len(text)
        if notes and not include_notes:
            notes_hidden += 1
        if not use_ocr and any(True for _ in _pictures(slide.shapes)):
            picture_slides.append(i)

    if rest:
        out.append(
            f"※ 응답 한도 max_chars={max_chars}에 도달해 슬라이드 {wanted[0]}–{wanted[len(wanted) - len(rest) - 1]}"
            f"까지만 담았습니다. slides=\"{','.join(map(str, rest))}\" 로 이어서 읽으세요."
        )
    if notes_hidden:
        out.append(f"※ 노트가 있는 슬라이드 {notes_hidden}장 (include_notes=True 또는 pptx_notes로 확인)")
    if ocr and not use_ocr:
        out.append("※ 그림 속 글자는 읽지 못했습니다. " + _ocr_status())
    elif picture_slides:
        nums = ",".join(map(str, picture_slides))
        out.append(f"※ 그림이 있는 슬라이드: {nums} — 그림 속 글자는 ocr_pptx(slides=\"{nums}\")로 읽을 수 있음")
    return "\n".join(out).rstrip()


@mcp.tool()
def ocr_pptx(path: str, slides: str = "", min_size: int = OCR_MIN_EDGE) -> str:
    """슬라이드에 들어 있는 그림(스크린샷·붙여넣은 도표·스캔 이미지 등) 속 글자만 OCR한다 (한국어·영어).

    OCR 엔진은 OS에 맞게 자동 선택된다 (macOS Vision / Windows OCR / RapidOCR / Tesseract).

    read_pptx는 텍스트 상자만 읽으므로, 그림으로 들어간 글자는 이 도구로 읽는다.
    같은 그림이 여러 슬라이드에 반복되면(로고 등) 한 번만 보여준다.

    Args:
        path: PPTX 파일 경로.
        slides: 슬라이드 목록. 예: "2,5,7" 또는 "3-6". 비우면 전체.
        min_size: 긴 변이 이 픽셀보다 작은 그림(아이콘 등)은 건너뛴다.

    Returns:
        슬라이드별 그림 이름·크기와 OCR 텍스트. 글자가 없는 그림은 개수만 표시.
    """
    if not _ocr_ready():
        return _ocr_status()
    try:
        file_path, prs = _open(path)
    except ValueError as exc:
        return str(exc)

    total = len(prs.slides)
    wanted = _wanted_slides(slides, total) if slides.strip() else list(range(1, total + 1))
    if isinstance(wanted, str):
        return wanted

    slide_list = list(prs.slides)
    out = [f"# {file_path.name} — 그림 OCR ({ocr_backends.backend_name()})", ""]
    seen: dict[str, int] = {}  # 그림 해시 → 처음 나온 슬라이드
    done = no_text = small = repeated = failed = 0
    stopped_at = None
    for i in wanted:
        slide_out: list[str] = []
        for shape in _pictures(slide_list[i - 1].shapes):
            if done >= MAX_OCR_IMAGES_PER_CALL:
                stopped_at = i
                break
            digest = hashlib.sha1(shape.image.blob).hexdigest()
            if digest in seen:
                repeated += 1
                continue
            seen[digest] = i
            try:
                img = PILImage.open(io.BytesIO(shape.image.blob))
                size = img.size
            except Exception:
                failed += 1
                slide_out.append(f"[{shape.name}] (열 수 없는 그림 형식: {shape.image.ext})")
                continue
            if max(size) < min_size:
                small += 1
                continue
            try:
                text = _ocr_picture(shape)
            except Exception as exc:
                failed += 1
                slide_out.append(f"[{shape.name}] (OCR 실패: {exc})")
                continue
            done += 1
            if not text:
                no_text += 1
                continue
            slide_out.append(f"[{shape.name} · {size[0]}×{size[1]}]\n{_clip(text)}")
        if slide_out:
            out.append(f"## 슬라이드 {i}: {_slide_title(slide_list[i - 1])}")
            out.extend(slide_out)
            out.append("")
        if stopped_at:
            break

    if len(out) == 2:
        out.append("그림 속에서 읽을 글자가 없습니다.")
    notes = []
    if no_text:
        notes.append(f"글자 없는 그림 {no_text}개")
    if small:
        notes.append(f"작은 그림 {small}개 건너뜀 (긴 변 < {min_size}px)")
    if repeated:
        notes.append(f"반복 그림 {repeated}개는 한 번만 처리")
    if failed:
        notes.append(f"처리 못 한 그림 {failed}개")
    if notes:
        out.append("※ " + " · ".join(notes))
    if stopped_at:
        rest = [n for n in wanted if n >= stopped_at]
        out.append(
            f"※ 한 번에 그림 {MAX_OCR_IMAGES_PER_CALL}개까지만 처리합니다. "
            f"slides=\"{','.join(map(str, rest))}\" 로 이어서 읽으세요."
        )
    return "\n".join(out).rstrip()


@mcp.tool()
def pptx_notes(path: str, slides: str = "") -> str:
    """발표자 노트만 추출한다. 본문 없이 노트만 필요할 때 read_pptx보다 훨씬 적은 분량이다.

    Args:
        path: PPTX 파일 경로.
        slides: 슬라이드 목록. 예: "2,5,7" 또는 "3-6". 비우면 전체.

    Returns:
        노트가 있는 슬라이드의 번호·제목·노트.
    """
    try:
        file_path, prs = _open(path)
    except ValueError as exc:
        return str(exc)

    total = len(prs.slides)
    wanted = _wanted_slides(slides, total) if slides.strip() else list(range(1, total + 1))
    if isinstance(wanted, str):
        return wanted

    slide_list = list(prs.slides)
    out = [f"# {file_path.name} — 발표자 노트", ""]
    found = 0
    for i in wanted:
        notes = _slide_notes(slide_list[i - 1])
        if notes:
            found += 1
            out.append(f"## 슬라이드 {i}: {_slide_title(slide_list[i - 1])}")
            out.append(_clip(notes))
            out.append("")
    if not found:
        return f"{file_path.name}: 지정한 슬라이드에 발표자 노트가 없습니다."
    return "\n".join(out).rstrip()


@mcp.tool()
def search_pptx(query: str, path: str = "~/Downloads", include_notes: bool = True) -> str:
    """PPTX 파일(또는 폴더의 모든 PPTX)에서 문구를 찾아 파일·슬라이드 번호와 문맥만 보여준다.

    어느 덱·어느 슬라이드에 있는지 모를 때, 전부 읽는 대신 먼저 쓴다.
    내용이 똑같은 사본 파일은 한 번만 검색한다.

    Args:
        query: 찾을 문구 (대소문자·공백 차이 무시).
        path: PPTX 파일 또는 폴더 경로. 기본값은 다운로드 폴더.
        include_notes: 발표자 노트도 검색할지 여부.

    Returns:
        슬라이드당 한 줄 "파일 · 슬라이드 n: …첫 문맥… (+n회 더)" 목록.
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
        files = _pptx_files(target)
    elif target.is_file():
        files = [target]
    else:
        return f"파일이나 폴더가 없습니다: {target}"
    if not files:
        return f"{target} 에 PPTX 파일이 없습니다."

    hits: list[str] = []
    seen: dict[str, str] = {}
    copies: list[str] = []
    failed: list[str] = []
    for p in files:
        try:
            prs = Presentation(str(p))
        except Exception:
            failed.append(p.name)
            continue

        texts: list[tuple[int, str, str]] = []
        for i, slide in enumerate(prs.slides, 1):
            texts.append((i, "", " ".join(_slide_lines(slide))))
            if include_notes:
                notes = " ".join(_slide_notes(slide).split())
                if notes:
                    texts.append((i, " (노트)", notes))

        digest = hashlib.sha1(repr(texts).encode()).hexdigest()
        if digest in seen:
            copies.append(f"{p.name} = {seen[digest]}")
            continue
        seen[digest] = p.name

        # 슬라이드당 한 줄: 첫 위치의 문맥과 등장 횟수만 보여준다.
        for i, where, text in texts:
            lower = text.lower()
            found = pattern.search(lower)
            if not found:
                continue
            pos = found.start()
            count = len(pattern.findall(lower))
            lo, hi = max(0, pos - 50), min(len(text), pos + len(needle) + 50)
            more = f" (+{count - 1}회 더)" if count > 1 else ""
            hits.append(f"- {p.name} · 슬라이드 {i}{where}: …{text[lo:hi]}…{more}")
            if len(hits) >= MAX_SEARCH_HITS:
                break
        if len(hits) >= MAX_SEARCH_HITS:
            break

    head = f"'{query}' 검색 결과: 슬라이드 {len(hits)}곳"
    if len(hits) >= MAX_SEARCH_HITS:
        head += f" (최대 {MAX_SEARCH_HITS}곳까지만 표시 — 파일을 지정하면 좁힐 수 있음)"
    out = [head]
    out += hits or ["(없음)"]
    if copies:
        out.append("\n내용이 같은 사본이라 건너뜀: " + "; ".join(copies))
    if failed:
        out.append("열 수 없어 건너뜀: " + ", ".join(failed))
    return "\n".join(out)


def _match_slides(a: list[list[str]], b: list[list[str]]) -> list[tuple[int | None, int | None]]:
    """두 덱의 슬라이드를 짝짓는다. 순서를 우선 따르고, 순서대로 안 맞으면 내용이 가장 비슷한 것과 짝짓는다."""
    def sim(x: list[str], y: list[str]) -> float:
        sx, sy = set(x), set(y)
        return len(sx & sy) / len(sx | sy) if sx | sy else 1.0

    pairs: list[tuple[int | None, int | None]] = []
    used_a: set[int] = set()
    for j, sb in enumerate(b):
        best, best_i = 0.0, None
        for i, sa in enumerate(a):
            if i in used_a:
                continue
            score = sim(sa, sb)
            # 같은 제목이면 가산점. 동점이면 앞쪽(순서가 맞는 쪽)이 남는다.
            if sa and sb and sa[0] == sb[0]:
                score += 0.5
            if score > best:
                best, best_i = score, i
        if best_i is not None and best >= 0.3:
            used_a.add(best_i)
            pairs.append((best_i, j))
        else:
            pairs.append((None, j))
    pairs += [(i, None) for i in range(len(a)) if i not in used_a]
    return pairs


@mcp.tool()
def diff_pptx(path_a: str, path_b: str, include_notes: bool = False) -> str:
    """두 PPTX(예: 이전 버전과 수정본)를 슬라이드 단위로 비교해 바뀐 부분만 보여준다.

    비슷한 두 파일을 둘 다 읽는 것보다 훨씬 적은 분량이다. 슬라이드 순서가 바뀌어도
    내용으로 짝을 찾는다.

    Args:
        path_a: 기준 파일 (이전 버전).
        path_b: 비교 파일 (새 버전).
        include_notes: 발표자 노트 변경도 비교할지 여부.

    Returns:
        추가·삭제·수정된 슬라이드와 바뀐 줄(- 이전 / + 새). 같은 슬라이드는 생략.
    """
    try:
        file_a, prs_a = _open(path_a)
        file_b, prs_b = _open(path_b)
    except ValueError as exc:
        return str(exc)

    def collect(prs) -> tuple[list[list[str]], list[str]]:
        lines, notes = [], []
        for slide in prs.slides:
            lines.append(_slide_lines(slide))
            notes.append(" ".join(_slide_notes(slide).split()))
        return lines, notes

    a_lines, a_notes = collect(prs_a)
    b_lines, b_notes = collect(prs_b)

    out = [f"# diff: {file_a.name} ({len(a_lines)}장) → {file_b.name} ({len(b_lines)}장)", ""]
    unchanged: list[str] = []
    moved: list[str] = []
    for ia, ib in _match_slides(a_lines, b_lines):
        if ia is None:
            out.append(f"## + 추가: 새 슬라이드 {ib + 1}: {b_lines[ib][0] if b_lines[ib] else '(빈 슬라이드)'}")
            out.append(_clip("\n".join(b_lines[ib][1:])) or "(본문 없음)")
            out.append("")
            continue
        if ib is None:
            out.append(f"## − 삭제: 이전 슬라이드 {ia + 1}: {a_lines[ia][0] if a_lines[ia] else '(빈 슬라이드)'}")
            out.append("")
            continue

        changed_lines = [
            l for l in difflib.unified_diff(a_lines[ia], b_lines[ib], lineterm="", n=0)
            if l[:1] in "+-" and not l.startswith(("+++", "---"))
        ]
        notes_changed = include_notes and a_notes[ia] != b_notes[ib]
        label = f"{ia + 1}" if ia == ib else f"{ia + 1} → {ib + 1}"
        if not changed_lines and not notes_changed:
            (unchanged if ia == ib else moved).append(label)
            continue

        out.append(f"## ~ 수정: 슬라이드 {label}: {b_lines[ib][0] if b_lines[ib] else ''}")
        if changed_lines:
            out.append(_clip("\n".join(changed_lines)))
        if notes_changed:
            out.append(f"[노트 이전] {a_notes[ia] or '(없음)'}")
            out.append(f"[노트 새것] {b_notes[ib] or '(없음)'}")
        out.append("")

    has_changes = len(out) > 2
    if not has_changes:
        same = "내용이 같습니다" if not moved else "내용은 같고 슬라이드 순서만 다릅니다"
        out.append(f"두 파일의 {same}." + ("" if include_notes else " (노트는 비교하지 않음)"))
    if moved:
        out.append(f"순서만 바뀐 슬라이드 (이전 → 새): {', '.join(moved)}")
    if unchanged and has_changes:
        out.append(f"변경 없는 슬라이드 {len(unchanged)}장 생략: {', '.join(unchanged)}")
    return "\n".join(out).rstrip()


@mcp.prompt()
def summarize_deck(path: str) -> str:
    """PPTX를 업무용으로 요약하는 프롬프트 템플릿."""
    return (
        f"read_pptx 도구로 '{path}' 를 읽고 다음 형식으로 정리해줘.\n\n"
        "1. 한 줄 요약\n"
        "2. 핵심 메시지 3~5개 (각 1줄)\n"
        "3. 결정사항 / 액션 아이템 (있으면, 담당·기한 포함)\n"
        "4. 수치·근거가 제시된 부분\n"
        "5. 불명확하거나 확인이 필요한 부분\n\n"
        "원문에 없는 내용은 추측하지 말고 '불명확'으로 표시해줘."
    )


if __name__ == "__main__":
    mcp.run()

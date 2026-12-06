"""Excel(xlsx·xlsm·xls·csv) 내용 추출 MCP 서버

로컬에서만 동작하는 stdio 방식 MCP 서버입니다.
파일 내용은 이 프로세스가 실행되는 PC를 벗어나지 않고,
AI에게는 이 서버가 반환하기로 한 텍스트만 전달됩니다.

토큰 절약 원칙: 시트 전체를 넘기기 전에 구조(excel_outline)·열 요약(sheet_stats)·
조건 검색(query_sheet)으로 필요한 부분만 고르게 한다. 표는 탭 구분(TSV)으로 내보내고
빈 행·빈 열은 뺀다.

실행:
    python excel_mcp_server.py

AI 앱 설정 예 (claude_desktop_config.json 등):
    {
      "mcpServers": {
        "excel": {
          "command": "python",
          "args": ["/path/to/excel_mcp_server.py"],
          "env": {"EXCEL_ALLOWED_DIRS": "/Users/me/Downloads"}
        }
      }
    }
"""

from __future__ import annotations

import csv
import difflib
import functools
import hashlib
import io
import os
import posixpath
import re
import sys
import time
import zipfile
from contextlib import contextmanager
from datetime import date, datetime
from datetime import time as dtime
from pathlib import Path
from typing import Callable, Iterator
from xml.etree import ElementTree as ET

import openpyxl
from openpyxl.utils import column_index_from_string, get_column_letter, range_boundaries

try:
    import xlrd  # 옛 .xls 형식

    XLRD_AVAILABLE = True
except ImportError:
    XLRD_AVAILABLE = False

try:
    from mcp.server.mcpserver import MCPServer as _Server  # mcp >= 2.0
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _Server  # mcp < 2.0

# 시트에 붙여 넣은 그림 속 글자 OCR 엔진은 OS에 맞게 자동으로 고른다 (같은 폴더의 ocr_backends.py).
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from PIL import Image as PILImage

    import ocr_backends

    OCR_IMPORTED = True
except ImportError:
    OCR_IMPORTED = False

mcp = _Server("excel-reader", version="1.0.0")

EXTS = (".xlsx", ".xlsm", ".xls", ".csv", ".tsv")
MAX_FILE_MB = 100
FULL_LOAD_MAX_MB = 30  # 이보다 큰 xlsx는 표·병합·그림 정보 없이 빠른 모드로만 연다
DEFAULT_MAX_CHARS = 30000
MAX_CELL_CHARS = 300
MAX_SEARCH_HITS = 50
LIST_BUDGET_S = 20.0
SEARCH_BUDGET_S = 40.0
SIMILAR_THRESHOLD = 0.6
FINGERPRINT_ROWS = 20000  # 파일 비교용으로 읽는 최대 행 수
STATS_MAX_CELLS = 2_000_000
MAX_OCR_IMAGES_PER_CALL = 40
OCR_MIN_EDGE = 100

_fp_cache: dict[str, dict] = {}  # 파일 키 → 목록·비교용 지문 (서버가 떠 있는 동안만)
_ocr_cache: dict[str, str] = {}


# ---------------------------------------------------------------- 경로 · 공통

def _allowed_dirs() -> list[Path]:
    """EXCEL_ALLOWED_DIRS 환경변수로 접근 가능 디렉터리를 제한한다 (여러 개는 OS 경로 구분자로).

    설정하지 않았거나 비어 있으면 어떤 경로도 읽지 않는다 (홈 폴더 전체를 열어 두지 않기 위해).
    """
    raw = os.environ.get("EXCEL_ALLOWED_DIRS", "")
    dirs = [Path(p.strip()).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]
    if not dirs:
        raise ValueError(
            "EXCEL_ALLOWED_DIRS 환경변수가 설정되지 않아 파일을 읽지 않습니다.\n"
            "읽을 폴더를 지정해 서버를 다시 등록하세요. 예:\n"
            "  claude mcp add excel -s user -e EXCEL_ALLOWED_DIRS=/path/to/folder -- <python> <excel_mcp_server.py>\n"
            f"여러 폴더는 '{os.pathsep}' 로 구분합니다."
        )
    return dirs


def _is_allowed(path: Path, allowed: list[Path]) -> bool:
    """이미 realpath로 해석한 경로가 허용 폴더 안에 있는지."""
    return any(path == base or base in path.parents for base in allowed)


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
    if not _is_allowed(path, allowed):
        raise ValueError(
            f"허용되지 않은 경로입니다: {path}\n"
            f"허용 범위: {', '.join(str(b) for b in allowed)}"
        )
    return path


def _file(path: str) -> Path:
    file_path = _resolve(path)
    if not file_path.is_file():
        raise ValueError(f"파일이 없습니다: {file_path}")
    if file_path.suffix.lower() not in EXTS:
        raise ValueError(f"지원하지 않는 형식입니다: {file_path.name} (가능: {', '.join(EXTS)})")
    size_mb = file_path.stat().st_size / 1_048_576
    if size_mb > MAX_FILE_MB:
        raise ValueError(f"파일이 너무 큽니다 ({size_mb:.0f} MB > {MAX_FILE_MB} MB).")
    return file_path


def _excel_files(base: Path) -> list[Path]:
    """폴더의 스프레드시트 파일을 최신 수정순으로. Office 임시 파일(~$)은 뺀다.

    항목마다 실제 경로(realpath, 심볼릭 링크 해석)를 구해 허용 범위를 다시 확인한다.
    허용 폴더 밖을 가리키는 링크는 목록에서 빼고 내용도 읽지 않는다.
    돌려주는 경로는 해석된 실제 경로이며, 같은 파일을 가리키는 항목은 한 번만 남긴다.
    """
    allowed = _allowed_dirs()
    found: dict[Path, None] = {}
    for p in base.iterdir():
        if p.suffix.lower() not in EXTS or p.name.startswith("~$"):
            continue
        try:
            real = Path(os.path.realpath(p))
        except (OSError, ValueError):
            continue
        if not _is_allowed(real, allowed) or real.suffix.lower() not in EXTS:
            continue
        try:
            if not real.is_file():
                continue
        except OSError:
            continue
        found[real] = None
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def _file_key(path: Path) -> str:
    st = path.stat()
    return f"{path}|{st.st_mtime_ns}|{st.st_size}"


def _clean(text: str) -> str:
    """깨진 유니코드(짝 없는 서로게이트)를 바꿔 응답 인코딩 오류를 막는다."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _search_pattern(needle: str) -> re.Pattern:
    """소문자 검색어의 정규식. 4글자 이하 영문·숫자 검색어(DFT, SSN 등)는 단어 단위로만 찾는다."""
    pat = re.escape(needle)
    if len(needle) <= 4:
        if needle[0].isascii() and needle[0].isalnum():
            pat = r"(?<![0-9a-z])" + pat
        if needle[-1].isascii() and needle[-1].isalnum():
            pat += r"(?![0-9a-z])"
    return re.compile(pat)


# ---------------------------------------------------------------- 값 표시

def _fmt(v) -> str:
    """셀 값을 짧은 한 줄 글자로. 탭·줄바꿈은 표 모양을 깨므로 바꾼다."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e15:
            return str(int(v))
        return f"{v:.15g}"
    if isinstance(v, datetime):
        if (v.hour, v.minute, v.second, v.microsecond) == (0, 0, 0, 0):
            return v.date().isoformat()
        return v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, (date, dtime)):
        return v.isoformat()
    s = str(v).strip()
    if not s:
        return ""
    s = s.replace("\r\n", "\n").replace("\t", " ").replace("\n", "⏎")
    if len(s) > MAX_CELL_CHARS:
        s = s[:MAX_CELL_CHARS] + "…"
    return _clean(s)


_NUM_RE = re.compile(r"^[-+]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$|^[-+]?\.\d+$")


def _num(v) -> float | None:
    """숫자 또는 숫자처럼 생긴 글자("1,234.5")를 float로. 아니면 None."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            s = v.strip()
            if _NUM_RE.match(s):
                return float(s.replace(",", ""))
    except OverflowError:  # 1e308을 넘는 정수
        return float("inf") if v > 0 else float("-inf")
    return None


def _trim(row: list) -> list:
    """뒤쪽 빈 칸을 뺀다."""
    end = len(row)
    while end and (row[end - 1] is None or (isinstance(row[end - 1], str) and not row[end - 1].strip())):
        end -= 1
    return row[:end]


def _empty(row: list) -> bool:
    return not _trim(row)


# ---------------------------------------------------------------- 파일 읽기 (형식 공통)

class Sheet:
    """시트 하나. rows()는 (1부터 시작하는 행 번호, 1열부터의 값 목록)을 차례로 돌려준다."""

    def __init__(self, name: str, state: str, rows: Callable[[], Iterator[tuple[int, list]]]):
        self.name, self.state, self._rows = name, state, rows

    def rows(self) -> Iterator[tuple[int, list]]:
        return self._rows()


def _openpyxl_rows(ws) -> Iterator[tuple[int, list]]:
    for r, row in enumerate(ws.iter_rows(min_row=1, min_col=1, values_only=True), start=1):
        yield r, list(row)


def _xls_value(cell, datemode):
    t = cell.ctype
    if t in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if t == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate_as_datetime(cell.value, datemode)
        except Exception:
            return cell.value
    if t == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if t == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(cell.value, "#ERR")
    if t == xlrd.XL_CELL_NUMBER and float(cell.value).is_integer():
        return int(cell.value)
    return cell.value


def _decode_text(raw: bytes) -> str:
    # 한국어 Excel이 저장한 CSV는 cp949(EUC-KR)인 경우가 많다.
    for enc in ("utf-8-sig", "cp949", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _csv_value(s: str):
    """CSV 칸은 파일에 적힌 글자 그대로 둔다 (007, 01012345678, 19자리 번호가 바뀌지 않도록).
    숫자 비교·합계가 필요한 곳(query_sheet, sheet_stats)에서만 _num/_exact로 그때그때 바꾼다."""
    s = s.strip()
    return s or None


_INT_RE = re.compile(r"^[-+]?(\d{1,3}(,\d{3})+|\d+)$")


EXACT_MAX_DIGITS = 20  # 이보다 긴 정수 모양 글자는 float로 (아주 긴 숫자에서 int 변환·나눗셈 오류 방지)


def _exact(v):
    """_num과 같지만 20자리 이하 정수(또는 정수 모양 글자)는 int로 돌려 15자리 넘는 수도 정밀도를 잃지 않는다.
    더 긴 숫자는 _num(float, 아주 크면 inf)으로 처리한다."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        if abs(v) >= 10**EXACT_MAX_DIGITS:
            try:
                return float(v)
            except OverflowError:
                return float("inf") if v > 0 else float("-inf")
        return v
    if isinstance(v, str):
        t = v.strip()
        if _INT_RE.match(t):
            digits = t.replace(",", "").lstrip("+-")
            if len(digits) <= EXACT_MAX_DIGITS:
                return int(t.replace(",", ""))
    return _num(v)


@contextmanager
def _book(path: Path, formulas: bool = False):
    """파일 형식에 맞게 열어 Sheet 목록을 준다. 끝나면 파일을 닫는다 (Windows 파일 잠금 방지).

    formulas=True면 xlsx의 수식 셀은 계산값 대신 수식(=SUM(...))을 준다.
    """
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        try:
            wb = openpyxl.load_workbook(path, read_only=True, data_only=not formulas)
        except Exception as exc:
            raise ValueError(
                f"Excel 파일로 열 수 없습니다: {path.name} ({type(exc).__name__}).\n"
                "암호·DRM(사내 보안)이 걸렸거나 손상된 파일일 수 있습니다."
            )
        try:
            sheets = []
            for ws in wb.worksheets:
                ws.reset_dimensions()  # 파일에 적힌 범위가 틀린 경우가 있어 실제 셀로 읽는다
                sheets.append(Sheet(ws.title, ws.sheet_state, lambda ws=ws: _openpyxl_rows(ws)))
            yield sheets
        finally:
            wb.close()
    elif ext == ".xls":
        if not XLRD_AVAILABLE:
            raise ValueError("옛 .xls 형식을 읽으려면 xlrd가 필요합니다 (pip install xlrd).")
        try:
            book = xlrd.open_workbook(str(path), on_demand=True)
        except Exception as exc:
            raise ValueError(f".xls 파일로 열 수 없습니다: {path.name} ({exc}). 암호가 걸렸거나 손상된 파일일 수 있습니다.")
        try:
            sheets = []
            for i in range(book.nsheets):
                sh = book.sheet_by_index(i)
                state = {0: "visible", 1: "hidden", 2: "veryHidden"}.get(sh.visibility, "visible")

                def rows(sh=sh):
                    for r in range(sh.nrows):
                        yield r + 1, [_xls_value(c, book.datemode) for c in sh.row(r)]

                sheets.append(Sheet(sh.name, state, rows))
            yield sheets
        finally:
            book.release_resources()
    else:  # .csv / .tsv
        text = _decode_text(path.read_bytes())
        if ext == ".tsv":
            delim = "\t"
        else:
            try:
                delim = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|").delimiter
            except csv.Error:
                delim = ","

        def rows():
            for r, rec in enumerate(csv.reader(io.StringIO(text), delimiter=delim), start=1):
                yield r, [_csv_value(s) for s in rec]

        yield [Sheet(path.stem, "visible", rows)]


def _pick_sheet(sheets: list[Sheet], name: str) -> Sheet:
    """시트 이름(대소문자 무시) 또는 1부터 시작하는 번호로 고른다. 비우면 처음 보이는 시트."""
    if not sheets:
        raise ValueError("시트가 없습니다.")
    if not name.strip():
        return next((s for s in sheets if s.state == "visible"), sheets[0])
    want = name.strip()
    for s in sheets:
        if s.name == want:
            return s
    for s in sheets:
        if s.name.casefold() == want.casefold():
            return s
    if want.isdigit() and 1 <= int(want) <= len(sheets):
        return sheets[int(want) - 1]
    raise ValueError(f"시트를 찾지 못했습니다: {name}\n시트 목록: {', '.join(s.name for s in sheets)}")


def _used(rows: list[tuple[int, list]]) -> tuple[int, int, int, int] | None:
    """값이 있는 행들의 (첫 행, 끝 행, 첫 열, 끝 열). 열은 1부터."""
    if not rows:
        return None
    c0, c1 = 10**9, 0
    for _, vals in rows:
        for i, v in enumerate(vals):
            if v is not None and not (isinstance(v, str) and not v.strip()):
                c0 = min(c0, i + 1)
                c1 = max(c1, i + 1)
    return rows[0][0], rows[-1][0], c0, c1


def _a1(r0: int, r1: int, c0: int, c1: int) -> str:
    return f"{get_column_letter(c0)}{r0}:{get_column_letter(c1)}{r1}"


def _scan(sheet: Sheet, limit: int | None = None) -> list[tuple[int, list]]:
    """값이 있는 행만 모은다 (뒤쪽 빈 칸 제거)."""
    out = []
    for r, vals in sheet.rows():
        vals = _trim(vals)
        if vals:
            out.append((r, vals))
            if limit and len(out) >= limit:
                break
    return out


def _header_row(rows: list[tuple[int, list]]) -> int | None:
    """표의 머리글 행을 추정한다: 앞쪽 30행 중 값이 충분히 많고 대부분 글자인 첫 행.
    맨 위 제목·부제 줄(칸 1개)은 건너뛴다."""
    head = rows[:30]
    if not head:
        return None
    widest = max(sum(v is not None and _fmt(v) != "" for v in vals) for _, vals in head)
    for r, vals in head:
        filled = [v for v in vals if v is not None and _fmt(v) != ""]
        if len(filled) >= max(2, widest * 0.5):
            texts = sum(isinstance(v, str) and _num(v) is None for v in filled)
            if texts >= len(filled) * 0.6:
                return r
    return head[0][0]


def _tsv(rows: list[tuple[int, list]], c0: int, c1: int) -> list[str]:
    """행 번호 + 열 문자 머리줄이 붙은 탭 구분 표."""
    out = ["행\t" + "\t".join(get_column_letter(c) for c in range(c0, c1 + 1))]
    for r, vals in rows:
        cells = [_fmt(vals[c - 1]) if c - 1 < len(vals) else "" for c in range(c0, c1 + 1)]
        while cells and cells[-1] == "":
            cells.pop()
        out.append(f"{r}\t" + "\t".join(cells))
    return out


def _bounds(spec: str) -> tuple[int, int, int, int]:
    """"B2:F100", "A:C", "5:20", "C" 같은 범위를 (첫 행, 끝 행, 첫 열, 끝 열)로. 없는 쪽은 열림."""
    spec = spec.replace("$", "").strip().upper()
    if not spec:
        return 1, 10**9, 1, 16384
    if ":" not in spec:
        spec = f"{spec}:{spec}"
    try:
        c0, r0, c1, r1 = range_boundaries(spec)
    except Exception:
        raise ValueError(f"범위를 이해하지 못했습니다: {spec} (예: B2:F100, A:C, 5:20)")
    return r0 or 1, r1 or 10**9, c0 or 1, c1 or 16384


# ---------------------------------------------------------------- 차트 (xlsx 내부 XML)

_NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}
_CHART_KIND = {
    "barChart": "막대", "bar3DChart": "막대(3D)", "lineChart": "꺾은선", "line3DChart": "꺾은선(3D)",
    "pieChart": "원형", "pie3DChart": "원형(3D)", "doughnutChart": "도넛", "areaChart": "영역",
    "area3DChart": "영역(3D)", "scatterChart": "분산형", "bubbleChart": "거품형", "radarChart": "방사형",
    "stockChart": "주식형", "surfaceChart": "표면형", "ofPieChart": "원형 대 원형",
}


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, str]:
    """part의 관계 파일을 읽어 rId → 패키지 안 절대 경로."""
    folder, name = posixpath.split(part)
    rel_path = posixpath.join(folder, "_rels", name + ".rels")
    if rel_path not in z.namelist():
        return {}
    out = {}
    for rel in ET.fromstring(z.read(rel_path)).findall("rel:Relationship", _NS):
        target = rel.get("Target", "")
        if rel.get("TargetMode") == "External":
            continue
        full = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id")] = full
    return out


def _chart_text(el) -> str:
    return "".join(t.text or "" for t in el.iter(f"{{{_NS['a']}}}t")).strip() if el is not None else ""


def _describe_chart(xml: bytes) -> str:
    root = ET.fromstring(xml)
    chart = root.find("c:chart", _NS)
    if chart is None:
        return "차트"
    title = _chart_text(chart.find("c:title", _NS))
    plot = chart.find("c:plotArea", _NS)
    kinds, series = [], []
    for el in list(plot) if plot is not None else []:
        tag = el.tag.split("}")[-1]
        if tag not in _CHART_KIND:
            continue
        kinds.append(_CHART_KIND[tag])
        for ser in el.findall("c:ser", _NS):
            name = ser.findtext("c:tx/c:strRef/c:strCache/c:pt/c:v", default="", namespaces=_NS) \
                or ser.findtext("c:tx/c:v", default="", namespaces=_NS) \
                or ser.findtext("c:tx/c:strRef/c:f", default="", namespaces=_NS)
            ref = ""
            for path in ("c:val/c:numRef/c:f", "c:yVal/c:numRef/c:f", "c:val/c:strRef/c:f"):
                ref = ser.findtext(path, default="", namespaces=_NS)
                if ref:
                    break
            cat = ""
            for path in ("c:cat/c:strRef/c:f", "c:cat/c:numRef/c:f", "c:xVal/c:numRef/c:f", "c:xVal/c:strRef/c:f"):
                cat = ser.findtext(path, default="", namespaces=_NS)
                if cat:
                    break
            series.append(f"{name or '계열'} = {ref or '(값 직접 입력)'}" + (f" (항목 {cat})" if cat else ""))
    desc = f"{'·'.join(dict.fromkeys(kinds)) or '기타'} 차트"
    if title:
        desc += f" '{title}'"
    if series:
        shown = "; ".join(series[:6]) + (f"; 외 {len(series) - 6}개" if len(series) > 6 else "")
        desc += f" — 계열: {shown}"
    return _clean(desc)


def _charts_by_sheet(path: Path) -> dict[str, list[str]]:
    """xlsx의 시트별 차트 설명 (openpyxl은 차트를 읽지 않으므로 XML을 직접 본다)."""
    out: dict[str, list[str]] = {}
    try:
        with zipfile.ZipFile(path) as z:
            wb_rels = _rels(z, "xl/workbook.xml")
            root = ET.fromstring(z.read("xl/workbook.xml"))
            for sh in root.findall("m:sheets/m:sheet", _NS):
                part = wb_rels.get(sh.get(f"{{{_NS['r']}}}id"))
                if not part or part not in z.namelist():
                    continue
                descs = []
                for drawing in _rels(z, part).values():
                    if "/drawings/" not in drawing or drawing not in z.namelist():
                        continue
                    for chart in _rels(z, drawing).values():
                        if "/charts/" in chart and chart in z.namelist():
                            try:
                                descs.append(_describe_chart(z.read(chart)))
                            except Exception:
                                descs.append("차트 (해석 실패)")
                # 차트 시트(시트 전체가 차트)는 관계에 차트가 바로 걸려 있다.
                if "chartsheets/" in part:
                    for drawing in _rels(z, part).values():
                        for chart in _rels(z, drawing).values():
                            if "/charts/" in chart and chart in z.namelist():
                                descs.append(_describe_chart(z.read(chart)))
                if descs:
                    out[sh.get("name")] = descs
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- OCR

def _ocr_ready() -> bool:
    return OCR_IMPORTED and ocr_backends.available()


def _ocr_status() -> str:
    if not OCR_IMPORTED:
        return "OCR을 쓸 수 없습니다: pillow가 설치되지 않았습니다 (pip install -r requirements.txt)."
    return ocr_backends.status()


def _ocr_bytes(blob: bytes, min_size: int) -> tuple[str | None, tuple[int, int] | None]:
    key = hashlib.sha1(blob).hexdigest()
    try:
        img = PILImage.open(io.BytesIO(blob))
        img.load()
    except Exception:
        return None, None  # EMF/WMF 등 열 수 없는 형식
    size = img.size
    if max(size) < min_size or min(size) < 8:
        return None, size
    if key in _ocr_cache:
        return _ocr_cache[key], size
    if img.mode not in ("RGB", "RGBA", "L", "LA"):
        img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
    if img.mode in ("RGBA", "LA"):
        bg = PILImage.new("RGB", img.size, "white")
        bg.paste(img, mask=img.getchannel("A"))
        img = bg
    text = ocr_backends.recognize(img)
    if len(_ocr_cache) > 500:
        _ocr_cache.clear()
    _ocr_cache[key] = text
    return text, size


# ---------------------------------------------------------------- 지문 (목록·검색의 사본 판별)

def _fingerprint(path: Path) -> dict:
    key = _file_key(path)
    if key in _fp_cache:
        return _fp_cache[key]
    rec: dict = {"sheets": [], "digest": None, "rows": set(), "error": ""}
    try:
        h = hashlib.sha1()
        budget = FINGERPRINT_ROWS
        with _book(path) as sheets:
            for s in sheets:
                rows = _scan(s)
                u = _used(rows)
                rec["sheets"].append((s.name, s.state, (u[1] - u[0] + 1, u[3] - u[2] + 1) if u else (0, 0)))
                h.update(s.name.encode("utf-8", "replace") + b"\x00")
                for _, vals in rows:
                    line = "\t".join(_fmt(v) for v in vals)
                    h.update(line.encode("utf-8", "replace") + b"\n")
                    if budget > 0:
                        rec["rows"].add(hash(line))
                        budget -= 1
        rec["digest"] = h.hexdigest()
    except Exception as exc:
        rec["error"] = str(exc).splitlines()[0]
    if len(_fp_cache) > 2000:
        _fp_cache.clear()
    _fp_cache[key] = rec
    return rec


# ---------------------------------------------------------------- 도구

def _safe(fn):
    """도구에서 예상하지 못한 예외가 나도 MCP 오류 대신 읽을 수 있는 글자로 돌려준다 (트레이스백 없음)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 어떤 예외도 도구 밖으로 내보내지 않는다
            msg = str(exc).splitlines()[0][:300] if str(exc) else ""
            return f"처리 중 오류가 발생했습니다 ({type(exc).__name__}): {msg}".rstrip(": ")
    return wrapper


@mcp.tool()
@_safe
def list_excel(directory: str = "~/Downloads") -> str:
    """디렉터리의 스프레드시트(xlsx·xlsm·xls·csv·tsv) 목록. 파일을 열지 않고도 고를 수 있게
    시트 이름과 크기(행×열), 그리고 내용이 같거나 비슷한 다른 파일을 함께 보여준다.

    Args:
        directory: 검색할 디렉터리. 기본값은 다운로드 폴더.

    Returns:
        파일명, 크기, 수정일, 시트별 행×열, 동일/유사 파일 표시.
        "내용 동일" 파일은 다시 읽을 필요가 없고, "유사" 파일은 diff_excel로 차이만 보면 된다.
        파일이 많으면 20초 동안 분석한 만큼만 보여주고, 다시 부르면 이어서 분석한다.
    """
    try:
        base = _resolve(directory)
    except ValueError as exc:
        return str(exc)
    if not base.is_dir():
        return f"디렉터리가 아닙니다: {base}"
    files = _excel_files(base)
    if not files:
        return f"{base} 에 스프레드시트 파일이 없습니다."

    start = time.monotonic()
    recs, pending = [], 0
    for p in files:
        if _file_key(p) in _fp_cache or time.monotonic() - start < LIST_BUDGET_S:
            recs.append(_fingerprint(p))
        else:
            recs.append(None)
            pending += 1

    lines = [f"{base} 의 스프레드시트 {len(files)}개:", ""]
    for i, (p, rec) in enumerate(zip(files, recs)):
        st = p.stat()
        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        head = f"- {p.name} ({st.st_size / 1_048_576:.1f} MB, 수정 {mtime})"
        if rec is None:
            lines.append(head + " — (분석 대기: 다시 호출하면 이어서)")
            continue
        if rec["error"]:
            lines.append(head + f" — {rec['error']}")
            continue
        parts = []
        for name, state, (nr, nc) in rec["sheets"][:8]:
            mark = "" if state == "visible" else " [숨김]"
            parts.append(f"{name}{mark} {nr}×{nc}" if nr else f"{name}{mark} (빈 시트)")
        more = f" 외 {len(rec['sheets']) - 8}개" if len(rec["sheets"]) > 8 else ""
        line = f"{head} — 시트 {len(rec['sheets'])}: {', '.join(parts)}{more}"

        prior = [(q, o) for q, o in zip(files[:i], recs[:i]) if o and not o["error"]]
        same = [q.name for q, o in prior if o["digest"] == rec["digest"]]
        if same:
            line += f"\n    ↳ 내용 동일: {same[0]}"
        elif rec["rows"]:
            best, best_name = 0.0, ""
            for q, o in prior:
                if not o["rows"]:
                    continue
                score = len(rec["rows"] & o["rows"]) / len(rec["rows"] | o["rows"])
                if score > best:
                    best, best_name = score, q.name
            if best >= SIMILAR_THRESHOLD:
                line += f"\n    ↳ 유사 ({best:.0%}): {best_name} — diff_excel로 차이만 확인 가능"
        lines.append(line)
    if pending:
        lines += ["", f"※ {pending}개 파일은 아직 분석하지 않았습니다. 다시 호출하면 이어서 분석합니다."]
    return "\n".join(lines)


@mcp.tool()
@_safe
def excel_outline(path: str) -> str:
    """통합 문서의 구조만 보여준다 (값은 머리글 한 줄만). 무엇을 읽을지 정할 때 먼저 쓴다.

    시트마다: 숨김 여부, 실제 값이 있는 범위, 추정 머리글 행, 수식 수(계산값이 없는 수식 경고 포함),
    표(Table)·필터·틀 고정·병합 셀 수, 그림 수, 차트(종류·제목·계열 범위).
    통합 문서의 이름 정의(Named range)도 보여준다.
    """
    try:
        file_path = _file(path)
    except ValueError as exc:
        return str(exc)

    ext = file_path.suffix.lower()
    lines = [f"# {file_path.name}"]
    full = None
    if ext in (".xlsx", ".xlsm") and file_path.stat().st_size / 1_048_576 <= FULL_LOAD_MAX_MB:
        try:
            full = openpyxl.load_workbook(file_path, data_only=False)  # 수식·표·병합·그림 정보
        except Exception:
            full = None
    charts = _charts_by_sheet(file_path) if ext in (".xlsx", ".xlsm") else {}

    try:
        with _book(file_path) as sheets:
            if full is not None and full.chartsheets:
                lines.append(f"차트 시트: {', '.join(cs.title for cs in full.chartsheets)}")
            for s in sheets:
                rows = _scan(s)
                u = _used(rows)
                state = "" if s.state == "visible" else " [숨김]" if s.state == "hidden" else " [아주 숨김]"
                lines += ["", f"## {s.name}{state}"]
                if not u:
                    lines.append("빈 시트")
                    continue
                lines.append(f"값 범위 {_a1(*u)} — 값 있는 행 {len(rows)}개, 열 {u[3] - u[2] + 1}개")
                hr = _header_row(rows)
                if hr is not None:
                    vals = dict(rows)[hr]
                    cells = [f"{get_column_letter(i + 1)}:{_fmt(v)[:30]}" for i, v in enumerate(vals) if _fmt(v)]
                    shown = " | ".join(cells[:15]) + (f" | …외 {len(cells) - 15}열" if len(cells) > 15 else "")
                    lines.append(f"머리글 추정 {hr}행: {shown}")
                if full is not None and s.name in full.sheetnames:
                    ws = full[s.name]
                    formulas = missing = 0
                    value_map = {r: vals for r, vals in rows}
                    for row in ws.iter_rows():
                        for c in row:
                            if c.data_type == "f" or (isinstance(c.value, str) and c.value.startswith("=")):
                                formulas += 1
                                vals = value_map.get(c.row)
                                if vals is None or c.column - 1 >= len(vals) or vals[c.column - 1] is None:
                                    missing += 1
                    extra = []
                    if formulas:
                        extra.append(f"수식 {formulas}개")
                        if missing:
                            extra.append(f"그중 계산값 없음 {missing}개 (Excel에서 다시 저장하면 생김)")
                    if ws.tables:
                        extra.append("표: " + ", ".join(f"{t.name}({t.ref})" for t in ws.tables.values()))
                    if ws.auto_filter and ws.auto_filter.ref:
                        extra.append(f"필터 {ws.auto_filter.ref}")
                    if ws.freeze_panes:
                        extra.append(f"틀 고정 {ws.freeze_panes}")
                    if ws.merged_cells.ranges:
                        extra.append(f"병합 셀 {len(ws.merged_cells.ranges)}개")
                    if ws._images:
                        extra.append(f"그림 {len(ws._images)}개 (ocr_excel로 읽기)")
                    if extra:
                        lines.append(" · ".join(extra))
                for desc in charts.get(s.name, []):
                    lines.append(f"차트: {desc}")
    except ValueError as exc:
        return str(exc)

    if full is not None:
        names = []
        try:
            for name, dn in full.defined_names.items():
                names.append(f"{name} = {dn.attr_text}")
            for ws in full.worksheets:
                for name, dn in ws.defined_names.items():
                    names.append(f"{ws.title}!{name} = {dn.attr_text}")
        except Exception:
            pass
        names = [n for n in names if not n.split(" = ")[0].split("!")[-1].startswith("_xlnm")]
        if names:
            lines += ["", "이름 정의: " + "; ".join(names[:30])]
    if ext == ".xls":
        lines += ["", "※ .xls는 값만 읽습니다 (수식·차트·그림 정보 없음)."]
    return _clean("\n".join(lines))


@mcp.tool()
@_safe
def read_sheet(
    path: str,
    sheet: str = "",
    range: str = "",
    start_row: int = 0,
    max_rows: int = 300,
    formulas: bool = False,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """시트의 값을 탭 구분 표로 읽는다. 빈 행·빈 열은 빼고, 각 줄 앞에 실제 행 번호를 붙인다.

    Args:
        path: 파일 경로.
        sheet: 시트 이름 또는 번호(1부터). 비우면 첫 번째 보이는 시트.
        range: 읽을 범위. 예: "B2:F100", "A:C"(열만), "5:20"(행만). 비우면 전체.
        start_row: 이 행부터 읽기 (이어 읽기용). 0이면 range의 첫 행부터.
        max_rows: 한 번에 내보낼 최대 행 수 (값 있는 행 기준).
        formulas: True면 수식 셀을 계산값 대신 수식(=SUM(...))으로 (xlsx만).
        max_chars: 응답 최대 글자 수. 넘으면 행 단위로 멈추고 이어 읽을 start_row를 알려준다.

    큰 시트는 먼저 sheet_stats(열 요약)나 query_sheet(조건 검색)로 필요한 행만 고르는 편이 토큰이 적게 든다.
    """
    try:
        file_path = _file(path)
        r0, r1, c0, c1 = _bounds(range)
    except ValueError as exc:
        return str(exc)
    if start_row > 0:
        r0 = max(r0, start_row)
    max_rows = max(1, min(max_rows, 5000))
    budget = max(2000, max_chars)

    try:
        with _book(file_path, formulas=formulas) as sheets:
            s = _pick_sheet(sheets, sheet)
            picked: list[tuple[int, list]] = []
            size = 0
            next_row = None
            for r, vals in s.rows():
                if r < r0:
                    continue
                if r > r1:
                    break
                vals = _trim(vals[c0 - 1:c1] if c0 > 1 or c1 < 16384 else vals)
                if not vals:
                    continue
                line_len = sum(len(_fmt(v)) + 1 for v in vals) + 6
                if picked and (len(picked) >= max_rows or size + line_len > budget):
                    next_row = r
                    break
                picked.append((r, [None] * (c0 - 1) + vals if c0 > 1 else vals))
                size += line_len
    except ValueError as exc:
        return str(exc)

    title = f"# {file_path.name} › {s.name}"
    if formulas and file_path.suffix.lower() in (".xlsx", ".xlsm"):
        title += " (수식 표시)"
    if not picked:
        return title + "\n\n(이 범위에 값이 없습니다)"
    u = _used(picked)
    lines = [title, f"표시 {_a1(*u)} · {len(picked)}행", ""] + _tsv(picked, u[2], u[3])
    if next_row:
        lines += ["", f"※ 응답 한도에서 멈췄습니다. 이어 읽기: start_row={next_row}"
                  + (f", range=\"{range}\"" if range else "")]
    return "\n".join(lines)


def _columns(header: list, rows: list[tuple[int, list]]) -> list[int]:
    width = max([len(header)] + [len(v) for _, v in rows]) if rows or header else 0
    return [c for c in range(1, width + 1)
            if (c - 1 < len(header) and _fmt(header[c - 1])) or any(c - 1 < len(v) and _fmt(v[c - 1]) for _, v in rows)]


def _col_name(header: list, c: int) -> str:
    name = _fmt(header[c - 1]) if c - 1 < len(header) else ""
    return f"{get_column_letter(c)}:{name[:40]}" if name else get_column_letter(c)


def _table(sheets: list[Sheet], sheet: str, header_row: int):
    """시트를 (시트, 머리글 행 번호, 머리글 값, 데이터 행들)로 나눈다."""
    s = _pick_sheet(sheets, sheet)
    rows = _scan(s)
    if not rows:
        return s, None, [], []
    hr = header_row if header_row > 0 else _header_row(rows)
    header = next((v for r, v in rows if r == hr), [])
    data = [(r, v) for r, v in rows if r > hr]
    return s, hr, header, data


@mcp.tool()
@_safe
def sheet_stats(path: str, sheet: str = "", header_row: int = 0) -> str:
    """시트를 다 읽지 않고 열마다 요약한다: 채워진 칸 수, 값 종류, 숫자 최소·최대·평균·합계,
    날짜 범위, 글자 열의 고유값 수와 자주 나오는 값. 큰 표를 파악할 때 read_sheet보다 훨씬 적게 든다.

    Args:
        path: 파일 경로.
        sheet: 시트 이름 또는 번호. 비우면 첫 번째 보이는 시트.
        header_row: 머리글 행 번호. 0이면 자동 추정 (맨 위 제목 줄은 건너뜀).
    """
    try:
        file_path = _file(path)
        with _book(file_path) as sheets:
            s, hr, header, data = _table(sheets, sheet, header_row)
    except ValueError as exc:
        return str(exc)
    if hr is None:
        return f"# {file_path.name} › {s.name}\n\n빈 시트입니다."

    cols = _columns(header, data)
    if len(cols) * len(data) > STATS_MAX_CELLS:
        data = data[: STATS_MAX_CELLS // max(1, len(cols))]
        note = f"\n※ 너무 커서 앞쪽 {len(data)}행만 요약했습니다."
    else:
        note = ""
    lines = [f"# {file_path.name} › {s.name}",
             f"머리글 {hr}행 · 데이터 {len(data)}행 ({data[0][0] if data else '-'}~{data[-1][0] if data else '-'}행) · 열 {len(cols)}개",
             ""]
    for c in cols:
        vals = [v[c - 1] for _, v in data if c - 1 < len(v) and _fmt(v[c - 1]) != ""]
        numvals = [v for v in vals if not isinstance(v, (datetime, date)) and _num(v) is not None]
        nums = [_exact(v) for v in numvals]
        dates = [v for v in vals if isinstance(v, (datetime, date))]
        texts = [_fmt(v) for v in vals if _num(v) is None and not isinstance(v, (datetime, date, bool))]
        bools = [v for v in vals if isinstance(v, bool)]
        kinds = [(k, n) for k, n in (("숫자", len(nums)), ("날짜", len(dates)), ("글자", len(texts)), ("참/거짓", len(bools))) if n]
        kind = " · ".join(f"{k} {n}" for k, n in kinds) if len(kinds) > 1 else (kinds[0][0] if kinds else "비어 있음")
        parts = [f"- {_col_name(header, c)} — 채움 {len(vals)}/{len(data)} · {kind}"]
        if nums:
            try:
                total = sum(nums)
            except (OverflowError, ValueError):
                total = float("nan")
            try:
                mean = total / len(nums)
            except (OverflowError, ValueError):
                mean = float("inf") if total > 0 else float("-inf")
            lo, hi = min(zip(nums, range(len(nums))))[1], max(zip(nums, range(len(nums))))[1]
            lo_t = numvals[lo] if isinstance(numvals[lo], str) else nums[lo]  # 글자(CSV)는 적힌 그대로
            hi_t = numvals[hi] if isinstance(numvals[hi], str) else nums[hi]
            parts.append(f"  숫자: 최소 {_fmt(lo_t)} · 최대 {_fmt(hi_t)} · 평균 {mean:,.4g} · 합계 {_fmt(total)}")
        if dates:
            ds = sorted(d if isinstance(d, datetime) else datetime(d.year, d.month, d.day) for d in dates)
            parts.append(f"  날짜: {_fmt(ds[0])} ~ {_fmt(ds[-1])}")
        if texts:
            counts: dict[str, int] = {}
            for t in texts:
                counts[t] = counts.get(t, 0) + 1
            top = sorted(counts.items(), key=lambda kv: -kv[1])
            if len(counts) <= 15 or top[0][1] > 1:
                shown = " · ".join(f"{k[:30]} {n}" for k, n in top[:8])
                more = f" · …외 {len(counts) - 8}종" if len(counts) > 8 else ""
                parts.append(f"  글자: 고유 {len(counts)}종 — {shown}{more}")
            else:
                parts.append(f"  글자: 모두 다름 ({len(counts)}종) — 예: {' · '.join(k[:30] for k in list(counts)[:3])}")
        lines.append("\n".join(parts))
    return _clean("\n".join(lines) + note)


_COND_RE = re.compile(r"^\s*(.+?)\s*(>=|<=|!=|!~|=|>|<|~)\s*(.*?)\s*$")


def _resolve_column(name: str, header: list, cols: list[int]) -> int:
    key = name.strip().casefold()
    labels = {c: _fmt(header[c - 1]).casefold() if c - 1 < len(header) else "" for c in cols}
    exact = [c for c, lab in labels.items() if lab == key]
    if len(exact) == 1:
        return exact[0]
    if re.fullmatch(r"[a-z]{1,3}", key):
        try:
            c = column_index_from_string(key.upper())
        except ValueError:
            c = 0
        if c in cols:
            return c
    partial = [c for c, lab in labels.items() if key and key in lab]
    if len(partial) == 1:
        return partial[0]
    names = ", ".join(_col_name(header, c) for c in cols)
    why = "여러 열과 겹칩니다" if partial or exact else "없습니다"
    raise ValueError(f"열 '{name}' 이(가) {why}. 열 이름 또는 문자(A, B…)로 지정하세요.\n열: {names}")


def _as_date(s: str):
    try:
        return datetime.fromisoformat(s.strip())
    except ValueError:
        return None


def _match(v, op: str, want: str) -> bool:
    text = _fmt(v)
    if op in ("~", "!~"):
        hit = want.casefold() in text.casefold()
        return hit if op == "~" else not hit
    if want == "" and op in ("=", "!="):
        return (text == "") == (op == "=")
    if isinstance(v, (datetime, date)) and _as_date(want):
        a = v if isinstance(v, datetime) else datetime(v.year, v.month, v.day)
        b = _as_date(want)
    else:
        a, b = _exact(v), _exact(want)
        if a is None or b is None:
            if op in (">", "<", ">=", "<="):
                # 숫자 조건인데 칸이 숫자가 아니면("2025–2026" 등) 크기를 비교할 수 없으므로 제외한다.
                if b is not None or text == "":
                    return False
            a, b = text.casefold(), want.casefold()
    return _cmp(a, b, op)


def _cmp(a, b, op: str) -> bool:
    return {"=": a == b, "!=": a != b, ">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b}[op]


@mcp.tool()
@_safe
def query_sheet(
    path: str,
    where: str = "",
    sheet: str = "",
    columns: str = "",
    header_row: int = 0,
    max_rows: int = 200,
    max_chars: int = 20000,
) -> str:
    """조건에 맞는 행만 골라 읽는다 (필요한 열만 고를 수도 있음). 큰 표에서 토큰을 가장 아끼는 방법.

    Args:
        path: 파일 경로.
        where: 조건. ';'로 여러 개를 이으면 모두 만족하는 행.
            연산자: = != > < >= <= ~(포함) !~(포함 안 함). 값을 비우면 빈 칸: "비고="
            예: "부서=DFT; 금액>=1000", "상태~진행", "날짜>=2026-01-01"
            열은 머리글 이름(대소문자 무시, 일부만 써도 하나로 정해지면 됨) 또는 열 문자(A, B…).
        sheet: 시트 이름 또는 번호. 비우면 첫 번째 보이는 시트.
        columns: 보여줄 열 (쉼표로 구분, 이름 또는 문자). 비우면 전체 열.
        header_row: 머리글 행 번호. 0이면 자동 추정.
        max_rows: 보여줄 최대 행 수. 일치 개수는 전체를 센다.
        max_chars: 응답 최대 글자 수.
    """
    try:
        file_path = _file(path)
        with _book(file_path) as sheets:
            s, hr, header, data = _table(sheets, sheet, header_row)
            if hr is None:
                return f"# {file_path.name} › {s.name}\n\n빈 시트입니다."
            cols = _columns(header, data)
            conds = []
            for part in [p for p in re.split(r";|&&", where) if p.strip()]:
                m = _COND_RE.match(part)
                if not m:
                    return f"조건을 이해하지 못했습니다: '{part.strip()}' (예: 금액>=1000, 상태~진행)"
                conds.append((_resolve_column(m.group(1), header, cols), m.group(2), m.group(3).strip().strip("'\"")))
            show = [_resolve_column(c, header, cols) for c in columns.split(",") if c.strip()] or cols
    except ValueError as exc:
        return str(exc)

    hits = [(r, v) for r, v in data
            if all(_match(v[c - 1] if c - 1 < len(v) else None, op, want) for c, op, want in conds)]
    lines = [f"# {file_path.name} › {s.name}",
             f"조건: {where.strip() or '(없음)'} → 일치 {len(hits)}행 / 데이터 {len(data)}행 (머리글 {hr}행)", ""]
    out = ["행\t" + "\t".join(_col_name(header, c) for c in show)]
    size = len(out[0])
    shown = 0
    for r, v in hits[: max(1, min(max_rows, 5000))]:
        cells = [_fmt(v[c - 1]) if c - 1 < len(v) else "" for c in show]
        line = f"{r}\t" + "\t".join(cells).rstrip("\t")
        if shown and size + len(line) > max_chars:
            break
        out.append(line)
        size += len(line) + 1
        shown += 1
    lines += out
    if shown < len(hits):
        lines += ["", f"※ {len(hits)}행 중 {shown}행만 표시했습니다. 조건을 좁히거나 columns로 열을 줄이세요."]
    return _clean("\n".join(lines))


@mcp.tool()
@_safe
def search_excel(query: str, path: str = "~/Downloads") -> str:
    """파일 하나 또는 폴더 전체의 스프레드시트에서 문구를 찾는다. 일치하는 행마다 한 줄
    (파일 › 시트!셀: 그 행의 값). 내용이 같은 사본 파일은 건너뛴다.

    Args:
        query: 찾을 문구 (대소문자 무시). 4글자 이하 영문·숫자는 단어 단위로만 일치.
        path: 파일 또는 폴더. 기본값은 다운로드 폴더.
    """
    needle = query.strip().lower()
    if not needle:
        return "검색어가 비어 있습니다."
    try:
        target = _resolve(path)
    except ValueError as exc:
        return str(exc)
    if target.is_dir():
        files = _excel_files(target)
    elif target.is_file():
        try:
            files = [_file(str(target))]
        except ValueError as exc:
            return str(exc)
    else:
        return f"경로가 없습니다: {target}"

    pat = _search_pattern(needle)
    start = time.monotonic()
    hits: list[str] = []
    total = 0
    seen: dict[str, str] = {}
    skipped, unread = [], []
    for p in files:
        if time.monotonic() - start > SEARCH_BUDGET_S:
            unread.append(p.name)
            continue
        fp = _fingerprint(p)
        if fp["digest"] and fp["digest"] in seen:
            skipped.append(f"{p.name}(= {seen[fp['digest']]})")
            continue
        if fp["digest"]:
            seen[fp["digest"]] = p.name
        try:
            with _book(p) as sheets:
                for s in sheets:
                    for r, vals in s.rows():
                        texts = [_fmt(v) for v in vals]
                        cols = [i for i, t in enumerate(texts) if t and pat.search(t.lower())]
                        if not cols:
                            continue
                        total += 1
                        if len(hits) < MAX_SEARCH_HITS:
                            row = " | ".join(t for t in texts if t)
                            if len(row) > 200:
                                row = row[:200] + "…"
                            more = f" (+{len(cols) - 1}칸)" if len(cols) > 1 else ""
                            hits.append(f"- {p.name} › {s.name}!{get_column_letter(cols[0] + 1)}{r}{more}: {row}")
        except ValueError:
            continue

    lines = [f"'{query}' 검색: {total}행 일치" + (f" (처음 {len(hits)}행 표시)" if total > len(hits) else ""), ""]
    lines += hits or ["(일치하는 곳이 없습니다)"]
    if skipped:
        lines += ["", "내용이 같아 건너뛴 사본: " + ", ".join(skipped)]
    if unread:
        lines += ["", f"※ 시간 한도로 {len(unread)}개 파일은 검색하지 못했습니다. 파일을 지정해 다시 검색하세요."]
    return _clean("\n".join(lines))


def _change(xa: str, xb: str, width: int = 80) -> str:
    """바뀐 부분이 보이도록 공통 앞부분·뒷부분을 줄여 "이전" → "이후"로."""
    if len(xa) <= width and len(xb) <= width:
        return f'"{xa}" → "{xb}"'
    p = 0
    while p < min(len(xa), len(xb)) and xa[p] == xb[p]:
        p += 1
    s = 0
    while s < min(len(xa), len(xb)) - p and xa[-1 - s] == xb[-1 - s]:
        s += 1
    lead = max(0, p - 15)

    def cut(x: str) -> str:
        mid = x[lead:len(x) - s + 15 if s > 15 else len(x)]
        if len(mid) > width:
            mid = mid[:width] + "…"
        return ("…" if lead else "") + mid + ("…" if s > 15 else "")

    return f'"{cut(xa)}" → "{cut(xb)}"'


def _row_key(vals: list) -> tuple[str, ...]:
    return tuple(_fmt(v) for v in _trim(vals))


@mcp.tool()
@_safe
def diff_excel(path_a: str, path_b: str, sheet: str = "", max_chars: int = 20000) -> str:
    """두 스프레드시트(버전)를 비교해 바뀐 것만 보여준다: 추가·삭제된 시트, 행 추가·삭제,
    바뀐 셀(이전 → 이후). 두 파일을 통째로 읽는 것보다 훨씬 적게 든다.

    Args:
        path_a: 이전 파일.
        path_b: 이후 파일.
        sheet: 특정 시트만 비교 (비우면 이름이 같은 시트끼리 모두).
        max_chars: 응답 최대 글자 수.

    행이 끼워지거나 빠져도 나머지 행은 맞춰서 비교한다. 열이 끼워지면 많은 셀이 바뀐 것으로 보일 수 있다.
    """
    try:
        fa, fb = _file(path_a), _file(path_b)
        with _book(fa) as sa:
            A = {s.name: _scan(s) for s in sa}
        with _book(fb) as sb:
            B = {s.name: _scan(s) for s in sb}
    except ValueError as exc:
        return str(exc)

    names = [n for n in A if n in B]
    if sheet:
        names = [n for n in names if n.casefold() == sheet.casefold()]
        if not names:
            return f"두 파일에 모두 있는 시트 '{sheet}' 가 없습니다. A: {', '.join(A)} / B: {', '.join(B)}"
    lines = [f"# 비교: {fa.name} → {fb.name}"]
    if not sheet:
        added = [n for n in B if n not in A]
        removed = [n for n in A if n not in B]
        if added:
            lines.append("시트 추가: " + ", ".join(f"{n}({len(B[n])}행)" for n in added))
        if removed:
            lines.append("시트 삭제: " + ", ".join(f"{n}({len(A[n])}행)" for n in removed))

    def show(r, vals):
        t = " | ".join(_fmt(v) for v in vals if _fmt(v))
        return t[:200] + "…" if len(t) > 200 else t

    changed_any = False
    for n in names:
        a, b = A[n], B[n]
        ka, kb = [_row_key(v) for _, v in a], [_row_key(v) for _, v in b]
        if ka == kb and [r for r, _ in a] == [r for r, _ in b]:
            continue
        out: list[str] = []
        sm = difflib.SequenceMatcher(None, ka, kb, autojunk=False)
        stats = {"~": 0, "+": 0, "-": 0}
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            pairs = []
            if tag == "replace":
                # 비슷한 행끼리 짝지어 셀 단위로 보여주고, 나머지는 추가·삭제로.
                for k in range(min(i2 - i1, j2 - j1)):
                    ra, rb = ka[i1 + k], kb[j1 + k]
                    width = max(len(ra), len(rb), 1)
                    same = sum(1 for x in range(width) if (ra[x] if x < len(ra) else "") == (rb[x] if x < len(rb) else ""))
                    if same >= width / 2:
                        pairs.append((i1 + k, j1 + k))
            pa = {i for i, _ in pairs}
            pb = {j for _, j in pairs}
            for i, j in pairs:
                (r_a, va), (r_b, vb) = a[i], b[j]
                width = max(len(va), len(vb))
                cells = []
                for x in range(width):
                    xa = _fmt(va[x]) if x < len(va) else ""
                    xb = _fmt(vb[x]) if x < len(vb) else ""
                    if xa != xb:
                        cells.append(f"{get_column_letter(x + 1)} {_change(xa, xb)}")
                where = f"행 {r_a}" if r_a == r_b else f"행 {r_a}→{r_b}"
                out.append(f"~ {where}: " + "; ".join(cells))
                stats["~"] += 1
            for i in range(i1, i2):
                if i not in pa:
                    out.append(f"- 행 {a[i][0]} (이전): {show(*a[i])}")
                    stats["-"] += 1
            for j in range(j1, j2):
                if j not in pb:
                    out.append(f"+ 행 {b[j][0]}: {show(*b[j])}")
                    stats["+"] += 1
        if not out:  # 값은 같고 위치(행 번호)만 바뀐 경우
            out.append(f"값은 같고 행 위치만 바뀌었습니다 ({a[0][0] if a else '-'}행 시작 → {b[0][0] if b else '-'}행 시작)")
        changed_any = True
        lines += ["", f"## {n} — 값 있는 행 {len(a)} → {len(b)} (수정 {stats['~']} · 추가 {stats['+']} · 삭제 {stats['-']})"]
        lines += out
    if not changed_any and len(lines) == 1:
        lines.append("\n값이 바뀐 곳이 없습니다 (서식·수식 자체의 변화는 비교하지 않음).")
    text = "\n".join(lines)
    if len(text) > max_chars:
        cut = text.rfind("\n", 0, max_chars)
        text = text[:cut] + f"\n\n※ 응답 한도({max_chars}자)에서 잘랐습니다. sheet=로 시트를 지정해 나눠 보세요."
    return _clean(text)


@mcp.tool()
@_safe
def ocr_excel(path: str, sheet: str = "", min_size: int = OCR_MIN_EDGE) -> str:
    """시트에 붙여 넣은 그림(스크린샷·스캔·표 이미지) 속 글자를 OCR로 읽는다 (xlsx만).
    OCR 엔진은 OS에 맞게 자동 선택된다 (macOS Vision / Windows OCR / RapidOCR / Tesseract).

    Args:
        path: 파일 경로.
        sheet: 특정 시트만 (비우면 모든 시트).
        min_size: 긴 변이 이보다 작은 그림(아이콘)은 건너뛴다.
    """
    try:
        file_path = _file(path)
    except ValueError as exc:
        return str(exc)
    if file_path.suffix.lower() not in (".xlsx", ".xlsm"):
        return "그림 OCR은 xlsx·xlsm 파일만 지원합니다."
    if not _ocr_ready():
        return _ocr_status()
    try:
        wb = openpyxl.load_workbook(file_path)
    except Exception as exc:
        return f"Excel 파일로 열 수 없습니다: {file_path.name} ({type(exc).__name__})"
    targets = wb.worksheets
    if sheet:
        targets = [ws for ws in wb.worksheets if ws.title.casefold() == sheet.casefold()]
        if not targets:
            return f"시트를 찾지 못했습니다: {sheet}\n시트 목록: {', '.join(wb.sheetnames)}"

    lines = [f"# {file_path.name} — 그림 OCR ({ocr_backends.backend_name()})"]
    done = 0
    seen: set[str] = set()
    skipped = 0
    for ws in targets:
        part = []
        for img in ws._images:
            if done >= MAX_OCR_IMAGES_PER_CALL:
                break
            try:
                blob = img._data()
            except Exception:
                continue
            h = hashlib.sha1(blob).hexdigest()
            if h in seen:
                continue
            seen.add(h)
            try:
                anchor = img.anchor._from
                cell = f"{get_column_letter(anchor.col + 1)}{anchor.row + 1}"
            except Exception:
                cell = "?"
            try:
                text, size = _ocr_bytes(blob, min_size)
            except Exception as exc:
                part.append(f"[{cell}] OCR 실패: {exc}")
                continue
            if text is None:
                skipped += 1
                continue
            done += 1
            part.append(f"[{cell} · {size[0]}×{size[1]}]\n{text or '(글자 없음)'}")
        if part:
            lines += ["", f"## {ws.title}"] + part
    if done == 0 and len(lines) == 1:
        lines.append("\n읽을 그림이 없습니다." + (f" (작거나 열 수 없는 그림 {skipped}개 건너뜀)" if skipped else ""))
    elif skipped:
        lines.append(f"\n※ 작거나 열 수 없는 그림(EMF 등) {skipped}개는 건너뛰었습니다.")
    if done >= MAX_OCR_IMAGES_PER_CALL:
        lines.append(f"※ 한 번에 그림 {MAX_OCR_IMAGES_PER_CALL}개까지만 읽습니다. sheet=로 나눠 읽으세요.")
    return _clean("\n".join(lines))


@mcp.prompt()
def summarize_workbook(path: str) -> str:
    """스프레드시트를 업무용으로 요약하는 프롬프트 템플릿."""
    return (
        f"'{path}' 를 요약해줘. 먼저 excel_outline으로 구조를 보고, 큰 시트는 sheet_stats로 열을 요약한 뒤 "
        "필요한 부분만 query_sheet나 read_sheet(range=...)로 읽어.\n\n"
        "1. 이 파일의 목적 (한 줄)\n"
        "2. 시트별 내용과 핵심 수치\n"
        "3. 눈에 띄는 값 (최대·최소, 이상치, 빈 칸이 많은 열)\n"
        "4. 확인이 필요한 부분 (계산값 없는 수식, 숨김 시트 등)\n\n"
        "원문에 없는 내용은 추측하지 말고 '불명확'으로 표시해줘."
    )


if __name__ == "__main__":
    mcp.run()

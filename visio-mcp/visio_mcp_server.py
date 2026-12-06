"""Visio(vsdx·vsdm) 다이어그램 추출 MCP 서버

로컬에서만 동작하는 stdio 방식 MCP 서버입니다.
파일 내용은 이 프로세스가 실행되는 PC를 벗어나지 않고,
AI에게는 이 서버가 반환하기로 한 텍스트만 전달됩니다.

만들기: 논리 회로 넷리스트(구조적 Verilog·JSON) → 게이트 기호 회로도, PowerPoint 슬라이드 → Visio 페이지.
간이 미리보기 PNG로 결과를 눈으로 확인할 수 있다.

다이어그램을 그림이 아니라 구조로 돌려준다: 도형(글자·종류·도형 데이터), 컨테이너/스윔레인 소속,
연결선(A → B : 라벨). 그림으로 보는 것보다 토큰이 훨씬 적고, 흐름을 그대로 따라갈 수 있다.
vsdx 내부 XML을 직접 읽으므로 Visio가 없어도(macOS·Linux 포함) 동작한다.
옛 .vsd(바이너리) 형식은 읽지 못한다 → Visio에서 .vsdx로 저장해서 쓴다.

실행:
    python visio_mcp_server.py

AI 앱 설정 예 (claude_desktop_config.json 등):
    {
      "mcpServers": {
        "visio": {
          "command": "python",
          "args": ["/path/to/visio_mcp_server.py"],
          "env": {"VISIO_ALLOWED_DIRS": "/Users/<you>/Downloads"}
        }
      }
    }
"""

from __future__ import annotations

import hashlib
import io
import errno
import os
import posixpath
import re
import sys
import time
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

try:
    from mcp.server.mcpserver import Image, MCPServer as _Server  # mcp >= 2.0
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _Server, Image  # mcp < 2.0

# 다이어그램에 붙여 넣은 그림 속 글자 OCR 엔진은 OS에 맞게 자동으로 고른다 (같은 폴더의 ocr_backends.py).
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from PIL import Image as PILImage

    import ocr_backends

    OCR_IMPORTED = True
except ImportError:
    OCR_IMPORTED = False

mcp = _Server("visio-reader", version="1.1.0")

EXTS = (".vsdx", ".vsdm")
LEGACY_EXTS = (".vsd", ".vss", ".vst")
MAX_FILE_MB = 100
MAX_PART_MB = 200  # 압축을 푼 XML 한 개의 최대 크기 (압축 폭탄 방지)
DEFAULT_MAX_CHARS = 30000
MAX_TEXT = 300
MAX_SEARCH_HITS = 50
SEARCH_BUDGET_S = 40.0
SIMILAR_THRESHOLD = 0.6
MAX_OCR_IMAGES_PER_CALL = 40
OCR_MIN_EDGE = 100
def _time_budget() -> float:
    """create_visio_schematic 호출 하나의 전체 시간 예산 (초). 기본 9초 — 1 MB 입력도 10초 안에 끝나거나 멈춘다
    (저장·다시 읽기 확인 시간 여유 포함).
    큰 설계를 일부러 그릴 때만 VISIO_TIME_BUDGET_S로 늘린다 (2~300)."""
    try:
        v = float(os.environ.get("VISIO_TIME_BUDGET_S", "") or 9.0)
    except ValueError:
        v = 9.0
    return max(2.0, min(v, 300.0))


RTLNA_TIMEOUT_S = 8.0       # rtlna 자식 프로세스 상한 (남은 예산이 더 적으면 그만큼)

V = "http://schemas.microsoft.com/office/visio/2012/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"
_REL_ID = f"{{{R}}}id"

_doc_cache: dict[str, "Doc"] = {}
_ocr_cache: dict[str, str] = {}


def _q(tag: str) -> str:
    return f"{{{V}}}{tag}"


# ---------------------------------------------------------------- 경로 · 공통

def _allowed_dirs() -> list[Path]:
    """VISIO_ALLOWED_DIRS 환경변수로 접근 가능 디렉터리를 제한한다 (여러 개는 OS 경로 구분자로).

    설정하지 않았거나 비어 있으면 빈 목록 → 어떤 파일도 읽거나 쓰지 않는다 (홈 폴더 전체를 암묵적으로 허용하지 않는다).
    """
    raw = os.environ.get("VISIO_ALLOWED_DIRS", "")
    return [Path(p.strip()).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


_NO_ALLOWED_DIRS = (
    "VISIO_ALLOWED_DIRS 환경변수가 설정되지 않아 어떤 파일도 읽거나 쓰지 않습니다.\n"
    "쓸 폴더를 지정한 뒤 서버를 다시 시작하세요 (여러 개는 '" + os.pathsep + "'로 구분). 예:\n"
    "  claude mcp add visio -s user -e VISIO_ALLOWED_DIRS=/Users/<you>/Downloads -- "
    "/path/to/.venv/bin/python /path/to/visio_mcp_server.py"
)


def _resolve(path_str: str, for_write: bool = False) -> Path:
    """경로를 검증하고 해석한다. 허용 범위 밖이면 예외를 던진다.
    상대 경로: 읽기는 허용 폴더들에서 있는 파일을 찾고, 쓰기(for_write)는 항상 첫 번째 허용 폴더 기준
    (다른 허용 폴더에 같은 이름 파일이 있어도 그 파일을 덮어쓰지 않는다)."""
    if not _allowed_dirs():
        raise ValueError(_NO_ALLOWED_DIRS)
    path = Path(path_str).expanduser()
    if not path.is_absolute() and for_write:
        path = (_allowed_dirs()[0] / path).resolve()
    elif not path.is_absolute():
        for base in _allowed_dirs():
            candidate = (base / path).resolve()
            if candidate.exists():
                path = candidate
                break
        else:
            # 아직 없는 파일(저장 경로): 첫 번째 허용 폴더 기준 (서버 작업 폴더가 아니라)
            path = (_allowed_dirs()[0] / path).resolve()
    else:
        path = path.resolve()

    allowed = _allowed_dirs()
    if not any(path == base or base in path.parents for base in allowed):
        raise ValueError(
            f"허용되지 않은 경로입니다: {path}\n"
            f"허용 범위: {', '.join(str(b) for b in allowed)}"
        )
    return path


def _visio_files(base: Path, legacy: bool = False) -> list[Path]:
    exts = EXTS + (LEGACY_EXTS if legacy else ())
    return sorted(
        (p for p in base.iterdir()
         if p.suffix.lower() in exts and not p.name.startswith("~$") and p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _file_key(path: Path) -> str:
    st = path.stat()
    return f"{path}|{st.st_mtime_ns}|{st.st_size}"


def _clean(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


def _search_pattern(needle: str) -> re.Pattern:
    """소문자 검색어의 정규식. 4글자 이하 영문·숫자 검색어는 단어 단위로만 찾는다."""
    pat = re.escape(needle)
    if len(needle) <= 4:
        if needle[0].isascii() and needle[0].isalnum():
            pat = r"(?<![0-9a-z])" + pat
        if needle[-1].isascii() and needle[-1].isalnum():
            pat += r"(?![0-9a-z])"
    return re.compile(pat)


def _short(text: str, n: int = MAX_TEXT) -> str:
    return text if len(text) <= n else text[:n] + "…"


# ---------------------------------------------------------------- vsdx 읽기

class Shape:
    __slots__ = ("id", "name", "master", "text", "data", "links", "parent", "children", "one_d",
                 "foreign", "image_rel", "x", "y", "w", "h", "container", "refs", "begin_arrow", "end_arrow")

    def __init__(self, sid: str):
        self.id = sid
        self.name = self.master = self.text = ""
        self.data: list[tuple[str, str]] = []
        self.links: list[str] = []
        self.parent: str | None = None
        self.children: list[str] = []
        self.one_d = self.foreign = self.container = False
        self.image_rel = ""
        self.x = self.y = self.w = self.h = 0.0
        self.refs: set[str] = set()
        self.begin_arrow = self.end_arrow = None


class Page:
    def __init__(self, index: int, name: str, background: bool):
        self.index, self.name, self.background = index, name, background
        self.shapes: dict[str, Shape] = {}
        self.top: list[str] = []
        self.ends: dict[str, dict[str, str]] = {}  # 연결선 id → {"begin": 도형 id, "end": 도형 id}
        self.rels: dict[str, str] = {}  # 페이지 관계 rId → 패키지 안 경로 (그림)
        self.member_of: dict[str, str] = {}  # 도형 id → 컨테이너 id


class Doc:
    def __init__(self, path: Path):
        self.path = path
        self.pages: list[Page] = []
        self.title = ""


def _read_part(z: zipfile.ZipFile, name: str) -> bytes:
    info = z.getinfo(name)
    if info.file_size > MAX_PART_MB * 1_048_576:
        raise ValueError(f"파일 안의 {name} 이(가) 너무 큽니다.")
    return z.read(name)


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """part의 관계: rId → (종류, 패키지 안 절대 경로)."""
    folder, name = posixpath.split(part)
    rel_path = posixpath.join(folder, "_rels", name + ".rels")
    if rel_path not in z.namelist():
        return {}
    out = {}
    for rel in ET.fromstring(_read_part(z, rel_path)).findall(f"{{{PR}}}Relationship"):
        if rel.get("TargetMode") == "External":
            continue
        target = rel.get("Target", "")
        full = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id")] = (rel.get("Type", "").rsplit("/", 1)[-1], full)
    return out


def _cells(el) -> dict[str, ET.Element]:
    return {c.get("N"): c for c in el.findall(_q("Cell"))}


def _sections(el) -> dict[str, ET.Element]:
    return {s.get("N"): s for s in el.findall(_q("Section"))}


def _shape_text(el) -> str | None:
    t = el.find(_q("Text"))
    if t is None:
        return None
    raw = "".join(t.itertext())
    return " ".join(line.strip() for line in raw.replace("\r", "\n").replace(" ", "\n").split("\n") if line.strip())


def _rows(section) -> dict[str, dict[str, ET.Element]]:
    """섹션의 행 이름(N 또는 IX) → 셀들. Del='1' 행은 삭제 표시."""
    out = {}
    if section is None:
        return out
    for row in section.findall(_q("Row")):
        key = row.get("N") or row.get("IX") or str(len(out))
        out[key] = {"__del__": row} if row.get("Del") == "1" else _cells(row)
    return out


def _merged_rows(inst, master, name: str) -> dict[str, dict[str, ET.Element]]:
    """인스턴스 섹션을 마스터 섹션 위에 덮어쓴다 (도형 데이터·사용자 셀 상속)."""
    base = _rows(_sections(master).get(name)) if master is not None else {}
    for key, cells in _rows(_sections(inst).get(name)).items():
        if "__del__" in cells:
            base.pop(key, None)
        else:
            merged = dict(base.get(key, {}))
            merged.update(cells)
            base[key] = merged
    return base


def _v(cell) -> str:
    return (cell.get("V") or "").strip() if cell is not None else ""


def _num(cell) -> float:
    try:
        return float(cell.get("V")) if cell is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


_SHEET_REF = re.compile(r"Sheet\.(\d+)!")
_ID_SUFFIX = re.compile(r"\[\d+\]")
_CONTAINER_HINT = re.compile(r"container|swimlane|swim lane|컨테이너|스윔 ?레인|separator", re.I)


def _master_shapes(z: zipfile.ZipFile, masters_part: str) -> tuple[dict[str, str], dict[str, dict]]:
    """마스터 ID → 이름, 마스터 ID → {"top": 첫 도형, "byid": {도형 id: 도형}}."""
    names, shapes = {}, {}
    if not masters_part or masters_part not in z.namelist():
        return names, shapes
    rels = _rels(z, masters_part)
    for m in ET.fromstring(_read_part(z, masters_part)).findall(_q("Master")):
        mid = m.get("ID")
        names[mid] = m.get("Name") or m.get("NameU") or ""
        rel = m.find(_q("Rel"))
        part = rels.get(rel.get(_REL_ID), ("", ""))[1] if rel is not None else ""
        if not part or part not in z.namelist():
            continue
        root = ET.fromstring(_read_part(z, part))
        top = root.find(f"{_q('Shapes')}/{_q('Shape')}")
        byid = {s.get("ID"): s for s in root.iter(_q("Shape"))}
        shapes[mid] = {"top": top, "byid": byid}
    return names, shapes


def _parse_shape(el, page: Page, parent: Shape | None, masters: tuple, inherited_master: str | None) -> Shape:
    names, mshapes = masters
    sid = el.get("ID")
    s = Shape(sid)
    s.parent = parent.id if parent else None
    mid = el.get("Master") or inherited_master
    mel = None
    if mid and mid in mshapes:
        if el.get("MasterShape"):
            mel = mshapes[mid]["byid"].get(el.get("MasterShape"))
        elif el.get("Master"):
            mel = mshapes[mid]["top"]
    s.master = names.get(el.get("Master"), "") if el.get("Master") else ""
    s.name = el.get("Name") or el.get("NameU") or ""

    cells = _cells(el)
    mcells = _cells(mel) if mel is not None else {}

    def cell(n):
        return cells.get(n) if n in cells else mcells.get(n)

    text = _shape_text(el)
    if text is None and mel is not None:
        text = _shape_text(mel)
    s.text = text or ""
    s.one_d = cell("BeginX") is not None and cell("EndX") is not None
    s.foreign = el.get("Type") == "Foreign"
    if s.foreign:
        fd = el.find(_q("ForeignData"))
        rel = fd.find(_q("Rel")) if fd is not None else None
        if rel is not None:
            s.image_rel = rel.get(_REL_ID) or ""
    s.x, s.y, s.w, s.h = (_num(cell(n)) for n in ("PinX", "PinY", "Width", "Height"))
    ba, ea = cell("BeginArrow"), cell("EndArrow")
    s.begin_arrow = _num(ba) if ba is not None else None
    s.end_arrow = _num(ea) if ea is not None else None
    rel_cell = cells.get("Relationships")
    if rel_cell is not None:
        s.refs = set(_SHEET_REF.findall(rel_cell.get("F") or ""))

    for key, row in _merged_rows(el, mel, "Property").items():
        if "__del__" in row or _v(row.get("Invisible")) in ("1", "TRUE"):
            continue
        vcell = row.get("Value")
        # F="No Formula"는 값을 넣지 않은 칸 (Visio 화면에는 빈칸으로 보인다).
        if vcell is None or (vcell.get("F") or "") == "No Formula":
            continue
        value = _v(vcell)
        if not value:
            continue
        label = _v(row.get("Label")) or key
        s.data.append((label, _short(value, 120)))
    for key, row in _merged_rows(el, mel, "Hyperlink").items():
        addr = _v(row.get("Address")) or _v(row.get("SubAddress"))
        if addr:
            desc = _v(row.get("Description"))
            s.links.append(f"{desc} <{addr}>" if desc and desc != addr else addr)
    user = _merged_rows(el, mel, "User")
    structure = _v(user.get("msvStructureType", {}).get("Value")).strip('"').lower()
    categories = _v(user.get("msvShapeCategories", {}).get("Value"))
    s.container = structure in ("container", "list") or bool(
        _CONTAINER_HINT.search(f"{s.master} {categories}") and not s.one_d)

    page.shapes[sid] = s
    subs = el.find(_q("Shapes"))
    if subs is not None:
        for child in subs.findall(_q("Shape")):
            c = _parse_shape(child, page, s, masters, mid)
            s.children.append(c.id)
    return s


def _assign_containers(page: Page) -> None:
    """도형의 컨테이너 소속을 정한다: Visio가 적어 둔 관계(Relationships 셀)를 먼저 쓰고,
    없으면 위치(컨테이너 영역 안에 도형 중심이 있는지)로 판단한다. 가장 작은 컨테이너를 고른다."""
    sh = page.shapes
    conts = [c for c in page.top if sh[c].container]
    if not conts:
        return

    def area(cid):
        return sh[cid].w * sh[cid].h

    for sid in page.top:
        s = sh[sid]
        if s.container and not s.refs:
            continue
        cands = set()
        for r in s.refs:
            if r in sh and sh[r].container and r != sid:
                cands.add(r)
        for cid in conts:
            if sid in sh[cid].refs and not s.container:
                cands.add(cid)
        if not cands and not s.one_d:
            for cid in conts:
                c = sh[cid]
                if cid != sid and abs(s.x - c.x) <= c.w / 2 and abs(s.y - c.y) <= c.h / 2 and area(cid) > s.w * s.h:
                    cands.add(cid)
        if s.container:  # 컨테이너 안의 컨테이너(교차 기능 순서도의 레인 등)는 더 큰 것에만
            cands = {c for c in cands if area(c) > area(sid)}
        if cands:
            page.member_of[sid] = min(cands, key=area)


def _load(path: Path) -> Doc:
    key = _file_key(path)
    if key in _doc_cache:
        return _doc_cache[key]
    doc = Doc(path)
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError(f"vsdx 파일로 열 수 없습니다: {path.name}. 암호·DRM이 걸렸거나 손상된 파일일 수 있습니다.")
    with z:
        names = z.namelist()
        doc_part = "visio/document.xml"
        drels = _rels(z, doc_part) if doc_part in names else {}
        pages_part = next((p for t, p in drels.values() if t == "pages"), "visio/pages/pages.xml")
        masters_part = next((p for t, p in drels.values() if t == "masters"), "visio/masters/masters.xml")
        if pages_part not in names:
            raise ValueError(f"Visio 페이지를 찾지 못했습니다: {path.name}")
        masters = _master_shapes(z, masters_part)
        if "docProps/core.xml" in names:
            core = ET.fromstring(_read_part(z, "docProps/core.xml"))
            doc.title = next((el.text or "" for el in core.iter() if el.tag.endswith("}title")), "").strip()

        prels = _rels(z, pages_part)
        for i, pel in enumerate(ET.fromstring(_read_part(z, pages_part)).findall(_q("Page")), start=1):
            page = Page(i, pel.get("Name") or pel.get("NameU") or f"Page-{i}", pel.get("Background") == "1")
            rel = pel.find(_q("Rel"))
            part = prels.get(rel.get(_REL_ID), ("", ""))[1] if rel is not None else ""
            if part and part in names:
                page.rels = {k: p for k, (t, p) in _rels(z, part).items()}
                root = ET.fromstring(_read_part(z, part))
                shapes = root.find(_q("Shapes"))
                if shapes is not None:
                    for el in shapes.findall(_q("Shape")):
                        page.top.append(_parse_shape(el, page, None, masters, None).id)
                connects = root.find(_q("Connects"))
                for c in connects.findall(_q("Connect")) if connects is not None else []:
                    end = {"BeginX": "begin", "EndX": "end"}.get(c.get("FromCell", ""))
                    if end and c.get("FromSheet") in page.shapes:
                        page.ends.setdefault(c.get("FromSheet"), {})[end] = c.get("ToSheet")
            _assign_containers(page)
            doc.pages.append(page)
    if len(_doc_cache) > 200:
        _doc_cache.clear()
    _doc_cache[key] = doc
    return doc


def _open(path: str) -> Doc:
    file_path = _resolve(path)
    if not file_path.is_file():
        raise ValueError(f"파일이 없습니다: {file_path}")
    ext = file_path.suffix.lower()
    if ext in LEGACY_EXTS:
        raise ValueError(
            f"{file_path.name}: 옛 Visio 바이너리 형식({ext})은 읽지 못합니다. "
            "Visio에서 '다른 이름으로 저장 → .vsdx'로 바꾸거나, LibreOffice Draw로 열어 .vsdx로 내보내세요."
        )
    if ext not in EXTS:
        raise ValueError(f"지원하지 않는 형식입니다: {file_path.name} (가능: {', '.join(EXTS)})")
    size_mb = file_path.stat().st_size / 1_048_576
    if size_mb > MAX_FILE_MB:
        raise ValueError(f"파일이 너무 큽니다 ({size_mb:.0f} MB > {MAX_FILE_MB} MB).")
    try:
        return _load(file_path)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"vsdx 파일을 해석하지 못했습니다: {file_path.name} ({type(exc).__name__}: {exc})")


def _parse_pages(spec: str, doc: Doc, include_background: bool) -> list[Page]:
    """"1,3", "2-4", 페이지 이름(쉼표 구분)으로 고른다. 비우면 전경 페이지 전부."""
    if not spec.strip():
        return [p for p in doc.pages if include_background or not p.background]
    out: list[Page] = []
    for part in [x.strip() for x in spec.split(",") if x.strip()]:
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            out += [p for p in doc.pages if a <= p.index <= b]
        elif part.isdigit():
            out += [p for p in doc.pages if p.index == int(part)]
        else:
            hit = [p for p in doc.pages if p.name.casefold() == part.casefold()]
            if not hit:
                raise ValueError(f"페이지를 찾지 못했습니다: {part}\n페이지: " +
                                 ", ".join(f"{p.index}.{p.name}" for p in doc.pages))
            out += hit
    seen = set()
    return [p for p in out if not (p.index in seen or seen.add(p.index))]


# ---------------------------------------------------------------- 다이어그램 → 글

def _connector_ids(page: Page) -> set[str]:
    return set(page.ends) | {sid for sid, s in page.shapes.items() if s.one_d}


def _label(page: Page, sid: str | None, n: int = 40) -> str:
    """연결선 끝에 쓸 도형 이름: 글자 → 글자 있는 상위 그룹 → 마스터 이름. 뒤에 [id]."""
    if sid is None or sid not in page.shapes:
        return "(연결 안 됨)"
    s = page.shapes[sid]
    cur = s
    while cur is not None and not cur.text:
        cur = page.shapes.get(cur.parent) if cur.parent else None
    base = cur.text if cur is not None else (s.master or s.name or "도형")
    return f"{_short(base, n)}[{(cur or s).id}]"


def _arrow(s: Shape) -> str:
    b, e = s.begin_arrow, s.end_arrow
    if b is None and e is None:
        return "→"
    b, e = (b or 0) > 0, (e or 0) > 0
    return "↔" if b and e else "←" if b else "→" if e else "—"


def _edges(page: Page) -> list[tuple[str, str, str, str]]:
    """(시작 라벨, 화살표, 끝 라벨, 연결선 글자). 화면 순서(위→아래, 왼→오)로."""
    out = []
    for cid, ends in page.ends.items():
        s = page.shapes[cid]
        out.append(((-round(s.y, 2), round(s.x, 2)), _label(page, ends.get("begin")), _arrow(s),
                    _label(page, ends.get("end")), s.text))
    out.sort(key=lambda e: e[0])
    return [e[1:] for e in out]


def _worth(page: Page, sid: str, endpoints: set[str]) -> bool:
    s = page.shapes[sid]
    return bool(s.text or s.data or s.links or s.container or sid in endpoints
                or any(_worth(page, c, endpoints) for c in s.children))


def _order(page: Page, ids: list[str]) -> list[str]:
    return sorted(ids, key=lambda i: (-round(page.shapes[i].y, 1), round(page.shapes[i].x, 1)))


def _page_text(page: Page, include_data: bool = True) -> tuple[str, dict]:
    sh = page.shapes
    conns = _connector_ids(page)
    endpoints = {v for e in page.ends.values() for v in e.values()}
    stats = {"shapes": 0, "edges": len(page.ends), "images": 0, "skipped": 0}
    lines: list[str] = []

    def node(sid: str, depth: int) -> None:
        s = sh[sid]
        if s.foreign:
            stats["images"] += 1
        if sid in conns:
            return
        if not _worth(page, sid, endpoints):
            if not s.foreign:
                stats["skipped"] += 1
            return
        pad = "  " * depth
        kind = f" ({s.master})" if s.master and s.master != s.text else ""
        if s.text or sid in endpoints or s.data or s.links:
            label = _short(s.text) if s.text else (s.name or "도형")
            lines.append(f"{pad}- [{sid}] {label}{kind}")
            stats["shapes"] += 1
            if include_data and s.data:
                lines.append(f"{pad}  · " + " | ".join(f"{k}: {v}" for k, v in s.data))
            for link in s.links[:3]:
                lines.append(f"{pad}  · 링크: {link}")
            deeper = depth + 1
        else:
            deeper = depth
        for c in _order(page, s.children):
            node(c, deeper)

    members: dict[str, list[str]] = {}
    for sid, cid in page.member_of.items():
        members.setdefault(cid, []).append(sid)
    containers = [c for c in page.top if sh[c].container]

    def container(cid: str, depth: int) -> None:
        c = sh[cid]
        title = c.text or c.master or "컨테이너"
        lines.append(f"{'  ' * depth}[{_short(title, 80)}] (컨테이너 [{cid}])")
        stats["shapes"] += 1
        if include_data and c.data:
            lines.append(f"{'  ' * depth}  · " + " | ".join(f"{k}: {v}" for k, v in c.data))
        for sid in _order(page, members.get(cid, [])):
            if sh[sid].container:
                container(sid, depth + 1)
            else:
                node(sid, depth + 1)
        for sub in _order(page, c.children):
            node(sub, depth + 1)

    for cid in _order(page, containers):
        if cid not in page.member_of:
            container(cid, 0)
    loose = [sid for sid in page.top if sid not in page.member_of and not sh[sid].container]
    if containers and any(_worth(page, s, endpoints) and s not in conns for s in loose):
        lines.append("[컨테이너 밖]")
        for sid in _order(page, loose):
            node(sid, 1)
    else:
        for sid in _order(page, loose):
            node(sid, 0)

    edges = _edges(page)
    if edges:
        lines += ["", "연결:"]
        for a, arrow, b, text in edges:
            lines.append(f"- {a} {arrow} {b}" + (f" : {_short(text, 80)}" if text else ""))
    lines_1d = [sid for sid in conns if sid not in page.ends and sh[sid].text]
    if lines_1d:
        lines += ["", "연결 안 된 선의 글자: " + " / ".join(_short(sh[s].text, 60) for s in _order(page, lines_1d))]
    return "\n".join(lines), stats


def _page_lines(page: Page) -> list[str]:
    """비교·검색·지문용 평평한 줄 목록."""
    out = []
    for sid, s in page.shapes.items():
        if s.text:
            out.append(s.text)
        out += [f"{k}: {v}" for k, v in s.data]
    out += [f"{a} {arrow} {b} {t}".strip() for a, arrow, b, t in _edges(page)]
    return out


# ---------------------------------------------------------------- 도구

@mcp.tool()
def list_visio(directory: str = "~/Downloads") -> str:
    """디렉터리의 Visio 파일(vsdx·vsdm) 목록: 페이지 수·페이지 이름·도형/연결 수, 그리고 내용이 같거나
    비슷한 다른 파일. 옛 .vsd 파일도 보여주지만 읽으려면 .vsdx로 저장해야 한다.

    Args:
        directory: 검색할 디렉터리. 기본값은 다운로드 폴더.
    """
    try:
        base = _resolve(directory)
    except ValueError as exc:
        return str(exc)
    if not base.is_dir():
        return f"디렉터리가 아닙니다: {base}"
    files = _visio_files(base, legacy=True)
    if not files:
        return f"{base} 에 Visio 파일이 없습니다."

    info = []
    for p in files:
        rec = {"path": p, "summary": "", "digest": None, "lines": set()}
        try:
            doc = _open(str(p))
            fg = [pg for pg in doc.pages if not pg.background]
            all_lines = [ln for pg in doc.pages for ln in _page_lines(pg)]
            shapes = sum(len(pg.shapes) - len(_connector_ids(pg)) for pg in fg)
            edges = sum(len(pg.ends) for pg in fg)
            names = ", ".join(pg.name for pg in fg[:6]) + (f" 외 {len(fg) - 6}" if len(fg) > 6 else "")
            rec["summary"] = f"페이지 {len(fg)} ({names}) · 도형 {shapes} · 연결 {edges}"
            if doc.title:
                rec["summary"] = f"'{_short(doc.title, 50)}' — " + rec["summary"]
            rec["digest"] = hashlib.sha1("\n".join(sorted(all_lines)).encode("utf-8", "replace")).hexdigest()
            rec["lines"] = set(all_lines)
        except ValueError as exc:
            rec["summary"] = str(exc).splitlines()[0]
        info.append(rec)

    lines = [f"{base} 의 Visio 파일 {len(files)}개:", ""]
    for i, rec in enumerate(info):
        st = rec["path"].stat()
        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        line = f"- {rec['path'].name} ({st.st_size / 1_048_576:.1f} MB, 수정 {mtime}) — {rec['summary']}"
        same = [o["path"].name for o in info[:i] if rec["digest"] and o["digest"] == rec["digest"]]
        if same:
            line += f"\n    ↳ 내용 동일: {same[0]}"
        elif rec["lines"]:
            best, best_name = 0.0, ""
            for o in info[:i]:
                if o["lines"] and o["digest"] != rec["digest"]:
                    score = len(rec["lines"] & o["lines"]) / len(rec["lines"] | o["lines"])
                    if score > best:
                        best, best_name = score, o["path"].name
            if best >= SIMILAR_THRESHOLD:
                line += f"\n    ↳ 유사 ({best:.0%}): {best_name} — diff_visio로 차이만 확인 가능"
        lines.append(line)
    return _clean("\n".join(lines))


@mcp.tool()
def visio_outline(path: str) -> str:
    """다이어그램의 구조만: 페이지마다 도형·연결·그림 수, 컨테이너/스윔레인 이름, 많이 쓴 도형 종류.
    어떤 페이지를 read_visio로 읽을지 정할 때 먼저 쓴다."""
    try:
        doc = _open(path)
    except ValueError as exc:
        return str(exc)
    lines = [f"# {doc.path.name}" + (f" — {doc.title}" if doc.title else "")]
    for pg in doc.pages:
        conns = _connector_ids(pg)
        shapes = [s for sid, s in pg.shapes.items() if sid not in conns]
        images = sum(s.foreign for s in shapes)
        conts = [pg.shapes[c].text or pg.shapes[c].master or f"[{c}]" for c in _order(pg, [c for c in pg.top if pg.shapes[c].container])]
        kinds = Counter(s.master for s in shapes if s.master and not s.container)
        head = f"\n## p.{pg.index} {pg.name}" + (" (배경 페이지)" if pg.background else "")
        body = f"도형 {len(shapes) - images} · 연결 {len(pg.ends)}" + (f" · 그림 {images} (ocr_visio로 읽기)" if images else "")
        lines += [head, body]
        if conts:
            lines.append("컨테이너: " + ", ".join(_short(c, 40) for c in conts[:15]))
        if kinds:
            lines.append("도형 종류: " + ", ".join(f"{k} {n}" for k, n in kinds.most_common(8)))
    return _clean("\n".join(lines))


@mcp.tool()
def read_visio(
    path: str,
    pages: str = "",
    include_data: bool = True,
    include_background: bool = False,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Visio 다이어그램을 구조로 읽는다: 도형([id] 글자 (도형 종류)), 도형 데이터, 컨테이너/스윔레인 소속,
    연결(A[id] → B[id] : 선 라벨). 도형은 위→아래, 왼→오른쪽 순서. 글자·데이터 없는 장식 도형은 뺀다.

    Args:
        path: 파일 경로 (.vsdx, .vsdm).
        pages: "1,3", "2-4" 또는 페이지 이름(쉼표 구분). 비우면 전경 페이지 전부.
        include_data: 도형 데이터(Shape Data) 포함 여부.
        include_background: 배경 페이지(제목 블록 등)도 포함.
        max_chars: 응답 최대 글자 수. 넘으면 페이지 단위로 멈추고 이어 읽을 pages를 알려준다.

    화살표: → 끝 쪽 화살표, ← 시작 쪽, ↔ 양쪽, — 화살표 없음 (화살표 정보가 없으면 그린 방향 →).
    """
    try:
        doc = _open(path)
        chosen = _parse_pages(pages, doc, include_background)
    except ValueError as exc:
        return str(exc)
    out = [f"# {doc.path.name}" + (f" — {doc.title}" if doc.title else "")]
    size = len(out[0])
    images = []
    for n, pg in enumerate(chosen):
        body, stats = _page_text(pg, include_data)
        block = f"\n## p.{pg.index} {pg.name}" + (" (배경)" if pg.background else "") + \
                f" — 도형 {stats['shapes']} · 연결 {stats['edges']}\n" + (body or "(글자 있는 도형 없음)")
        if stats["images"]:
            images.append(pg.index)
        if n and size + len(block) > max_chars:
            rest = ",".join(str(p.index) for p in chosen[n:])
            out.append(f"\n※ 응답 한도({max_chars}자)에서 멈췄습니다. 이어 읽기: pages=\"{rest}\"")
            break
        out.append(block)
        size += len(block)
    if images:
        out.append(f"\n※ 그림이 있는 페이지: {', '.join(map(str, images))} — 그림 속 글자는 ocr_visio로 읽을 수 있습니다.")
    return _clean("\n".join(out))


@mcp.tool()
def search_visio(query: str, path: str = "~/Downloads") -> str:
    """파일 하나 또는 폴더 전체의 Visio 다이어그램에서 문구를 찾는다 (도형 글자·도형 데이터·연결선 라벨).
    일치하는 도형마다 한 줄. 내용이 같은 사본 파일은 건너뛴다.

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
    files = _visio_files(target) if target.is_dir() else [target] if target.is_file() else []
    if not files:
        return f"검색할 Visio 파일이 없습니다: {target}"

    pat = _search_pattern(needle)
    start = time.monotonic()
    hits, total, seen, skipped, failed = [], 0, {}, [], []
    for p in files:
        if time.monotonic() - start > SEARCH_BUDGET_S:
            failed.append(f"{p.name}(시간 한도)")
            continue
        try:
            doc = _open(str(p))
        except ValueError as exc:
            if not target.is_dir():
                return str(exc)
            failed.append(p.name)
            continue
        digest = hashlib.sha1("\n".join(sorted(ln for pg in doc.pages for ln in _page_lines(pg)))
                              .encode("utf-8", "replace")).hexdigest()
        if digest in seen:
            skipped.append(f"{p.name}(= {seen[digest]})")
            continue
        seen[digest] = p.name
        for pg in doc.pages:
            for sid, s in pg.shapes.items():
                fields = [s.text] + [f"{k}: {v}" for k, v in s.data]
                found = [f for f in fields if f and pat.search(f.lower())]
                if not found:
                    continue
                total += 1
                if len(hits) < MAX_SEARCH_HITS:
                    where = f"{p.name} › p.{pg.index} {pg.name}"
                    kind = "연결선" if sid in pg.ends else (s.master or "도형")
                    hits.append(f"- {where} › [{sid}] ({kind}) {_short(' | '.join(found), 160)}")
    lines = [f"'{query}' 검색: {total}곳 일치" + (f" (처음 {len(hits)}곳 표시)" if total > len(hits) else ""), ""]
    lines += hits or ["(일치하는 곳이 없습니다)"]
    if skipped:
        lines += ["", "내용이 같아 건너뛴 사본: " + ", ".join(skipped)]
    if failed:
        lines += ["", "읽지 못한 파일: " + ", ".join(failed)]
    return _clean("\n".join(lines))


@mcp.tool()
def diff_visio(path_a: str, path_b: str) -> str:
    """두 다이어그램(버전)을 비교해 바뀐 것만: 페이지 추가·삭제, 도형 추가·삭제·글자/데이터 변경,
    연결 추가·삭제. 두 파일을 통째로 읽는 것보다 훨씬 적게 든다. 페이지는 이름으로 짝짓는다.
    """
    try:
        da, db = _open(path_a), _open(path_b)
    except ValueError as exc:
        return str(exc)

    lines = [f"# 비교: {da.path.name} → {db.path.name}"]
    pa = {p.name: p for p in da.pages}
    pb = {p.name: p for p in db.pages}
    if [n for n in pb if n not in pa]:
        lines.append("페이지 추가: " + ", ".join(n for n in pb if n not in pa))
    if [n for n in pa if n not in pb]:
        lines.append("페이지 삭제: " + ", ".join(n for n in pa if n not in pb))

    def nodes(pg: Page) -> dict[str, str]:
        conns = _connector_ids(pg)
        return {sid: s.text + (" {" + ", ".join(f"{k}: {v}" for k, v in s.data) + "}" if s.data else "")
                for sid, s in pg.shapes.items() if sid not in conns and (s.text or s.data)}

    changed = False
    for name in [n for n in pa if n in pb]:
        a, b = pa[name], pb[name]
        na, nb = nodes(a), nodes(b)
        out = []
        removed = {k: v for k, v in na.items() if k not in nb}
        added = {k: v for k, v in nb.items() if k not in na}
        # 다시 그려 id만 바뀐 같은 도형은 변경으로 치지 않는다.
        for k, v in list(removed.items()):
            twin = next((j for j, w in added.items() if w == v), None)
            if twin is not None:
                del removed[k], added[twin]
        for k in [k for k in na if k in nb and na[k] != nb[k]]:
            out.append(f"~ [{k}] \"{_short(na[k], 100)}\" → \"{_short(nb[k], 100)}\"")
        out += [f"- [{k}] {_short(v, 120)}" for k, v in removed.items()]
        out += [f"+ [{k}] {_short(v, 120)}" for k, v in added.items()]

        def edge_set(pg):
            # id는 다시 그리면 바뀌므로 빼고 글자로 비교한다.
            strip = _ID_SUFFIX.sub
            return Counter(f"{strip('', x)} {arrow} {strip('', y)}" + (f" : {t}" if t else "")
                           for x, arrow, y, t in _edges(pg))

        ea, eb = edge_set(a), edge_set(b)
        out += [f"- 연결 {e}" for e in (ea - eb).elements()]
        out += [f"+ 연결 {e}" for e in (eb - ea).elements()]
        if out:
            changed = True
            lines += ["", f"## {name}"] + out
    if not changed and len(lines) == 1:
        lines.append("\n도형 글자·데이터·연결은 바뀐 곳이 없습니다 (위치·서식 변화는 비교하지 않음).")
    return _clean("\n".join(lines))


def _ocr_ready() -> bool:
    return OCR_IMPORTED and ocr_backends.available()


def _ocr_status() -> str:
    if not OCR_IMPORTED:
        return "OCR을 쓸 수 없습니다: pillow가 설치되지 않았습니다 (pip install -r requirements.txt)."
    return ocr_backends.status()


@mcp.tool()
def ocr_visio(path: str, pages: str = "", min_size: int = OCR_MIN_EDGE) -> str:
    """다이어그램에 붙여 넣은 그림(스크린샷·스캔) 속 글자를 OCR로 읽는다.
    OCR 엔진은 OS에 맞게 자동 선택된다 (macOS Vision / Windows OCR / RapidOCR / Tesseract).

    Args:
        path: 파일 경로.
        pages: "1,3", "2-4" 또는 페이지 이름. 비우면 전경 페이지 전부.
        min_size: 긴 변이 이보다 작은 그림(아이콘)은 건너뛴다.

    EMF/WMF 같은 벡터 그림은 열 수 없어 건너뛴다.
    """
    try:
        doc = _open(path)
        chosen = _parse_pages(pages, doc, False)
    except ValueError as exc:
        return str(exc)
    if not _ocr_ready():
        return _ocr_status()
    lines = [f"# {doc.path.name} — 그림 OCR ({ocr_backends.backend_name()})"]
    done = skipped = 0
    seen: set[str] = set()
    with zipfile.ZipFile(doc.path) as z:
        for pg in chosen:
            part = []
            for sid in _order(pg, [s for s, sh in pg.shapes.items() if sh.foreign and sh.image_rel]):
                if done >= MAX_OCR_IMAGES_PER_CALL:
                    break
                media = pg.rels.get(pg.shapes[sid].image_rel)
                if not media or media not in z.namelist():
                    continue
                blob = _read_part(z, media)
                h = hashlib.sha1(blob).hexdigest()
                if h in seen:
                    continue
                seen.add(h)
                try:
                    img = PILImage.open(io.BytesIO(blob))
                    img.load()
                except Exception:
                    skipped += 1
                    continue
                if max(img.size) < min_size:
                    skipped += 1
                    continue
                if h not in _ocr_cache:
                    if img.mode not in ("RGB", "L"):
                        rgba = img.convert("RGBA")
                        bg = PILImage.new("RGB", img.size, "white")
                        bg.paste(rgba, mask=rgba.getchannel("A"))
                        img = bg
                    _ocr_cache[h] = ocr_backends.recognize(img)
                done += 1
                part.append(f"[{sid} · {img.size[0]}×{img.size[1]}]\n{_ocr_cache[h] or '(글자 없음)'}")
            if part:
                lines += ["", f"## p.{pg.index} {pg.name}"] + part
    if done == 0:
        lines.append("\n읽을 그림이 없습니다." + (f" (작거나 열 수 없는 그림 {skipped}개 건너뜀)" if skipped else ""))
    elif skipped:
        lines.append(f"\n※ 작거나 열 수 없는 그림(EMF 등) {skipped}개는 건너뛰었습니다.")
    return _clean("\n".join(lines))


# ---------------------------------------------------------------- 만들기 (넷리스트·PPTX → vsdx)

def _out_path(save_path: str, overwrite: bool) -> Path:
    out = _resolve(save_path, for_write=True)
    if out.suffix.lower() != ".vsdx":
        raise ValueError("저장 파일 이름은 .vsdx로 끝나야 합니다.")
    if not out.parent.is_dir():
        raise ValueError(f"저장할 폴더가 없습니다: {out.parent}")
    if out.is_dir():
        raise ValueError(f"저장 경로가 폴더입니다: {out.name} — 파일 이름(.vsdx)을 주세요.")
    if out.exists() and not overwrite:
        raise ValueError(f"이미 있는 파일입니다: {out.name} — 덮어쓰려면 overwrite=true")
    return out


def _err(exc: Exception) -> str:
    """ValueError는 그대로, OSError는 한국어 한 줄 (영어 원문 '[Errno 21] …' 대신)."""
    if isinstance(exc, OSError) and not isinstance(exc, ValueError):
        why = {errno.EISDIR: "폴더입니다", errno.EACCES: "권한이 없습니다", errno.EPERM: "권한이 없습니다",
               errno.ENOSPC: "디스크 공간이 부족합니다", errno.ENOENT: "없습니다", errno.EROFS: "읽기 전용입니다",
               errno.EEXIST: "이미 있습니다"}.get(exc.errno, "파일 작업에 실패했습니다")
        name = Path(exc.filename).name if getattr(exc, "filename", None) else ""
        return _reply(f"파일 오류: {name + ' — ' if name else ''}{why}")
    return _reply(str(exc))


def _viewer_html() -> Path | None:
    """visio-viewer/index.html 위치. VISIO_VIEWER_HTML 환경 변수가 있으면 그것, 없으면 이 폴더 옆 visio-viewer."""
    env = os.environ.get("VISIO_VIEWER_HTML", "").strip()
    p = Path(env).expanduser() if env else Path(__file__).resolve().parent.parent / "visio-viewer" / "index.html"
    return p if p.is_file() else None


def _launch(path: Path) -> None:
    """기본 브라우저로 연다. stdio MCP라 표준 출력에 아무것도 새지 않게 한다."""
    import subprocess
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606
        return
    cmd = ["open", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


VIEWER_MARK = '<meta name="generator" content="visio-mcp">'
VIEWER_MARK_SCAN = 4096  # 표시는 <head> 바로 뒤에 넣으므로 앞부분만 본다
VIEWER_MAX_TRIES = 20


def _is_our_viewer(path: Path) -> bool:
    """이 서버가 만든 뷰어 페이지(generator 표시가 있는 일반 파일)인지. 심볼릭 링크·폴더·읽기 실패는 '아님'."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as fh:
            head = fh.read(VIEWER_MARK_SCAN)
        return VIEWER_MARK.encode("ascii") in head
    except OSError:
        return False


def _viewer_target(vsdx: Path) -> tuple[Path | None, list[Path]]:
    """뷰어 html을 쓸 자리. <이름>.html이 없거나 이 서버가 만든 것이면 그 자리,
    아니면 <이름>.visio-view.html, <이름>.visio-view-2.html … 중 비었거나 우리 것인 첫 자리.
    (쓸 자리, 건드리지 않고 비켜 간 기존 파일들)을 돌려준다."""
    names = [vsdx.with_suffix(".html"), vsdx.with_name(vsdx.stem + ".visio-view.html")]
    names += [vsdx.with_name(f"{vsdx.stem}.visio-view-{k}.html") for k in range(2, VIEWER_MAX_TRIES)]
    skipped: list[Path] = []
    for cand in names:
        if not os.path.lexists(cand) or _is_our_viewer(cand):
            return cand, skipped
        skipped.append(cand)
    return None, skipped


def _open_in_viewer(vsdx: Path, launch: bool = True) -> str:
    """vsdx를 visio-viewer HTML에 넣은 뷰어 페이지를 옆에 만들고 브라우저로 연다. 결과 한 줄을 돌려준다.
    사용자가 만든 html은 덮어쓰지 않는다: 이 서버가 만든 페이지(generator 표시)만 다시 쓰고,
    그 밖의 같은 이름 파일이 있으면 <이름>.visio-view.html 같은 겹치지 않는 이름에 쓴다."""
    import base64
    import html as _html
    import tempfile
    viewer = _viewer_html()
    if viewer is None:
        return "뷰어: visio-viewer/index.html을 찾지 못했습니다 (VISIO_VIEWER_HTML로 경로 지정 가능)."
    page = viewer.read_text(encoding="utf-8")
    idx = page.rfind("<script>")
    if idx < 0 or 'getElementById(\'vsdx-data\')' not in page:
        return "뷰어: 이 버전의 visio-viewer는 파일 끼워 넣기를 지원하지 않습니다. 뷰어를 최신으로 바꿔 주세요."
    data = base64.b64encode(vsdx.read_bytes()).decode("ascii")
    block = (f'<script id="vsdx-data" type="application/octet-stream" data-name="{_html.escape(vsdx.name)}">'
             + "\n".join(data[i:i + 120] for i in range(0, len(data), 120)) + "</script>\n")
    body = page[:idx] + block + page[idx:]
    head = re.search(r"<head[^>]*>", body[:VIEWER_MARK_SCAN // 2], re.I)
    at = head.end() if head else 0
    body = body[:at] + "\n" + VIEWER_MARK + body[at:]
    out, skipped = _viewer_target(vsdx)
    if out is None:
        return (f"뷰어: 같은 이름의 html이 이미 있어 만들지 않았습니다 ({', '.join(p.name for p in skipped[:3])} 등). "
                "기존 파일은 그대로 두었습니다.")
    fd, tmp = tempfile.mkstemp(prefix=".visio-view-", suffix=".tmp", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(tmp, 0o644)  # mkstemp는 0600 — 예전 write_text와 같은 권한으로
        os.replace(tmp, out)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    note = (f" (기존 {', '.join(p.name for p in skipped[:3])}은(는) 사용자 파일이라 그대로 두고 다른 이름으로 만들었습니다)"
            if skipped else "")
    if not launch:
        return f"뷰어: {out}{note}"
    try:
        _launch(out)
        return f"뷰어: {out}{note} (브라우저에서 열었습니다)"
    except OSError as exc:
        return f"뷰어: {out}{note} (브라우저를 열지 못했습니다: {exc})"


class _VerifyError(Exception):
    pass


def _missing_ports(doc: "Doc", ports: dict, page_unit: dict) -> list[str]:
    """입력의 포트 목록(모듈마다)과 파일에 그려진 포트 도형(데이터 '포트'=입력/출력, '넷')을 비교한다.
    빠진 포트 이름들 (없으면 빈 목록) — 그림이 '모두 일치'라고 말하기 전에 확인."""
    import vsdx_writer
    found: dict[int, set] = {}
    for pg in doc.pages:
        ui = page_unit.get(pg.name)
        if ui is None:
            ui = next((u for n, u in page_unit.items() if vsdx_writer.clean(n) == pg.name), None)
        if ui is None:
            continue
        for sh in pg.shapes.values():
            d = dict(sh.data)
            kind = d.get("포트")
            if kind in ("입력", "출력") and "넷" in d:
                found.setdefault(ui, set()).add(("in" if kind == "입력" else "out", d["넷"]))
    miss = []
    for ui, want in ports.items():
        got = found.get(ui, set())
        for dr, net in want:
            if (dr, _short(vsdx_writer.clean(net), 120)) not in got:
                miss.append(f"{'입력' if dr == 'in' else '출력'} {net}")
    return miss


def _check_glue_pages(out: Path, expected: dict[str, list], budget=None, ports: dict | None = None,
                      page_unit: dict | None = None) -> tuple[str, bool, list[str]]:
    """저장한 파일을 다시 읽어 페이지마다 연결선이 의도한 도형끼리 붙어 있는지 확인한다. ports가 있으면 입력의
    포트가 하나도 빠지지 않고 그려졌는지도 확인한다 (빠진 포트 목록을 함께 돌려준다).
    페이지 이름은 파일에 쓸 때처럼 제어 문자를 지운 이름으로 비교한다. 페이지마다 시간 예산을 확인한다."""
    import vsdx_writer
    doc = _load(out)
    miss_ports = _missing_ports(doc, ports, page_unit or {}) if ports else []
    by_name = {vsdx_writer.clean(pg.name): pg for pg in doc.pages}
    missing = extra = total = 0
    for name, exp in expected.items():
        if budget is not None:
            budget.check()
        pg = by_name.get(vsdx_writer.clean(name))
        got = Counter((e.get("begin"), e.get("end")) for e in pg.ends.values()) if pg else Counter()
        want = Counter((str(a), str(b)) for a, b, *_ in exp)
        missing += sum((want - got).values())
        extra += sum((got - want).values())
        total += sum(got.values())
    if not missing and not extra:
        return f"자체 확인: 다시 읽은 연결 {total}개가 넷리스트와 모두 일치 (페이지 {len(expected)}장)", True, miss_ports
    return (f"자체 확인: 불일치 — 빠진 연결 {missing}, 예상 밖 연결 {extra} (버그일 수 있으니 알려주세요)", False,
            miss_ports)


_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _reply(text: str) -> str:
    """도구 답: 입력에서 온 제어 문자(NUL·ESC …)를 '?'로 (터미널·로그를 흐트러뜨리지 않게)."""
    return _CTRL.sub("?", _clean(text))


def sch_short(s: str, n: int) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


def _incomplete(rep: dict) -> list[str]:
    """그림이 입력을 다 보여 주지 못하는 이유들 (있으면 '모두 일치'라고 말하지 않는다)."""
    out = []
    if rep.get("undriven"):
        out.append(f"구동하는 곳이 없는 넷 {len(rep['undriven'])}개")
    if rep.get("undriven_out"):
        out.append(f"구동하는 곳이 없는 출력 {len(rep['undriven_out'])}개")
    if rep.get("multi_drv"):
        out.append(f"구동이 둘 이상인 넷 {len(rep['multi_drv'])}개")
    if rep.get("bbox"):
        out.append(f"정의 없는 모듈(블랙박스, 핀 방향 추측) {len(rep['bbox'])}개")
    if rep.get("ports_missing"):
        out.append(f"그림에 없는 포트 {len(rep['ports_missing'])}개 ({', '.join(rep['ports_missing'][:5])})")
    return out


@mcp.tool()
def create_visio_schematic(netlist: str, save_path: str, title: str = "", label_nets: bool = False,
                           overwrite: bool = False, open_viewer: bool = True, liberty: str = "",
                           skew: str = "", skew_pairs: str = "3", engine: str = "auto", top: str = "",
                           instance: str = "", cone: str = "", depth: int = -1, flatten: bool = False,
                           max_cells: int = 40, bit_level: bool = False, route_clocks: bool = False) -> str:
    """RTL(Verilog·SystemVerilog·VHDL)이나 게이트 넷리스트로 읽기 쉬운 Visio 회로도(.vsdx)를 만든다.
    결과로 저장 경로, 페이지 목록(페이지마다 셀 수), 자체 확인(다시 읽은 연결이 넷리스트와 같은지), 경고를 돌려준다.
    회로도를 그려 달라거나, RTL·넷리스트 구조를 그림으로 보고 싶을 때 쓴다. 다 그린 뒤 preview_visio로 페이지를 확인한다.

    RTL(.v/.sv/.vhd/.vhdl, .f 파일 목록)은 rtl-netlist-analyzer로 elaboration 해서 버스 단위로 그린다:
    레지스터(폭 [n-1:0], 클록 삼각형, 리셋 R), n:1 MUX 사다리꼴(아래 S 선택), 연산 블록(+ − × < ==),
    게이트·리덕션은 IEEE 모양, CONCAT/자르기는 버스 리퍼, 상수는 회색 꼬리표. 여러 비트 신호는 굵은 선 하나 + "/8".
    배치는 왼쪽(입력)→오른쪽(출력) 단계별 열, 레지스터는 자기 열, 선 교차를 줄이고, 되먹임은 위·아래로 돌린다.
    클록·리셋은 선을 끌지 않고 이름 깃발로 붙인다 (route_clocks=true면 선으로).
    크면 나눈다: 하위 모듈은 최상위 페이지에 포트가 달린 블록, 모듈마다 자기 페이지 (블록 클릭 → 하위, ▲ → 상위).
    한 페이지 셀은 max_cells개까지 — 넘으면 클록 도메인·출력 콘으로 나누고, 페이지 사이 신호는 상대 페이지 번호가 적힌
    노란 꼬리표(클릭하면 이동). 페이지마다 범례·제목 칸(설계·모듈·소스·페이지 x/y), 3장보다 많으면 목차 페이지.
    게이트 넷리스트(구조적 Verilog·JSON)는 예전처럼 표준 셀 기호(AOI/OAI 나무, 가산기, ICG …)로 그리고,
    비트별 레지스터 q_reg[0..7]은 버스 기호 하나로 묶는다 (bit_level=true면 예전처럼 비트마다).

    그림(회로도 이미지)에서 옮길 때: 먼저 그림을 보고 넷리스트를 쓰고, 사용자에게 확인받은 뒤 이 도구를 쓴다.

    Args:
        netlist: 파일 경로(.v .sv .vhd .vhdl .f .json) 또는 넷리스트 텍스트.
            .json은 rtlna `export --format schematic` 결과이거나 예전 넷리스트 JSON
            ({"name","inputs","outputs","cells":[{"name","type","pins":{핀:넷}}]}).
            구조적 Verilog 예: "module fa(input A, input B, input Ci, output S, output Co); wire n1,n2,n3;
              xor U1(n1, A, B); xor U2(S, n1, Ci); and U3(n2, n1, Ci); and U4(n3, A, B); or U5(Co, n2, n3); endmodule"
        save_path: 저장할 .vsdx 경로 (허용 폴더 안).
        title: 설계 이름 (비우면 최상위 모듈 이름).
        label_nets: 넷마다 이름을 구동 핀 옆에 한 번 적는다 (기본은 버스 폭 "/n"만, 이름은 도형 데이터).
        overwrite: 같은 이름 파일이 있으면 덮어쓴다 (기본 false: 덮어쓰지 않음).
        open_viewer: 저장 뒤 visio-viewer로 만든 <이름>.html을 옆에 두고 브라우저로 연다.
        liberty: .lib 경로(여러 개면 쉼표). 셀 함수·핀 방향을 이름 추측 대신 Liberty에서 읽는다.
        skew: rtlna `skew --json` 결과(경로 또는 JSON). 쌍마다 페이지 하나에 공통 클록 경로(보라)·launch(빨강)·
            capture(파랑)·데이터 경로(초록)를 색칠한다 (이때 클록은 선으로 그리고, RTL은 평평하게 펼친다).
        skew_pairs: 그릴 쌍. 숫자면 |skew| 큰 순서로 그만큼 (기본 3), "launch->capture, ..."면 이름이 맞는 쌍만.
        engine: "auto"(기본: 동작 기술·여러 모듈이면 RTL, 아니면 게이트 넷리스트), "netlist", "rtl".
        top: 최상위 모듈 이름 (비우면 자동).
        instance: 이 인스턴스 경로(u_core/u_alu)와 그 아래만 그린다.
        cone: 이 넷 이름(글롭, 예 "cnt*")의 입력·출력 쪽 셀만 그린다 (신호 하나 디버깅용).
        depth: instance·계층 단계 수 (cone과 함께면 셀 단계 수, 기본 4). -1이면 제한 없음.
        flatten: 계층을 펼쳐 한 모듈로 그린다 (셀 이름 u_a/u_b/셀).
        max_cells: 한 페이지에 둘 셀 기호 수 상한 (기본 40, 5~200). 페이지는 22×17 in 안에서 이만큼까지 채운다.
        bit_level: 비트마다 따로 그린다 (예전 방식).
        route_clocks: 클록·리셋도 깃발 대신 선으로 잇는다.
    """
    try:
        import schematic_job
        import vsdx_writer
        from layout import Budget
        out = _out_path(save_path, overwrite)
        opts = schematic_job.Options(title=title, label_nets=label_nets, engine=engine, top=top, instance=instance,
                                     cone=cone, depth=depth, flatten=flatten, max_cells=max_cells,
                                     bit_level=bit_level, route_clocks=route_clocks, liberty=liberty, skew=skew,
                                     skew_pairs=skew_pairs)
        t0 = time.time()
        total_s = _time_budget()
        budget = Budget(total_s)
        opts.timeout = max(1.0, min(RTLNA_TIMEOUT_S if total_s <= 9.5 else total_s - 1.0, total_s - 1.0))
        job = schematic_job.make(netlist, opts, _resolve, _allowed_dirs())
        budget.check()
        hl_pairs = _skew_selection(skew, skew_pairs, budget) if skew.strip() else []
        if skew.strip() and not hl_pairs:
            return "skew 결과에서 고른 쌍이 없습니다 (skew_pairs를 확인하세요)."
        if hl_pairs:
            pages, rep = schematic_job.draw_skew(job, opts, hl_pairs, budget)
        else:
            pages, rep = schematic_job.draw_document(job, opts, budget)
        budget.check()

        def verify(tmp: str):
            try:
                return _check_glue_pages(Path(tmp), rep["expected"], budget, rep.get("ports_expected"),
                                         rep.get("page_unit"))
            except schematic_job.LayoutTimeout:
                raise
            except Exception as exc:     # 다시 읽지 못하는 파일은 최종 이름으로 내보내지 않는다
                raise _VerifyError(type(exc).__name__)
        # 같은 경로 호출은 차례로. 임시 파일을 다시 읽어 확인한 뒤에만 최종 이름으로 (overwrite=false면 새로 만들 때만)
        with vsdx_writer.path_lock(out):
            if out.exists() and not overwrite:
                raise ValueError(f"이미 있는 파일입니다: {out.name} — 그리는 동안 같은 이름 파일이 생겨 저장하지 않았습니다 "
                                 "(덮어쓰려면 overwrite=true)")
            check, glue_ok, miss_ports = vsdx_writer.save(pages, str(out), job["design"], overwrite=overwrite,
                                                          check=budget.check, verify=verify)
        rep["ports_missing"] = miss_ports
    except _VerifyError as exc:
        return (f"저장할 파일을 다시 읽지 못해 저장하지 않았습니다 ({exc}). 예전 파일은 그대로입니다. 입력과 함께 알려 "
                "주세요.")
    except schematic_job.LayoutTimeout:
        return (f"시간 예산({_time_budget():.1f}초)을 넘어 멈췄습니다. top·instance·cone·depth로 범위를 좁히거나 max_cells를 "
                "줄여 주세요 (큰 설계를 일부러 그릴 때는 서버 설정 VISIO_TIME_BUDGET_S로 예산을 늘릴 수 있습니다).")
    except (ValueError, OSError) as exc:
        return _err(exc)
    except ImportError as exc:
        return f"필요한 패키지가 없습니다: {exc} — pip install -r requirements.txt"
    except RecursionError:
        return "입력이 너무 깊게 중첩되어 그리지 못했습니다."
    except Exception as exc:  # 예상 못 한 입력: 추적 정보 대신 읽을 수 있는 한 줄
        return f"회로도를 만들지 못했습니다: {type(exc).__name__}: {exc} (입력과 함께 알려 주세요)"
    kinds = ", ".join(f"{k} {n}" for k, n in sorted(rep["kinds"].items(), key=lambda t: (-t[1], t[0]))[:14])
    issues = _incomplete(rep)
    head = check
    if rep.get("boundary") and glue_ok and not issues:
        head = check.replace("모두 일치", "일치") + (f" — 단, 그린 범위(cone·depth·스큐 경로) 경계에서 잘린 넷 {rep['boundary']}개는 "
                                                   "회색 점선 입력으로 표시 (다른 곳에서 구동)")
    if issues and glue_ok:
        head = (f"자체 확인: 그림이 불완전합니다 — {', '.join(issues)}. 빨간·주황 '?' 표시를 확인하세요 "
                f"(다시 읽은 연결 {check.split('연결 ')[1].split('개')[0]}개는 그린 넷리스트와 같음).")
    oversize = rep.get("oversize", [])
    lines = [f"저장: {out}",
             f"설계 {job['design']} · 셀 {rep['cells']}개 ({kinds}) · 페이지 {len(pages)}장 · {time.time() - t0:.1f}초",
             head]
    if rep.get("domains"):
        lines.append("클록 도메인: " + ", ".join(d for d, _ in rep["domains"][:8])
                     + (f" 외 {len(rep['domains']) - 8}개" if len(rep["domains"]) > 8 else "")
                     + (f" · 도메인을 넘는 선(CDC) {rep['cdc']}개 (자주색)" if rep.get("cdc") else " · CDC 없음"))
    lines.append("페이지 크기: 상한 22×17 in (넘을 때만 나누고, 작은 페이지는 이웃과 합침)"
                 + (f" — 상한을 넘는 페이지 {len(oversize)}장: {', '.join(oversize[:5])} (더 나눌 수 없음: 셀 하나 또는 강조 경로가 큼)" if oversize
                    else " — 모든 페이지가 상한 안") + (f" · 크기 때문에 {rep['splits']}번 더 나눴습니다" if rep.get("splits") else "")
                 + (f" · 작은 페이지 {rep['merges']}번 합침" if rep.get("merges") else ""))
    lines += ["", "| 페이지 | 이름 | 담은 것 | 셀 | 선 | 깃발 | 다른 페이지 연결 | 크기(in) |", "|---|---|---|---|---|---|---|---|"]
    for r in rep["pages"][:40]:
        w, h = r["size"]
        about = sch_short(r.get("about", ""), 60) or "-"
        lines.append(f"| {r['no']} | {r['name']} | {about} | {r['cells']} | {r['wires']} | {r['flags']} | {r['offpage']} | "
                     f"{w:.1f}×{h:.1f}{' ⚠ 큼' if r.get('oversize') else ''} |")
    if len(rep["pages"]) > 40:
        lines.append(f"| … | 나머지 {len(rep['pages']) - 40}장 생략 | | | | | | |")
    if rep.get("undriven") or rep.get("undriven_out"):
        lines.append("구동하는 곳을 찾지 못한 넷 (빨간 '?'): " + ", ".join((rep.get("undriven", []) + rep.get("undriven_out", []))[:12])
                     + (" …" if len(rep.get("undriven", [])) + len(rep.get("undriven_out", [])) > 12 else ""))
    for k, rec in enumerate(hl_pairs, 1):
        lines.append(f"skew 페이지 {k}: {rec.get('launch')} → {rec.get('capture')}  skew {rec.get('skew')}  "
                     f"공통점 {rec.get('common_point') or '-'}  {' '.join(rec.get('flags') or [])}")
    if job["notes"]:
        lines.append("")
        lines += [f"- {x}" for x in job["notes"][:10]]
    if job["rtl_warnings"]:
        lines.append("rtl-netlist-analyzer 경고:\n" + "\n".join(f"- {x}" for x in job["rtl_warnings"][:10]))
    if rep["warnings"]:
        lines.append("경고:\n" + "\n".join(f"- {x}" for x in rep["warnings"][:30]))
        if len(rep["warnings"]) > 30:
            lines.append(f"- … 경고 {len(rep['warnings']) - 30}개 더")
    if open_viewer:
        lines.append(_open_in_viewer(out))
    lines.append("모양 확인: preview_visio(path, page=N)로 페이지별 미리보기를 볼 수 있습니다.")
    return _reply("\n".join(lines))


SKEW_MAX_ITEMS = 200      # skew_pairs에 적을 수 있는 이름 쌍 수 상한
SKEW_SCAN_MAX = 5000      # 이름 일부로 찾을 때 훑는 기록 수 상한 (항목 200 × 5000 = 1백만 비교 이하)
SKEW_MAX_MB = 20          # skew JSON 크기 상한


def _skew_selection(skew: str, which: str, budget=None) -> list[dict]:
    """rtlna skew --json 결과에서 그릴 쌍을 고른다. 선형: 이름 쌍은 중복을 빼고 SKEW_MAX_ITEMS개까지, 정확히 맞는
    이름은 사전으로 찾고, 고른 기록은 id 집합으로 기억하고, 페이지 상한(SKEW_MAX_PAGES)만큼 고르면 멈춘다."""
    import json as _json
    import schematic_job
    src = skew.strip()
    if not src.startswith(("{", "[")):
        f = _resolve(src)
        if f.stat().st_size > SKEW_MAX_MB * 1_048_576:
            raise ValueError(f"skew 파일이 너무 큽니다 (> {SKEW_MAX_MB} MB).")
        src = f.read_text(encoding="utf-8", errors="replace")
    elif len(src) > SKEW_MAX_MB * 1_048_576:
        raise ValueError(f"skew JSON이 너무 큽니다 (> {SKEW_MAX_MB} MB).")
    data = _json.loads(src)
    recs = data.get("pairs", [data]) if isinstance(data, dict) else list(data) if isinstance(data, list) else []
    recs = [r for r in recs if isinstance(r, dict) and isinstance(r.get("launch"), str) and isinstance(r.get("capture"), str)
            and r.get("launch") and r.get("capture")]
    which = (which or "").strip() if isinstance(which, str) else str(which)
    cap = schematic_job.SKEW_MAX_PAGES
    if not which or which.isdigit():
        n = min(int(which or 3), cap) if len(which) < 6 else cap
        recs = sorted(recs, key=lambda r: -abs(r["skew"]) if isinstance(r.get("skew"), (int, float)) else 0)
        return recs[:max(1, n)]
    items = list(dict.fromkeys(x.strip() for x in which.split(",") if x.strip()))
    if len(items) > SKEW_MAX_ITEMS:
        raise ValueError(f"skew_pairs에 쌍이 {len(items)}개입니다 — {SKEW_MAX_ITEMS}개까지 적어 주세요 "
                         f"(한 번에 그리는 쌍은 {cap}개까지).")
    exact: dict[tuple[str, str], int] = {}
    by_launch: dict[str, int] = {}
    for i, r in enumerate(recs):
        exact.setdefault((r["launch"], r["capture"]), i)
        by_launch.setdefault(r["launch"], i)
    chosen: list[int] = []
    taken: set[int] = set()
    for k, item in enumerate(items):
        if budget is not None and k % 4 == 0:
            budget.check()
        a, _, b = item.partition("->")
        a, b = a.strip(), b.strip()
        hit = exact.get((a, b)) if b else by_launch.get(a)
        if hit is None or hit in taken:
            hit = None
            for i, r in enumerate(recs[:SKEW_SCAN_MAX]):   # 이름 일부만 적은 경우: 앞쪽 SKEW_SCAN_MAX개만 훑기
                if i not in taken and a in r["launch"] and (not b or b in r["capture"]):
                    hit = i
                    break
        if hit is not None and hit not in taken:
            taken.add(hit)
            chosen.append(hit)
            if len(chosen) >= cap:
                break
    return [recs[i] for i in chosen]


@mcp.tool()
def pptx_to_visio(path: str, save_path: str, slides: str = "", overwrite: bool = False,
                  open_viewer: bool = True) -> str:
    """PowerPoint(.pptx)에 그린 도형을 Visio(.vsdx)로 옮긴다. 슬라이드 하나 → 페이지 하나.
    위치·크기·회전·채움·선·글자, 기본 도형과 자유형 모양, 그림, 그룹(풀어서)을 옮기고,
    도형에 붙은 연결선은 Visio에서도 같은 위치에 붙인다. 표·차트·SmartArt는 건너뛰고 알려준다.

    Args:
        path: .pptx 경로.
        save_path: 저장할 .vsdx 경로 (허용 폴더 안).
        slides: "1,3" 또는 "2-4". 비우면 전부.
        overwrite: 같은 이름 파일이 있으면 덮어쓴다.
        open_viewer: 저장 뒤 visio-viewer로 만든 <이름>.html을 옆에 두고 브라우저로 연다
            (사용자가 만든 같은 이름 html은 덮어쓰지 않고 <이름>.visio-view.html에 쓴다).
    """
    try:
        import pptx_convert
        import vsdx_writer
        src = _resolve(path)
        if src.suffix.lower() != ".pptx" or not src.is_file():
            return f".pptx 파일이 아닙니다: {src.name}"
        out = _out_path(save_path, overwrite)
        chosen = None
        if slides.strip():
            chosen = set()
            for part in slides.split(",")[:1000]:
                a, _, b = part.strip().partition("-")
                lo, hi = int(a), int(b or a)
                # 범위가 커도 실제 슬라이드 수(파일 안)까지만 의미가 있다 → 상한을 두어 큰 목록을 만들지 않는다
                chosen.update(range(max(1, lo), min(hi, lo + 100_000, 1_000_000) + 1))
        pages, st = pptx_convert.convert(str(src), sorted(chosen) if chosen is not None else None)
        with vsdx_writer.path_lock(out):
            if out.exists() and not overwrite:
                raise ValueError(f"이미 있는 파일입니다: {out.name} — 덮어쓰려면 overwrite=true")
            vsdx_writer.save(pages, str(out), src.stem, overwrite=overwrite)
    except (ValueError, OSError) as exc:
        return _err(exc)
    except ImportError as exc:
        return f"필요한 패키지가 없습니다: {exc} — pip install -r requirements.txt"
    except Exception as exc:  # 손상된 pptx 등
        return f"변환하지 못했습니다: {type(exc).__name__}: {exc}"
    lines = [f"저장: {out}",
             f"페이지 {st['pages']} · 도형 {st['shapes']} · 그림 {st['pictures']} · 연결선 {st['connectors']} "
             f"(도형에 붙은 끝 {st['glued']}) · 건너뜀 {st['skipped']}"]
    if st["warnings"]:
        lines.append("경고:\n" + "\n".join(f"- {x}" for x in st["warnings"][:30]))
    if open_viewer:
        lines.append(_open_in_viewer(out))
    return "\n".join(lines)


@mcp.tool()
def view_visio(path: str, launch: bool = True) -> str:
    """Visio 파일(.vsdx)을 브라우저용 visio-viewer로 연다. 파일을 끼워 넣은 <이름>.html을 같은 폴더에 만들고
    기본 브라우저로 띄운다 (설치·업로드 없음, 확대·이동·도형 검색 가능). 사용자에게 다이어그램을 보여 줄 때 쓴다.
    같은 이름의 html이 이미 있고 이 도구가 만든 것이 아니면 덮어쓰지 않고 <이름>.visio-view.html에 쓴다
    (결과에 실제로 쓴 파일 경로가 나온다). 열 수 없는 vsdx면 html을 만들지 않고 오류를 돌려준다.
    뷰어 페이지는 열 때 Google Fonts 글꼴을 불러온다(인터넷 연결 시).

    Args:
        path: .vsdx 경로.
        launch: false면 html만 만들고 브라우저는 열지 않는다.
    """
    try:
        src = _resolve(path)
        if src.suffix.lower() not in EXTS or not src.is_file():
            return f".vsdx 파일이 아닙니다: {src.name}"
        _open(str(src))  # 깨진 파일이면 html을 만들지 않고 읽기 오류를 돌려준다
        return _open_in_viewer(src, launch)
    except (ValueError, OSError) as exc:
        return str(exc)


@mcp.tool()
def preview_visio(path: str, page: int = 1, max_px: int = 1400) -> list:
    """Visio 페이지를 간이 렌더링한 PNG 미리보기. 만든 결과를 눈으로 확인할 때 쓴다.
    Visio 화면과 똑같지는 않다 (테마 색·그림자·일부 곡선은 근사). 내용 파악은 read_visio가 토큰이 훨씬 적다.

    Args:
        path: .vsdx 경로.
        page: 페이지 번호 (1부터).
        max_px: 긴 변 최대 픽셀 (400~2400).
    """
    try:
        import vsdx_preview
        file_path = _resolve(path)
        if not file_path.is_file():
            return [f"파일이 없습니다: {file_path.name}"]
        img, name = vsdx_preview.render(str(file_path), page, max(400, min(int(max_px), 2400)))
    except (ValueError, OSError, KeyError, zipfile.BadZipFile) as exc:
        return [f"미리보기를 만들지 못했습니다: {exc}"]
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return [f"{file_path.name} p.{page} {name} (간이 미리보기 {img.width}×{img.height})",
            Image(data=buf.getvalue(), format="png")]


@mcp.prompt()
def summarize_diagram(path: str) -> str:
    """Visio 다이어그램을 업무용으로 요약하는 프롬프트 템플릿."""
    return (
        f"read_visio 도구로 '{path}' 를 읽고 다음 형식으로 정리해줘.\n\n"
        "1. 이 다이어그램이 보여주는 것 (한 줄)\n"
        "2. 흐름 순서 (시작 → 끝, 분기 조건 포함)\n"
        "3. 담당(스윔레인/컨테이너)별 역할\n"
        "4. 끊긴 연결·끝이 없는 흐름처럼 확인이 필요한 부분\n\n"
        "원문에 없는 내용은 추측하지 말고 '불명확'으로 표시해줘."
    )


if __name__ == "__main__":
    try:
        import rtl_input
        rtl_input._install_signal_handlers()   # 서버가 끝나면 rtlna 자식 프로세스 그룹도 끝낸다
    except ImportError:
        pass
    mcp.run()

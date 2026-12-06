"""Word(docx·docm·dotx) 문서 추출 MCP 서버

로컬에서만 동작하는 stdio 방식 MCP 서버입니다.
파일 내용은 이 프로세스가 실행되는 PC를 벗어나지 않고,
AI에게는 이 서버가 반환하기로 한 텍스트만 전달됩니다.

토큰 절약 원칙: 문서 전체를 넘기기 전에 구조(docx_outline: 제목 목차·표·댓글·변경 내용 수)를 보고
필요한 절(section)이나 블록 범위만 읽게 한다. 본문은 마크다운(제목 #, 목록 번호, 표)으로 돌려준다.
docx 내부 XML을 직접 읽으므로 Word가 없어도(macOS·Linux 포함) 동작한다.
옛 .doc(바이너리) 형식은 읽지 못한다 → Word·LibreOffice에서 .docx로 저장해서 쓴다.

실행:
    python docx_mcp_server.py

AI 앱 설정 예 (claude_desktop_config.json 등):
    {
      "mcpServers": {
        "docx": {
          "command": "python",
          "args": ["/path/to/docx_mcp_server.py"],
          "env": {"DOCX_ALLOWED_DIRS": "/Users/me/Downloads"}
        }
      }
    }
"""

from __future__ import annotations

import difflib
import hashlib
import io
import os
import posixpath
import re
import sys
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

try:
    from mcp.server.mcpserver import MCPServer as _Server  # mcp >= 2.0
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _Server  # mcp < 2.0

# 문서에 붙여 넣은 그림 속 글자 OCR 엔진은 OS에 맞게 자동으로 고른다 (같은 폴더의 ocr_backends.py).
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from PIL import Image as PILImage

    import ocr_backends

    OCR_IMPORTED = True
except ImportError:
    OCR_IMPORTED = False

mcp = _Server("docx-reader", version="1.0.0")

EXTS = (".docx", ".docm", ".dotx", ".dotm")
LEGACY_EXTS = (".doc", ".dot", ".rtf")
MAX_FILE_MB = 100
MAX_PART_MB = 200  # 압축을 푼 XML 한 개의 최대 크기 (압축 폭탄 방지)
DEFAULT_MAX_CHARS = 30000
MAX_SEARCH_HITS = 50
LIST_BUDGET_S = 20.0
SEARCH_BUDGET_S = 40.0
SIMILAR_THRESHOLD = 0.6
MAX_OCR_IMAGES_PER_CALL = 40
OCR_MIN_EDGE = 100
MAX_CELL_CHARS = 400

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
VML = "urn:schemas-microsoft-com:vml"
W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
W15 = "http://schemas.microsoft.com/office/word/2012/wordml"


def w(tag: str) -> str:
    return f"{{{W}}}{tag}"


WVAL = w("val")
_MARK = re.compile(r"\[댓글[^\]]*\]")  # 검색·비교용 글에서는 댓글 표시를 뺀다
_doc_cache: dict[str, "Doc"] = {}
_ocr_cache: dict[str, str] = {}


# ---------------------------------------------------------------- 경로 · 공통

def _allowed_dirs() -> list[Path]:
    """DOCX_ALLOWED_DIRS 환경변수로 접근 가능 디렉터리를 제한한다 (여러 개는 OS 경로 구분자로).

    설정하지 않거나 비어 있으면 어떤 경로도 허용하지 않는다 (홈 전체를 열지 않도록 안전하게 거부).
    """
    raw = os.environ.get("DOCX_ALLOWED_DIRS", "")
    dirs = [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]
    if not dirs:
        raise ValueError(
            "DOCX_ALLOWED_DIRS 환경변수가 설정되지 않아 파일을 열 수 없습니다.\n"
            "읽을 폴더를 지정해 서버를 다시 등록해 주세요. 예: "
            "claude mcp add docx -s user -e DOCX_ALLOWED_DIRS=/path/to/docs -- <python> <docx_mcp_server.py>"
        )
    return dirs


def _inside(path: Path, allowed: list[Path]) -> bool:
    """realpath로 해석된 path가 허용 디렉터리 안에 있는지."""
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
    if not _inside(path, allowed):
        raise ValueError(
            f"허용되지 않은 경로입니다: {path}\n"
            f"허용 범위: {', '.join(str(b) for b in allowed)}"
        )
    return path


def _docx_files(base: Path, legacy: bool = False) -> tuple[list[Path], int]:
    """폴더의 Word 파일 목록과, 허용 범위 밖을 가리켜 건너뛴 항목(링크) 수.

    각 항목을 realpath로 해석해 _resolve와 같은 허용 범위 검사를 한다. 범위 밖을 가리키는 링크는
    stat()·열기 전에 빼므로 크기·날짜·내용 어느 것도 출력되지 않는다.
    """
    exts = EXTS + (LEGACY_EXTS if legacy else ())
    allowed = _allowed_dirs()
    files, outside = [], 0
    for p in base.iterdir():
        if p.suffix.lower() not in exts or p.name.startswith("~$"):
            continue
        try:
            real = p.resolve()
        except (OSError, RuntimeError):
            outside += 1
            continue
        if not _inside(real, allowed):
            outside += 1
            continue
        if real.is_file():
            files.append(p)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files, outside


_OUTSIDE_NOTE = "※ 허용 범위 밖을 가리키는 링크 {n}개는 열지 않고 건너뛰었습니다."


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


def _short(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


# ---------------------------------------------------------------- 패키지 읽기

def _read_part(z: zipfile.ZipFile, name: str) -> bytes:
    info = z.getinfo(name)
    if info.file_size > MAX_PART_MB * 1_048_576:
        raise ValueError(f"문서 안의 {name} 이(가) 너무 큽니다 ({info.file_size / 1_048_576:.0f} MB).")
    return z.read(name)


def _xml(z: zipfile.ZipFile, name: str | None):
    if not name or name not in z.namelist():
        return None
    try:
        return ET.fromstring(_read_part(z, name))
    except ET.ParseError:
        return None


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str, bool]]:
    """관계 id → (종류 끝 이름, 대상 파트 경로, 외부 링크 여부)."""
    folder, name = posixpath.split(part)
    rp = posixpath.join(folder, "_rels", name + ".rels")
    root = _xml(z, rp)
    out = {}
    if root is None:
        return out
    for r in root.findall(f"{{{PR}}}Relationship"):
        target = r.get("Target", "")
        external = r.get("TargetMode") == "External"
        if not external:
            target = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
        out[r.get("Id")] = (r.get("Type", "").rsplit("/", 1)[-1], target, external)
    return out


# ---------------------------------------------------------------- 문서 모델

@dataclass
class Block:
    n: int  # 블록 번호 (글자 있는 문단·표만 센다)
    kind: str  # p, tbl
    text: str  # 마크다운 한 덩어리
    plain: str  # 검색·비교용 (표는 행마다 줄)
    level: int = 0  # 제목 수준 (0 = 본문)
    page: int = 1
    listed: bool = False  # 목록 항목 (이어지는 항목은 빈 줄 없이 붙인다)
    rows: list[list[str]] = field(default_factory=list)  # 표
    comments: list[str] = field(default_factory=list)  # 이 블록에 달린 댓글 id
    images: list[int] = field(default_factory=list)


@dataclass
class Comment:
    id: str
    author: str
    date: str
    text: str
    anchor: str = ""
    block: int = 0
    parent: str | None = None
    done: bool = False


@dataclass
class Change:
    kind: str  # 삽입, 삭제, 이동
    author: str
    date: str
    text: str
    block: int


@dataclass
class Image:
    n: int
    part: str
    alt: str
    block: int


class Doc:
    def __init__(self, path: Path):
        self.path = path
        self.props: dict[str, str] = {}
        self.blocks: list[Block] = []
        self.comments: dict[str, Comment] = {}
        self.changes: list[Change] = []
        self.images: list[Image] = []
        self.notes: dict[str, str] = {}  # "각주 3" → 글
        self.headers: list[str] = []
        self.footers: list[str] = []
        self.has_pages = False  # Word가 저장한 쪽 나눔 정보가 있는지
        self.macros = False
        self.mode = "final"


class _Walk:
    """본문 XML을 문서 순서대로 훑으며 글자를 모은다."""

    def __init__(self, doc: Doc, rels, styles, numbering, mode: str):
        self.doc, self.rels, self.styles, self.num = doc, rels, styles, numbering
        self.mode = mode  # final(변경 반영) · original(변경 전) · markup(둘 다 표시)
        self.page = 1
        self.block_no = 0
        self.open_comments: dict[str, list[str]] = {}
        self.counters: dict[str, list[int]] = {}
        self.cur_comments: list[str] = []
        self.cur_images: list[int] = []
        self.cur_boxes: list[str] = []  # 문단에 붙은 글상자 → 문단 뒤에 따로 보여준다
        self.in_change: list[tuple[str, str, str, list[str]]] = []

    # ---- 글자
    def text(self, el) -> str:
        out: list[str] = []
        self._text(el, out)
        return "".join(out)

    def _emit(self, s: str, out: list[str]):
        out.append(s)
        for buf in self.open_comments.values():
            buf.append(s)
        for ch in self.in_change:
            ch[3].append(s)

    def _text(self, el, out: list[str]):
        for c in el:
            tag = c.tag
            if tag == w("r"):
                rpr = c.find(w("rPr"))
                if rpr is not None and rpr.find(w("vanish")) is not None and rpr.find(w("specVanish")) is None:
                    continue  # 숨긴 글자
                self._text(c, out)
            elif tag == w("t"):
                self._emit(c.text or "", out)
            elif tag == w("delText"):
                self._emit(c.text or "", out)
            elif tag == w("tab") or tag == w("ptab"):
                self._emit("\t", out)
            elif tag in (w("br"), w("cr")):
                if c.get(w("type")) != "page":  # 쪽 번호는 Word가 기록한 lastRenderedPageBreak로만 센다
                    self._emit("⏎", out)
            elif tag == w("lastRenderedPageBreak"):
                self.doc.has_pages = True
                self.page += 1
            elif tag == w("noBreakHyphen"):
                self._emit("-", out)
            elif tag == w("sym"):
                ch = c.get(w("char"), "")
                try:
                    code = int(ch, 16)
                    self._emit(chr(code - 0xF000) if code >= 0xF000 else chr(code), out)
                except ValueError:
                    pass
            elif tag in (w("ins"), w("moveTo")):
                if self.mode == "original":
                    self._track(c, "삽입" if tag == w("ins") else "이동(새 위치)", [])
                    continue
                if self.mode == "markup":
                    out.append("{+")
                self._track(c, "삽입" if tag == w("ins") else "이동(새 위치)", out)
                if self.mode == "markup":
                    out.append("+}")
            elif tag in (w("del"), w("moveFrom")):
                if self.mode == "final":
                    self._track(c, "삭제" if tag == w("del") else "이동(원래 위치)", [])
                    continue
                if self.mode == "markup":
                    out.append("[-")
                self._track(c, "삭제" if tag == w("del") else "이동(원래 위치)", out)
                if self.mode == "markup":
                    out.append("-]")
            elif tag == w("commentRangeStart"):
                self.open_comments.setdefault(c.get(w("id"), ""), [])
            elif tag == w("commentRangeEnd"):
                cid = c.get(w("id"), "")
                buf = self.open_comments.pop(cid, None)
                if buf is not None and cid in self.doc.comments:
                    self.doc.comments[cid].anchor = "".join(buf)
            elif tag == w("commentReference"):
                cid = c.get(w("id"), "")
                if cid in self.doc.comments:
                    self.doc.comments[cid].block = self.block_no + 1
                    self.cur_comments.append(cid)
                    out.append(f"[댓글{cid}]")
            elif tag in (w("footnoteReference"), w("endnoteReference")):
                kind = "각주" if tag == w("footnoteReference") else "미주"
                out.append(f"[^{'' if kind == '각주' else 'e'}{c.get(w('id'), '')}]")
            elif tag in (w("drawing"), w("pict"), w("object")):
                self._drawing(c, out)
            elif tag == f"{{{MC}}}AlternateContent":
                choice = c.find(f"{{{MC}}}Choice")
                self._text(choice if choice is not None else c, out)
            elif tag in (f"{{{M}}}oMath", f"{{{M}}}oMathPara"):
                eq = "".join(t.text or "" for t in c.iter(f"{{{M}}}t"))
                if eq.strip():
                    self._emit(f"[수식: {eq.strip()}]", out)
            elif tag in (w("rPr"), w("pPr"), w("sectPr"), w("instrText"), w("delInstrText"), w("fldChar"),
                         w("tblPr"), w("trPr"), w("tcPr"), w("rPrChange"), w("pPrChange")):
                continue
            else:  # hyperlink, smartTag, sdt, sdtContent, fldSimple, customXml 등
                self._text(c, out)

    def _track(self, el, kind: str, out: list[str]):
        rec = (kind, el.get(w("author"), ""), (el.get(w("date")) or "")[:10], [])
        self.in_change.append(rec)
        self._text(el, out if out is not None else [])
        self.in_change.pop()
        txt = "".join(rec[3]).strip()
        if txt:
            self.doc.changes.append(Change(kind, rec[1], rec[2], txt, self.block_no + 1))

    def _drawing(self, el, out: list[str]):
        # 글상자
        boxes = list(el.iter(w("txbxContent")))
        if boxes:
            inner = " / ".join(_short(" ".join(self.text(p) for p in b.iter(w("p"))), 300) for b in boxes)
            if inner.strip() and inner not in self.cur_boxes:
                self.cur_boxes.append(inner)
        # 그림
        rid = None
        for blip in el.iter(f"{{{A}}}blip"):
            rid = blip.get(f"{{{R}}}embed") or blip.get(f"{{{R}}}link")
            break
        if rid is None:
            for im in el.iter(f"{{{VML}}}imagedata"):
                rid = im.get(f"{{{R}}}id")
                break
        if rid and rid in self.rels and not self.rels[rid][2]:
            alt = ""
            for dp in el.iter(f"{{{WP}}}docPr"):
                alt = (dp.get("descr") or dp.get("title") or "").strip()
                break
            n = len(self.doc.images) + 1
            self.doc.images.append(Image(n, self.rels[rid][1], alt, self.block_no + 1))
            self.cur_images.append(n)
            out.append(f"[그림{n}" + (f": {_short(alt, 80)}" if alt else "") + "]")
        elif not boxes:
            for gd in el.iter(f"{{{A}}}graphicData"):
                uri = gd.get("uri", "")
                if uri.endswith("/chart"):
                    out.append("[차트]")
                elif uri.endswith("/diagram"):
                    out.append("[SmartArt]")
                break

    # ---- 문단
    def para_style(self, p):
        ppr = p.find(w("pPr"))
        sid = None
        num = None
        outline = None
        if ppr is not None:
            ps = ppr.find(w("pStyle"))
            sid = ps.get(WVAL) if ps is not None else None
            np_ = ppr.find(w("numPr"))
            if np_ is not None:
                il, ni = np_.find(w("ilvl")), np_.find(w("numId"))
                num = (ni.get(WVAL) if ni is not None else None, int(il.get(WVAL)) if il is not None else 0)
            ol = ppr.find(w("outlineLvl"))
            if ol is not None:
                outline = int(ol.get(WVAL, "9"))
        st = self.styles.get(sid or self.styles.get("__default__", ""), {})
        if num is None or num[0] is None:
            snum = st.get("num")
            if snum:
                num = (snum[0], num[1] if num else snum[1])
        if outline is None:
            outline = st.get("outline")
        level = 0
        if st.get("title"):
            level = -1  # 문서 제목: # 로 보여주되 목차의 절로 치지 않는다
        elif outline is not None and outline < 9:
            level = outline + 1
        return level, num, st.get("name", "")

    def number(self, num) -> tuple[str, bool]:
        """(목록 번호 글자, 글머리표 여부)."""
        if not num or not num[0] or num[0] == "0":
            return "", False
        num_id, ilvl = num
        info = self.num.get(num_id)
        if not info:
            return "", False
        lvls = info["levels"]
        if ilvl not in lvls:
            return "", False
        key = info["abstract"]
        cnt = self.counters.setdefault(key, [None] * 9)
        if cnt[ilvl] is None:
            cnt[ilvl] = info["start"].get(ilvl, lvls[ilvl]["start"])
        else:
            cnt[ilvl] += 1
        for d in range(ilvl + 1, 9):
            cnt[d] = None
        fmt = lvls[ilvl]["fmt"]
        if fmt == "bullet":
            return "-", True
        if fmt == "none":
            return "", False
        text = lvls[ilvl]["text"]

        def sub(m):
            k = int(m.group(1)) - 1
            v = cnt[k] if k < 9 and cnt[k] is not None else lvls.get(k, {}).get("start", 1)
            return _numfmt(v, lvls.get(k, {}).get("fmt", "decimal"))
        return re.sub(r"%(\d)", sub, text).strip(), False


def _roman(n: int) -> str:
    vals = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
            (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    out = ""
    for v, s in vals:
        while n >= v:
            out += s
            n -= v
    return out or "0"


def _numfmt(n: int, fmt: str) -> str:
    if fmt in ("upperRoman", "lowerRoman"):
        r = _roman(n)
        return r if fmt == "upperRoman" else r.lower()
    if fmt in ("upperLetter", "lowerLetter"):
        s = chr(65 + (n - 1) % 26) * ((n - 1) // 26 + 1)
        return s if fmt == "upperLetter" else s.lower()
    if fmt == "ganada":
        return "가나다라마바사아자차카타파하"[(n - 1) % 14]
    if fmt == "chosung":
        return "ㄱㄴㄷㄹㅁㅂㅅㅇㅈㅊㅋㅌㅍㅎ"[(n - 1) % 14]
    if fmt == "decimalEnclosedCircle" and 1 <= n <= 20:
        return chr(0x2460 + n - 1)
    if fmt == "decimalZero":
        return f"{n:02d}"
    return str(n)


def _styles(z, part) -> dict:
    root = _xml(z, part)
    out: dict = {}
    if root is None:
        return out
    raw = {}
    for s in root.findall(w("style")):
        if s.get(w("type")) != "paragraph":
            continue
        sid = s.get(w("styleId"))
        name_el, based = s.find(w("name")), s.find(w("basedOn"))
        ppr = s.find(w("pPr"))
        ol = ppr.find(w("outlineLvl")) if ppr is not None else None
        np_ = ppr.find(w("numPr")) if ppr is not None else None
        num = None
        if np_ is not None and np_.find(w("numId")) is not None:
            il = np_.find(w("ilvl"))
            num = (np_.find(w("numId")).get(WVAL), int(il.get(WVAL)) if il is not None else 0)
        raw[sid] = {"name": name_el.get(WVAL, "") if name_el is not None else sid,
                    "based": based.get(WVAL) if based is not None else None,
                    "outline": int(ol.get(WVAL)) if ol is not None else None, "num": num}
        if s.get(w("default")) == "1":
            out["__default__"] = sid
    for sid in raw:
        info, cur, seen = {"name": raw[sid]["name"]}, sid, set()
        while cur in raw and cur not in seen:
            seen.add(cur)
            r = raw[cur]
            if "outline" not in info and r["outline"] is not None:
                info["outline"] = r["outline"]
            if "num" not in info and r["num"] is not None:
                info["num"] = r["num"]
            cur = r["based"]
        name = info["name"].lower()
        m = re.fullmatch(r"heading (\d)", name)
        if m and "outline" not in info:
            info["outline"] = int(m.group(1)) - 1
        if name in ("title", "제목"):
            info["title"] = True
        out[sid] = info
    return out


def _numbering(z, part) -> dict:
    root = _xml(z, part)
    if root is None:
        return {}
    abstract = {}
    for an in root.findall(w("abstractNum")):
        lv = {}
        for l in an.findall(w("lvl")):
            il = int(l.get(w("ilvl"), "0"))
            st, nf, lt = l.find(w("start")), l.find(w("numFmt")), l.find(w("lvlText"))
            lv[il] = {"start": int(st.get(WVAL, "1")) if st is not None else 1,
                      "fmt": nf.get(WVAL, "decimal") if nf is not None else "decimal",
                      "text": lt.get(WVAL, "") if lt is not None else ""}
        abstract[an.get(w("abstractNumId"))] = lv
    out = {}
    for n in root.findall(w("num")):
        aid = n.find(w("abstractNumId"))
        aid = aid.get(WVAL) if aid is not None else None
        start = {}
        for ov in n.findall(w("lvlOverride")):
            so = ov.find(w("startOverride"))
            if so is not None:
                start[int(ov.get(w("ilvl"), "0"))] = int(so.get(WVAL, "1"))
        if aid in abstract:
            # 같은 추상 번호를 쓰더라도 시작 번호를 다시 정하면 따로 센다
            out[n.get(w("numId"))] = {"abstract": aid + (f"#{n.get(w('numId'))}" if start else ""),
                                      "levels": abstract[aid], "start": start}
    return out


MAX_TABLE_DEPTH = 4


def _cell_text(walk: _Walk, tc, depth: int = 0) -> str:
    if depth >= MAX_TABLE_DEPTH:  # 표 안의 표가 너무 깊으면 글자만 이어 붙인다
        return _short("".join(x.text or "" for x in tc.iter(w("t"))), MAX_CELL_CHARS)
    parts = []
    for c in tc:
        if c.tag == w("p"):
            t = walk.text(c).strip()
            if t:
                parts.append(t)
        elif c.tag == w("tbl"):
            rows = _direct_rows(walk, c, depth + 1)
            parts.append(" / ".join(" | ".join(r) for r in rows))
        elif c.tag in (w("sdt"), w("customXml")):
            inner = c.find(w("sdtContent")) if c.tag == w("sdt") else c
            if inner is not None:
                t = _cell_text(walk, inner, depth)
                if t:
                    parts.append(t)
    s = "⏎".join(parts).replace("\t", " ")
    return s if len(s) <= MAX_CELL_CHARS else s[:MAX_CELL_CHARS] + "…"


def _direct_rows(walk: _Walk, tbl, depth: int = 0) -> list[list[str]]:
    """중첩 표의 행은 빼고 이 표의 행만."""
    rows = []
    for tr in [c for c in tbl if c.tag == w("tr")] + [x for sdt in tbl.findall(w("sdt"))
                                                       for x in sdt.iter(w("tr"))]:
        row = []
        cells = [c for c in tr if c.tag == w("tc")] + [x for sdt in tr.findall(w("sdt")) for x in sdt.findall(f".//{w('tc')}")]
        for tc in cells:
            tcpr = tc.find(w("tcPr"))
            span, vcont = 1, False
            if tcpr is not None:
                gs = tcpr.find(w("gridSpan"))
                span = int(gs.get(WVAL, "1")) if gs is not None else 1
                vm = tcpr.find(w("vMerge"))
                vcont = vm is not None and vm.get(WVAL, "continue") == "continue"
            row.append("〃" if vcont else _cell_text(walk, tc, depth))
            row += [""] * (span - 1)
        if any(x.strip() for x in row):
            rows.append(row)
    return rows


def _md_table(rows: list[list[str]]) -> str:
    width = max(len(r) for r in rows)
    esc = [[c.replace("|", "\\|") for c in r] + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(esc[0]) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(r) + " |" for r in esc[1:]]
    return "\n".join(lines)


def _part_text(z, part, walk: _Walk) -> str:
    root = _xml(z, part)
    if root is None:
        return ""
    out = []
    for p in root.iter(w("p")):
        t = walk.text(p).strip()
        if t:
            out.append(t)
    return " / ".join(out)


def _load(path: Path, mode: str = "final") -> Doc:
    key = _file_key(path) + "|" + mode
    if key in _doc_cache:
        return _doc_cache[key]
    try:
        doc = _parse(path, mode)
    except RecursionError:
        raise ValueError(f"문서 구조가 너무 깊게 중첩되어 읽지 못했습니다: {path.name}")
    if len(_doc_cache) > 100:
        _doc_cache.clear()
    _doc_cache[key] = doc
    return doc


def _parse(path: Path, mode: str) -> Doc:
    doc = Doc(path)
    doc.mode = mode
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError(f"docx 파일로 열 수 없습니다: {path.name}. 암호·DRM이 걸렸거나 손상된 파일일 수 있습니다.")
    with z:
        names = z.namelist()
        root_rels = _rels(z, "")
        main = next((t for k, t, ext in root_rels.values() if k == "officeDocument"), "word/document.xml")
        if main not in names:
            if "EncryptedPackage" in names or not names:
                raise ValueError(f"암호가 걸린 문서입니다: {path.name}")
            raise ValueError(f"Word 본문을 찾지 못했습니다: {path.name}")
        rels = _rels(z, main)
        by_kind: dict[str, list[str]] = {}
        for k, t, ext in rels.values():
            if not ext:
                by_kind.setdefault(k, []).append(t)
        doc.macros = any(n.endswith("vbaProject.bin") for n in names)
        styles = _styles(z, (by_kind.get("styles") or [None])[0])
        numbering = _numbering(z, (by_kind.get("numbering") or [None])[0])

        core = _xml(z, "docProps/core.xml")
        if core is not None:
            for el in core:
                tag = el.tag.rsplit("}", 1)[-1]
                if el.text and tag in ("title", "subject", "creator", "lastModifiedBy", "created", "modified", "revision"):
                    doc.props[tag] = el.text.strip()
        app = _xml(z, "docProps/app.xml")
        if app is not None:
            for el in app:
                tag = el.tag.rsplit("}", 1)[-1]
                if el.text and tag in ("Pages", "Words", "Characters", "Template"):
                    doc.props[tag] = el.text.strip()

        # 댓글 (먼저 읽어 두고 본문에서 대상 글을 채운다)
        walk = _Walk(doc, rels, styles, numbering, mode)
        croot = _xml(z, (by_kind.get("comments") or [None])[0])
        para_of: dict[str, str] = {}
        if croot is not None:
            for c in croot.findall(w("comment")):
                cid = c.get(w("id"), "")
                paras = c.findall(f".//{w('p')}")
                text = " ".join(walk.text(p).strip() for p in paras).strip()
                doc.comments[cid] = Comment(cid, c.get(w("author"), ""), (c.get(w("date")) or "")[:10], text)
                if paras:
                    pid = paras[-1].get(f"{{{W14}}}paraId")
                    if pid:
                        para_of[pid] = cid
        ext_root = _xml(z, (by_kind.get("commentsExtended") or [None])[0])
        if ext_root is not None:
            for ce in ext_root.iter(f"{{{W15}}}commentEx"):
                cid = para_of.get(ce.get(f"{{{W15}}}paraId", ""))
                if cid:
                    doc.comments[cid].done = ce.get(f"{{{W15}}}done") == "1"
                    parent = ce.get(f"{{{W15}}}paraIdParent")
                    if parent in para_of:
                        doc.comments[cid].parent = para_of[parent]

        body = _xml(z, main)
        body = body.find(w("body")) if body is not None else None
        if body is None:
            raise ValueError(f"Word 본문을 찾지 못했습니다: {path.name}")

        def visit(container):
            for el in container:
                if el.tag == w("p"):
                    walk.cur_comments, walk.cur_images, walk.cur_boxes = [], [], []
                    page = walk.page
                    level, num, _ = walk.para_style(el)
                    t = walk.text(el).strip()
                    boxes = list(walk.cur_boxes)
                    if not t and not walk.cur_images:
                        for bx in boxes:
                            walk.block_no += 1
                            doc.blocks.append(Block(walk.block_no, "p", f"> [글상자] {bx}", bx, 0, page))
                        continue
                    prefix, bullet = walk.number(num)
                    walk.block_no += 1
                    plain = (prefix + " " if prefix and not bullet else "") + t
                    if level:
                        md = "#" * min(max(level, 1), 6) + " " + plain
                    elif prefix:
                        indent = "  " * (num[1] if num else 0)
                        md = f"{indent}{prefix} {t}" if not bullet else f"{indent}- {t}"
                    else:
                        md = t
                    plain = _MARK.sub("", plain)
                    doc.blocks.append(Block(walk.block_no, "p", md, plain, max(level, 0), page, bool(prefix) and not level,
                                            comments=list(walk.cur_comments), images=list(walk.cur_images)))
                    for bx in boxes:
                        walk.block_no += 1
                        doc.blocks.append(Block(walk.block_no, "p", f"> [글상자] {bx}", bx, 0, page))
                elif el.tag == w("tbl"):
                    walk.cur_comments, walk.cur_images = [], []
                    page = walk.page
                    rows = _direct_rows(walk, el)
                    if not rows:
                        continue
                    walk.block_no += 1
                    doc.blocks.append(Block(walk.block_no, "tbl", _md_table(rows),
                                            _MARK.sub("", "\n".join(" | ".join(r) for r in rows)), 0, page, False, rows,
                                            list(walk.cur_comments), list(walk.cur_images)))
                elif el.tag == w("sdt"):
                    inner = el.find(w("sdtContent"))
                    if inner is not None:
                        visit(inner)
                elif el.tag in (w("customXml"), f"{{{MC}}}AlternateContent"):
                    visit(el)
        visit(body)

        for kind, label in (("footnotes", "각주"), ("endnotes", "미주")):
            nroot = _xml(z, (by_kind.get(kind) or [None])[0])
            if nroot is None:
                continue
            for note in nroot:
                if note.get(w("type")) in ("separator", "continuationSeparator", "continuationNotice"):
                    continue
                t = " ".join(walk.text(p).strip() for p in note.iter(w("p"))).strip()
                if t:
                    doc.notes[f"{'' if label == '각주' else 'e'}{note.get(w('id'))}"] = t
        for kind, dest in (("header", doc.headers), ("footer", doc.footers)):
            for part in by_kind.get(kind, []):
                hw = _Walk(doc, _rels(z, part), styles, numbering, mode)
                hw.block_no = -1  # 머리글의 그림·변경은 본문 번호에 붙이지 않는다
                t = _part_text(z, part, hw).strip()
                t = re.sub(r"\[그림\d+[^\]]*\]", "[그림]", t)
                if t and t not in dest:
                    dest.append(t)
        doc.images = [im for im in doc.images if im.block >= 1] or doc.images
    return doc


def _open(path: str, mode: str = "final") -> Doc:
    file_path = _resolve(path)
    if not file_path.is_file():
        raise ValueError(f"파일이 없습니다: {file_path}")
    ext = file_path.suffix.lower()
    if ext in LEGACY_EXTS:
        raise ValueError(f"옛 Word 형식({ext})은 읽지 못합니다: {file_path.name} — Word나 LibreOffice에서 .docx로 저장해 주세요.")
    if ext not in EXTS:
        raise ValueError(f"지원하지 않는 형식입니다: {file_path.name} (가능: {', '.join(EXTS)})")
    size_mb = file_path.stat().st_size / 1_048_576
    if size_mb > MAX_FILE_MB:
        raise ValueError(f"파일이 너무 큽니다 ({size_mb:.0f} MB > {MAX_FILE_MB} MB).")
    return _load(file_path, mode)


# ---------------------------------------------------------------- 절(section) · 범위

def _sections(doc: Doc) -> list[tuple[Block, int]]:
    """(제목 블록, 이 절의 마지막 블록 번호). 다음 같은·상위 수준 제목 전까지."""
    heads = [b for b in doc.blocks if b.level]
    out = []
    last = doc.blocks[-1].n if doc.blocks else 0
    for i, h in enumerate(heads):
        end = next((x.n - 1 for x in heads[i + 1:] if x.level <= h.level), last)
        out.append((h, end))
    return out


def _pick(doc: Doc, section: str, blocks: str) -> tuple[int, int, str]:
    lo, hi = 1, doc.blocks[-1].n if doc.blocks else 0
    label = ""
    if section.strip():
        q = section.strip().casefold()
        secs = _sections(doc)
        hit = next((s for s in secs if s[0].plain.casefold().split(" ", 1)[0].rstrip(".") == q.rstrip(".")), None)
        hit = hit or next((s for s in secs if s[0].plain.casefold() == q), None)
        hit = hit or next((s for s in secs if q in s[0].plain.casefold()), None)
        if hit is None:
            names = ", ".join(_short(s[0].plain, 40) for s in secs[:30])
            raise ValueError(f"절을 찾지 못했습니다: {section}\n제목 목록: {names or '(제목 스타일을 쓴 문단 없음 — blocks=로 범위를 지정하세요)'}")
        lo, hi = hit[0].n, hit[1]
        label = hit[0].plain
    if blocks.strip():
        m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d*)\s*)?", blocks)
        if not m:
            raise ValueError('blocks는 "120-180", "120-" 또는 "42" 형식입니다.')
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else (hi if "-" in blocks else a)
        lo, hi = max(lo, a), min(hi, b)
    return lo, hi, label


def _comment_line(c: Comment, doc: Doc) -> str:
    who = c.author or "?"
    state = " (해결됨)" if c.done else ""
    reply = f" ↳ 댓글{c.parent}에 대한 답글" if c.parent else ""
    target = f" — 대상: \"{_short(c.anchor, 80)}\"" if c.anchor.strip() and not c.parent else ""
    return f"[댓글{c.id}] {who}{(' ' + c.date) if c.date else ''}{state}{reply}: {_short(c.text, 300)}{target}"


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

def _fingerprint(doc: Doc) -> tuple[str, set[str]]:
    texts = [b.plain for b in doc.blocks]
    digest = hashlib.sha1("\n".join(texts).encode("utf-8", "replace")).hexdigest()
    return digest, {hashlib.sha1(t.encode("utf-8", "replace")).hexdigest()[:16] for t in texts}


# ---------------------------------------------------------------- 도구

@mcp.tool()
def list_docx(directory: str = "~/Downloads") -> str:
    """디렉터리의 Word 문서(docx·docm·dotx) 목록. 파일을 열지 않고도 고를 수 있게
    제목·쪽수·글자 수·첫 제목, 그리고 내용이 같거나 비슷한 다른 파일을 함께 보여준다.

    Args:
        directory: 검색할 디렉터리. 기본값은 다운로드 폴더.

    "내용 동일" 파일은 다시 읽을 필요가 없고, "유사" 파일은 diff_docx로 차이만 보면 된다.
    파일이 많으면 20초 동안 분석한 만큼만 보여주고, 다시 부르면 이어서 분석한다.
    """
    try:
        base = _resolve(directory)
    except ValueError as exc:
        return str(exc)
    if not base.is_dir():
        return f"디렉터리가 아닙니다: {base}"
    try:
        files, outside = _docx_files(base, legacy=True)
    except ValueError as exc:
        return str(exc)
    if not files:
        return f"{base} 에 Word 문서가 없습니다." + ("\n" + _OUTSIDE_NOTE.format(n=outside) if outside else "")
    start = time.monotonic()
    lines = [f"{base} 의 Word 문서 {len(files)}개:", ""]
    seen: list[tuple[str, str, set[str]]] = []
    pending = 0
    for p in files:
        st = p.stat()
        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        head = f"- {p.name} ({st.st_size / 1_048_576:.1f} MB, 수정 {mtime})"
        if p.suffix.lower() in LEGACY_EXTS:
            lines.append(head + " — 옛 형식: .docx로 저장해야 읽을 수 있음")
            continue
        cached = any(k.startswith(_file_key(p) + "|") for k in _doc_cache)
        if not cached and time.monotonic() - start > LIST_BUDGET_S:
            lines.append(head + " — (분석 대기: 다시 호출하면 이어서)")
            pending += 1
            continue
        try:
            doc = _load(_resolve(str(p)))  # 열기 직전에 다시 허용 범위 검사 (그 사이 바뀐 링크 대비)
        except Exception as exc:
            lines.append(head + f" — {str(exc).splitlines()[0][:100] if isinstance(exc, ValueError) else type(exc).__name__}")
            continue
        info = []
        if doc.props.get("title"):
            info.append(f"제목 \"{_short(doc.props['title'], 50)}\"")
        if doc.props.get("Pages"):
            info.append(f"{doc.props['Pages']}쪽")
        chars = sum(len(b.plain) for b in doc.blocks)
        info.append(f"{chars:,}자")
        heads = [b for b in doc.blocks if b.level]
        if heads:
            info.append(f"제목 {len(heads)}개 (첫: {_short(heads[0].plain, 40)})")
        elif doc.blocks:
            info.append(f"첫 줄: {_short(doc.blocks[0].plain, 40)}")
        tables = sum(1 for b in doc.blocks if b.kind == "tbl")
        if tables:
            info.append(f"표 {tables}")
        if doc.comments:
            info.append(f"댓글 {len(doc.comments)}")
        if doc.changes:
            info.append(f"변경 내용 {len(doc.changes)}")
        line = f"{head} — {', '.join(info)}"
        digest, hashes = _fingerprint(doc)
        same = next((name for name, d, _ in seen if d == digest), None)
        if same:
            line += f"\n    ↳ 내용 동일: {same}"
        elif hashes:
            best, best_name = 0.0, ""
            for name, _, hs in seen:
                if hs:
                    score = len(hashes & hs) / len(hashes | hs)
                    if score > best:
                        best, best_name = score, name
            if best >= SIMILAR_THRESHOLD:
                line += f"\n    ↳ 유사 ({best:.0%}): {best_name} — diff_docx로 차이만 확인 가능"
        seen.append((p.name, digest, hashes))
        lines.append(line)
    if pending:
        lines += ["", f"※ {pending}개 파일은 아직 분석하지 않았습니다. 다시 호출하면 이어서 분석합니다."]
    if outside:
        lines += ["", _OUTSIDE_NOTE.format(n=outside)]
    return _clean("\n".join(lines))


@mcp.tool()
def docx_outline(path: str) -> str:
    """문서의 구조만 보여준다. 무엇을 읽을지 정할 때 먼저 쓴다.

    문서 정보(제목·작성자·수정일·쪽수), 제목(Heading) 목차 — 블록 번호·쪽·분량,
    표(위치·행×열·첫 행), 그림·댓글·변경 내용(Track Changes)·각주 수, 머리글/바닥글.
    read_docx(section="3.2") 또는 read_docx(blocks="120-180")로 필요한 부분만 읽는다.
    """
    try:
        doc = _open(path)
    except ValueError as exc:
        return str(exc)
    p = doc.props
    lines = [f"# {doc.path.name}"]
    meta = []
    for key, label in (("title", "제목"), ("creator", "작성"), ("lastModifiedBy", "마지막 수정"),
                       ("modified", "수정일"), ("Pages", "쪽"), ("revision", "수정 횟수")):
        if p.get(key):
            val = p[key][:19].replace("T", " ") if key == "modified" else _short(p[key], 60)
            meta.append(f"{label}: {val}")
    if meta:
        lines.append(" · ".join(meta))
    chars = sum(len(b.plain) for b in doc.blocks)
    lines.append(f"블록 {len(doc.blocks)}개 (글자 있는 문단·표) · 본문 {chars:,}자" +
                 (" · 매크로 포함(.docm)" if doc.macros else ""))
    secs = _sections(doc)
    if secs:
        lines += ["", "## 목차 (블록 번호" + (" · 쪽" if doc.has_pages else "") + " · 분량)"]
        for h, end in secs[:300]:
            size = sum(len(b.plain) for b in doc.blocks if h.n < b.n <= end)
            pg = f" p.{h.page}" if doc.has_pages else ""
            lines.append(f"{'  ' * (h.level - 1)}- {_short(h.plain, 80)}  [b{h.n}–{end}{pg}, {size:,}자]")
        if len(secs) > 300:
            lines.append(f"  … 제목 {len(secs) - 300}개 더")
    else:
        lines += ["", "제목 스타일(Heading)을 쓴 문단이 없습니다 → read_docx(blocks=\"1-80\")처럼 범위로 읽으세요."]
        firsts = [b for b in doc.blocks if b.kind == "p"][:5]
        if firsts:
            lines.append("앞부분: " + " / ".join(_short(b.plain, 50) for b in firsts))
    tables = [b for b in doc.blocks if b.kind == "tbl"]
    if tables:
        lines += ["", f"## 표 {len(tables)}개"]
        for b in tables[:40]:
            ncol = max(len(r) for r in b.rows)
            lines.append(f"- b{b.n}" + (f" p.{b.page}" if doc.has_pages else "") +
                         f": {len(b.rows)}행×{ncol}열 — {_short(' | '.join(c for c in b.rows[0] if c), 90)}")
        if len(tables) > 40:
            lines.append(f"  … 표 {len(tables) - 40}개 더")
    extra = []
    if doc.images:
        extra.append(f"그림 {len(doc.images)}개 (그림 속 글자는 ocr_docx)")
    if doc.comments:
        open_n = sum(1 for c in doc.comments.values() if not c.done and not c.parent)
        extra.append(f"댓글 {len(doc.comments)}개 (해결 안 된 것 {open_n}) → docx_review")
    if doc.changes:
        authors = sorted({c.author for c in doc.changes if c.author})
        extra.append(f"변경 내용(Track Changes) {len(doc.changes)}건" + (f" — {', '.join(authors[:5])}" if authors else "") +
                     " → docx_review, 본문은 기본으로 변경 반영본")
    if doc.notes:
        extra.append(f"각주·미주 {len(doc.notes)}개")
    if extra:
        lines += ["", "## 기타"] + [f"- {x}" for x in extra]
    if doc.headers or doc.footers:
        lines += ["", "## 머리글/바닥글"]
        lines += [f"- 머리글: {_short(h, 100)}" for h in doc.headers[:3]]
        lines += [f"- 바닥글: {_short(f, 100)}" for f in doc.footers[:3]]
    return _clean("\n".join(lines))


@mcp.tool()
def read_docx(
    path: str,
    section: str = "",
    blocks: str = "",
    tracked: str = "final",
    include_comments: bool = True,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Word 문서 본문을 마크다운으로 읽는다: 제목은 #, 목록은 번호·글머리표, 표는 | 표 |, 그림은 [그림n: 설명],
    각주는 [^n](끝에 내용), 댓글은 [댓글n](끝에 작성자·내용·대상 글).

    Args:
        path: 파일 경로 (.docx, .docm, .dotx).
        section: 이 제목의 절만 — 번호("3.2"), 제목 글 전체 또는 일부. docx_outline의 목차 참고.
        blocks: 블록 범위 "120-180" / "120-" / "42" (docx_outline·search_docx가 알려주는 b번호).
        tracked: 변경 내용(Track Changes) 처리 — "final"(반영본, 기본) · "original"(변경 전) · "markup"({+삽입+} [-삭제-]).
        include_comments: 댓글 표시 여부.
        max_chars: 응답 최대 글자 수. 넘으면 블록 경계에서 멈추고 이어 읽을 blocks를 알려준다.
    """
    if tracked not in ("final", "original", "markup"):
        return 'tracked는 "final", "original", "markup" 중 하나입니다.'
    try:
        doc = _open(path, tracked)
        lo, hi, label = _pick(doc, section, blocks)
    except ValueError as exc:
        return str(exc)
    chosen = [b for b in doc.blocks if lo <= b.n <= hi]
    if not chosen:
        return f"읽을 내용이 없습니다 (블록 {lo}–{hi}, 전체 {len(doc.blocks)})."
    head = f"# {doc.path.name}" + (f" — {label}" if label else "") + f" (블록 {chosen[0].n}–{chosen[-1].n} / {len(doc.blocks)})"
    if doc.changes and tracked == "final":
        head += f"\n※ 변경 내용 {len(doc.changes)}건은 반영한 상태로 보여줍니다 (tracked=\"markup\"이면 표시)"
    parts: list[str] = []
    size = len(head)
    shown_comments: list[str] = []
    notes: list[str] = []
    stopped = None
    prev = None
    for b in chosen:
        text = b.text if include_comments else _MARK.sub("", b.text)
        if size + len(text) > max_chars and parts:
            stopped = b.n
            break
        sep = "\n" if prev is not None and prev.listed and b.listed else "\n\n"
        parts.append((sep if parts else "") + text)
        size += len(text) + len(sep)
        prev = b
        if include_comments:
            shown_comments += b.comments
        notes += re.findall(r"\[\^(e?\d+)\]", text)
    body = head + "\n\n" + "".join(parts)
    if notes:
        lines = [f"[^{k}] {_short(doc.notes[k], 400)}" for k in dict.fromkeys(notes) if k in doc.notes]
        if lines:
            body += "\n\n--- 각주\n" + "\n".join(lines)
    if shown_comments:
        ids = list(dict.fromkeys(shown_comments))
        replies = [c.id for c in doc.comments.values() if c.parent in ids and c.id not in ids]
        body += "\n\n--- 댓글\n" + "\n".join(_comment_line(doc.comments[i], doc) for i in ids + replies if i in doc.comments)
    if stopped:
        body += f"\n\n※ 응답 한도({max_chars}자)에서 멈췄습니다. 이어 읽기: blocks=\"{stopped}-{hi}\""
    return _clean(body)


@mcp.tool()
def search_docx(query: str, path: str = "~/Downloads") -> str:
    """문서 하나 또는 폴더의 모든 Word 문서에서 문구 검색 (본문·표·각주·댓글·머리글).
    결과마다 파일, 블록 번호(b번호), 속한 절 제목, 앞뒤 글을 보여준다 → read_docx(blocks=...)로 이어 읽기.
    4글자 이하 영문 검색어는 단어 단위로만 일치한다. 내용이 같은 사본 파일은 건너뛴다.

    Args:
        query: 찾을 문구 (대소문자 무시).
        path: 파일 또는 디렉터리.
    """
    q = query.strip().casefold()
    if not q:
        return "검색어를 입력하세요."
    try:
        target = _resolve(path)
    except ValueError as exc:
        return str(exc)
    outside = 0
    if target.is_dir():
        try:
            files, outside = _docx_files(target)
        except ValueError as exc:
            return str(exc)
    else:
        files = [target]
    pat = _search_pattern(q)
    hits, start, digests, skipped, unread = [], time.monotonic(), {}, [], 0
    for f in files:
        if time.monotonic() - start > SEARCH_BUDGET_S:
            unread += 1
            continue
        try:
            doc = _open(str(f))
        except ValueError as exc:
            if not target.is_dir():
                return str(exc)
            continue
        digest = _fingerprint(doc)[0]
        if digest in digests:
            skipped.append(f"{f.name} (= {digests[digest]})")
            continue
        digests[digest] = f.name
        heading = ""
        heads = {b.n: b.plain for b in doc.blocks if b.level}

        def snip(text: str, m) -> str:
            a, b = max(0, m.start() - 60), min(len(text), m.end() + 60)
            return ("…" if a else "") + " ".join(text[a:b].split()) + ("…" if b < len(text) else "")
        for b in doc.blocks:
            if b.n in heads:
                heading = heads[b.n]
            low = b.plain.casefold()
            m = pat.search(low)
            if m:
                where = f"b{b.n}" + (f" p.{b.page}" if doc.has_pages else "") + (" 표" if b.kind == "tbl" else "")
                if b.kind == "tbl":
                    row = next(r for r in b.plain.split("\n") if pat.search(r.casefold()))
                    text = _short(row, 200)
                else:
                    text = snip(b.plain, m)
                hits.append(f"- {f.name} [{where}]" + (f" ({_short(heading, 40)})" if heading and b.n not in heads else "") + f": {text}")
        for k, t in doc.notes.items():
            m = pat.search(t.casefold())
            if m:
                hits.append(f"- {f.name} [각주 {k}]: {snip(t, m)}")
        for c in doc.comments.values():
            m = pat.search(c.text.casefold())
            if m:
                hits.append(f"- {f.name} [댓글{c.id} · b{c.block} · {c.author}]: {snip(c.text, m)}")
        for t in doc.headers + doc.footers:
            m = pat.search(t.casefold())
            if m:
                hits.append(f"- {f.name} [머리글/바닥글]: {snip(t, m)}")
        if len(hits) >= MAX_SEARCH_HITS:
            break
    if not hits:
        msg = f"'{query}' 를 찾지 못했습니다 ({len(files)}개 문서)."
    else:
        msg = f"'{query}' 검색 결과 {min(len(hits), MAX_SEARCH_HITS)}건" + \
              (" (더 있을 수 있음 — 파일을 좁혀 다시 검색)" if len(hits) >= MAX_SEARCH_HITS else "") + ":\n" + \
              "\n".join(hits[:MAX_SEARCH_HITS])
    if skipped:
        msg += f"\n※ 내용이 같은 사본이라 건너뜀: {', '.join(skipped[:10])}"
    if unread:
        msg += f"\n※ 시간 한도로 {unread}개 문서는 검색하지 못했습니다. 경로를 좁혀 주세요."
    if outside:
        msg += "\n" + _OUTSIDE_NOTE.format(n=outside)
    return _clean(msg)


@mcp.tool()
def docx_review(path: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """검토 내용만 모아 본다: 댓글(작성자·날짜·대상 글·답글·해결 여부)과 변경 내용(Track Changes: 삽입·삭제·이동,
    작성자·날짜·블록 번호). 본문 전체를 읽지 않고 검토 의견과 수정 사항을 확인할 때 쓴다.

    Args:
        path: 파일 경로.
        max_chars: 응답 최대 글자 수.
    """
    try:
        doc = _open(path)
    except ValueError as exc:
        return str(exc)
    if not doc.comments and not doc.changes:
        return f"{doc.path.name}: 댓글과 변경 내용(Track Changes)이 없습니다."
    out = [f"# {doc.path.name} — 검토 내용"]
    if doc.comments:
        tops = [c for c in doc.comments.values() if not c.parent]
        open_n = sum(1 for c in tops if not c.done)
        out += ["", f"## 댓글 {len(doc.comments)}개 (해결 안 된 것 {open_n})"]
        for c in sorted(tops, key=lambda c: (c.block or 10 ** 9, int(c.id) if c.id.isdigit() else 0)):
            out.append(f"- b{c.block} " + _comment_line(c, doc))
            for r in doc.comments.values():
                if r.parent == c.id:
                    out.append(f"    - [댓글{r.id}] {r.author}{(' ' + r.date) if r.date else ''}: {_short(r.text, 300)}")
    if doc.changes:
        by_author: dict[str, int] = {}
        for c in doc.changes:
            by_author[c.author or "?"] = by_author.get(c.author or "?", 0) + 1
        out += ["", f"## 변경 내용 {len(doc.changes)}건 — " + ", ".join(f"{a} {n}" for a, n in by_author.items())]
        for c in doc.changes:
            out.append(f"- b{c.block} {c.kind} ({c.author}{' ' + c.date if c.date else ''}): {_short(c.text, 200)}")
    text = "\n".join(out)
    if len(text) > max_chars:
        cut = text[:max_chars].rsplit("\n", 1)[0]
        text = cut + f"\n※ 응답 한도({max_chars}자)에서 멈췄습니다. max_chars를 늘리면 더 보여줍니다."
    return _clean(text)


def _word_diff(a: str, b: str) -> str:
    ta, tb = re.findall(r"\S+|\s+", a), re.findall(r"\S+|\s+", b)
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if op == "equal":
            seg = "".join(ta[i1:i2])
            out.append(seg if len(seg) <= 60 else seg[:25] + " … " + seg[-25:])
        else:
            if i2 > i1:
                out.append("[-" + "".join(ta[i1:i2]) + "-]")
            if j2 > j1:
                out.append("{+" + "".join(tb[j1:j2]) + "+}")
    return " ".join("".join(out).split())


def _diff_items(doc: Doc) -> list[tuple[str, int, str]]:
    items = []
    for b in doc.blocks:
        if b.kind == "tbl":
            for r in b.rows:
                items.append(("표", b.n, " | ".join(r)))
        else:
            items.append(("", b.n, b.plain))
    return items


@mcp.tool()
def diff_docx(path_a: str, path_b: str, max_chars: int = 20000) -> str:
    """두 Word 문서(옛 버전 → 새 버전)를 문단·표 행 단위로 비교한다. 바뀐 문단은 단어 단위로
    [-지운 글-] {+새 글+} 로 보여주고, 바뀐 곳이 속한 절 제목을 함께 붙인다. 버전이 여러 개일 때 전체를 다시 읽지 않아도 된다.

    Args:
        path_a: 기준(옛) 문서.
        path_b: 비교(새) 문서.
        max_chars: 응답 최대 글자 수.
    """
    try:
        da, db = _open(path_a), _open(path_b)
    except ValueError as exc:
        return str(exc)
    ia, ib = _diff_items(da), _diff_items(db)
    heads_b = {b.n: b.plain for b in db.blocks if b.level}
    heads_a = {b.n: b.plain for b in da.blocks if b.level}

    def section_of(heads: dict[int, str], n: int) -> str:
        best = ""
        for k in sorted(heads):
            if k > n:
                break
            best = heads[k]
        return best

    sm = difflib.SequenceMatcher(None, [x[2] for x in ia], [x[2] for x in ib], autojunk=False)
    out, counts = [], {"추가": 0, "삭제": 0, "변경": 0}
    last_sec = None

    def add(sec: str, line: str):
        nonlocal last_sec
        if sec != last_sec:
            out.append(f"\n## {_short(sec, 80)}" if sec else "\n## (첫 제목 앞)")
            last_sec = sec
        out.append(line)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        a_items, b_items = ia[i1:i2], ib[j1:j2]
        pairs = []
        if op == "replace":
            # 비슷한 것끼리 짝짓고 나머지는 추가·삭제
            used = set()
            for x in a_items:
                best, bj = 0.0, None
                for j, y in enumerate(b_items):
                    if j in used:
                        continue
                    r = difflib.SequenceMatcher(None, x[2], y[2], autojunk=False).quick_ratio()
                    if r > best:
                        best, bj = r, j
                if bj is not None and best >= 0.5:
                    used.add(bj)
                    pairs.append((x, b_items[bj]))
                else:
                    pairs.append((x, None))
            pairs += [(None, y) for j, y in enumerate(b_items) if j not in used]
        else:
            pairs = [(x, None) for x in a_items] + [(None, y) for y in b_items]
        for x, y in pairs:
            if x and y:
                counts["변경"] += 1
                add(section_of(heads_b, y[1]), f"~ b{x[1]}→b{y[1]}{' 표' if y[0] else ''}: {_short(_word_diff(x[2], y[2]), 600)}")
            elif x:
                counts["삭제"] += 1
                add(section_of(heads_a, x[1]), f"- b{x[1]}{' 표' if x[0] else ''}: {_short(x[2], 300)}")
            else:
                counts["추가"] += 1
                add(section_of(heads_b, y[1]), f"+ b{y[1]}{' 표' if y[0] else ''}: {_short(y[2], 300)}")
    head = f"# {da.path.name} → {db.path.name}\n변경 {counts['변경']} · 추가 {counts['추가']} · 삭제 {counts['삭제']} " \
           f"(문단·표 행 단위, b번호는 각 문서의 블록 번호)"
    if not out:
        return head + "\n\n본문 차이가 없습니다." + (" (댓글·변경 내용 기록은 비교하지 않음)" if da.comments or db.comments else "")
    text = head + "\n" + "\n".join(out)
    if len(text) > max_chars:
        text = text[:max_chars].rsplit("\n", 1)[0] + f"\n※ 응답 한도({max_chars}자)에서 멈췄습니다."
    return _clean(text)


@mcp.tool()
def ocr_docx(path: str, blocks: str = "", min_size: int = OCR_MIN_EDGE) -> str:
    """문서에 붙여 넣은 그림(스크린샷·스캔·표 이미지) 속 글자를 OCR로 읽는다.
    OCR 엔진은 OS에 맞게 자동 선택된다 (macOS Vision / Windows OCR / RapidOCR / Tesseract).

    Args:
        path: 파일 경로.
        blocks: 이 블록 범위의 그림만 ("120-180"). 비우면 전부.
        min_size: 긴 변이 이보다 작은 그림(아이콘)은 건너뛴다.
    """
    try:
        doc = _open(path)
        lo, hi, _ = _pick(doc, "", blocks)
    except ValueError as exc:
        return str(exc)
    images = [im for im in doc.images if lo <= im.block <= hi]
    if not images:
        return f"{doc.path.name}: 그림이 없습니다."
    if not _ocr_ready():
        return _ocr_status()
    lines = [f"# {doc.path.name} — 그림 OCR ({ocr_backends.backend_name()})"]
    done, skipped, seen = 0, 0, set()
    with zipfile.ZipFile(doc.path) as z:
        names = set(z.namelist())
        for im in images:
            if done >= MAX_OCR_IMAGES_PER_CALL:
                lines.append(f"\n※ 한 번에 그림 {MAX_OCR_IMAGES_PER_CALL}개까지만 읽습니다. blocks=\"{im.block}-\"로 이어 읽으세요.")
                break
            if im.part not in names:
                continue
            blob = _read_part(z, im.part)
            h = hashlib.sha1(blob).hexdigest()
            if h in seen:
                continue
            seen.add(h)
            try:
                text, size = _ocr_bytes(blob, min_size)
            except Exception as exc:
                lines.append(f"\n[그림{im.n} · b{im.block}] OCR 실패: {exc}")
                continue
            if text is None:
                skipped += 1
                continue
            done += 1
            alt = f" · 설명: {_short(im.alt, 60)}" if im.alt else ""
            lines.append(f"\n[그림{im.n} · b{im.block} · {size[0]}×{size[1]}{alt}]\n{text or '(글자 없음)'}")
    if done == 0:
        lines.append("\n읽을 그림이 없습니다." + (f" (작거나 열 수 없는 그림 {skipped}개 건너뜀)" if skipped else ""))
    elif skipped:
        lines.append(f"\n※ 작거나 열 수 없는 그림(EMF 등) {skipped}개는 건너뛰었습니다.")
    return _clean("\n".join(lines))


@mcp.prompt()
def summarize_document(path: str) -> str:
    """Word 문서를 업무용으로 요약하는 프롬프트 템플릿."""
    return (
        f"'{path}' 를 요약해줘. 먼저 docx_outline으로 목차를 보고, 필요한 절만 read_docx(section=...)로 읽어. "
        "댓글·변경 내용이 있으면 docx_review로 확인해.\n\n"
        "1. 이 문서의 목적 (한 줄)\n"
        "2. 절별 핵심 내용\n"
        "3. 결정·요청·기한 등 해야 할 일\n"
        "4. 해결 안 된 댓글·수정 중인 부분\n\n"
        "원문에 없는 내용은 추측하지 말고 '불명확'으로 표시해줘."
    )


if __name__ == "__main__":
    mcp.run()

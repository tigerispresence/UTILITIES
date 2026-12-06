"""vsdx(Visio) 파일 쓰기.

문서 서식(스타일시트·테마·창 설정)과 '동적 연결선' 마스터는 Visio가 실제로 저장한 템플릿
(vsdx 패키지의 media.vsdx, BSD-3 라이선스)에서 그대로 가져오고, 페이지·도형·연결만 새로 쓴다.
그래야 Visio가 문제없이 여는 파일이 된다.

좌표는 모두 인치, Visio 방식(왼쪽 아래가 원점, y는 위로 커짐). 도형 위치는 중심점(PinX, PinY).
도형 모양(Geometry)은 도형 크기에 대한 비율(0~1) 좌표로 적는다 → Visio에서 크기를 바꿔도 모양이 유지된다.
"""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import os
import re
import shutil
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from xml.sax.saxutils import escape, quoteattr

NS = ("xmlns='http://schemas.microsoft.com/office/visio/2012/main' "
      "xmlns:r='http://schemas.openxmlformats.org/officeDocument/2006/relationships' xml:space='preserve'")
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONNECTOR_MASTER = "2"  # 템플릿 안의 Visio '동적 연결선' 마스터 ID
IMAGE_TYPES = {".png": ("image/png", "Bitmap", "PNG"), ".jpg": ("image/jpeg", "Bitmap", "JPEG"),
               ".jpeg": ("image/jpeg", "Bitmap", "JPEG"), ".gif": ("image/gif", "Bitmap", "GIF"),
               ".bmp": ("image/bmp", "Bitmap", "BMP"), ".emf": ("image/x-emf", "EnhMetaFile", None),
               ".wmf": ("image/x-wmf", "MetaFile", None)}


def template_path() -> str:
    spec = importlib.util.find_spec("vsdx")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("vsdx 패키지가 필요합니다 (pip install -r requirements.txt). "
                           "Visio가 저장한 문서 서식을 거기서 가져옵니다.")
    path = os.path.join(list(spec.submodule_search_locations)[0], "media", "media.vsdx")
    if not os.path.exists(path):
        raise RuntimeError(f"Visio 템플릿을 찾지 못했습니다: {path}")
    return path


def _n(v: float) -> str:
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def clean(text) -> str:
    """XML 1.0에 쓸 수 없는 글자(제어 문자·짝 없는 서로게이트·U+FFFE/FFFF)를 '?'로 바꾼다."""
    return _XML_BAD.sub("?", str(text))


def cell(name: str, value, formula: str | None = None, unit: str | None = None) -> str:
    v = _n(value) if isinstance(value, float) else clean(value)
    out = f"<Cell N='{name}' V={quoteattr(v)}"
    if unit:
        out += f" U='{unit}'"
    if formula:
        out += f" F={quoteattr(clean(formula))}"
    return out + "/>"


class Geom:
    """도형 외곽선 하나 (비율 좌표, y는 위로)."""

    def __init__(self, fill: bool = True, line: bool = True):
        self.rows: list[tuple[str, tuple]] = []
        self.fill, self.line = fill, line

    def move(self, x, y):
        self.rows.append(("RelMoveTo", (x, y)))
        return self

    def to(self, x, y):
        self.rows.append(("RelLineTo", (x, y)))
        return self

    def curve(self, x, y, ax, ay, bx, by):
        """(ax,ay), (bx,by)를 제어점으로 하는 3차 베지어로 (x,y)까지."""
        self.rows.append(("RelCubBezTo", (x, y, ax, ay, bx, by)))
        return self

    def ellipse(self, cx, cy, rx, ry):
        self.rows.append(("Ellipse", (cx, cy, rx, ry)))
        return self

    def poly(self, pts, close: bool = True):
        self.move(*pts[0])
        for p in pts[1:]:
            self.to(*p)
        if close:
            self.to(*pts[0])
        return self

    def xml(self, ix: int, w: float, h: float) -> str:
        out = [f"<Section N='Geometry' IX='{ix}'>", cell("NoFill", 0 if self.fill else 1),
               cell("NoLine", 0 if self.line else 1), cell("NoShow", 0), cell("NoSnap", 0), cell("NoQuickDrag", 0)]
        for k, (kind, v) in enumerate(self.rows, start=1):
            if kind == "Ellipse":
                cx, cy, rx, ry = v
                pts = {"X": (cx, "Width"), "Y": (cy, "Height"), "A": (cx + rx, "Width"), "B": (cy, "Height"),
                       "C": (cx, "Width"), "D": (cy + ry, "Height")}
                cells = "".join(cell(n, r * (w if dim == "Width" else h), f"{dim}*{_n(r)}") for n, (r, dim) in pts.items())
            else:
                cells = "".join(cell(n, float(val)) for n, val in zip("XYABCD", v))
            out.append(f"<Row T='{kind}' IX='{k}'>{cells}</Row>")
        out.append("</Section>")
        return "".join(out)


@dataclass
class ShapeSpec:
    """2차원 도형. x, y는 중심(인치). 그룹이면 children의 x, y는 그룹 왼쪽 아래 기준."""
    x: float = 0.0
    y: float = 0.0
    w: float = 1.0
    h: float = 1.0
    text: str = ""
    geoms: list[Geom] = field(default_factory=list)
    pins: list[tuple[float, float]] = field(default_factory=list)  # 연결점 (비율 좌표)
    data: list[tuple[str, str]] = field(default_factory=list)  # 도형 데이터
    fill: str | None = "#FFFFFF"  # None이면 템플릿 스타일을 따른다
    line: str | None = "#000000"
    line_pt: float | None = 1.0
    dash: bool = False
    font_pt: float | None = None
    bold: bool = False
    text_color: str | None = "#000000"
    text_below: bool = False  # 글자를 도형 아래에 (논리 게이트 이름 등)
    text_above: bool = False  # 글자를 도형 위에 (아래쪽에 핀이 있는 MUX 등)
    text_w: float = 0.0  # 위·아래 글자 칸 너비 (0이면 도형 너비에 맞춤)
    text_align: int | None = None  # 0 왼쪽, 1 가운데, 2 오른쪽
    valign: int | None = None  # 0 위, 1 가운데, 2 아래
    text_margin: tuple[float, float] | None = None  # (왼쪽, 오른쪽) 글자 여백 인치
    angle: float = 0.0  # 라디안, 반시계
    flipx: bool = False
    flipy: bool = False
    rounding: float = 0.0
    children: list["ShapeSpec"] = field(default_factory=list)
    image: tuple[bytes, str] | None = None  # (바이트, 확장자) → Foreign 그림 도형
    links: list[tuple[str, str]] = field(default_factory=list)  # (설명, 이 문서 안 페이지 이름) 하이퍼링크
    name: str = ""
    id: int = 0


@dataclass
class ConnSpec:
    """연결선. src/dst는 (도형, 연결점 번호 또는 None=도형 전체에 붙임) 또는 None(안 붙임).
    route는 시작점부터 끝점까지의 꺾은선 좌표(페이지 기준 인치)."""
    route: list[tuple[float, float]]
    src: tuple[ShapeSpec, int | None] | None = None
    dst: tuple[ShapeSpec, int | None] | None = None
    text: str = ""
    begin_arrow: int = 0
    end_arrow: int = 0
    data: list[tuple[str, str]] = field(default_factory=list)
    line: str = "#000000"
    line_pt: float = 1.0
    dash: bool = False
    straight: bool = False  # 직선 연결선(라우팅 안 함)
    id: int = 0


class Page:
    def __init__(self, name: str, width: float, height: float):
        self.name, self.width, self.height = name, width, height
        self.shapes: list[ShapeSpec] = []
        self.conns: list[ConnSpec] = []
        self._next = 1

    def _assign(self, s: ShapeSpec) -> None:
        s.id = self._next
        self._next += 1
        for c in s.children:
            self._assign(c)

    def add(self, s: ShapeSpec) -> ShapeSpec:
        self._assign(s)
        self.shapes.append(s)
        return s

    def connect(self, c: ConnSpec) -> ConnSpec:
        c.id = self._next
        self._next += 1
        self.conns.append(c)
        return c


# ---------------------------------------------------------------- XML 만들기

def _text_xml(text: str) -> str:
    return f"<Text>{escape(clean(text))}</Text>" if text else ""


def _props_xml(data: list[tuple[str, str]]) -> str:
    if not data:
        return ""
    rows = []
    for i, (label, value) in enumerate(data):
        rows.append(f"<Row N='Row_{i + 1}'>{cell('Value', value, unit='STR')}{cell('Label', label)}"
                    f"{cell('Type', 0)}</Row>")
    return f"<Section N='Property'>{''.join(rows)}</Section>"


def _shape_xml(s: ShapeSpec, media: dict[int, str]) -> str:
    kind = "Group" if s.children else "Foreign" if s.image else "Shape"
    out = [f"<Shape ID='{s.id}'" + (f" NameU={quoteattr(clean(s.name))} Name={quoteattr(clean(s.name))}" if s.name else "") +
           f" Type='{kind}' LineStyle='3' FillStyle='3' TextStyle='3'>",
           cell("PinX", float(s.x)), cell("PinY", float(s.y)), cell("Width", float(s.w)), cell("Height", float(s.h)),
           cell("LocPinX", s.w / 2, "Width*0.5"), cell("LocPinY", s.h / 2, "Height*0.5"),
           cell("Angle", float(s.angle)), cell("FlipX", int(s.flipx)), cell("FlipY", int(s.flipy))]
    if s.rounding:
        out.append(cell("Rounding", float(s.rounding)))
    if s.fill == "none":  # 채우기 없음
        out.append(cell("FillPattern", 0))
    elif s.fill:
        out += [cell("FillForegnd", s.fill), cell("FillPattern", 1)]
    if s.line == "none":  # 선 없음
        out.append(cell("LinePattern", 0))
    elif s.line:
        out += [cell("LineColor", s.line), cell("LinePattern", 2 if s.dash else 1)]
    if s.line_pt is not None:
        out.append(cell("LineWeight", s.line_pt / 72, unit="PT"))
    if s.image:
        out += [cell("ImgOffsetX", 0.0, "ImgWidth*0"), cell("ImgOffsetY", 0.0, "ImgHeight*0"),
                cell("ImgWidth", float(s.w), "Width*1"), cell("ImgHeight", float(s.h), "Height*1")]
    if s.text_below or s.text_above:
        tw = s.text_w or max(s.w * 2, 0.8)
        th = 0.2 + 0.12 * (s.text.count("\n") if s.text_w else 0)
        dy = 0.02 + th / 2
        out += [cell("TxtPinX", s.w / 2, "Width*0.5"), cell("TxtPinY", (s.h + dy) if s.text_above else -dy),
                cell("TxtWidth", tw), cell("TxtHeight", th),
                cell("TxtLocPinX", tw / 2, "TxtWidth*0.5"), cell("TxtLocPinY", th / 2, "TxtHeight*0.5")]
    if s.valign is not None:
        out.append(cell("VerticalAlign", s.valign))
    if s.text_margin:
        out += [cell("LeftMargin", float(s.text_margin[0]), unit="IN"), cell("RightMargin", float(s.text_margin[1]), unit="IN")]
    if s.text and (s.font_pt or s.text_color or s.bold):
        row = ""
        if s.font_pt:
            row += cell("Size", s.font_pt / 72, unit="PT")
        if s.text_color:
            row += cell("Color", s.text_color)
        if s.bold:
            row += cell("Style", 1)
        out.append(f"<Section N='Character'><Row IX='0'>{row}</Row></Section>")
    if s.text and s.text_align is not None:
        out.append(f"<Section N='Paragraph'><Row IX='0'>{cell('HorzAlign', s.text_align)}</Row></Section>")
    out.append(_props_xml(s.data))
    if s.links:
        rows = "".join(f"<Row N='Row_{i + 1}'>{cell('Description', d)}{cell('Address', '')}{cell('SubAddress', sub)}"
                       f"{cell('Frame', '')}{cell('NewWindow', 0)}{cell('Default', 1 if i == 0 else 0)}</Row>"
                       for i, (d, sub) in enumerate(s.links))
        out.append(f"<Section N='Hyperlink'>{rows}</Section>")
    if s.pins:
        rows = "".join(f"<Row IX='{i}'>{cell('X', rx * s.w, f'Width*{_n(rx)}')}{cell('Y', ry * s.h, f'Height*{_n(ry)}')}"
                       f"{cell('DirX', 0)}{cell('DirY', 0)}{cell('Type', 0)}{cell('AutoGen', 0)}</Row>"
                       for i, (rx, ry) in enumerate(s.pins))
        out.append(f"<Section N='Connection'>{rows}</Section>")
    for ix, g in enumerate(s.geoms):
        out.append(g.xml(ix, s.w, s.h))
    if s.image:
        _, ftype, comp = IMAGE_TYPES[s.image[1]]
        out.append(f"<ForeignData ForeignType='{ftype}'" + (f" CompressionType='{comp}'" if comp else "") +
                   f"><Rel r:id='{media[s.id]}'/></ForeignData>")
    if s.children:
        out.append("<Shapes>" + "".join(_shape_xml(c, media) for c in s.children) + "</Shapes>")
    out.append(_text_xml(s.text))
    out.append("</Shape>")
    return "".join(out)


def _glue(ref: tuple[ShapeSpec, int | None] | None) -> tuple[str | None, str | None]:
    """연결선 끝 셀의 수식과 Connect의 ToCell."""
    if ref is None:
        return None, None
    shape, pin = ref
    if pin is None:  # 도형 전체에 붙이기 (Visio가 가까운 곳을 고름)
        return "_WALKGLUE", "PinX"
    return f"PAR(PNT(Sheet.{shape.id}!Connections.X{pin + 1},Sheet.{shape.id}!Connections.Y{pin + 1}))", \
        f"Connections.X{pin + 1}"


def _conn_xml(c: ConnSpec) -> str:
    (bx, by), (ex, ey) = c.route[0], c.route[-1]
    w, h = ex - bx, ey - by
    out = [f"<Shape ID='{c.id}' NameU='Dynamic connector.{c.id}' Name='Dynamic connector.{c.id}' Type='Shape' Master='{CONNECTOR_MASTER}'>",
           cell("PinX", (bx + ex) / 2, "Inh"), cell("PinY", (by + ey) / 2, "Inh"),
           cell("Width", float(w), "Inh"), cell("Height", float(h), "Inh"),
           cell("LocPinX", w / 2, "Inh"), cell("LocPinY", h / 2, "Inh")]
    for end, ref, (x, y) in (("Begin", c.src, (bx, by)), ("End", c.dst, (ex, ey))):
        formula, _ = _glue(ref)
        if formula == "_WALKGLUE":
            a, b = ("BegTrigger", "EndTrigger") if end == "Begin" else ("EndTrigger", "BegTrigger")
            formula = f"_WALKGLUE({a},{b},WalkPreference)"
        out += [cell(f"{end}X", float(x), formula), cell(f"{end}Y", float(y), formula)]
    if c.src:
        out.append(cell("BegTrigger", 2, f"_XFTRIGGER(Sheet.{c.src[0].id}!EventXFMod)"))
    if c.dst:
        out.append(cell("EndTrigger", 2, f"_XFTRIGGER(Sheet.{c.dst[0].id}!EventXFMod)"))
    out += [cell("LineColor", c.line), cell("LineWeight", c.line_pt / 72, unit="PT"),
            cell("LinePattern", 2 if c.dash else 1), cell("BeginArrow", c.begin_arrow), cell("EndArrow", c.end_arrow)]
    if c.straight:
        out.append(cell("ConLineRouteExt", 1))  # 직선
    else:
        out.append(cell("ShapeRouteStyle", 1))  # 직각
    if c.text:
        out.append(_conn_label_xml(c, bx, by))
    out.append(_props_xml(c.data))
    rows = [f"<Row T='MoveTo' IX='1'>{cell('X', 0.0)}{cell('Y', 0.0)}</Row>"]
    for k, (x, y) in enumerate(c.route[1:], start=2):
        rows.append(f"<Row T='LineTo' IX='{k}'>{cell('X', x - bx)}{cell('Y', y - by)}</Row>")
    # 마스터(Dynamic connector)의 모양은 3행이라, 2점 직선이면 3행째를 물려받아 엉뚱한 선이 생긴다 → 지운다
    rows += [f"<Row T='LineTo' IX='{k}' Del='1'/>" for k in range(len(c.route) + 1, 4)]
    out.append(f"<Section N='Geometry' IX='0'>{cell('NoFill', 1)}{cell('NoLine', 0)}{cell('NoShow', 0)}"
               f"{cell('NoSnap', 0)}{cell('NoQuickDrag', 0)}{''.join(rows)}</Section>")
    out.append(_text_xml(c.text))
    out.append("</Shape>")
    return "".join(out)


def _conn_label_xml(c: ConnSpec, bx: float, by: float) -> str:
    """연결선 글자 위치: 가장 긴 가로 구간의 가운데 바로 위 (가로 구간이 없으면 가장 긴 구간 옆) →
    선이 글자를 가로지르지 않는다. 바탕색은 깔지 않는다 (짧은 구간이면 옆 도형을 가린다). 좌표는 연결선 로컬."""
    segs = list(zip(c.route, c.route[1:]))
    horiz = [(a, b) for a, b in segs if abs(a[1] - b[1]) < 1e-6]
    pool = horiz or segs
    a, b = max(pool, key=lambda s: abs(s[1][0] - s[0][0]) + abs(s[1][1] - s[0][1]))
    tw, th = max(0.3, 0.07 * len(c.text) + 0.08), 0.16
    mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
    if horiz:
        my += th / 2 + 0.01           # 선 바로 위
    else:
        mx += tw / 2 + 0.03           # 세로선 오른쪽
    return "".join([cell("TxtPinX", mx - bx), cell("TxtPinY", my - by), cell("TxtWidth", tw), cell("TxtHeight", th),
                    cell("TxtLocPinX", tw / 2), cell("TxtLocPinY", th / 2), cell("TxtAngle", 0),
                    cell("TextBkgnd", 0)])   # 템플릿 연결선 스타일의 흰 글자 바탕을 끈다 (짧은 구간에서 옆 도형을 가림)


def _connects_xml(page: Page) -> str:
    rows = []
    for c in page.conns:
        for cell_name, part, ref in (("BeginX", 9, c.src), ("EndX", 12, c.dst)):
            if ref is None:
                continue
            _, to_cell = _glue(ref)
            to_part = 3 if ref[1] is None else 100 + ref[1]
            rows.append(f"<Connect FromSheet='{c.id}' FromCell='{cell_name}' FromPart='{part}' "
                        f"ToSheet='{ref[0].id}' ToCell='{to_cell}' ToPart='{to_part}'/>")
    return f"<Connects>{''.join(rows)}</Connects>" if rows else ""


def _all_shapes(shapes):
    for s in shapes:
        yield s
        yield from _all_shapes(s.children)


_LOCKS = [threading.Lock() for _ in range(64)]      # 같은 저장 경로 호출을 차례로 (경로 해시로 고른 잠금)


@contextmanager
def path_lock(path):
    """같은 경로에 저장하는 호출(서버의 작업 스레드들)을 한 번에 하나씩 처리한다."""
    key = os.path.normcase(os.path.realpath(str(path)))
    lock = _LOCKS[int(hashlib.sha1(key.encode("utf-8", "surrogatepass")).hexdigest()[:8], 16) % len(_LOCKS)]
    with lock:
        yield


class ExistsError(ValueError):
    """overwrite=false인데 저장하는 사이에 같은 이름 파일이 생겼다."""


def _publish(tmp: str, path: str, overwrite: bool) -> None:
    """임시 파일을 최종 이름으로. overwrite면 os.replace (원자적 바꿔치기). 아니면 새로 만들 때만:
    os.link는 대상이 있으면 EEXIST로 실패한다 → 그 사이 생긴 파일을 절대 바꾸지 않는다. 하드 링크를 못 쓰는 파일
    시스템이면 O_CREAT|O_EXCL|O_NOFOLLOW로 새 파일을 만들어 복사한다."""
    if overwrite:
        os.replace(tmp, path)
        return
    try:
        os.link(tmp, path, follow_symlinks=False)
    except FileExistsError:
        raise ExistsError(f"이미 있는 파일입니다: {os.path.basename(path)} — 그리는 동안 같은 이름 파일이 생겨 저장하지 "
                          "않았습니다 (덮어쓰려면 overwrite=true)")
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK, errno.ENOSYS,
                             errno.EACCES):
            raise
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags, 0o666)
        except FileExistsError:
            raise ExistsError(f"이미 있는 파일입니다: {os.path.basename(path)} — 그리는 동안 같은 이름 파일이 생겨 저장하지 "
                              "않았습니다 (덮어쓰려면 overwrite=true)")
        try:
            with os.fdopen(fd, "wb") as dst, open(tmp, "rb") as src:
                shutil.copyfileobj(src, dst)
        except BaseException:
            try:
                os.unlink(path)      # 방금 우리가 만든 파일만 (O_EXCL로 만들었다)
            except OSError:
                pass
            raise
    os.unlink(tmp)


def save(pages: list[Page], path: str, title: str = "", *, overwrite: bool = True, check=None, verify=None):
    """페이지들을 vsdx로 저장한다: 같은 폴더의 임시 파일에 쓰고 → verify(임시 파일)로 다시 읽어 확인 → 최종 이름으로.
    check: 페이지마다 부르는 시간 예산 확인 (넘으면 예외 → 임시 파일을 지우고 아무것도 남기지 않는다).
    verify가 실패(예외)하면 최종 파일을 만들지 않는다 → overwrite=true여도 예전 파일이 그대로 남는다.
    overwrite=false면 저장 순간에 같은 이름이 생겼어도 바꾸지 않는다 (ExistsError). verify의 결과를 돌려준다."""
    tpl = zipfile.ZipFile(template_path())
    keep = ["visio/document.xml", "visio/windows.xml", "visio/masters/masters.xml",
            "visio/masters/master1.xml", "visio/masters/_rels/masters.xml.rels"]
    parts: dict[str, bytes] = {name: tpl.read(name) for name in keep}
    parts["visio/_rels/document.xml.rels"] = (
        f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?><Relationships xmlns='{REL_NS}'>"
        "<Relationship Id='rId1' Type='http://schemas.microsoft.com/visio/2010/relationships/masters' Target='masters/masters.xml'/>"
        "<Relationship Id='rId2' Type='http://schemas.microsoft.com/visio/2010/relationships/pages' Target='pages/pages.xml'/>"
        "<Relationship Id='rId3' Type='http://schemas.microsoft.com/visio/2010/relationships/windows' Target='windows.xml'/>"
        "</Relationships>").encode()
    parts["_rels/.rels"] = (
        f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?><Relationships xmlns='{REL_NS}'>"
        "<Relationship Id='rId1' Type='http://schemas.microsoft.com/visio/2010/relationships/document' Target='visio/document.xml'/>"
        "<Relationship Id='rId2' Type='http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties' Target='docProps/core.xml'/>"
        "<Relationship Id='rId3' Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties' Target='docProps/app.xml'/>"
        "</Relationships>").encode()

    page_entries, page_rels = [], []
    media_types: set[str] = set()
    n_media = 0
    for i, page in enumerate(pages, start=1):
        media: dict[int, str] = {}
        rels = []
        for s in _all_shapes(page.shapes):
            if s.image:
                n_media += 1
                ext = s.image[1]
                media_types.add(ext)
                rid = f"rId{len(rels) + 1}"
                media[s.id] = rid
                parts[f"visio/media/image{n_media}{ext}"] = s.image[0]
                rels.append(f"<Relationship Id='{rid}' Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/image' "
                            f"Target='../media/image{n_media}{ext}'/>")
        if check is not None:
            check()
        body = "".join(_shape_xml(s, media) for s in page.shapes) + "".join(_conn_xml(c) for c in page.conns)
        parts[f"visio/pages/page{i}.xml"] = (
            f"<?xml version='1.0' encoding='utf-8' ?><PageContents {NS}><Shapes>{body}</Shapes>"
            f"{_connects_xml(page)}</PageContents>").encode("utf-8")
        if rels:
            parts[f"visio/pages/_rels/page{i}.xml.rels"] = (
                f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?><Relationships xmlns='{REL_NS}'>{''.join(rels)}</Relationships>").encode()
        name = quoteattr(clean(page.name))
        page_entries.append(
            f"<Page ID='{i - 1}' NameU={name} Name={name}><PageSheet LineStyle='0' FillStyle='0' TextStyle='0'>"
            f"{cell('PageWidth', float(page.width))}{cell('PageHeight', float(page.height))}"
            f"{cell('PageScale', 1, unit='IN')}{cell('DrawingScale', 1, unit='IN')}{cell('DrawingSizeType', 3)}"
            f"{cell('DrawingScaleType', 0)}{cell('InhibitSnap', 0)}</PageSheet><Rel r:id='rId{i}'/></Page>")
        page_rels.append(f"<Relationship Id='rId{i}' Type='http://schemas.microsoft.com/visio/2010/relationships/page' Target='page{i}.xml'/>")
    parts["visio/pages/pages.xml"] = f"<?xml version='1.0' encoding='utf-8' ?><Pages {NS}>{''.join(page_entries)}</Pages>".encode("utf-8")
    parts["visio/pages/_rels/pages.xml.rels"] = (
        f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?><Relationships xmlns='{REL_NS}'>{''.join(page_rels)}</Relationships>").encode()

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    parts["docProps/core.xml"] = (
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?><cp:coreProperties "
        "xmlns:cp='http://schemas.openxmlformats.org/package/2006/metadata/core-properties' xmlns:dc='http://purl.org/dc/elements/1.1/' "
        "xmlns:dcterms='http://purl.org/dc/terms/' xmlns:xsi='http://www.w3.org/2001/XMLSchema-instance'>"
        f"<dc:title>{escape(clean(title))}</dc:title><dc:creator>visio-mcp</dc:creator>"
        f"<dcterms:created xsi:type='dcterms:W3CDTF'>{now}</dcterms:created>"
        f"<dcterms:modified xsi:type='dcterms:W3CDTF'>{now}</dcterms:modified></cp:coreProperties>").encode("utf-8")
    parts["docProps/app.xml"] = (
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?><Properties "
        "xmlns='http://schemas.openxmlformats.org/officeDocument/2006/extended-properties'>"
        "<Application>Microsoft Visio</Application></Properties>").encode()

    over = [("/visio/document.xml", "application/vnd.ms-visio.drawing.main+xml"),
            ("/visio/masters/masters.xml", "application/vnd.ms-visio.masters+xml"),
            ("/visio/masters/master1.xml", "application/vnd.ms-visio.master+xml"),
            ("/visio/pages/pages.xml", "application/vnd.ms-visio.pages+xml"),
            ("/visio/windows.xml", "application/vnd.ms-visio.windows+xml"),
            ("/docProps/core.xml", "application/vnd.openxmlformats-package.core-properties+xml"),
            ("/docProps/app.xml", "application/vnd.openxmlformats-officedocument.extended-properties+xml")]
    over += [(f"/visio/pages/page{i}.xml", "application/vnd.ms-visio.page+xml") for i in range(1, len(pages) + 1)]
    defaults = [("rels", "application/vnd.openxmlformats-package.relationships+xml"), ("xml", "application/xml")]
    defaults += [(ext[1:], IMAGE_TYPES[ext][0]) for ext in sorted(media_types)]
    parts["[Content_Types].xml"] = (
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?><Types xmlns='http://schemas.openxmlformats.org/package/2006/content-types'>"
        + "".join(f"<Default Extension='{e}' ContentType='{t}'/>" for e, t in defaults)
        + "".join(f"<Override PartName='{p}' ContentType='{t}'/>" for p, t in over) + "</Types>").encode()

    # 같은 폴더에 새 임시 파일 (O_EXCL, 이름 예측 불가, 심볼릭 링크를 따라가지 않음) → 확인 → 최종 이름 (_publish).
    # 이미 있는 <이름>.tmp 같은 파일은 건드리지 않는다. 실패하면 임시 파일을 지운다.
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".visio-", suffix=".vsdx.part", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            with zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("[Content_Types].xml", parts.pop("[Content_Types].xml"))
                for k, (name, data) in enumerate(parts.items()):
                    if check is not None and k % 8 == 0:
                        check()
                    z.writestr(name, data)
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)       # mkstemp은 0600 → 보통 파일 권한으로
        result = verify(tmp) if verify is not None else None
        if check is not None:
            check()
        _publish(tmp, path, overwrite)
        return result
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

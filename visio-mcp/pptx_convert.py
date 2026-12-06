"""PowerPoint 슬라이드 → Visio 페이지 (그린 도형을 그대로 옮긴다).

- 슬라이드 하나가 Visio 페이지 하나. 크기·위치·회전·뒤집기·채움·선·글자를 옮긴다.
- 기본 도형(사각형·둥근 사각형·타원·삼각형·마름모·평행사변형·사다리꼴·육각형·화살표·순서도 도형 등)은
  같은 모양으로, '자유형'(custGeom)은 경로를 그대로 옮긴다. 모르는 도형은 사각형으로 그리고 도형 데이터에 원래 이름을 남긴다.
- 연결선(꺾인선·직선·곡선)이 도형에 붙어 있으면 Visio에서도 그 도형의 같은 위치(연결점)에 붙인다.
- 그림은 그림 그대로, 그룹은 풀어서 옮긴다. 표·차트·SmartArt는 건너뛰고 경고로 알려준다.
"""

from __future__ import annotations

import math
from xml.etree import ElementTree as ET

from pptx import Presentation

from vsdx_writer import IMAGE_TYPES, ConnSpec, Geom, Page, ShapeSpec

EMU = 914400
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
R_EMBED = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
K = 0.5523
SCHEME_ALIAS = {"tx1": "dk1", "bg1": "lt1", "tx2": "dk2", "bg2": "lt2"}


# ---------------------------------------------------------------- 색

def _theme(slide) -> dict[str, str]:
    colors = {}
    try:
        master = slide.slide_layout.slide_master
        for rel in master.part.rels.values():
            if rel.reltype.endswith("/theme"):
                root = ET.fromstring(rel.target_part.blob)
                scheme = root.find(f".//{A}clrScheme")
                for el in scheme if scheme is not None else []:
                    tag = el.tag.replace(A, "")
                    c = el[0] if len(el) else None
                    if c is None:
                        continue
                    val = c.get("lastClr") if c.tag == f"{A}sysClr" else c.get("val")
                    if val:
                        colors[tag] = "#" + val.upper()
    except Exception:
        pass
    colors.setdefault("dk1", "#000000")
    colors.setdefault("lt1", "#FFFFFF")
    colors.setdefault("accent1", "#4472C4")
    return colors


def _mods(rgb: str, el) -> str:
    r, g, b = (int(rgb[i:i + 2], 16) / 255 for i in (1, 3, 5))
    for m in el:
        tag, v = m.tag.replace(A, ""), int(m.get("val", "100000")) / 100000
        if tag == "lumMod" or tag == "lumOff":
            mx, mn = max(r, g, b), min(r, g, b)
            lum = (mx + mn) / 2
            if tag == "lumMod":
                f = v
                r, g, b = (r * f, g * f, b * f) if lum else (r, g, b)
            else:
                r, g, b = (min(1, r + v), min(1, g + v), min(1, b + v))
        elif tag == "shade":
            r, g, b = r * v, g * v, b * v
        elif tag == "tint":
            r, g, b = (1 - (1 - r) * v, 1 - (1 - g) * v, 1 - (1 - b) * v)
    return "#{:02X}{:02X}{:02X}".format(*(max(0, min(255, round(c * 255))) for c in (r, g, b)))


def _color(fill_el, theme, ph_color: str | None = None) -> str | None:
    """solidFill·schemeClr 등 색 요소 → '#RRGGBB'."""
    if fill_el is None:
        return None
    for c in fill_el.iter():
        tag = c.tag.replace(A, "")
        if tag == "srgbClr":
            return _mods("#" + c.get("val", "000000").upper(), c)
        if tag == "sysClr":
            return _mods("#" + (c.get("lastClr") or "000000").upper(), c)
        if tag == "schemeClr":
            name = c.get("val", "")
            if name == "phClr":
                base = ph_color or "#000000"
            else:
                base = theme.get(SCHEME_ALIAS.get(name, name), "#000000")
            return _mods(base, c)
        if tag == "prstClr":
            return {"black": "#000000", "white": "#FFFFFF", "red": "#FF0000", "blue": "#0000FF",
                    "green": "#008000", "yellow": "#FFFF00", "gray": "#808080"}.get(c.get("val"), "#000000")
    return None


def _style_color(el, ref: str, theme) -> str | None:
    """p:style의 fillRef·lnRef·fontRef 색."""
    st = el.find(f"{P}style")
    if st is None:
        return None
    r = st.find(f"{A}{ref}")
    if r is None or (ref != "fontRef" and r.get("idx") == "0"):
        return None
    return _color(r, theme)


# ---------------------------------------------------------------- 모양

def _rect(g: Geom) -> Geom:
    return g.poly([(0, 0), (1, 0), (1, 1), (0, 1)])


def _ngon(n: int, start: float) -> list[tuple[float, float]]:
    return [(0.5 + 0.5 * math.cos(start + 2 * math.pi * i / n), 0.5 + 0.5 * math.sin(start + 2 * math.pi * i / n))
            for i in range(n)]


def _preset(prst: str, w: float, h: float) -> tuple[list[Geom], float, bool]:
    """프리셋 이름 → (모양 목록(y 위쪽이 1), 모서리 둥글기(인치), 알아본 모양인지)."""
    g = Geom()
    rounding = 0.0
    p = prst
    if p in ("rect", "flowChartProcess", "flowChartPredefinedProcess", "flowChartInternalStorage", "snip1Rect", ""):
        _rect(g)
    elif p in ("roundRect", "flowChartAlternateProcess", "round2SameRect", "round1Rect"):
        _rect(g)
        rounding = 0.1667 * min(w, h)
    elif p == "flowChartTerminator":
        _rect(g)
        rounding = 0.5 * min(w, h)
    elif p in ("ellipse", "flowChartConnector", "donut", "flowChartOr", "flowChartSummingJunction"):
        g.ellipse(0.5, 0.5, 0.5, 0.5)
    elif p in ("triangle", "flowChartExtract", "flowChartMerge"):
        g.poly([(0, 1), (1, 1), (0.5, 0)] if p == "flowChartMerge" else [(0, 0), (1, 0), (0.5, 1)])
    elif p == "rtTriangle":
        g.poly([(0, 0), (1, 0), (0, 1)])
    elif p in ("diamond", "flowChartDecision"):
        g.poly([(0.5, 0), (1, 0.5), (0.5, 1), (0, 0.5)])
    elif p in ("parallelogram", "flowChartInputOutput", "flowChartData"):
        o = min(0.25 * h / w, 0.4) if w else 0.2
        g.poly([(0, 0), (1 - o, 0), (1, 1), (o, 1)])
    elif p == "trapezoid":
        o = min(0.25 * h / w, 0.4) if w else 0.2
        g.poly([(0, 0), (1, 0), (1 - o, 1), (o, 1)])
    elif p in ("hexagon", "flowChartPreparation"):
        o = min(0.25 * h / w, 0.45) if w else 0.25
        g.poly([(o, 0), (1 - o, 0), (1, 0.5), (1 - o, 1), (o, 1), (0, 0.5)])
    elif p == "octagon":
        o = 0.29
        g.poly([(o, 0), (1 - o, 0), (1, o), (1, 1 - o), (1 - o, 1), (o, 1), (0, 1 - o), (0, o)])
    elif p == "pentagon":
        g.poly(_ngon(5, math.pi / 2))
    elif p in ("homePlate", "flowChartOffpageConnector"):
        g.poly([(0, 0), (0.8, 0), (1, 0.5), (0.8, 1), (0, 1)] if p == "homePlate"
               else [(0, 0.2), (0.5, 0), (1, 0.2), (1, 1), (0, 1)])
    elif p == "chevron":
        g.poly([(0, 0), (0.8, 0), (1, 0.5), (0.8, 1), (0, 1), (0.2, 0.5)])
    elif p in ("rightArrow", "leftArrow", "upArrow", "downArrow"):
        pts = [(0, 0.25), (0.65, 0.25), (0.65, 0), (1, 0.5), (0.65, 1), (0.65, 0.75), (0, 0.75)]
        if p == "leftArrow":
            pts = [(1 - x, y) for x, y in pts]
        elif p == "upArrow":
            pts = [(y, x) for x, y in pts]
        elif p == "downArrow":
            pts = [(y, 1 - x) for x, y in pts]
        g.poly(pts)
    elif p == "flowChartDelay":  # AND 게이트 모양
        g.move(0, 0).to(0.5, 0).curve(1, 0.5, 0.5 + 0.5 * K, 0, 1, 0.5 - 0.5 * K) \
            .curve(0.5, 1, 1, 0.5 + 0.5 * K, 0.5 + 0.5 * K, 1).to(0, 1).to(0, 0)
    elif p == "flowChartDocument":
        g.move(0, 0.15).curve(1, 0.15, 0.4, -0.15, 0.6, 0.45).to(1, 1).to(0, 1).to(0, 0.15)
    elif p == "can" or p == "flowChartMagneticDisk":
        g.move(0, 0.1).to(0, 0.9).curve(1, 0.9, 0, 1.03, 1, 1.03).to(1, 0.1) \
            .curve(0, 0.1, 1, -0.03, 0, -0.03)
        g2 = Geom(fill=False).move(0, 0.9).curve(1, 0.9, 0, 0.77, 1, 0.77)
        return [g, g2], 0.0, True
    elif p == "plus" or p == "flowChartCollate":
        g.poly([(0.33, 0), (0.67, 0), (0.67, 0.33), (1, 0.33), (1, 0.67), (0.67, 0.67), (0.67, 1),
                (0.33, 1), (0.33, 0.67), (0, 0.67), (0, 0.33), (0.33, 0.33)])
    elif p == "star5":
        pts = []
        for i in range(10):
            r = 0.5 if i % 2 == 0 else 0.2
            a = math.pi / 2 + math.pi * i / 5
            pts.append((0.5 + r * math.cos(a), 0.5 + r * math.sin(a)))
        g.poly(pts)
    elif p in ("line", "straightConnector1"):
        g = Geom(fill=False).move(0, 1).to(1, 0)
    else:
        _rect(g)
        return [g], 0.0, False
    return [g], rounding, True


def _arc_pts(cx, cy, rx, ry, a0, sweep, n=12):
    return [(cx + rx * math.cos(a0 + sweep * i / n), cy + ry * math.sin(a0 + sweep * i / n)) for i in range(1, n + 1)]


def _cust_geom(cg, w_emu: int, h_emu: int) -> list[Geom]:
    """custGeom 경로 → Geom (비율 좌표, y 위쪽)."""
    out = []
    for path in cg.iter(f"{A}path"):
        pw = float(path.get("w") or w_emu or 1)
        ph = float(path.get("h") or h_emu or 1)
        g = Geom(fill=path.get("fill") != "none", line=path.get("stroke") != "0")

        def pt(el):
            return float(el.get("x", 0)) / pw, 1 - float(el.get("y", 0)) / ph
        cur = start = (0.0, 0.0)
        for cmd in path:
            tag = cmd.tag.replace(A, "")
            pts = [pt(p) for p in cmd.findall(f"{A}pt")]
            if tag == "moveTo" and pts:
                g.move(*pts[0])
                cur = start = pts[0]
            elif tag == "lnTo" and pts:
                g.to(*pts[0])
                cur = pts[0]
            elif tag == "cubicBezTo" and len(pts) == 3:
                g.curve(pts[2][0], pts[2][1], pts[0][0], pts[0][1], pts[1][0], pts[1][1])
                cur = pts[2]
            elif tag == "quadBezTo" and len(pts) == 2:
                c, e = pts
                g.curve(e[0], e[1], cur[0] + 2 / 3 * (c[0] - cur[0]), cur[1] + 2 / 3 * (c[1] - cur[1]),
                        e[0] + 2 / 3 * (c[0] - e[0]), e[1] + 2 / 3 * (c[1] - e[1]))
                cur = e
            elif tag == "arcTo":
                wr, hr = float(cmd.get("wR", 0)) / pw, float(cmd.get("hR", 0)) / ph
                st, sw = math.radians(float(cmd.get("stAng", 0)) / 60000), math.radians(float(cmd.get("swAng", 0)) / 60000)
                # PPTX 각도는 y 아래쪽 기준 → y 위쪽에서는 각도 부호가 바뀐다
                cx, cy = cur[0] - wr * math.cos(st), cur[1] + hr * math.sin(st)
                for x, y in _arc_pts(cx, cy, wr, -hr, st, sw):
                    g.to(x, y)
                    cur = (x, y)
            elif tag == "close":
                g.to(*start)
                cur = start
        if g.rows:
            out.append(g)
    return out


# ---------------------------------------------------------------- 변환

class _Xf:
    """그룹 안 좌표(EMU) → 슬라이드 좌표(EMU)."""

    def __init__(self, ox=0.0, oy=0.0, sx=1.0, sy=1.0, cx=0.0, cy=0.0):
        self.ox, self.oy, self.sx, self.sy, self.cx, self.cy = ox, oy, sx, sy, cx, cy

    def pt(self, x, y):
        return self.ox + (x - self.cx) * self.sx, self.oy + (y - self.cy) * self.sy

    def child(self, grp_el) -> "_Xf":
        xf = grp_el.find(f"{P}grpSpPr/{A}xfrm")
        if xf is None:
            return self
        off, ext, choff, chext = (xf.find(f"{A}{t}") for t in ("off", "ext", "chOff", "chExt"))
        if None in (off, ext, choff, chext):
            return self
        gx, gy = self.pt(int(off.get("x")), int(off.get("y")))
        sx = int(ext.get("cx")) / max(1, int(chext.get("cx"))) * self.sx
        sy = int(ext.get("cy")) / max(1, int(chext.get("cy"))) * self.sy
        return _Xf(gx, gy, sx, sy, int(choff.get("x")), int(choff.get("y")))


def _xfrm(el):
    for path in (f"{P}spPr/{A}xfrm", f"{P}grpSpPr/{A}xfrm", f"{P}xfrm"):
        xf = el.find(path)
        if xf is not None:
            return xf
    return None


def _box(el, xf: _Xf):
    """(왼쪽, 위, 너비, 높이) 슬라이드 EMU, 회전(도), 좌우·상하 뒤집기."""
    x = _xfrm(el)
    if x is None or x.find(f"{A}off") is None:
        return None
    off, ext = x.find(f"{A}off"), x.find(f"{A}ext")
    l, t = xf.pt(int(off.get("x")), int(off.get("y")))
    w, h = int(ext.get("cx")) * xf.sx, int(ext.get("cy")) * xf.sy
    return l, t, w, h, int(x.get("rot", 0)) / 60000, x.get("flipH") == "1", x.get("flipV") == "1"


def _line_style(sppr, el, theme):
    ln = sppr.find(f"{A}ln") if sppr is not None else None
    color = _style_color(el, "lnRef", theme)
    width = None
    dash = False
    head = tail = 0
    if ln is not None:
        if ln.find(f"{A}noFill") is not None:
            color = "none"
        c = _color(ln.find(f"{A}solidFill"), theme)
        color = c or color
        if ln.get("w"):
            width = int(ln.get("w")) / 12700
        pd = ln.find(f"{A}prstDash")
        dash = pd is not None and pd.get("val") not in (None, "solid")
        he, te = ln.find(f"{A}headEnd"), ln.find(f"{A}tailEnd")
        head = 13 if he is not None and he.get("type") not in (None, "none") else 0
        tail = 13 if te is not None and te.get("type") not in (None, "none") else 0
    return color, width, dash, head, tail


def _text_props(shape, el, theme):
    size = bold = color = None
    align = None
    if not getattr(shape, "has_text_frame", False):
        return "", None, False, None, None, None
    tf = shape.text_frame
    text = "\n".join(p.text for p in tf.paragraphs).strip()
    for para in tf.paragraphs:
        if para.alignment is not None and align is None:
            align = {1: 0, 2: 1, 3: 2}.get(int(para.alignment), None)
        for run in para.runs:
            if run.font.size and size is None:
                size = run.font.size.pt
            if run.font.bold:
                bold = True
            rpr = run._r.find(f"{A}rPr")
            if rpr is not None and color is None:
                color = _color(rpr.find(f"{A}solidFill"), theme)
    if color is None:
        color = _style_color(el, "fontRef", theme)
    body = el.find(f"{P}txBody/{A}bodyPr")
    valign = {"t": 0, "ctr": 1, "b": 2}.get(body.get("anchor")) if body is not None else None
    return text, size, bool(bold), color, align, valign


def _shape_spec(shape, el, box, theme, slide_h, warnings) -> ShapeSpec | None:
    l, t, w, h, rot, fh, fv = box
    W, H = w / EMU, h / EMU
    spec = ShapeSpec(x=(l + w / 2) / EMU, y=slide_h - (t + h / 2) / EMU, w=max(W, 0.01), h=max(H, 0.01),
                     angle=-math.radians(rot), flipx=fh, flipy=fv, name=shape.name)
    spec.data = [("PPTX 이름", shape.name)]
    sppr = el.find(f"{P}spPr")
    tag = el.tag.replace(P, "")
    if tag == "pic":
        try:
            blob, ext = shape.image.blob, "." + shape.image.ext.lower().lstrip(".")
            if ext not in IMAGE_TYPES:  # tiff 등 → png로
                import io
                from PIL import Image
                buf = io.BytesIO()
                Image.open(io.BytesIO(blob)).save(buf, "PNG")
                blob, ext = buf.getvalue(), ".png"
            spec.image = (blob, ext)
        except Exception as exc:
            warnings.append(f"그림 '{shape.name}' 을(를) 읽지 못했습니다: {exc}")
            return None
        spec.fill = spec.line = spec.line_pt = None
        return spec
    cg = sppr.find(f"{A}custGeom") if sppr is not None else None
    pg = sppr.find(f"{A}prstGeom") if sppr is not None else None
    if cg is not None:
        spec.geoms = _cust_geom(cg, int(w), int(h))
        spec.data.append(("모양", "자유형"))
    else:
        prst = pg.get("prst") if pg is not None else "rect"
        spec.geoms, spec.rounding, known = _preset(prst, W, H)
        spec.data.append(("모양", prst))
        if not known:
            warnings.append(f"'{shape.name}': '{prst}' 모양은 사각형으로 그렸습니다")
    # 채움
    fill = None
    if sppr is not None and sppr.find(f"{A}noFill") is not None:
        fill = None
    elif sppr is not None and sppr.find(f"{A}solidFill") is not None:
        fill = _color(sppr.find(f"{A}solidFill"), theme)
    elif sppr is not None and sppr.find(f"{A}gradFill") is not None:
        gs = sppr.find(f"{A}gradFill/{A}gsLst/{A}gs")
        fill = _color(gs, theme) if gs is not None else None
    elif sppr is not None and (sppr.find(f"{A}blipFill") is not None or sppr.find(f"{A}pattFill") is not None):
        fill = "#FFFFFF"
    else:
        fill = _style_color(el, "fillRef", theme)
    is_textbox = el.find(f"{P}nvSpPr/{P}cNvSpPr") is not None and el.find(f"{P}nvSpPr/{P}cNvSpPr").get("txBox") == "1"
    color, width, dash, head, tail = _line_style(sppr, el, theme)
    spec.fill = fill or "none"
    has_ln = sppr is not None and sppr.find(f"{A}ln") is not None
    if color == "none" or (color is None and (is_textbox or not has_ln)):
        spec.line = "none"
    else:
        spec.line = color or "#000000"
    spec.line_pt = width or (0.75 if spec.line != "none" else None)
    spec.dash = dash
    if spec.fill == "none":
        for g in spec.geoms:
            g.fill = False
    if spec.line == "none":
        for g in spec.geoms:
            g.line = False
    text, size, bold, tcolor, align, valign = _text_props(shape, el, theme)
    spec.text, spec.font_pt, spec.bold = text, size or (18 if text else None), bold
    spec.text_color = tcolor or "#000000"
    spec.text_align, spec.valign = align, valign
    return spec


def _pin_on(spec: ShapeSpec, px: float, py: float) -> int:
    """페이지 좌표의 점을 도형의 연결점으로 만든다 (회전·뒤집기 고려). 연결점 번호를 돌려준다."""
    dx, dy = px - spec.x, py - spec.y
    c, s = math.cos(-spec.angle), math.sin(-spec.angle)
    lx, ly = dx * c - dy * s, dx * s + dy * c
    if spec.flipx:
        lx = -lx
    if spec.flipy:
        ly = -ly
    rx, ry = 0.5 + lx / spec.w, 0.5 + ly / spec.h
    for i, (ax, ay) in enumerate(spec.pins):
        if abs(ax - rx) < 1e-4 and abs(ay - ry) < 1e-4:
            return i
    spec.pins.append((rx, ry))
    return len(spec.pins) - 1


MAX_PAGES = 300      # 한 문서 페이지 상한


def convert(path: str, slides: list[int] | None = None) -> tuple[list[Page], dict]:
    prs = Presentation(path)
    sw, sh = prs.slide_width / EMU, prs.slide_height / EMU
    pages, warnings = [], []
    stats = {"shapes": 0, "connectors": 0, "glued": 0, "pictures": 0, "skipped": 0}
    want = set(slides) if slides is not None else None
    for idx, slide in enumerate(prs.slides, 1):
        if want is not None and idx not in want:
            continue
        if len(pages) >= MAX_PAGES:     # 출력 크기 예산 (회로도와 같은 페이지 상한)
            warnings.append(f"슬라이드가 많아 앞의 {MAX_PAGES}장만 옮겼습니다 (slides로 고르세요)")
            break
        theme = _theme(slide)
        title = ""
        try:
            if slide.shapes.title is not None and slide.shapes.title.text.strip():
                title = slide.shapes.title.text.strip().replace("\n", " ")[:40]
        except Exception:
            pass
        page = Page(f"{idx}. {title}" if title else f"슬라이드 {idx}", sw, sh)
        by_id: dict[int, ShapeSpec] = {}
        conns = []

        def walk(shapes, xf: _Xf):
            for shape in shapes:
                el = shape._element
                tag = el.tag.replace(P, "")
                if tag == "grpSp":
                    gx = _xfrm(el)
                    if gx is not None and int(gx.get("rot", 0)):
                        warnings.append(f"슬라이드 {idx} '{shape.name}': 회전된 그룹은 회전 없이 풀었습니다")
                    walk(shape.shapes, xf.child(el))
                    continue
                if tag == "cxnSp":
                    conns.append((shape, el, xf))
                    continue
                if tag == "graphicFrame":
                    kind = "표" if getattr(shape, "has_table", False) else "차트" if getattr(shape, "has_chart", False) else "개체(SmartArt 등)"
                    warnings.append(f"슬라이드 {idx} '{shape.name}': {kind}는 옮기지 않았습니다")
                    stats["skipped"] += 1
                    continue
                if tag not in ("sp", "pic"):
                    stats["skipped"] += 1
                    continue
                box = _box(el, xf)
                if box is None:  # 위치가 레이아웃에서 오는 자리 표시자
                    try:
                        box = (shape.left, shape.top, shape.width, shape.height, shape.rotation, False, False)
                        if None in box:
                            raise ValueError
                        l, t = xf.pt(box[0], box[1])
                        box = (l, t, box[2] * xf.sx, box[3] * xf.sy) + box[4:]
                    except Exception:
                        continue
                if tag == "sp" and getattr(shape, "is_placeholder", False) and not shape.text_frame.text.strip():
                    continue  # 빈 자리 표시자
                spec = _shape_spec(shape, el, box, theme, sh, warnings)
                if spec is None:
                    continue
                page.add(spec)
                by_id[shape.shape_id] = spec
                stats["pictures" if spec.image else "shapes"] += 1

        walk(slide.shapes, _Xf())
        for shape, el, xf in conns:
            box = _box(el, xf)
            if box is None:
                continue
            l, t, w, h, rot, fh, fv = box
            x0, y0, x1, y1 = l, t, l + w, t + h
            if fh:
                x0, x1 = x1, x0
            if fv:
                y0, y1 = y1, y0
            if rot:  # 회전된 연결선: 가운데 기준으로 양 끝을 돌린다
                cx, cy, a = (x0 + x1) / 2, (y0 + y1) / 2, math.radians(rot)
                def turn(x, y):
                    return (cx + (x - cx) * math.cos(a) - (y - cy) * math.sin(a),
                            cy + (x - cx) * math.sin(a) + (y - cy) * math.cos(a))
                (x0, y0), (x1, y1) = turn(x0, y0), turn(x1, y1)
            b = (x0 / EMU, sh - y0 / EMU)
            e = (x1 / EMU, sh - y1 / EMU)
            pg = el.find(f"{P}spPr/{A}prstGeom")
            prst = pg.get("prst") if pg is not None else "straightConnector1"
            straight = prst.startswith("straight") or prst == "line"
            if straight:
                route = [b, e]
            elif prst in ("bentConnector2", "curvedConnector2"):  # 한 번 꺾임
                route = [b, (b[0], e[1]), e] if round(rot) % 180 == 90 else [b, (e[0], b[1]), e]
            else:  # 꺾인선·곡선 → 직각 꺾은선. 꺾이는 위치는 adj1 (기본 50%)
                gd = el.find(f"{P}spPr/{A}prstGeom/{A}avLst/{A}gd")
                frac = 0.5
                if gd is not None and (gd.get("fmla") or "").startswith("val "):
                    frac = int(gd.get("fmla").split()[1]) / 100000
                vertical = round(rot) % 180 == 90  # 90° 돌린 꺾인선은 세로로 먼저 나간다
                if (fv if vertical else fh):
                    frac = 1 - frac
                if vertical:
                    my = b[1] + (e[1] - b[1]) * frac
                    route = [b, (b[0], my), (e[0], my), e]
                else:
                    mx = b[0] + (e[0] - b[0]) * frac
                    route = [b, (mx, b[1]), (mx, e[1]), e]
            color, width, dash, head, tail = _line_style(el.find(f"{P}spPr"), el, theme)
            c = ConnSpec(route=route, line=color if color not in (None, "none") else "#000000",
                         line_pt=width or 0.75, dash=dash, begin_arrow=head, end_arrow=tail, straight=straight,
                         data=[("PPTX 이름", shape.name)])
            nv = el.find(f"{P}nvCxnSpPr/{P}cNvCxnSpPr")
            for which, end_pt in (("stCxn", b), ("endCxn", e)):
                ref = nv.find(f"{A}{which}") if nv is not None else None
                target = by_id.get(int(ref.get("id"))) if ref is not None else None
                if target is not None:
                    pin = _pin_on(target, *end_pt)
                    if which == "stCxn":
                        c.src = (target, pin)
                    else:
                        c.dst = (target, pin)
                    stats["glued"] += 1
            page.connect(c)
            stats["connectors"] += 1
        pages.append(page)
    if not pages:
        raise ValueError("옮길 슬라이드가 없습니다 (슬라이드 번호를 확인하세요).")
    stats["warnings"] = warnings
    stats["pages"] = len(pages)
    stats["size"] = (sw, sh)
    return pages, stats

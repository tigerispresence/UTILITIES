"""vsdx 페이지를 PNG로 간이 렌더링 (Visio 없이 결과를 눈으로 확인하는 용도).

그리는 것: 도형 외곽선(MoveTo·LineTo·Rel*·CubBez·Arc·Ellipse 등), 채움·선 색, 그룹·회전·뒤집기,
마스터에서 물려받은 모양, 연결선과 화살표, 글자, 그림. 테마 색·그림자·글꼴 세부·곡선 일부(NURBS)는
근사하거나 생략한다 → Visio 화면과 똑같지는 않다.
"""

from __future__ import annotations

import io
import math
import os
import posixpath
import zipfile
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

V = "{http://schemas.microsoft.com/office/visio/2012/main}"
R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"

FONT_CANDIDATES = [
    "/System/Library/Fonts/AppleSDGothicNeo.ttc", "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    "C:/Windows/Fonts/malgun.ttf", "C:/Windows/Fonts/gulim.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
_font_path = next((p for p in FONT_CANDIDATES if os.path.exists(p)), None)
_fonts: dict[int, ImageFont.ImageFont] = {}


def _font(px: int):
    px = max(6, min(px, 200))
    if px not in _fonts:
        _fonts[px] = ImageFont.truetype(_font_path, px) if _font_path else ImageFont.load_default()
    return _fonts[px]


def _rels(z, part):
    folder, name = posixpath.split(part)
    p = posixpath.join(folder, "_rels", name + ".rels")
    if p not in z.namelist():
        return {}
    return {r.get("Id"): posixpath.normpath(posixpath.join(folder, r.get("Target")))
            for r in ET.fromstring(z.read(p)).findall(f"{PR}Relationship")}


def _cells(el):
    return {c.get("N"): c for c in el.findall(f"{V}Cell")} if el is not None else {}


def _num(c, default=0.0):
    try:
        return float(c.get("V")) if c is not None and c.get("V") not in (None, "") else default
    except ValueError:
        return default


def _color(c):
    v = (c.get("V") or "") if c is not None else ""
    if v.startswith("#") and len(v) == 7:
        return v
    return None


class _T:
    """2D 변환: 로컬 → 페이지."""

    def __init__(self, a=1.0, b=0.0, c=0.0, d=1.0, e=0.0, f=0.0):
        self.m = (a, b, c, d, e, f)

    def __call__(self, x, y):
        a, b, c, d, e, f = self.m
        return a * x + c * y + e, b * x + d * y + f

    def then(self, other: "_T") -> "_T":  # 먼저 self, 다음 other
        a1, b1, c1, d1, e1, f1 = self.m
        a2, b2, c2, d2, e2, f2 = other.m
        return _T(a2 * a1 + c2 * b1, b2 * a1 + d2 * b1, a2 * c1 + c2 * d1, b2 * c1 + d2 * d1,
                  a2 * e1 + c2 * f1 + e2, b2 * e1 + d2 * f1 + f2)


def _local_to_parent(cells, mcells):
    def g(n, d=0.0):
        return _num(cells.get(n) if n in cells else mcells.get(n), d)
    pinx, piny, w, h = g("PinX"), g("PinY"), g("Width"), g("Height")
    lx, ly = g("LocPinX", w / 2), g("LocPinY", h / 2)
    ang = g("Angle")
    fx, fy = g("FlipX") == 1, g("FlipY") == 1
    t = _T(e=-lx, f=-ly)
    if fx:
        t = t.then(_T(a=-1))
    if fy:
        t = t.then(_T(d=-1))
    ca, sa = math.cos(ang), math.sin(ang)
    return t.then(_T(ca, sa, -sa, ca, pinx, piny)), w, h


def _bez(p0, p1, p2, p3, n=12):
    out = []
    for i in range(1, n + 1):
        t = i / n
        mt = 1 - t
        out.append((mt ** 3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t ** 3 * p3[0],
                    mt ** 3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t ** 3 * p3[1]))
    return out


def _arc3(p0, pm, p1, n=12):
    """세 점을 지나는 원호 (근사)."""
    ax, ay = p0
    bx, by = pm
    cx, cy = p1
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [p1]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    a0, am, a1 = (math.atan2(p[1] - uy, p[0] - ux) for p in (p0, pm, p1))

    def norm(a):
        return a % (2 * math.pi)
    ccw = norm(am - a0) < norm(a1 - a0)
    sweep = norm(a1 - a0) if ccw else -norm(a0 - a1)
    return [(ux + r * math.cos(a0 + sweep * i / n), uy + r * math.sin(a0 + sweep * i / n)) for i in range(1, n + 1)]


def _paths(geo_sections, w, h, sx=1.0, sy=1.0):
    """Geometry 섹션들 → [(점 목록, 채움 여부, 선 여부)] (로컬 좌표)."""
    out = []
    for sec in geo_sections:
        sc = _cells(sec)
        if _num(sc.get("NoShow")) == 1:
            continue
        fill, line = _num(sc.get("NoFill")) != 1, _num(sc.get("NoLine")) != 1
        cur: list[tuple[float, float]] = []
        pos = (0.0, 0.0)
        for row in sec.findall(f"{V}Row"):
            if row.get("Del") == "1":
                continue
            t = row.get("T", "")
            c = _cells(row)

            def v(n, rel=None):
                val = _num(c.get(n))
                if rel == "x":
                    return val * w
                if rel == "y":
                    return val * h
                return val * (sx if n in ("X", "A", "C") else sy)
            rel = t.startswith("Rel")
            X = v("X", "x" if rel else None)
            Y = v("Y", "y" if rel else None)
            if t in ("MoveTo", "RelMoveTo"):
                if len(cur) > 1:
                    out.append((cur, fill, line))
                cur, pos = [(X, Y)], (X, Y)
            elif t in ("LineTo", "RelLineTo", "PolylineTo", "NURBSTo", "SplineKnot", "SplineStart"):
                cur.append((X, Y))
                pos = (X, Y)
            elif t in ("CubBezTo", "RelCubBezTo"):
                a = (v("A", "x" if rel else None), v("B", "y" if rel else None))
                b = (v("C", "x" if rel else None), v("D", "y" if rel else None))
                cur += _bez(pos, a, b, (X, Y))
                pos = (X, Y)
            elif t in ("RelQuadBezTo",):
                a = (v("A", "x"), v("B", "y"))
                cur += _bez(pos, (pos[0] + 2 / 3 * (a[0] - pos[0]), pos[1] + 2 / 3 * (a[1] - pos[1])),
                            (X + 2 / 3 * (a[0] - X), Y + 2 / 3 * (a[1] - Y)), (X, Y))
                pos = (X, Y)
            elif t == "ArcTo":
                bulge = v("A")
                mx, my = (pos[0] + X) / 2, (pos[1] + Y) / 2
                dx, dy = X - pos[0], Y - pos[1]
                ln = math.hypot(dx, dy) or 1
                pm = (mx - dy / ln * bulge, my + dx / ln * bulge)
                cur += _arc3(pos, pm, (X, Y)) if abs(bulge) > 1e-6 else [(X, Y)]
                pos = (X, Y)
            elif t in ("EllipticalArcTo", "RelEllipticalArcTo"):
                pm = (v("A", "x" if rel else None), v("B", "y" if rel else None))
                cur += _arc3(pos, pm, (X, Y))
                pos = (X, Y)
            elif t in ("Ellipse", "InfiniteLine"):
                if t == "Ellipse":
                    cx, cy = X, Y
                    rx = abs(v("A") - cx) or abs(v("C") - cx)
                    ry = abs(v("D") - cy) or abs(v("B") - cy)
                    pts = [(cx + rx * math.cos(2 * math.pi * i / 40), cy + ry * math.sin(2 * math.pi * i / 40)) for i in range(41)]
                    out.append((pts, fill, line))
        if len(cur) > 1:
            out.append((cur, fill, line))
    return out


class _Ctx:
    def __init__(self, z, masters, page_rels, scale, page_h, pad):
        self.z, self.masters, self.rels = z, masters, page_rels
        self.scale, self.page_h, self.pad = scale, page_h, pad

    def px(self, p):
        return (self.pad + p[0] * self.scale, self.pad + (self.page_h - p[1]) * self.scale)


def _draw_shape(el, parent: _T, ctx: _Ctx, draw, img, master_id=None):
    cells = _cells(el)
    mid = el.get("Master") or master_id
    mshape = None
    if mid in ctx.masters:
        mm = ctx.masters[mid]
        mshape = mm["byid"].get(el.get("MasterShape")) if el.get("MasterShape") else mm["top"]
    mcells = _cells(mshape)

    def cv(n, d=0.0):
        return _num(cells.get(n) if n in cells else mcells.get(n), d)
    one_d = ("BeginX" in cells or "BeginX" in mcells) and ("EndX" in cells or "EndX" in mcells)
    if one_d:
        bx, by, ex, ey = cv("BeginX"), cv("BeginY"), cv("EndX"), cv("EndY")
        t = _T(e=bx, f=by).then(parent)
        w, h = ex - bx, ey - by
    else:
        local, w, h = _local_to_parent(cells, mcells)
        t = local.then(parent)
    geos = el.findall(f"{V}Section[@N='Geometry']")
    sx = sy = 1.0
    if not geos and mshape is not None:
        geos = mshape.findall(f"{V}Section[@N='Geometry']")
        mw, mh = _num(mcells.get("Width"), w), _num(mcells.get("Height"), h)
        sx, sy = (w / mw if mw else 1), (h / mh if mh else 1)
    fill = _color(cells.get("FillForegnd")) or _color(mcells.get("FillForegnd"))
    if _num(cells.get("FillPattern"), 1) == 0:
        fill = None
    line = _color(cells.get("LineColor")) or _color(mcells.get("LineColor")) or "#000000"
    lw = max(1, int(cv("LineWeight", 0.01) * ctx.scale * 0.9))
    if _num(cells.get("LinePattern"), 1) == 0:
        line = None

    fd = el.find(f"{V}ForeignData")
    if fd is not None:
        rel = fd.find(f"{V}Rel")
        part = ctx.rels.get(rel.get(R_ID)) if rel is not None else None
        try:
            pic = Image.open(io.BytesIO(ctx.z.read(part))).convert("RGBA")
            corners = [ctx.px(t(x, y)) for x, y in ((0, 0), (w, 0), (w, h), (0, h))]
            xs, ys = [p[0] for p in corners], [p[1] for p in corners]
            box = (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))
            if box[2] > box[0] and box[3] > box[1]:
                pic = pic.resize((box[2] - box[0], box[3] - box[1]))
                img.paste(pic, box[:2], pic)
        except Exception:
            pass

    if one_d and not geos:
        segs = [([(0, 0), (w, h)], False, True)]
    else:
        segs = _paths(geos, w, h, sx, sy)
    for pts, f, l in segs:
        pp = [ctx.px(t(*p)) for p in pts]
        if f and fill and len(pp) > 2:
            draw.polygon(pp, fill=fill)
        if l and line:
            draw.line(pp, fill=line, width=lw, joint="curve")
    if one_d and line:
        for which, cell_n in (("end", "EndArrow"), ("begin", "BeginArrow")):
            if cv(cell_n) > 0 and segs and len(segs[-1][0]) > 1:
                pts = segs[-1][0] if which == "end" else segs[0][0][::-1]
                a, b = ctx.px(t(*pts[-2])), ctx.px(t(*pts[-1]))
                ang = math.atan2(b[1] - a[1], b[0] - a[0])
                s = 0.09 * ctx.scale
                draw.polygon([b, (b[0] - s * math.cos(ang - 0.4), b[1] - s * math.sin(ang - 0.4)),
                              (b[0] - s * math.cos(ang + 0.4), b[1] - s * math.sin(ang + 0.4))], fill=line)

    text_el = el.find(f"{V}Text")
    if text_el is None and mshape is not None:
        text_el = mshape.find(f"{V}Text")
    text = "".join(text_el.itertext()).strip() if text_el is not None else ""
    if text:
        chars = el.find(f"{V}Section[@N='Character']")
        size = 8 / 72
        color = "#000000"
        if chars is not None and chars.find(f"{V}Row") is not None:
            rc = _cells(chars.find(f"{V}Row"))
            size = _num(rc.get("Size"), size)
            color = _color(rc.get("Color")) or color
        if one_d:
            pts = segs[0][0] if segs else [(0, 0), (w, h)]
            mid_pt = pts[len(pts) // 2]
            anchor = ctx.px(t(*mid_pt))
        elif "TxtPinX" in cells or "TxtPinY" in cells:
            anchor = ctx.px(t(cv("TxtPinX", w / 2), cv("TxtPinY", h / 2)))
        else:
            anchor = ctx.px(t(w / 2, h / 2))
        para = el.find(f"{V}Section[@N='Paragraph']")
        align = 1
        if para is not None and para.find(f"{V}Row") is not None:
            align = int(_num(_cells(para.find(f"{V}Row")).get("HorzAlign"), 1))
        font = _font(int(size * ctx.scale * 1.0))
        bbox = draw.multiline_textbbox((0, 0), text, font=font, align="center")
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        if align == 0 and not one_d:
            left = ctx.px(t(0.03, h / 2))[0]
            x0 = left
        elif align == 2 and not one_d:
            x0 = ctx.px(t(w - 0.03, h / 2))[0] - tw
        else:
            x0 = anchor[0] - tw / 2
        draw.multiline_text((x0, anchor[1] - th / 2 - bbox[1]), text, fill=color, font=font,
                            align={0: "left", 2: "right"}.get(align, "center"))

    subs = el.find(f"{V}Shapes")
    if subs is not None:
        for child in subs.findall(f"{V}Shape"):
            _draw_shape(child, t, ctx, draw, img, mid)


def render(path: str, page_index: int = 1, max_px: int = 1600) -> tuple[Image.Image, str]:
    """페이지를 그려 (PIL 이미지, 페이지 이름)을 돌려준다."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        doc_rels = _rels(z, "visio/document.xml")
        pages_part = next((p for p in doc_rels.values() if p.endswith("pages.xml")), "visio/pages/pages.xml")
        masters_part = next((p for p in doc_rels.values() if p.endswith("masters.xml")), "visio/masters/masters.xml")
        masters = {}
        if masters_part in names:
            mrels = _rels(z, masters_part)
            for m in ET.fromstring(z.read(masters_part)).findall(f"{V}Master"):
                rel = m.find(f"{V}Rel")
                part = mrels.get(rel.get(R_ID)) if rel is not None else None
                if part in names:
                    root = ET.fromstring(z.read(part))
                    masters[m.get("ID")] = {"top": root.find(f"{V}Shapes/{V}Shape"),
                                            "byid": {s.get("ID"): s for s in root.iter(f"{V}Shape")}}
        prels = _rels(z, pages_part)
        pages = ET.fromstring(z.read(pages_part)).findall(f"{V}Page")
        if not 1 <= page_index <= len(pages):
            raise ValueError(f"페이지 번호는 1~{len(pages)} 입니다.")
        pel = pages[page_index - 1]
        ps = _cells(pel.find(f"{V}PageSheet"))
        pw, ph = _num(ps.get("PageWidth"), 8.5), _num(ps.get("PageHeight"), 11)
        part = prels[pel.find(f"{V}Rel").get(R_ID)]
        root = ET.fromstring(z.read(part))
        scale = min(max_px / pw, max_px / ph) * 2  # 2배로 그린 뒤 줄여서 부드럽게
        pad = 10
        img = Image.new("RGBA", (int(pw * scale + 2 * pad), int(ph * scale + 2 * pad)), "white")
        draw = ImageDraw.Draw(img)
        ctx = _Ctx(z, masters, _rels(z, part), scale, ph, pad)
        shapes = root.find(f"{V}Shapes")
        for el in shapes.findall(f"{V}Shape") if shapes is not None else []:
            _draw_shape(el, _T(), ctx, draw, img)
        img = img.convert("RGB").resize((img.width // 2, img.height // 2), Image.LANCZOS)
        return img, pel.get("Name") or pel.get("NameU") or f"Page-{page_index}"

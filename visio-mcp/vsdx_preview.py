"""vsdx 페이지를 PNG로 간이 렌더링 (Visio 없이 결과를 눈으로 확인하는 용도).

visio-viewer(브라우저 뷰어)와 같은 규칙으로 그린다:
- 마스터 상속(셀·Geometry 행 단위 병합, 마스터 크기와 다르면 비율 맞춤)과 스타일시트(LineStyle·FillStyle·TextStyle)
- 도형 외곽선: MoveTo·LineTo·Rel*·ArcTo(양수 = 반시계)·EllipticalArcTo·Ellipse·베지어·PolylineTo·NURBSTo(꺾은선 근사)
- 채움·선 색과 투명도, 점선, 화살표, 그룹·회전·뒤집기, 연결선(1-D), 배경 페이지, 그림
- 글자: 글자 상자(TxtPin·TxtWidth·TxtAngle), 줄바꿈, 가로·세로 정렬, 굵게
테마 효과·그라데이션·그림자·한 도형 안의 여러 글자 서식은 생략하거나 근사한다 → Visio 화면과 똑같지는 않다.
"""

from __future__ import annotations

import io
import math
import os
import posixpath
import re
import zipfile
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

V = "{http://schemas.microsoft.com/office/visio/2012/main}"
R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"

SS = 3  # 3배로 그린 뒤 줄여서 테두리를 부드럽게
PAD_IN = 0.15

FONT_CANDIDATES = [
    "/System/Library/Fonts/AppleSDGothicNeo.ttc", "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    "C:/Windows/Fonts/malgun.ttf", "C:/Windows/Fonts/gulim.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
_windir = os.environ.get("WINDIR")
if _windir:  # Windows가 C: 이외 드라이브에 깔린 경우
    FONT_CANDIDATES[2:2] = [os.path.join(_windir, "Fonts", "malgun.ttf"), os.path.join(_windir, "Fonts", "gulim.ttc")]
_font_path = next((p for p in FONT_CANDIDATES if os.path.exists(p)), None)
_fonts: dict[int, ImageFont.ImageFont] = {}

PALETTE = ["#000000", "#ffffff", "#ff0000", "#00ff00", "#0000ff", "#ffff00", "#ff00ff", "#00ffff",
           "#800000", "#008000", "#000080", "#808000", "#800080", "#008080", "#c0c0c0", "#e6e6e6",
           "#cdcdcd", "#b3b3b3", "#9a9a9a", "#808080", "#666666", "#4d4d4d", "#333333", "#1a1a1a"]


def _font(px: int):
    px = max(4, min(int(px), 600))
    if px not in _fonts:
        try:
            _fonts[px] = ImageFont.truetype(_font_path, px) if _font_path else ImageFont.load_default(px)
        except (OSError, TypeError):
            _fonts[px] = ImageFont.load_default()
    return _fonts[px]


def _num(v, default=0.0):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def _color(v):
    if not v:
        return None
    v = v.strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", v):
        return v
    if v.isdigit() and int(v) < len(PALETTE):
        return PALETTE[int(v)]
    return None  # 테마 색(Themed) 등 → 기본값


def _rgba(hex_color, alpha=1.0):
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), max(0, min(255, round(alpha * 255))))


def _rels(z, part):
    folder, name = posixpath.split(part)
    p = posixpath.join(folder, "_rels", name + ".rels")
    if p not in z.namelist():
        return {}
    out = {}
    for r in ET.fromstring(z.read(p)).findall(f"{PR}Relationship"):
        if r.get("TargetMode") == "External":
            continue
        t = r.get("Target", "")
        out[r.get("Id")] = t.lstrip("/") if t.startswith("/") else posixpath.normpath(posixpath.join(folder, t))
    return out


# ---------------------------------------------------------------- 도형 모델

class _Node:
    __slots__ = ("el", "id", "name", "master", "ms", "styles", "cells", "sects", "text", "kids")

    def __init__(self, el):
        self.el = el
        self.id = el.get("ID")
        self.name = el.get("NameU") or el.get("Name") or ""
        self.master, self.ms = el.get("Master"), el.get("MasterShape")
        self.styles = {"L": el.get("LineStyle"), "F": el.get("FillStyle"), "T": el.get("TextStyle")}
        self.cells = {c.get("N"): c.get("V") for c in el.findall(f"{V}Cell")}
        self.sects: dict[str, dict[str, dict]] = {}
        for s in el.findall(f"{V}Section"):
            sec = {"cells": {c.get("N"): c.get("V") for c in s.findall(f"{V}Cell")}, "rows": {}, "del": s.get("Del") == "1"}
            for i, r in enumerate(s.findall(f"{V}Row")):
                rc = {}
                for c in r.findall(f"{V}Cell"):
                    rc[c.get("N")] = c.get("V")
                    if c.get("F"):
                        rc[c.get("N") + "$F"] = c.get("F")
                key = r.get("N") or r.get("IX") or str(i)
                sec["rows"][key] = {"T": r.get("T"), "cells": rc, "del": r.get("Del") == "1"}
            self.sects.setdefault(s.get("N"), {})[s.get("IX") or "0"] = sec
        t = el.find(f"{V}Text")
        self.text = "".join(t.itertext()).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") if t is not None else None
        subs = el.find(f"{V}Shapes")
        self.kids = subs.findall(f"{V}Shape") if subs is not None else []


class _Doc:
    def __init__(self, z):
        self.z = z
        self.nodes: dict[int, _Node] = {}
        self.masters: dict[str, dict] = {}
        self.styles: dict[str, _Node] = {}

    def node(self, el) -> _Node:
        n = self.nodes.get(id(el))
        if n is None:
            n = self.nodes[id(el)] = _Node(el)
        return n

    def master_of(self, n: _Node, mctx):
        mid = n.master or mctx
        m = self.masters.get(mid) if mid else None
        if not m:
            return None
        if n.ms:
            e = m["byid"].get(n.ms)
            return self.node(e) if e is not None else None
        return self.node(m["top"]) if n.master and m["top"] is not None else None

    def style_value(self, sid, kind, get):
        seen = set()
        while sid is not None and sid not in seen:
            seen.add(sid)
            s = self.styles.get(sid)
            if s is None:
                return None
            v = get(s)
            if v not in (None, ""):
                return v
            sid = s.styles[kind]
        return None


def _cell(doc, chain, name, kind=None):
    for x in chain:
        v = x.cells.get(name)
        if v not in (None, ""):
            return v
    if kind:
        for x in chain:
            if x.styles[kind] is not None:
                return doc.style_value(x.styles[kind], kind, lambda s: s.cells.get(name))
    return None


def _row0(doc, chain, sect, name, kind=None):
    def get(x):
        sec = x.sects.get(sect, {}).get("0")
        row = sec["rows"].get("0") if sec else None
        return row["cells"].get(name) if row else None
    for x in chain:
        v = get(x)
        if v not in (None, ""):
            return v
    if kind:
        for x in chain:
            if x.styles[kind] is not None:
                return doc.style_value(x.styles[kind], kind, get)
    return None


def _geoms(chain):
    """Geometry 섹션을 마스터 → 인스턴스 순서로 행·셀 단위로 덮어쓴다."""
    out: dict[str, dict] = {}
    for x in reversed(chain):
        for ix, s in x.sects.get("Geometry", {}).items():
            if s["del"]:
                out.pop(ix, None)
                continue
            o = out.setdefault(ix, {"cells": {}, "rows": {}})
            o["cells"].update({k: v for k, v in s["cells"].items() if v is not None})
            for rk, r in s["rows"].items():
                if r["del"]:
                    o["rows"].pop(rk, None)
                    continue
                p = o["rows"].get(rk, {"T": None, "cells": {}})
                o["rows"][rk] = {"T": r["T"] or p["T"],
                                 "cells": {**p["cells"], **{k: v for k, v in r["cells"].items() if v is not None}}}
    return [out[k] for k in sorted(out, key=lambda k: _num(k))]


# ---------------------------------------------------------------- 도형 외곽선

def _thru(p0, p1, p2):
    """p0에서 p1을 지나 p2까지 가는 원호의 점들 (p0 제외, p2 포함)."""
    (x0, y0), (x1, y1), (x2, y2) = p0, p1, p2
    d = 2 * (x0 * (y1 - y2) + x1 * (y2 - y0) + x2 * (y0 - y1))
    if abs(d) < 1e-12:
        return [p2]
    s0, s1, s2 = x0 * x0 + y0 * y0, x1 * x1 + y1 * y1, x2 * x2 + y2 * y2
    ux = (s0 * (y1 - y2) + s1 * (y2 - y0) + s2 * (y0 - y1)) / d
    uy = (s0 * (x2 - x1) + s1 * (x0 - x2) + s2 * (x1 - x0)) / d
    r = math.hypot(x0 - ux, y0 - uy)
    a0 = math.atan2(y0 - uy, x0 - ux)
    tau = 2 * math.pi
    e = (math.atan2(y2 - uy, x2 - ux) - a0) % tau
    if (math.atan2(y1 - uy, x1 - ux) - a0) % tau > e:
        e -= tau
    n = max(6, math.ceil(abs(e) / 0.12))
    return [(ux + r * math.cos(a0 + e * i / n), uy + r * math.sin(a0 + e * i / n)) for i in range(1, n)] + [p2]


def _bez(p0, p1, p2, p3, n=16):
    out = []
    for i in range(1, n + 1):
        t = i / n
        mt = 1 - t
        out.append((mt ** 3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t ** 3 * p3[0],
                    mt ** 3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t ** 3 * p3[1]))
    return out


def _path(g, w, h, sx, sy):
    """Geometry 섹션 하나 → ([(점들, 닫힘)], 열린 경로 있음)."""
    subs: list[list] = []
    cur: list[tuple[float, float]] = []

    def move(p):
        nonlocal cur
        if len(cur) > 1:
            subs.append(cur)
        cur = [p]

    def line(p):
        if not cur:
            cur.append((0.0, 0.0))
        cur.append(p)

    for _, r in sorted(g["rows"].items(), key=lambda kv: _num(kv[0])):
        c, t = r["cells"], r["T"] or ""
        x, y = _num(c.get("X")), _num(c.get("Y"))
        a, b, cc, dd = _num(c.get("A")), _num(c.get("B")), _num(c.get("C")), _num(c.get("D"), 1.0)
        pos = cur[-1] if cur else (0.0, 0.0)
        if t == "MoveTo":
            move((x * sx, y * sy))
        elif t == "RelMoveTo":
            move((x * w, y * h))
        elif t in ("LineTo", "SplineStart", "SplineKnot", "InfiniteLine"):
            line((x * sx, y * sy))
        elif t == "RelLineTo":
            line((x * w, y * h))
        elif t == "ArcTo":  # A = 활 높이, 양수면 반시계 방향 (Visio 규칙)
            end = (x * sx, y * sy)
            dx, dy = end[0] - pos[0], end[1] - pos[1]
            ch = math.hypot(dx, dy)
            bow = a * math.sqrt(abs(sx * sy))
            if abs(bow) < 1e-9 or ch < 1e-9:
                line(end)
            else:
                mid = ((pos[0] + end[0]) / 2 + bow * dy / ch, (pos[1] + end[1]) / 2 - bow * dx / ch)
                for p in _thru(pos, mid, end):
                    line(p)
        elif t in ("EllipticalArcTo", "RelEllipticalArcTo"):
            kx, ky = (w, h) if t.startswith("Rel") else (sx, sy)
            end, ctl = (x * kx, y * ky), (a * kx, b * ky)
            ratio = (dd * (kx / ky if ky else 1)) or 1.0
            cs, sn = math.cos(cc), math.sin(cc)

            def to(p):
                return ((p[0] * cs + p[1] * sn) / ratio, -p[0] * sn + p[1] * cs)

            def back(p):
                return (p[0] * ratio * cs - p[1] * sn, p[0] * ratio * sn + p[1] * cs)
            for p in _thru(to(pos), to(ctl), to(end)):
                line(back(p))
        elif t in ("CubBezTo", "RelCubBezTo"):
            kx, ky = (w, h) if t.startswith("Rel") else (sx, sy)
            for p in _bez(pos, (a * kx, b * ky), (cc * kx, dd * ky), (x * kx, y * ky)):
                line(p)
        elif t in ("QuadBezTo", "RelQuadBezTo"):
            kx, ky = (w, h) if t.startswith("Rel") else (sx, sy)
            q, end = (a * kx, b * ky), (x * kx, y * ky)
            for p in _bez(pos, (pos[0] + 2 / 3 * (q[0] - pos[0]), pos[1] + 2 / 3 * (q[1] - pos[1])),
                          (end[0] + 2 / 3 * (q[0] - end[0]), end[1] + 2 / 3 * (q[1] - end[1])), end):
                line(p)
        elif t == "Ellipse":  # 중심 (X,Y), 장축 위 점 (A,B), 단축 위 점 (C,D)
            ox, oy = x * sx, y * sy
            ux, uy, vx, vy = a * sx - ox, b * sy - oy, cc * sx - ox, dd * sy - oy
            move((ox + ux, oy + uy))
            for i in range(1, 65):
                th = i / 64 * 2 * math.pi
                line((ox + ux * math.cos(th) + vx * math.sin(th), oy + uy * math.cos(th) + vy * math.sin(th)))
        elif t in ("PolylineTo", "NURBSTo"):
            f = [float(v) for v in re.findall(r"-?\d*\.?\d+(?:[eE]-?\d+)?", c.get("A$F") or c.get("E$F") or "")]
            if t == "PolylineTo" and len(f) >= 2:
                rx, ry = f[0] == 0, f[1] == 0
                for i in range(2, len(f) - 1, 2):
                    line((f[i] * (w if rx else sx), f[i + 1] * (h if ry else sy)))
            elif t == "NURBSTo" and len(f) >= 4:
                rx, ry = f[2] == 0, f[3] == 0
                for i in range(4, len(f) - 3, 4):
                    line((f[i] * (w if rx else sx), f[i + 1] * (h if ry else sy)))
            line((x * sx, y * sy))
    if len(cur) > 1:
        subs.append(cur)
    out, is_open = [], False
    for s in subs:
        closed = abs(s[0][0] - s[-1][0]) < 1e-4 and abs(s[0][1] - s[-1][1]) < 1e-4
        is_open |= not closed
        out.append((s, closed))
    return out, is_open


# ---------------------------------------------------------------- 그리기

def _mul(m1, m2):
    """m1 다음 m2 (둘 다 (a,b,c,d,e,f))."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (a2 * a1 + c2 * b1, b2 * a1 + d2 * b1, a2 * c1 + c2 * d1, b2 * c1 + d2 * d1,
            a2 * e1 + c2 * f1 + e2, b2 * e1 + d2 * f1 + f2)


def _app(m, p):
    a, b, c, d, e, f = m
    return (a * p[0] + c * p[1] + e, b * p[0] + d * p[1] + f)


def _xform(px, py, ang, fx, fy, lx, ly):
    """로컬 → 부모: LocPin 기준 뒤집기·회전 후 Pin 위치로."""
    m = (1, 0, 0, 1, -lx, -ly)
    if fx or fy:
        m = _mul(m, (-1 if fx else 1, 0, 0, -1 if fy else 1, 0, 0))
    ca, sa = math.cos(ang), math.sin(ang)
    return _mul(m, (ca, sa, -sa, ca, px, py))


def _dashes(pts, on, off):
    """꺾은선을 점선 조각들로."""
    out, cur, left, drawing = [], [pts[0]], on, True
    for p0, p1 in zip(pts, pts[1:]):
        seg = math.dist(p0, p1)
        pos = 0.0
        while seg - pos > left:
            pos += left
            q = (p0[0] + (p1[0] - p0[0]) * pos / seg, p0[1] + (p1[1] - p0[1]) * pos / seg)
            if drawing:
                cur.append(q)
                out.append(cur)
            else:
                cur = [q]
            drawing = not drawing
            left = on if drawing else off
        left -= seg - pos
        if drawing:
            cur.append(p1)
        else:
            cur = [p1]
    if drawing and len(cur) > 1:
        out.append(cur)
    return out


def _wrap(text, font, max_px):
    lines = []
    for para in re.split(r"\n|\u2028|\u2029", text):
        if max_px < font.size * 2:
            lines.append(para)
            continue
        line = ""
        for w in re.split(r"(\s+)", para):
            trial = line + w
            if line and font.getlength(trial.rstrip()) > max_px:
                lines.append(line.rstrip())
                line = w.lstrip()
            else:
                line = trial
        lines.append(line.rstrip())
    return lines


class _Ctx:
    def __init__(self, doc, page_rels, scale, page_h, pad):
        self.doc, self.rels = doc, page_rels
        self.scale, self.page_h, self.pad = scale, page_h, pad

    def px(self, p):
        return (self.pad + p[0] * self.scale, self.pad + (self.page_h - p[1]) * self.scale)


def _draw_shape(el, parent, ctx: _Ctx, img, draw, mctx=None):
    doc = ctx.doc
    n = doc.node(el)
    m = doc.master_of(n, mctx)
    chain = [n, m] if m is not None else [n]
    mid = n.master or mctx

    def num(name, default=0.0, kind=None):
        return _num(_cell(doc, chain, name, kind), default)

    w, h = num("Width"), num("Height")
    mw = _num(m.cells.get("Width"), w) if m is not None else w
    mh = _num(m.cells.get("Height"), h) if m is not None else h
    scaled = m is not None and "Geometry" not in n.sects
    sx = w / mw if scaled and mw else 1.0
    sy = h / mh if scaled and mh else 1.0

    def dim(name, default, s):  # 마스터에서 물려받은 길이는 크기 비율만큼 늘인다
        v = n.cells.get(name)
        if v not in (None, ""):
            return _num(v, default)
        mv = m.cells.get(name) if m is not None else None
        return _num(mv, default) * s if mv not in (None, "") else default

    local = _xform(num("PinX"), num("PinY"), num("Angle"), _cell(doc, chain, "FlipX") == "1",
                   _cell(doc, chain, "FlipY") == "1", dim("LocPinX", w / 2, sx), dim("LocPinY", h / 2, sy))
    t = _mul(local, parent)
    s = ctx.scale

    lp = num("LinePattern", 1, "L")
    lc = _color(_cell(doc, chain, "LineColor", "L")) or "#000000"
    lw = max(1.0, num("LineWeight", 0.01, "L") * s)
    fp = num("FillPattern", 1, "F")
    fc = _color(_cell(doc, chain, "FillForegnd", "F")) or "#ffffff"
    fa = 1 - num("FillForegndTrans", 0, "F")

    fd = el.find(f"{V}ForeignData")
    if fd is not None:  # 그림
        rel = fd.find(f"{V}Rel")
        part = ctx.rels.get(rel.get(R_ID)) if rel is not None else None
        try:
            pic = Image.open(io.BytesIO(doc.z.read(part))).convert("RGBA")
            corners = [ctx.px(_app(t, p)) for p in ((0, 0), (w, 0), (w, h), (0, h))]
            xs, ys = [p[0] for p in corners], [p[1] for p in corners]
            box = (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))
            if box[2] > box[0] and box[3] > box[1]:
                pic = pic.resize((box[2] - box[0], box[3] - box[1]))
                img.alpha_composite(pic, box[:2])
        except Exception:
            pass

    line_pts = None  # 연결선 글자 위치용 (첫 경로, 로컬 좌표)
    for g in _geoms(chain):
        if g["cells"].get("NoShow") == "1":
            continue
        subs, is_open = _path(g, w, h, sx, sy)
        if not subs:
            continue
        if line_pts is None:
            line_pts = [p for pts, _ in subs for p in pts]
        no_fill = g["cells"].get("NoFill") == "1" or is_open or fp == 0
        no_line = g["cells"].get("NoLine") == "1" or lp == 0
        pix = [[ctx.px(_app(t, p)) for p in pts] for pts, _ in subs]
        if not no_fill:
            for pp in pix:
                if len(pp) > 2:
                    draw.polygon(pp, fill=_rgba(fc, fa))
        if no_line:
            continue
        for pp in pix:
            parts = _dashes(pp, lw * (1 if lp == 3 else 5), lw * (2 if lp == 3 else 3)) if lp > 1 else [pp]
            for q in parts:
                draw.line(q, fill=lc, width=max(1, round(lw)), joint="curve")
        for key, a, b in (("EndArrow", pix[-1][-2] if len(pix[-1]) > 1 else None, pix[-1][-1]),
                          ("BeginArrow", pix[0][1] if len(pix[0]) > 1 else None, pix[0][0])):
            if a is None or not num(key, 0, "L"):
                continue
            size = (0.06 + 0.025 * num(key + "Size", 2, "L")) * s
            dx, dy = b[0] - a[0], b[1] - a[1]
            ln = math.hypot(dx, dy) or 1
            ux, uy = dx / ln, dy / ln
            bx, by, hw = b[0] - ux * size, b[1] - uy * size, size * 0.4
            draw.polygon([b, (bx - uy * hw, by + ux * hw), (bx + uy * hw, by - ux * hw)], fill=lc)

    kids = n.kids or (m.kids if m is not None else [])
    for child in kids:
        _draw_shape(child, t, ctx, img, draw, mid)

    text = n.text if n.text is not None else (m.text if m is not None else None)
    if text and text.strip():
        tw, th = dim("TxtWidth", w, sx), dim("TxtHeight", h, sy)
        tpx, tpy = dim("TxtPinX", w / 2, sx), dim("TxtPinY", h / 2, sy)
        tlx, tly = dim("TxtLocPinX", tw / 2, sx), dim("TxtLocPinY", th / 2, sy)
        one_d = _cell(doc, chain, "BeginX") is not None
        if one_d and "TxtPinX" not in n.cells and line_pts and len(line_pts) > 1:
            # 글자 위치가 저장되지 않은 연결선: Visio 기본처럼 선 길이의 가운데에 똑바로 놓는다
            segs = list(zip(line_pts, line_pts[1:]))
            half, run = sum(math.dist(a, b) for a, b in segs) / 2, 0.0
            mx, my = line_pts[0]
            for a, b in segs:
                d = math.dist(a, b)
                if d and run + d >= half:
                    k = (half - run) / d
                    mx, my = a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k
                    break
                run += d
            cxp, cyp = _app(t, (mx, my))
            frame = (1, 0, 0, 1, cxp - tw / 2, cyp - th / 2)
        else:
            frame = _mul(_xform(tpx, tpy, num("TxtAngle"), False, False, tlx, tly), t)
        size = max(_num(_row0(doc, chain, "Character", "Size", "T"), 0.1667), 0.01)
        color = _color(_row0(doc, chain, "Character", "Color", "T")) or "#000000"
        bold = int(_num(_row0(doc, chain, "Character", "Style", "T"))) & 1
        ha = int(_num(_row0(doc, chain, "Paragraph", "HorzAlign", "T"), 1))
        va = int(num("VerticalAlign", 1, "T"))
        lm, rm, tm, bm = (num(k, 0.0556, "T") for k in ("LeftMargin", "RightMargin", "TopMargin", "BottomMargin"))
        font = _font(size * s)
        lines = _wrap(text, font, (tw - lm - rm) * s)
        lh = size * 1.2 * s
        tot = lh * len(lines)
        bw, bh = max(1, math.ceil(tw * s)), max(1, math.ceil(th * s))
        widest = max((font.getlength(x) for x in lines), default=0)
        # 글자가 상자보다 크면 상자를 넓혀 잘리지 않게 한다 (Visio도 넘치게 그린다)
        cw = bw + 2 * max(0, math.ceil(widest + (lm + rm) * s - bw)) + 4
        chh = bh + 2 * max(0, math.ceil(tot + (tm + bm) * s - bh)) + 4
        patch = Image.new("RGBA", (cw, chh), (0, 0, 0, 0))
        pd = ImageDraw.Draw(patch)
        ox, oy = (cw - bw) / 2, (chh - bh) / 2
        bk = _cell(doc, chain, "TextBkgnd", "T")
        bkc = _color(bk) if bk not in (None, "", "0") else None
        if bkc:  # 글자 바탕색 (연결선 이름이 선에 묻히지 않게)
            pd.rectangle([ox, oy, ox + bw - 1, oy + bh - 1],
                         fill=_rgba(bkc, 1 - _num(_cell(doc, chain, "TextBkgndTrans", "T"), 0)))
        y0 = oy + (tm * s if va == 0 else bh - bm * s - tot if va == 2 else (bh - tot) / 2)
        for i, line in enumerate(lines):
            lwid = font.getlength(line)
            x = ox + (lm * s if ha == 0 else bw - rm * s - lwid if ha == 2 else (bw - lwid) / 2)
            yy = y0 + lh * i + lh / 2
            try:
                pd.text((x, yy), line, font=font, fill=color, anchor="lm",
                        stroke_width=max(1, round(size * s * 0.025)) if bold else 0, stroke_fill=color if bold else None)
            except ValueError:  # FreeType 없는 Pillow의 비트맵 글꼴은 anchor를 지원하지 않는다
                pd.text((x, yy - lh / 2), line, font=font, fill=color)
        cx, cy = ctx.px(_app(frame, (tw / 2, th / 2)))
        ax, ay = _app(frame, (1, 0)), _app(frame, (0, 0))
        ang = math.degrees(math.atan2(ax[1] - ay[1], ax[0] - ay[0]))
        if abs(ang) > 0.5:
            patch = patch.rotate(ang, resample=Image.BICUBIC, expand=True)
        img.alpha_composite(patch, (round(cx - patch.width / 2), round(cy - patch.height / 2)))


def render(path: str, page_index: int = 1, max_px: int = 1600) -> tuple[Image.Image, str]:
    """페이지를 그려 (PIL 이미지, 페이지 이름)을 돌려준다. page_index는 1부터 (배경 페이지 포함 순서)."""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        doc = _Doc(z)
        doc_rels = _rels(z, "visio/document.xml")
        pages_part = next((p for p in doc_rels.values() if p.endswith("pages.xml")), "visio/pages/pages.xml")
        masters_part = next((p for p in doc_rels.values() if p.endswith("masters.xml")), "visio/masters/masters.xml")
        if pages_part not in names:
            raise ValueError("Visio 페이지를 찾지 못했습니다.")
        if masters_part in names:
            mrels = _rels(z, masters_part)
            for mel in ET.fromstring(z.read(masters_part)).findall(f"{V}Master"):
                rel = mel.find(f"{V}Rel")
                part = mrels.get(rel.get(R_ID)) if rel is not None else None
                if part in names:
                    root = ET.fromstring(z.read(part))
                    doc.masters[mel.get("ID")] = {"top": root.find(f"{V}Shapes/{V}Shape"),
                                                  "byid": {sh.get("ID"): sh for sh in root.iter(f"{V}Shape")}}
        if "visio/document.xml" in names:
            for st in ET.fromstring(z.read("visio/document.xml")).iter(f"{V}StyleSheet"):
                doc.styles[st.get("ID")] = doc.node(st)

        prels = _rels(z, pages_part)
        pages = ET.fromstring(z.read(pages_part)).findall(f"{V}Page")
        if not 1 <= page_index <= len(pages):
            raise ValueError(f"페이지 번호는 1~{len(pages)} 입니다.")
        pel = pages[page_index - 1]
        ps = {c.get("N"): c.get("V") for c in pel.findall(f"{V}PageSheet/{V}Cell")}
        pw, ph = _num(ps.get("PageWidth"), 8.5), _num(ps.get("PageHeight"), 11)

        # 배경 페이지(BackPage)는 뒤에서부터 먼저 그린다
        by_id = {p.get("ID"): p for p in pages}
        stack, seen, cur = [pel], set(), pel
        while cur.get("BackPage") in by_id and cur.get("BackPage") not in seen:
            seen.add(cur.get("BackPage"))
            cur = by_id[cur.get("BackPage")]
            stack.insert(0, cur)

        scale = min(max_px / (pw + 2 * PAD_IN), max_px / (ph + 2 * PAD_IN)) * SS
        pad = PAD_IN * scale
        img = Image.new("RGBA", (max(1, round((pw + 2 * PAD_IN) * scale)), max(1, round((ph + 2 * PAD_IN) * scale))), "white")
        draw = ImageDraw.Draw(img, "RGBA")
        for p in stack:
            rel = p.find(f"{V}Rel")
            part = prels.get(rel.get(R_ID)) if rel is not None else None
            if part not in names:
                continue
            ctx = _Ctx(doc, _rels(z, part), scale, ph, pad)
            shapes = ET.fromstring(z.read(part)).find(f"{V}Shapes")
            for el in shapes.findall(f"{V}Shape") if shapes is not None else []:
                _draw_shape(el, (1, 0, 0, 1, 0, 0), ctx, img, draw)
        img = img.convert("RGB").resize((max(1, img.width // SS), max(1, img.height // SS)), Image.LANCZOS)
        return img, pel.get("Name") or pel.get("NameU") or f"Page-{page_index}"

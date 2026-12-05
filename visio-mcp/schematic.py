"""논리 회로 넷리스트(구조적 Verilog 또는 JSON) → Visio 페이지.

- 게이트 기호: AND·OR·NAND·NOR·XOR·XNOR·NOT·BUF, D 플립플롭(스캔 플롭 SI/SE, 리셋·셋 포함), 래치, 2:1 MUX,
  그 밖의 셀은 핀 이름이 붙은 상자.
- 배치: 신호 흐름 깊이(입력에서 몇 단계)로 왼쪽→오른쪽 열을 만들고, 선이 덜 꺾이도록 세로 순서를 맞춘다.
  플립플롭 되먹임 같은 루프는 위·아래 우회 통로로 돌린다.
- 배선: 직각 선. 같은 넷의 갈래는 한 세로 줄기를 같이 쓰고, 갈라지는 곳에 점을 찍는다.
  모든 선은 게이트 핀(연결점)에 붙어 있어 Visio에서 게이트를 옮겨도 따라온다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from vsdx_writer import ConnSpec, Geom, Page, ShapeSpec

K = 0.5523  # 원호를 3차 베지어로 근사할 때의 제어점 비율

PRIMS = ("and", "or", "nand", "nor", "xor", "xnor", "not", "buf")
OUT_PIN = re.compile(r"^(y\w*|z\w*|q\w*|o|out\w*|so|co|do|dout)$", re.I)
FLOP_ROLE = {
    "d": "D", "si": "SI", "ti": "SI", "sd": "SI", "se": "SE", "te": "SE", "scan_en": "SE",
    "clk": "CLK", "ck": "CLK", "cp": "CLK", "c": "CLK", "clock": "CLK", "g": "EN", "en": "EN", "e": "EN", "gn": "EN",
    "q": "Q", "qn": "QN", "qb": "QN", "q_n": "QN", "nq": "QN", "so": "SO",
    "r": "R", "rn": "R", "rb": "R", "rst": "R", "rstn": "R", "reset": "R", "clr": "R", "clrn": "R", "cdn": "R",
    "s": "S", "sn": "S", "sb": "S", "set": "S", "pre": "S", "prn": "S", "sdn": "S",
}
MUX_ROLE = {"d0": "D0", "i0": "D0", "a": "D0", "a0": "D0", "d1": "D1", "i1": "D1", "b": "D1", "a1": "D1",
            "s": "S", "s0": "S", "sel": "S", "y": "Y", "z": "Y", "o": "Y", "out": "Y", "x": "Y"}


# ---------------------------------------------------------------- 넷리스트

@dataclass
class Cell:
    name: str
    kind: str  # PRIMS 중 하나, dff, latch, mux2, box
    label: str  # 원래 셀 종류 이름 (표시용)
    pins: dict[str, str]  # 핀 → 넷 (순서 유지)
    outs: list[str]


@dataclass
class Netlist:
    name: str = "schematic"
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    cells: list[Cell] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _kind(cell_type: str, pins: list[str]) -> str:
    t = cell_type.lower()
    if t in PRIMS:
        return t
    if t in ("inv", "inverter") or re.match(r"^(inv|not)", t):
        return "not"
    if re.match(r"^(buf|buffer)", t):
        return "buf"
    m = re.match(r"^(nand|nor|xnor|xor|and|or)\d", t)
    if m:
        return m.group(1)
    if "latch" in t or re.match(r"^(lat|dl[hl]?\b|dlat)", t):
        return "latch"
    low = {p.lower() for p in pins}
    if re.match(r"^(s?dff|fd|flop|scan|edff|dfr|dfs)", t) or (
            {"d", "q"} <= low and low & {"ck", "clk", "cp", "c", "clock"}):
        return "dff"
    if re.match(r"^mux2?(\b|_|x|\d)", t) or t == "mux":
        return "mux2"
    return "box"


def _norm_net(s: str) -> str:
    s = re.sub(r"\s+", "", s)
    return s


def _cell(name: str, cell_type: str, pins: dict[str, str], outs: list[str] | None = None) -> Cell:
    kind = _kind(cell_type, list(pins))
    if outs is None:
        if kind in ("dff", "latch"):
            outs = [p for p in pins if FLOP_ROLE.get(p.lower()) in ("Q", "QN", "SO")]
        elif kind == "mux2":
            outs = [p for p in pins if MUX_ROLE.get(p.lower()) == "Y"]
        else:
            outs = [p for p in pins if OUT_PIN.match(p)]
    return Cell(name, kind, cell_type.upper() if kind == "box" else cell_type, pins, outs)


def parse_json(text: str) -> Netlist:
    d = json.loads(text)
    nl = Netlist(d.get("name") or d.get("module") or "schematic", list(d.get("inputs", [])), list(d.get("outputs", [])))
    for i, c in enumerate(d.get("cells") or d.get("gates") or []):
        name = c.get("name") or f"U{i + 1}"
        ctype = c.get("type", "box")
        if "pins" in c:
            nl.cells.append(_cell(name, ctype, {k: _norm_net(str(v)) for k, v in c["pins"].items()}, c.get("outputs")))
        else:  # {"inputs": [...], "output": "n1"} 형식 (기본 게이트)
            ins = [_norm_net(str(v)) for v in c.get("inputs", [])]
            outs = c.get("output") or c.get("outputs") or []
            outs = [outs] if isinstance(outs, str) else list(outs)
            pins = {(chr(65 + k) if k < 26 else f"I{k}"): n for k, n in enumerate(ins)}
            pins.update({("Y" if len(outs) == 1 else f"Y{k}"): _norm_net(str(o)) for k, o in enumerate(outs)})
            nl.cells.append(Cell(name, _kind(ctype, list(pins)), ctype, pins,
                                 ["Y"] if len(outs) == 1 else [f"Y{k}" for k in range(len(outs))]))
    return nl


def _split_top(s: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return [x.strip() for x in out]


def parse_verilog(text: str) -> Netlist:
    src = re.sub(r"//[^\n]*", "", text)
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    m = re.search(r"\bmodule\s+(\w+)\s*(?:#\s*\((?:[^()]|\([^()]*\))*\)\s*)?(?:\((.*?)\))?\s*;(.*?)\bendmodule", src, re.S)
    if not m:
        raise ValueError("Verilog에서 'module ... endmodule'을 찾지 못했습니다.")
    nl = Netlist(m.group(1))
    header, body = m.group(2) or "", m.group(3)

    def declare(direction: str, names: str):
        for nm in _split_top(names):
            nm = re.sub(r"^(wire|reg|logic|signed)\s+", "", nm.strip())
            nm = re.sub(r"\[[^\]]*\]\s*", "", nm).strip()
            if re.fullmatch(r"\w+", nm):
                (nl.inputs if direction == "input" else nl.outputs).append(nm)

    # ANSI 포트 목록: "input A, input B, output [3:0] Y"
    current = None
    for item in _split_top(header):
        dm = re.match(r"^(input|output|inout)\s+(.*)$", item)
        if dm:
            current = dm.group(1)
            declare(current, dm.group(2))
        elif current:
            declare(current, item)
    buses: dict[str, tuple[int, int]] = {}
    for stmt in [s.strip() for s in body.split(";") if s.strip()]:
        dm = re.match(r"^(input|output|inout)\s+(?:wire\s+|reg\s+|logic\s+)?(?:\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*)?(.*)$", stmt, re.S)
        if dm:
            declare(dm.group(1), dm.group(4))
            if dm.group(2):
                for nm in _split_top(dm.group(4)):
                    buses[nm.strip()] = (int(dm.group(2)), int(dm.group(3)))
            continue
        if re.match(r"^(wire|reg|logic|tri|supply[01]|parameter|localparam|timescale|`)", stmt):
            continue
        if stmt.startswith("assign"):
            am = re.match(r"^assign\s+(\S+)\s*=\s*(\S+)$", stmt)
            if am and re.fullmatch(r"[\w\[\]']+", am.group(2)):  # assign y = x; → 버퍼로
                nl.cells.append(Cell(f"assign_{len(nl.cells) + 1}", "buf", "assign",
                                     {"A": _norm_net(am.group(2)), "Y": _norm_net(am.group(1))}, ["Y"]))
            else:
                nl.warnings.append(f"assign 식은 그리지 않았습니다: {stmt[:80]}")
            continue
        im = re.match(r"^(\w+)\s*(?:#\s*\((?:[^()]|\([^()]*\))*\)\s*)?(\w+)?\s*(?:\[[^\]]*\])?\s*\((.*)\)$", stmt, re.S)
        if not im:
            nl.warnings.append(f"이해하지 못한 문장: {stmt[:80]}")
            continue
        ctype, name, args = im.group(1), im.group(2) or f"{im.group(1)}_{len(nl.cells) + 1}", im.group(3)
        if args.strip().startswith("."):
            pins = {}
            for pm in re.finditer(r"\.(\w+)\s*\(\s*((?:[^()]|\([^()]*\))*?)\s*\)", args):
                if pm.group(2):
                    pins[pm.group(1)] = _norm_net(pm.group(2))
            nl.cells.append(_cell(name, ctype, pins))
        else:
            nets = [_norm_net(a) for a in _split_top(args)]
            if any(n.startswith("{") for n in nets):
                nl.warnings.append(f"{name}: 묶음 연결({{a,b}})은 지원하지 않습니다")
            kind = _kind(ctype, [])
            if kind in PRIMS:
                if kind in ("not", "buf"):
                    outs, ins = nets[:-1], nets[-1:]
                else:
                    outs, ins = nets[:1], nets[1:]
                pins = {(chr(65 + k) if k < 26 else f"I{k}"): n for k, n in enumerate(ins)}
                out_names = ["Y"] if len(outs) == 1 else [f"Y{k}" for k in range(len(outs))]
                pins.update(dict(zip(out_names, outs)))
                nl.cells.append(Cell(name, kind, ctype, pins, out_names))
            else:
                nl.warnings.append(f"{name}({ctype}): 위치 순서 연결은 핀 이름을 알 수 없어 P1, P2…로 그렸습니다")
                nl.cells.append(Cell(name, "box", ctype.upper(), {f"P{k + 1}": n for k, n in enumerate(nets)}, []))
    # 버스 포트: 실제로 쓰인 비트(D[0] 등)를 포트로 펼친다
    used = {n for c in nl.cells for n in c.pins.values()}
    for ports in (nl.inputs, nl.outputs):
        expanded = []
        for p in ports:
            bits = sorted((n for n in used if n.startswith(p + "[")), key=lambda s: int(re.sub(r"\D", "", s) or 0))
            expanded += bits if bits and p not in used else [p]
        ports[:] = expanded
    return nl


def parse(text: str) -> Netlist:
    t = text.strip()
    if not t:
        raise ValueError("넷리스트가 비어 있습니다.")
    try:
        return parse_json(t) if t.startswith("{") else parse_verilog(t)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 넷리스트를 읽지 못했습니다: {exc}")


# ---------------------------------------------------------------- 기호

BUBBLE = 0.055  # 반전 동그라미 반지름 (인치)
GATE_W = 0.75


def _and(g: Geom, bw: float) -> Geom:
    h = bw / 2
    return (g.move(0, 0).to(h, 0)
            .curve(bw, 0.5, h + h * K, 0, bw, 0.5 - 0.5 * K)
            .curve(h, 1, bw, 0.5 + 0.5 * K, h + h * K, 1)
            .to(0, 1).to(0, 0))


def _back_x(y: float, depth: float) -> float:
    """OR 계열 뒤쪽 오목 곡선의 y 위치에서의 x (비율)."""
    lo, hi = 0.0, 1.0  # t: 0 → (0,1), 1 → (0,0)
    for _ in range(40):
        t = (lo + hi) / 2
        yt = (1 - t) ** 3 + 3 * (1 - t) ** 2 * t * 0.75 + 3 * (1 - t) * t ** 2 * 0.25
        lo, hi = (t, hi) if yt > y else (lo, t)
    t = (lo + hi) / 2
    return 3 * depth * t * (1 - t)


def _or(g: Geom, x0: float, bw: float, depth: float) -> Geom:
    span = bw - x0
    return (g.move(x0, 0)
            .curve(bw, 0.5, x0 + span * 0.45, 0, x0 + span * 0.8, 0.15)
            .curve(x0, 1, x0 + span * 0.8, 0.85, x0 + span * 0.45, 1)
            .curve(x0, 0, x0 + depth, 0.75, x0 + depth, 0.25))


def gate_symbol(kind: str, n_in: int) -> tuple[ShapeSpec, list[tuple[float, float]], tuple[float, float]]:
    """기본 게이트 도형과 입력 핀들, 출력 핀 (비율 좌표)."""
    invert = kind in ("nand", "nor", "xnor", "not")
    n_in = max(1, n_in)
    w = GATE_W + (2 * BUBBLE if invert else 0)
    h = max(0.5, 0.18 * n_in + 0.14) if kind not in ("not", "buf") else 0.42
    bw = 1 - (2 * BUBBLE / w if invert else 0)
    s = ShapeSpec(w=w, h=h, line_pt=1.25)
    body = Geom()
    ins = [(0.0, 1 - (i + 1) / (n_in + 1)) for i in range(n_in)]
    stubs = Geom(fill=False)
    if kind in ("and", "nand"):
        _and(body, bw)
    elif kind in ("or", "nor"):
        _or(body, 0.0, bw, 0.2)
        for _, ry in ins:
            stubs.move(0, ry).to(_back_x(ry, 0.2) + 0.01, ry)
    elif kind in ("xor", "xnor"):
        _or(body, 0.1, bw, 0.2)
        extra = Geom(fill=False).move(0, 1).curve(0, 0, 0.2, 0.75, 0.2, 0.25)
        s.geoms.append(extra)
        for _, ry in ins:
            stubs.move(0, ry).to(_back_x(ry, 0.2) + 0.005, ry)
    else:  # not, buf
        body.poly([(0, 0), (bw, 0.5), (0, 1)])
    s.geoms.insert(0, body)
    if stubs.rows:
        s.geoms.append(stubs)
    if invert:
        rx, ry = BUBBLE / w, BUBBLE / h
        s.geoms.append(Geom().ellipse(bw + rx, 0.5, rx, ry))
    return s, ins, (1.0, 0.5)


def _label(x, y, text, align=1, size=6.5, w=0.5, h=0.16) -> ShapeSpec:
    return ShapeSpec(x=x, y=y, w=w, h=h, text=text, fill=None, line=None, line_pt=None, font_pt=size,
                     text_align=align)


def box_symbol(title: str, left: list[tuple[str, str]], right: list[tuple[str, str]],
               top: list[tuple[str, str]], bottom: list[tuple[str, str]], clock: set[str]):
    """핀 이름이 붙은 상자 (플립플롭·래치·일반 셀). 각 목록은 (핀 이름, 표시 이름).
    돌려주는 pins: 핀 이름 → 비율 좌표."""
    rows = max(len(left), len(right), 2)
    w = max(1.0, 0.09 * max([len(t) for t in [title]] + [0]) + 0.6)
    h = max(0.8, 0.24 * rows + 0.3)
    body = ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, text=title, font_pt=7, line_pt=1.25, valign=1)
    g = Geom().poly([(0, 0), (1, 0), (1, 1), (0, 1)])
    body.geoms.append(g)
    group = ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None, children=[body])
    pins: dict[str, tuple[float, float]] = {}

    def place(items, side):
        n = len(items)
        for i, (pin, shown) in enumerate(items):
            if side in ("L", "R"):
                ry = 1 - (i + 1) / (n + 1)
                rx = 0.0 if side == "L" else 1.0
                pins[pin] = (rx, ry)
                lx = 0.06 + 0.25 if side == "L" else w - 0.06 - 0.25
                if pin in clock:
                    tri = 0.09
                    g2 = Geom(fill=False).move(0, ry + tri / h).to(tri * 1.2 / w, ry).to(0, ry - tri / h)
                    body.geoms.append(g2)
                    lx += 0.08
                group.children.append(_label(lx, ry * h, shown, 0 if side == "L" else 2, w=0.5))
            else:
                rx = (i + 1) / (n + 1)
                ry = 1.0 if side == "T" else 0.0
                pins[pin] = (rx, ry)
                group.children.append(_label(rx * w, (h - 0.11) if side == "T" else 0.11, shown, 1, w=0.5))
    place(left, "L")
    place(right, "R")
    place(top, "T")
    place(bottom, "B")
    return group, pins


def mux_symbol():
    w, h = 0.6, 1.0
    body = ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, line_pt=1.25)
    body.geoms.append(Geom().poly([(0, 0), (1, 0.2), (1, 0.8), (0, 1)]))
    group = ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None,
                      children=[body, _label(0.14, 0.7 * h, "0", 0, w=0.2), _label(0.14, 0.3 * h, "1", 0, w=0.2)])
    return group, {"D0": (0.0, 0.7), "D1": (0.0, 0.3), "S": (0.5, 0.1), "Y": (1.0, 0.5)}


def port_symbol(name: str, is_input: bool, dashed: bool = False):
    w = max(0.55, 0.075 * len(name) + 0.3)
    s = ShapeSpec(w=w, h=0.28, text=name, font_pt=8, line_pt=1.0, dash=dashed)
    s.geoms.append(Geom().poly([(0, 0), (0.78, 0), (1, 0.5), (0.78, 1), (0, 1)]))
    return s, ((1.0, 0.5) if is_input else (0.0, 0.5))


# ---------------------------------------------------------------- 배치 · 배선

@dataclass
class Node:
    key: str
    kind: str  # in, out, cell
    spec: ShapeSpec
    pins: dict[str, tuple[int, float, float]]  # 핀 → (연결점 번호, rx, ry)
    title: str
    level: int = 0
    y: float = 0.0
    x: float = 0.0

    def pin_xy(self, pin: str) -> tuple[float, float]:
        _, rx, ry = self.pins[pin]
        return self.x + (rx - 0.5) * self.spec.w, self.y + (ry - 0.5) * self.spec.h


def _cell_node(c: Cell) -> Node:
    ins = [p for p in c.pins if p not in c.outs]
    if c.kind in PRIMS:
        spec, in_pts, out_pt = gate_symbol(c.kind, len(ins))
        pts = dict(zip(ins, in_pts))
        for o in c.outs:
            pts[o] = out_pt
        spec.text = c.name
        spec.text_below = True
        spec.font_pt = 7
    elif c.kind == "mux2":
        spec, roles = mux_symbol()
        pts = {}
        for p in c.pins:
            role = MUX_ROLE.get(p.lower())
            pts[p] = roles.get(role, (0.0, 0.5))
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    elif c.kind in ("dff", "latch"):
        left, right, top, bottom, clock = [], [], [], [], set()
        order = {"S": -1, "D": 0, "SI": 1, "SE": 2, "EN": 3, "R": 10}  # 셋·리셋도 왼쪽 (선이 테두리를 타지 않게)
        lefts = []
        for p in c.pins:
            role = FLOP_ROLE.get(p.lower(), "")
            if role in ("Q", "QN", "SO") or p in c.outs:
                right.append((p, p))
            elif role == "CLK":
                lefts.append((9, p))
                if c.kind == "dff":
                    clock.add(p)
            else:
                lefts.append((order.get(role, 5), p))
        left = [(p, p) for _, p in sorted(lefts, key=lambda t: t[0])]
        title = c.label if c.label.lower() not in ("dff", "latch") else ("DFF" if c.kind == "dff" else "LATCH")
        spec, pts = box_symbol(title, left, right, top, bottom, clock)
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    else:
        spec, pts = box_symbol(c.label, [(p, p) for p in ins], [(p, p) for p in c.outs], [], [], set())
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    spec.data = [("셀", c.label), ("이름", c.name),
                 ("핀", ", ".join(f"{p}={n}" for p, n in c.pins.items() if p not in c.outs) + " → " +
                  ", ".join(f"{p}={c.pins[p]}" for p in c.outs))]
    order = list(pts)
    spec.pins = [pts[p] for p in order]
    return Node(c.name, "cell", spec, {p: (i, *pts[p]) for i, p in enumerate(order)}, c.label)


def build_page(nl: Netlist, page_name: str = "", label_nets: bool = False) -> tuple[Page, dict]:
    warnings = list(nl.warnings)
    nodes: dict[str, Node] = {}
    for name in nl.inputs:
        spec, pin = port_symbol(name, True)
        spec.data = [("포트", "입력"), ("이름", name)]
        spec.pins = [pin]
        nodes[f"in:{name}"] = Node(f"in:{name}", "in", spec, {"OUT": (0, *pin)}, name)
    for c in nl.cells:
        key = f"cell:{c.name}"
        if key in nodes:
            warnings.append(f"셀 이름 중복: {c.name}")
            key += f"#{len(nodes)}"
        nodes[key] = _cell_node(c)
        nodes[key].key = key
    for name in nl.outputs:
        spec, pin = port_symbol(name, False)
        spec.data = [("포트", "출력"), ("이름", name)]
        spec.pins = [pin]
        nodes[f"out:{name}"] = Node(f"out:{name}", "out", spec, {"IN": (0, *pin)}, name)

    drivers: dict[str, list[tuple[str, str]]] = {}
    loads: dict[str, list[tuple[str, str]]] = {}
    for name in nl.inputs:
        drivers.setdefault(name, []).append((f"in:{name}", "OUT"))
    for name in nl.outputs:
        loads.setdefault(name, []).append((f"out:{name}", "IN"))
    for key, nd in nodes.items():
        if nd.kind != "cell":
            continue
        c = next(c for c in nl.cells if c.name == nd.key.split(":", 1)[1].split("#")[0])
        for p, net in c.pins.items():
            (drivers if p in c.outs else loads).setdefault(net, []).append((key, p))
    # 구동하는 곳이 없는 넷은 점선 입력 포트로 보여준다 (상수 1'b0 등 포함)
    for net in list(loads):
        if net not in drivers:
            spec, pin = port_symbol(net, True, dashed=True)
            spec.data = [("포트", "구동 없음" if "'" not in net else "상수"), ("이름", net)]
            spec.pins = [pin]
            nodes[f"in:{net}"] = Node(f"in:{net}", "in", spec, {"OUT": (0, *pin)}, net)
            drivers[net] = [(f"in:{net}", "OUT")]
            if "'" not in net:
                warnings.append(f"넷 '{net}' 을(를) 구동하는 곳이 없어 점선 입력으로 그렸습니다")
    for net, ds in drivers.items():
        if len(ds) > 1:
            warnings.append(f"넷 '{net}' 의 구동이 {len(ds)}곳입니다 ({', '.join(d[0].split(':', 1)[1] for d in ds)}) — 첫 번째만 그렸습니다")
    for name in nl.outputs:
        if name not in drivers:
            warnings.append(f"출력 '{name}' 을(를) 구동하는 곳이 없습니다")

    # 그래프 · 되먹임 끊기 · 단계(level)
    succ: dict[str, list[str]] = {k: [] for k in nodes}
    pred: dict[str, list[str]] = {k: [] for k in nodes}
    for net, ls in loads.items():
        if net not in drivers:
            continue
        d = drivers[net][0][0]
        for l, _ in ls:
            if l not in succ[d]:
                succ[d].append(l)
                pred[l].append(d)
    back: set[tuple[str, str]] = set()
    state: dict[str, int] = {}
    roots = [k for k in nodes if nodes[k].kind == "in"] + [k for k in nodes if nodes[k].kind != "in"]
    for r in roots:
        if r in state:
            continue
        stack = [(r, iter(succ[r]))]
        state[r] = 1
        while stack:
            v, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[v] = 2
                stack.pop()
            elif state.get(nxt) == 1:
                back.add((v, nxt))
            elif nxt not in state:
                state[nxt] = 1
                stack.append((nxt, iter(succ[nxt])))
    level = {k: 0 for k in nodes}
    indeg = {k: sum(1 for p in pred[k] if (p, k) not in back) for k in nodes}
    queue = [k for k in nodes if indeg[k] == 0]
    while queue:
        v = queue.pop(0)
        for s in succ[v]:
            if (v, s) in back:
                continue
            level[s] = max(level[s], level[v] + 1)
            indeg[s] -= 1
            if indeg[s] == 0:
                queue.append(s)
    for k, nd in nodes.items():
        if nd.kind == "cell":
            level[k] = max(1, level[k])
    last = max([level[k] for k in nodes if nodes[k].kind == "cell"] + [0]) + 1
    for k, nd in nodes.items():
        if nd.kind == "in":
            level[k] = 0
        elif nd.kind == "out":
            level[k] = last
        nd.level = level[k]
    cols: list[list[str]] = [[] for _ in range(last + 1)]
    for k in nodes:
        cols[nodes[k].level].append(k)

    # 세로 순서 (무게중심법) → 세로 위치
    GAP = 0.32
    pos = {k: i for col in cols for i, k in enumerate(col)}

    def bary(k, nbrs):
        ps = [pos[n] / max(1, len(cols[nodes[n].level])) for n in nbrs if n in pos]
        return sum(ps) / len(ps) if ps else pos[k] / max(1, len(cols[nodes[k].level]))
    for _ in range(4):
        for col in cols[1:]:
            col.sort(key=lambda k: bary(k, pred[k]))
            for i, k in enumerate(col):
                pos[k] = i
        for col in reversed(cols[:-1]):
            col.sort(key=lambda k: bary(k, succ[k]))
            for i, k in enumerate(col):
                pos[k] = i

    def stack(col, desired):
        prev = None
        for k in col:
            nd = nodes[k]
            y = desired[k]
            if prev is not None:
                y = min(y, prev.y - prev.spec.h / 2 - GAP - nd.spec.h / 2)
            nd.y = y
            prev = nd
        if col:
            shift = sum(desired[k] - nodes[k].y for k in col) / len(col)
            # 위로 올릴 때도 순서·간격은 유지된다 (모두 같은 만큼 이동)
            for k in col:
                nodes[k].y += shift

    def pin_y_of(net_driver_key, load_key):
        nd = nodes[net_driver_key]
        for net, ls in loads.items():
            if any(l == load_key for l, _ in ls) and drivers.get(net, [(None,)])[0][0] == net_driver_key:
                return nd.pin_xy(drivers[net][0][1])[1]
        return nd.y

    stack(cols[0], {k: -i * (nodes[k].spec.h + GAP) for i, k in enumerate(cols[0])})
    for _ in range(3):
        for col in cols[1:]:
            desired = {}
            for k in col:
                ps = [n for n in pred[k] if (n, k) not in back]
                desired[k] = sum(pin_y_of(n, k) for n in ps) / len(ps) if ps else nodes[k].y
            stack(col, desired)
        desired = {}
        for k in cols[0]:
            ss = succ[k]
            if ss:
                ys = []
                for s in ss:
                    for p, (i, rx, ry) in nodes[s].pins.items():
                        net = next((n for n, ls in loads.items() if (s, p) in ls), None)
                        if net and drivers.get(net, [(None,)])[0][0] == k:
                            ys.append(nodes[s].pin_xy(p)[1])
                desired[k] = sum(ys) / len(ys) if ys else nodes[k].y
            else:
                desired[k] = nodes[k].y
        stack(cols[0], desired)

    # 이웃 열에서 다른 넷의 출력 핀과 입력 핀이 같은 높이면 두 선이 한 줄로 이어져 보인다 → 조금 내린다
    net_of = {}
    for net, ls in loads.items():
        for l, p in ls:
            net_of[(l, p)] = net
    for net, ds in drivers.items():
        for d, p in ds:
            net_of[(d, p)] = net
    for _ in range(6):
        moved = False
        for k in range(1, len(cols)):
            outs_prev = [(nodes[d].pin_xy(p)[1], net_of.get((d, p))) for d in cols[k - 1]
                         for p in nodes[d].pins if (d, p) in net_of and drivers.get(net_of[(d, p)], [(None,)])[0][0] == d]
            for key in cols[k]:
                nd = nodes[key]
                for p in nd.pins:
                    net = net_of.get((key, p))
                    if net is None or drivers.get(net, [(None,)])[0][0] == key:
                        continue
                    y = nd.pin_xy(p)[1]
                    if any(abs(y - y2) < 0.06 and n2 != net for y2, n2 in outs_prev):
                        nd.y -= 0.12
                        moved = True
                        break
            if moved:
                stack(cols[k], {key: nodes[key].y for key in cols[k]})
        if not moved:
            break

    # 배선 계획 (x는 아직 모름: 통로 번호와 트랙으로)
    def side_pin(nd, pin):
        _, rx, ry = nd.pins[pin]
        return 0.05 < rx < 0.95

    def approach_y(nd, pin):
        """입력 핀에 가로로 다가갈 높이. 위·아래 핀은 도형 바깥에서 세로로 들어온다."""
        y = nd.pin_xy(pin)[1]
        if side_pin(nd, pin):
            return nd.y - nd.spec.h / 2 - 0.2 if nd.pins[pin][2] < 0.5 else nd.y + nd.spec.h / 2 + 0.2
        return y

    colw = [max(nodes[k].spec.w for k in col) if col else 0.5 for col in cols]

    def blocked(y, c):
        return any(abs(y - nodes[k].y) < nodes[k].spec.h / 2 + 0.1 for k in cols[c])

    tops = max(nodes[k].y + nodes[k].spec.h / 2 for k in nodes)
    bottoms = min(nodes[k].y - nodes[k].spec.h / 2 for k in nodes)
    plans = []  # (net, driver key, driver pin, load key, load pin, waypoints)
    vertical: dict[int, list[tuple[str, float, float]]] = {}
    lane_top = lane_bot = 0
    used_h: list[float] = []  # 우회 가로선(갭·되먹임 통로)이 이미 쓴 높이

    def free_h(y):
        return all(abs(y - u) >= 0.1 for u in used_h)

    long_h: list[tuple[float, int, int, str]] = []  # 열을 건너뛰는 가로선 (높이, 시작 열, 끝 열, 넷)

    def free_span(y, c0, c1, net):
        return all(n == net or abs(y - u) >= 0.1 or c1 < a or b < c0 for u, a, b, n in long_h)

    pin_h = [nd.pin_xy(p)[1] for nd in nodes.values() for p in nd.pins]  # 우회선이 핀 높이와 겹치지 않게

    def free_gap(y):
        return free_h(y) and all(abs(y - u) >= 0.1 for u in pin_h)

    for ls in loads.values():  # 위·아래 핀으로 들어가는 가로선 높이를 먼저 잡아 둔다
        for lkey, lpin in ls:
            if side_pin(nodes[lkey], lpin):
                used_h.append(approach_y(nodes[lkey], lpin))
                net_l = next((n for n, l2 in loads.items() if (lkey, lpin) in l2), "")
                long_h.append((approach_y(nodes[lkey], lpin), nodes[lkey].level - 1, nodes[lkey].level, net_l))
    entries: dict[int, list[tuple[str, float]]] = {}
    exits: dict[int, list[tuple[str, float]]] = {}

    def chan(k, net, y1, y2):
        vertical.setdefault(k, []).append((net, min(y1, y2), max(y1, y2)))
        return ("X", k, net)

    for net, ls in loads.items():
        if net not in drivers:
            continue
        dkey, dpin = drivers[net][0]
        dn = nodes[dkey]
        yd = dn.pin_xy(dpin)[1]
        for lkey, lpin in ls:
            ln = nodes[lkey]
            yl = approach_y(ln, lpin)
            c, d = dn.level, ln.level
            if d == c + 1:
                wp = [(chan(c, net, yd, yl), yd), (("X", c, net), yl)]
            elif d > c + 1:
                mids = range(c + 1, d)
                if all(not blocked(yd, m) for m in mids) and free_span(yd, c, d - 1, net):
                    long_h.append((yd, c, d - 1, net))
                    wp = [(chan(d - 1, net, yd, yl), yd), (("X", d - 1, net), yl)]
                elif all(not blocked(yl, m) for m in mids) and free_span(yl, c, d - 1, net):
                    long_h.append((yl, c, d - 1, net))
                    wp = [(chan(c, net, yd, yl), yd), (("X", c, net), yl)]
                else:
                    cands = {tops + 0.35, bottoms - 0.35}
                    for m in mids:
                        spans = sorted((nodes[k].y - nodes[k].spec.h / 2, nodes[k].y + nodes[k].spec.h / 2) for k in cols[m])
                        for (a0, a1), (b0, b1) in zip(spans, spans[1:]):
                            cands.add((a1 + b0) / 2)
                        for a0, a1 in spans:  # 막는 도형 바로 위·아래
                            cands.update((a1 + 0.2, a0 - 0.2))
                    target = (yd + yl) / 2
                    ok = [y for y in cands if all(not blocked(y, m) for m in mids) and free_gap(y)
                          and free_span(y, c, d - 1, net)]
                    if ok:
                        yg = min(ok, key=lambda y: (abs(y - target), y))
                    else:
                        yg = tops + 0.35
                        while not free_h(yg):
                            yg += 0.12
                    used_h.append(yg)
                    long_h.append((yg, c, d - 1, net))
                    wp = [(chan(c, net, yd, yg), yd), (("X", c, net), yg),
                          (chan(d - 1, net, yg, yl), yg), (("X", d - 1, net), yl)]
            else:  # 되먹임: 위나 아래로 돌아간다
                go_top = (tops - max(yd, yl)) <= (min(yd, yl) - bottoms)
                if go_top:
                    lane = tops + 0.3
                    while not free_h(lane):
                        lane += 0.15
                    lane_top += 1
                else:
                    lane = bottoms - 0.3
                    while not free_h(lane):
                        lane -= 0.15
                    lane_bot += 1
                used_h.append(lane)
                wp = [(chan(c, net, yd, lane), yd), (("X", c, net), lane),
                      (chan(max(d - 1, 0), net, lane, yl), lane), (("X", max(d - 1, 0), net), yl)]
            plans.append((net, dkey, dpin, lkey, lpin, wp))
            # 가로선이 통로에 들어오는(왼쪽에서) 곳과 나가는(오른쪽으로) 곳을 기록 → 트랙 순서 제약
            seq = [(w[0][1], w[1]) for w in wp]
            entries.setdefault(seq[0][0], []).append((net, yd))
            for (k1, y1), (k2, y2) in zip(seq, seq[1:]):
                if k1 != k2 and abs(y1 - y2) < 1e-9 and k2 > k1:
                    exits.setdefault(k1, []).append((net, y1))
                    entries.setdefault(k2, []).append((net, y1))
            exits.setdefault(seq[-1][0], []).append((net, yl))

    # 통로별 트랙: 넷마다 한 트랙. 같은 높이에서 왼쪽에서 들어오는 넷(P)의 트랙은 오른쪽으로 나가는
    # 다른 넷(Q)의 트랙보다 왼쪽이어야 두 가로선이 겹치지 않는다 (겹치면 연결된 것처럼 보인다).
    tracks: dict[tuple[int, str], int] = {}
    ntracks: dict[int, int] = {}
    for k, segs in vertical.items():
        span: dict[str, list[float]] = {}
        for net, a, b in segs:
            s = span.setdefault(net, [a, b])
            s[0], s[1] = min(s[0], a), max(s[1], b)
        base = sorted(span, key=lambda n: (-span[n][1], n))
        after: dict[str, set[str]] = {n: set() for n in base}  # n의 트랙 → 이 넷들보다 왼쪽
        for p_net, y in entries.get(k, []):
            for q_net, y2 in exits.get(k, []):
                if p_net != q_net and abs(y - y2) < 0.03 and p_net in after and q_net in after:
                    after[p_net].add(q_net)
        indeg = {n: 0 for n in base}
        for n in base:
            for q in after[n]:
                indeg[q] += 1
        order, ready = [], [n for n in base if indeg[n] == 0]
        while ready:
            ready.sort(key=base.index)
            n = ready.pop(0)
            order.append(n)
            for q in after[n]:
                indeg[q] -= 1
                if indeg[q] == 0:
                    ready.append(q)
        if len(order) < len(base):  # 제약이 서로 꼬이면 기본 순서
            order = base
        for i, n in enumerate(order):
            tracks[(k, n)] = i
        ntracks[k] = len(order)

    chanw = [max(0.6, 0.4 + 0.13 * ntracks.get(k, 0)) for k in range(len(cols))]
    MARGIN = 0.5
    xleft = [MARGIN]
    for k in range(1, len(cols)):
        xleft.append(xleft[k - 1] + colw[k - 1] + chanw[k - 1])
    for k, col in enumerate(cols):
        for key in col:
            nodes[key].x = xleft[k] + colw[k] / 2

    def track_x(k, net):
        return xleft[k] + colw[k] + 0.22 + 0.13 * tracks.get((k, net), 0)

    # 세로 위치를 페이지 안으로 (제목 줄 자리 포함)
    lanes_top = max([tops] + used_h)
    lanes_bot = min([bottoms] + used_h)
    lo = min(lanes_bot, bottoms) - MARGIN
    for nd in nodes.values():
        nd.y -= lo
    height = max(lanes_top, tops) - lo + MARGIN + 0.45
    width = xleft[-1] + colw[-1] + MARGIN

    page = Page(page_name or nl.name, width, height)
    title = ShapeSpec(x=MARGIN + 1.5, y=height - 0.3, w=3.0, h=0.3, text=nl.name, fill=None, line=None,
                      line_pt=None, font_pt=10, bold=True, text_align=0)
    page.add(title)
    for nd in nodes.values():
        nd.spec.x, nd.spec.y = nd.x, nd.y
        page.add(nd.spec)

    expected = []
    routes_by_net: dict[str, list[list[tuple[float, float]]]] = {}
    for net, dkey, dpin, lkey, lpin, wp in plans:
        dn, ln = nodes[dkey], nodes[lkey]
        p0, p1 = dn.pin_xy(dpin), ln.pin_xy(lpin)
        pts = [p0]
        for (xs, y) in wp:
            x = track_x(xs[1], xs[2])
            pts.append((x, y - lo))
        if side_pin(ln, lpin):  # 아래(위)에서 핀 바로 밑(위)까지 와서 세로로
            pts.append((p1[0], approach_y(ln, lpin)))  # 노드는 이미 페이지 좌표로 옮겨짐
        pts.append(p1)
        clean = [pts[0]]
        for p in pts[1:]:
            if abs(p[0] - clean[-1][0]) > 1e-6 or abs(p[1] - clean[-1][1]) > 1e-6:
                clean.append(p)
        # 한 줄 위의 가운데 점 제거
        route = [clean[0]]
        for i in range(1, len(clean) - 1):
            a, b, c2 = route[-1], clean[i], clean[i + 1]
            if (abs(a[0] - b[0]) < 1e-6 and abs(b[0] - c2[0]) < 1e-6) or (abs(a[1] - b[1]) < 1e-6 and abs(b[1] - c2[1]) < 1e-6):
                continue
            route.append(b)
        route.append(clean[-1])
        conn = ConnSpec(route=route, src=(dn.spec, dn.pins[dpin][0]), dst=(ln.spec, ln.pins[lpin][0]),
                        data=[("넷", net)], line_pt=1.0, text=net if label_nets else "")
        page.connect(conn)
        expected.append((dn.spec.id, ln.spec.id, net))
        routes_by_net.setdefault(net, []).append(route)

    # 갈림점에 점 찍기: 한 점에서 같은 넷의 선이 세 방향 이상으로 나가면 갈림점
    dots = 0
    for net, routes in routes_by_net.items():
        if len(routes) < 2:
            continue
        segs = [(a, b) for r in routes for a, b in zip(r, r[1:])]
        points = {(round(x, 4), round(y, 4)) for r in routes for x, y in r}
        for px, py in points:
            dirs = set()
            for (ax, ay), (bx, by) in segs:
                if abs(ax - bx) < 1e-6 and abs(ax - px) < 1e-4 and min(ay, by) - 1e-4 <= py <= max(ay, by) + 1e-4:
                    if max(ay, by) > py + 1e-4:
                        dirs.add("U")
                    if min(ay, by) < py - 1e-4:
                        dirs.add("D")
                elif abs(ay - by) < 1e-6 and abs(ay - py) < 1e-4 and min(ax, bx) - 1e-4 <= px <= max(ax, bx) + 1e-4:
                    if max(ax, bx) > px + 1e-4:
                        dirs.add("R")
                    if min(ax, bx) < px - 1e-4:
                        dirs.add("L")
            if len(dirs) >= 3:
                r = 0.035
                page.add(ShapeSpec(x=px, y=py, w=2 * r, h=2 * r, fill="#000000", line="#000000", line_pt=0.5,
                                   geoms=[Geom().ellipse(0.5, 0.5, 0.5, 0.5)]))
                dots += 1

    kinds: dict[str, int] = {}
    for c in nl.cells:
        kinds[c.label.upper()] = kinds.get(c.label.upper(), 0) + 1
    info = {"cells": len(nl.cells), "kinds": kinds, "inputs": len(nl.inputs), "outputs": len(nl.outputs),
            "nets": len(set(drivers) | set(loads)), "wires": len(plans), "feedback": len(back), "dots": dots,
            "columns": len(cols), "warnings": warnings, "expected": expected, "size": (width, height)}
    return page, info

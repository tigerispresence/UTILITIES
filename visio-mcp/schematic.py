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

import cellfunc
from vsdx_writer import ConnSpec, Geom, Page, ShapeSpec

K = 0.5523  # 원호를 3차 베지어로 근사할 때의 제어점 비율

PHYS = re.compile(r"^(dcap|decap|fill|gfill|filler|tapcell|tap\d|welltap|endcap|boundary|antenna|tapvpwrvgnd|diode|corner)",
                  re.I)
ADDER = re.compile(r"^(fa\d|ha\d|fa_|ha_|fax|hax|fa$|ha$|fah|addf|addh|fadd|hadd|fulladd|halfadd|cmpr|cmpe|ficon|fcicon|fcsicon|fici|fcsi)",
                   re.I)
POWER = re.compile(r"^(vpwr|vgnd|vpb|vnb|vdd\w*|vss\w*|vbp|vbn|vnw|vpw|vpp|vbb|gnd|pwr|kapwr|lowlvpwr|vpwrin)$", re.I)
PRIMS = ("and", "or", "nand", "nor", "xor", "xnor", "not", "buf")
OUT_PIN = re.compile(r"^(y\w*|z\w*|q\w*|o|out\w*|so|co|do|dout|x|gclk|eck|enclk|gck|clkout|cko)$", re.I)
FLOP_ROLE = {
    "d": "D", "si": "SI", "ti": "SI", "sd": "SI", "se": "SE", "te": "SE", "scan_en": "SE",
    "clk": "CLK", "ck": "CLK", "cp": "CLK", "cpn": "CLK", "ckn": "CLK", "clkn": "CLK", "c": "CLK", "clock": "CLK", "g": "EN", "en": "EN", "e": "EN", "gn": "EN",
    "q": "Q", "qn": "QN", "qb": "QN", "q_n": "QN", "nq": "QN", "so": "SO",
    "r": "R", "rn": "R", "rb": "R", "rst": "R", "rstn": "R", "reset": "R", "clr": "R", "clrn": "R", "cdn": "R",
    "s": "S", "sn": "S", "sb": "S", "set": "S", "pre": "S", "prn": "S", "sdn": "S",
}
MUX_ROLE = {"d0": "D0", "i0": "D0", "a": "D0", "a0": "D0", "d1": "D1", "i1": "D1", "b": "D1", "a1": "D1",
            "s": "S", "s0": "S", "sel": "S", "y": "Y", "z": "Y", "zn": "Y", "o": "Y", "out": "Y", "x": "Y"}


# ---------------------------------------------------------------- 넷리스트

@dataclass
class Cell:
    name: str
    kind: str  # PRIMS 중 하나, dff, latch, mux2, box
    label: str  # 원래 셀 종류 이름 (표시용)
    pins: dict[str, str]  # 핀 → 넷 (순서 유지)
    outs: list[str]
    func: str = ""  # 논리 함수 (Liberty 문법) — 기호를 함수에서 그릴 때
    func_src: str = ""  # liberty | name | guess


@dataclass
class Netlist:
    name: str = "schematic"
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    cells: list[Cell] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _base(cell_type: str) -> str:
    """라이브러리 접두어·접미어를 뗀 셀 이름 (소문자).
    sky130_fd_sc_hd__and2_2 → and2_2, TSMC ND2D1BWP30P140 → nd2, CKND2BWP → ckn, CKND2D4BWP → cknd2."""
    t = cell_type.split("__")[-1].lower()
    if "bwp" in t:
        t = re.sub(r"(d\d+(p\d+)?)?bwp\w*$", "", t)
    return t


# TSMC·ARM 등 표준 셀 이름 → 기본 게이트 (AOI·OAI·가산기 등 복합 셀은 이름 상자로 그린다)
ICG = r"^(?:ck(?:ln|lh)q|icg|clkgate|clk_gate|ckgt|ckgate|clkgt|s?dlclkp|tlatn\w*ca|cg[lp][np]|preicg|latchgate|gck)"
CPLX = re.compile(r"^(?:(aoi|oai|ao|oa)(\d{2,4})|([ao])(\d{2,4})(oi|ai|o|a)(?:_\d+)?$)", re.I)
_STD = [(ICG, "icg"), (CPLX.pattern, "cplx"), (ADDER.pattern, "adder"),
        (r"^(?:ck)?mux[234]n|^(?:ck)?mux[34]|^mxi\d", "muxn"),
        (r"^(buft|bufz|tbuf|bufif|invt|tinv|einv|ebuf|notif|ibufz)", "tri"),
        (r"^(tie(h|l|hi|lo|0|1)?$|tie_?(hi|lo)|conb|logic[01])", "tie"),
        (r"^(del\d|dly\d|dlygate|dlymetal|clkdlybuf|clkdlyinv|dlbuf|dl\d{2})", "delay"),
        (r"^(?:ck)?(?:nd|nand)\d", "nand"), (r"^(?:ck)?(?:nr|nor)\d", "nor"), (r"^(?:ck)?(?:xnr|xnor)\d", "xnor"),
        (r"^(?:ck)?xor\d", "xor"), (r"^(?:ck)?(?:an|and)\d", "and"), (r"^(?:ck)?or\d", "or"),
        (r"^(?:inv|ckn$|ckinv|clkinv|iv$)", "not"), (r"^(?:buff?|ckb$|ckbd|clkbuf|ckbuf)", "buf"),
        (r"^(?:ck)?mux\dn|^mxi", "box"), (r"^(?:ck)?mux2", "mux2"), (r"^l[hn]\w*q|^lat", "latch")]


def _kind(cell_type: str, pins: list[str]) -> str:
    t = cell_type.lower()
    if t in PRIMS:
        return t
    b = _base(cell_type)
    for rx, kind in _STD:
        if re.match(rx, b):
            return kind
    t = b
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
    if re.match(r"^(s?dff|fd|flop|scan|edff|dfr|dfs|s?e?df[a-z]*q|s?dfn)", t) or (
            {"d", "q"} <= low and low & {"ck", "clk", "cp", "c", "clock", "cpn", "ckn", "clkn"}):
        return "dff"
    if re.match(r"^mux2?(\b|_|x|\d)", t) or t == "mux":
        return "mux2"
    return "box"


def _norm_net(s: str) -> str:
    s = re.sub(r"\s+", "", s)
    s = s[1:] if s.startswith("\\") else s  # Verilog 이스케이프 이름 \divider.out → divider.out
    return s


def _cell(name: str, cell_type: str, pins: dict[str, str], outs: list[str] | None = None) -> Cell:
    kind = _kind(cell_type, list(pins))
    if outs is None:
        if kind in ("dff", "latch"):
            outs = [p for p in pins if FLOP_ROLE.get(p.lower()) in ("Q", "QN", "SO")]
        elif kind == "mux2":
            outs = [p for p in pins if MUX_ROLE.get(p.lower()) == "Y"]
        else:
            outs = [p for p in pins if OUT_PIN.match(p)
                    or (ADDER.match(_base(cell_type)) and re.match(r"^(s|sum|s\d|sn|con|cout)$", p, re.I))]
    c = Cell(name, kind, cell_type, pins, outs)
    if kind in ("box", "cplx", "nand", "nor", "and", "or") and cell_type.lower() not in PRIMS:
        ins = [p for p in pins if p not in outs]
        nf = cellfunc.name_function(cell_type, ins) if len(outs) == 1 else None
        if nf:
            c.func, c.func_src = nf
            c.kind = kind_from_func(c.func, ins)
    if c.kind == "box":
        c.label = cell_type.upper()
    return c


def kind_from_func(func: str, ins: list[str]) -> str:
    """한 출력 함수 → 그림 종류: 기본 게이트, 'tree'(게이트 나무), mux2, 'maj', 'box'."""
    try:
        e = cellfunc.parse_expr(func)
        tree = cellfunc.merge_xor(cellfunc.to_tree(e))
    except (ValueError, IndexError, KeyError):
        return "box"
    if cellfunc.read_once(tree):
        if tree.op == "var":
            return "not" if tree.inv else "buf"
        flat = all(k.op == "var" and not k.inv for k in tree.kids)
        if flat:
            return {"and": "nand", "or": "nor", "xor": "xnor"}[tree.op] if tree.inv else tree.op
        return "tree"
    sp = cellfunc.special_kind(e, cellfunc.variables(e))
    if sp in ("xor", "xnor"):
        return sp
    if sp == "mux2":
        return "mux2"
    return sp if sp in ("maj", "maji", "mux2i") else "box"


def apply_liberty(nl: Netlist, lib_text: str) -> int:
    """Liberty 함수·핀 방향으로 셀 종류를 다시 정한다. 바꾼 셀 수를 돌려준다."""
    lib = cellfunc.liberty_cells(lib_text)
    low = {k.lower(): v for k, v in lib.items()}
    n = 0
    for i, c in enumerate(nl.cells):
        info = lib.get(c.label) or low.get(c.label.lower())
        if not info:
            continue
        outs = [p for p in c.pins if p in info["outs"] or info["dirs"].get(p) == "output"]
        ins = [p for p in c.pins if p not in outs]
        n += 1
        if info["seq"] in ("ff", "latch", "icg"):
            kind = {"ff": "dff", "latch": "latch", "icg": "icg"}[info["seq"]]
            nl.cells[i] = Cell(c.name, kind, c.label, c.pins, outs or c.outs)
            continue
        funcs = {o: info["outs"][o] for o in outs if o in info["outs"]}
        named = _kind(c.label, list(c.pins))
        if named in ("tri", "delay", "muxn", "adder", "icg"):   # 전용 기호가 함수 나무보다 읽기 쉽다
            nl.cells[i] = Cell(c.name, named, c.label, c.pins, outs or c.outs)
            continue
        if not ins:
            nl.cells[i] = Cell(c.name, "tie", c.label, c.pins, outs)
            continue
        if len(funcs) == 1 and len(outs) == 1:
            f = next(iter(funcs.values()))
            k = kind_from_func(f, ins)
            try:
                used = {v.lower() for v in cellfunc.variables(cellfunc.parse_expr(f))}
            except (ValueError, IndexError):
                used = set()
            if {p.lower() for p in ins} - used:   # 함수에 안 나오는 입력(3상태 인에이블 등) → 상자
                k = "box"
            nl.cells[i] = Cell(c.name, k, c.label.upper() if k in ("box", "maj", "maji", "mux2i") else c.label, c.pins, outs, f, "liberty")
        elif len(outs) == 2 and ADDER.match(_base(c.label)):
            nl.cells[i] = Cell(c.name, "adder", c.label, c.pins, outs)
        else:
            nl.cells[i] = Cell(c.name, "box", c.label.upper(), c.pins, outs or c.outs)
    return n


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
                if not POWER.match(nm):  # 전원 포트(VPWR·VGND…)는 그리지 않는다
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
        im = re.match(r"^(\w+)\s*(?:#\s*\((?:[^()]|\([^()]*\))*\)\s*)?(\\\S+|\w+)?\s*(?:\[[^\]]*\])?\s*\((.*)\)$", stmt, re.S)
        if not im:
            nl.warnings.append(f"이해하지 못한 문장: {stmt[:80]}")
            continue
        ctype, name, args = im.group(1), (im.group(2) or f"{im.group(1)}_{len(nl.cells) + 1}").lstrip("\\"), im.group(3)
        if not args.strip() or PHYS.match(_base(ctype)):
            continue  # 연결 없는 셀·물리 전용 셀(DCAP·FILL·TAP 등)은 그리지 않는다
        if args.strip().startswith("."):
            pins = {}
            for pm in re.finditer(r"\.(\w+)\s*\(\s*((?:[^()]|\([^()]*\))*?)\s*\)", args):
                if pm.group(2) and not POWER.match(pm.group(1)):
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


def gate_symbol(kind: str, n_in: int, body_w: float | None = None,
                body_h: float | None = None, stubs_on: bool = True) -> tuple[ShapeSpec, list[tuple[float, float]], tuple[float, float]]:
    """기본 게이트 도형과 입력 핀들, 출력 핀 (비율 좌표). body_w·body_h로 크기를 정할 수 있다 (복합 게이트 안쪽용)."""
    invert = kind in ("nand", "nor", "xnor", "not")
    n_in = max(1, n_in)
    w = (body_w or GATE_W) + (2 * BUBBLE if invert else 0)
    h = body_h or (max(0.5, 0.18 * n_in + 0.14) if kind not in ("not", "buf") else 0.42)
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
    if stubs.rows and stubs_on:
        s.geoms.append(stubs)
    if invert:
        rx, ry = BUBBLE / w, BUBBLE / h
        s.geoms.append(Geom().ellipse(bw + rx, 0.5, rx, ry))
    return s, ins, (1.0, 0.5)


def _label(x, y, text, align=1, size=6.5, w=0.5, h=0.16) -> ShapeSpec:
    return ShapeSpec(x=x, y=y, w=w, h=h, text=text, fill=None, line=None, line_pt=None, font_pt=size,
                     text_align=align)


def box_symbol(title: str, left: list[tuple[str, str]], right: list[tuple[str, str]],
               top: list[tuple[str, str]], bottom: list[tuple[str, str]], clock: set[str],
               bubbles: set[str] = frozenset()):
    """핀 이름이 붙은 상자 (플립플롭·래치·일반 셀). 각 목록은 (핀 이름, 표시 이름).
    돌려주는 pins: 핀 이름 → 비율 좌표."""
    rows = max(len(left), len(right), 2)
    w = max(1.0, 0.075 * max([len(t) for t in title.split("\n")] + [0]) + 0.6)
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
                if pin in bubbles and side == "L":  # 낮은 쪽이 활성 (음 에지 클록·LN 래치 인에이블)
                    r = 0.035
                    pins[pin] = (-2 * r / w, ry)
                    body.geoms.append(Geom().ellipse(-r / w, ry, r / w, r / h))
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


def _wire_child(w: float, h: float, segs: list[list[tuple[float, float]]], dots=()) -> list[ShapeSpec]:
    """기호 안쪽 선 (인치 좌표 꺾은선들) → 자식 도형들."""
    g = Geom(fill=False)
    for pts in segs:
        g.move(pts[0][0] / w, pts[0][1] / h)
        for x, y in pts[1:]:
            g.to(x / w, y / h)
    out = [ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, fill=None, line_pt=1.0, geoms=[g])]
    for x, y in dots:
        r = 0.025
        out.append(ShapeSpec(x=x, y=y, w=2 * r, h=2 * r, fill="#000000", line="#000000", line_pt=0.5,
                             geoms=[Geom().ellipse(0.5, 0.5, 0.5, 0.5)]))
    return out


def _place(child: ShapeSpec, x0: float, cy: float) -> ShapeSpec:
    child.x, child.y = x0 + child.w / 2, cy
    return child


ICG_CLK = re.compile(r"^(cp|ck|clk|c|clkin|clk_in|clki)$", re.I)
ICG_TE = re.compile(r"^(te|se|sce|scan_en|test_en|tst)$", re.I)


def icg_symbol(label: str, ins: list[str], outs: list[str]):
    """통합 클록 게이트: (E | TE) → 래치(클록 반전일 때 통과) → AND(클록) → 게이트된 클록.
    CKLH 계열(하강 에지형)은 래치가 클록 높을 때 통과하고 OR로 합친다."""
    neg_type = bool(re.match(r"^cklh", _base(label)))
    clk = next((p for p in ins if ICG_CLK.match(p)), None)
    te = next((p for p in ins if ICG_TE.match(p)), None)
    en = [p for p in ins if p not in (clk, te)]
    w, h = 1.9, 1.15
    kids: list[ShapeSpec] = []
    segs: list[list[tuple[float, float]]] = []
    dots = []
    pins: dict[str, tuple[float, float]] = {}
    y_e, y_te, y_ck = 0.86, 0.66, 0.16
    lat_x, lat_w, lat_y0, lat_y1 = 0.72, 0.42, 0.5, 1.0   # 래치 상자 (인치)
    d_y, g_y, q_y = 0.86, 0.62, 0.74
    # 바깥 테두리 (점선) 과 이름
    frame = ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, fill="#FFFFFF", line_pt=0.75, dash=True,
                      geoms=[Geom().poly([(0, 0), (1, 0), (1, 1), (0, 1)])])
    kids.append(frame)
    kids.append(_label(0.32, h - 0.1, "ICG", 0, size=6, w=0.5))
    # 입력 쪽: 인에이블 (+테스트 인에이블 → OR)
    d_src = None
    if en and te:
        pins[en[0]] = (0.0, y_e / h)
        pins[te] = (0.0, y_te / h)
        og, o_in, _ = gate_symbol("or", 2, 0.3, 0.3)
        ocy = (y_e + y_te) / 2
        kids.append(_place(og, 0.25, ocy))
        for (rx, ry), py in zip(o_in, (y_e, y_te)):
            gy = ocy + (ry - 0.5) * 0.3
            bx = 0.25 + _back_x(ry, 0.2) * 0.3 + 0.005
            segs.append([(0.0, py), (0.14, py), (0.14, gy), (bx, gy)])
        d_src = (0.55, ocy)
    elif en:
        pins[en[0]] = (0.0, d_y / h)
        d_src = (0.0, d_y)
    for extra in en[1:]:
        pins[extra] = (0.0, 0.4 / h)
    if d_src:
        segs.append([d_src, (0.62, d_src[1]), (0.62, d_y), (lat_x, d_y)])
    # 래치
    lat = ShapeSpec(x=lat_x + lat_w / 2, y=(lat_y0 + lat_y1) / 2, w=lat_w, h=lat_y1 - lat_y0, text="LAT",
                    font_pt=5.5, line_pt=1.0, geoms=[Geom().poly([(0, 0), (1, 0), (1, 1), (0, 1)])])
    kids.append(lat)
    kids.append(_label(lat_x + 0.06, d_y, "D", 0, size=5, w=0.12, h=0.12))
    kids.append(_label(lat_x + 0.06 + (0.05 if not neg_type else 0), g_y, "G", 0, size=5, w=0.12, h=0.12))
    kids.append(_label(lat_x + lat_w - 0.06, q_y, "Q", 2, size=5, w=0.12, h=0.12))
    if not neg_type:  # 클록 낮을 때 통과: G 앞 반전 동그라미
        r = 0.035
        kids.append(ShapeSpec(x=lat_x - r, y=g_y, w=2 * r, h=2 * r, line_pt=1.0,
                              geoms=[Geom().ellipse(0.5, 0.5, 0.5, 0.5)]))
    # 클록: 래치 G 와 출력 게이트로 갈라진다
    gate_kind = "or" if neg_type else "and"
    ag, a_in, _ = gate_symbol(gate_kind, 2, 0.4, 0.36)
    ax, acy = 1.32, 0.42
    kids.append(_place(ag, ax, acy))
    top_y, bot_y = acy + (a_in[0][1] - 0.5) * 0.36, acy + (a_in[1][1] - 0.5) * 0.36
    bx_top = ax + (_back_x(a_in[0][1], 0.2) * 0.4 if gate_kind == "or" else 0) + 0.005
    bx_bot = ax + (_back_x(a_in[1][1], 0.2) * 0.4 if gate_kind == "or" else 0) + 0.005
    if clk:
        pins[clk] = (0.0, y_ck / h)
        g_end = lat_x - (0.07 if not neg_type else 0)
        segs.append([(0.0, y_ck), (1.2, y_ck), (1.2, bot_y), (bx_bot, bot_y)])
        segs.append([(0.5, y_ck), (0.5, g_y), (g_end, g_y)])
        dots.append((0.5, y_ck))
    segs.append([(lat_x + lat_w, q_y), (1.24, q_y), (1.24, top_y), (bx_top, top_y)])
    segs.append([(ax + 0.4, acy), (w, acy)])
    kids += _wire_child(w, h, segs, dots)
    for p, (rx, ry) in list(pins.items()):
        kids.append(_label(0.125, ry * h + 0.06, p, 0, size=5, w=0.3, h=0.12))
    for o in outs:
        pins[o] = (1.0, acy / h)
    group = ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None, children=kids)
    return group, pins


def _bubble(x: float, y: float, r: float = 0.04) -> ShapeSpec:
    return ShapeSpec(x=x, y=y, w=2 * r, h=2 * r, fill="#FFFFFF", line_pt=1.0,
                     geoms=[Geom().ellipse(0.5, 0.5, 0.5, 0.5)])


def tree_symbol(tree, outs: list[str], pin_map: dict[str, str]):
    """논리 함수 나무(입력이 한 번씩만 나오는 함수)를 게이트로 그린다.
    잎(입력)은 위→아래 한 줄씩, 게이트는 깊이별 열에, 반전 입력은 게이트 입구의 동그라미로."""
    pitch, top_m, x_lab = 0.2, 0.14, 0.3
    gw, colgap, rb = 0.4, 0.3, 0.04
    leaves = tree.leaves()
    h = len(leaves) * pitch + 2 * top_m
    lv: dict[int, int] = {}

    def level(nd) -> int:
        lv[id(nd)] = 0 if nd.op == "var" else 1 + max(level(k) for k in nd.kids)
        return lv[id(nd)]

    top = level(tree)
    colw = gw + 2 * BUBBLE + colgap
    pins: dict[str, tuple[float, float]] = {}
    kids_out: list[ShapeSpec] = []
    segs: list[list[tuple[float, float]]] = []
    y = h - top_m - pitch / 2
    out_at: dict[int, tuple[float, float]] = {}   # 노드 → 출력 끝 (x, y)
    for lf in leaves:
        pin = pin_map[lf.name]
        pins[pin] = (0.0, y / h)
        out_at[id(lf)] = (0.0, y)
        kids_out.append(_label(0.095, y + 0.06, pin, 0, size=5, w=0.3, h=0.12))
        y -= pitch

    def place(nd):
        if nd.op == "var":
            return
        for k in nd.kids:
            place(k)
        ys = [out_at[id(k)][1] for k in nd.kids]
        n = len(nd.kids)
        gh = max(0.32, (max(ys) - min(ys)) * (n + 1) / max(n - 1, 1)) if n > 1 else 0.32
        gh = min(gh, max(ys) - min(ys) + pitch * 0.95) if n > 1 else gh
        cy = (max(ys) + min(ys)) / 2
        kind = {"and": "nand", "or": "nor", "xor": "xnor"}[nd.op] if nd.inv else nd.op
        g, g_in, _ = gate_symbol(kind, n, gw, gh)
        gx = x_lab + 0.1 + (lv[id(nd)] - 1) * colw
        kids_out.append(_place(g, gx, cy))
        need = [i for i, k in enumerate(nd.kids)
                if abs(out_at[id(k)][1] - (cy + (g_in[i][1] - 0.5) * gh)) > 1e-6]
        order = sorted(need, key=lambda i: -abs(out_at[id(nd.kids[i])][1] - cy))
        rank = {i: r for r, i in enumerate(order)}
        for i, k in enumerate(nd.kids):
            sx, sy = out_at[id(k)]
            ty = cy + (g_in[i][1] - 0.5) * gh
            back = _back_x(g_in[i][1], 0.2) * gw if nd.op in ("or", "xor") else 0.0
            ex = gx + back + 0.005
            if k.op == "var" and k.inv:          # 반전 입력: 게이트 입구에 동그라미
                kids_out.append(_bubble(ex - rb, ty, rb))
                ex -= 2 * rb
            if i in rank:
                jx = gx - 0.08 - 2 * rb - 0.05 * (len(order) - 1 - rank[i])
                segs.append([(sx, sy), (jx, sy), (jx, ty), (ex, ty)])
            else:
                segs.append([(sx, sy), (ex, ty)])
        out_at[id(nd)] = (gx + g.w, cy)

    place(tree)
    w, oy = out_at[id(tree)]
    kids_out += _wire_child(w, h, segs)
    for o in outs:
        pins[o] = (1.0, oy / h)
    return ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None, children=kids_out), pins


TRI_EN = re.compile(r"^(oe|oen|oeb|oe_b|en|enb|en_b|e|tn|te|te_b|g|gn|ena|c)$", re.I)


def tri_symbol(label: str, ins: list[str], outs: list[str]):
    """3상태 버퍼·인버터: 삼각형 + 위쪽 인에이블 핀 (낮은 쪽 활성이면 동그라미)."""
    inv = bool(re.match(r"^(invt|tinv|einv|notif|ibufz)", _base(label)))
    en = next((p for p in ins if TRI_EN.match(p)), ins[-1] if len(ins) > 1 else None)
    data = [p for p in ins if p != en]
    spec, in_pts, out_pt = gate_symbol("not" if inv else "buf", max(1, len(data)))
    pins = dict(zip(data, in_pts))
    for o in outs:
        pins[o] = out_pt
    if en:
        low = en.lower() in ("oen", "oeb", "oe_b", "enb", "en_b", "tn", "te_b", "gn")
        r = 0.035
        y0 = 0.8 + (2 * r / spec.h if low else 0)      # 삼각형 윗변(x=0.4에서 y≈0.8)까지 내려오는 인에이블 선
        spec.geoms.append(Geom(fill=False).move(0.4, y0).to(0.4, 1.0))
        if low:
            spec.geoms.append(Geom().ellipse(0.4, 0.8 + r / spec.h, r / spec.w, r / spec.h))
        pins[en] = (0.4, 1.0)
    return spec, pins


def tie_symbol(label: str, outs: list[str]):
    """타이 셀: 출력마다 상수 1·0 상자."""
    b = _base(label)
    hi = bool(re.search(r"(h|hi|1)$", re.sub(r"_\d+$", "", b))) or "hi" in b
    right = [(o, o) for o in outs]
    title = "TIE\n" + ("1" if hi else "0") if len(outs) == 1 else "TIE"
    if len(outs) > 1:   # sky130 conb: HI·LO
        right = [(o, f"{o}={1 if re.match(r'^(hi|h|one|tieh)', o, re.I) else 0}") for o in outs]
    return box_symbol(title, [], right, [], [], set())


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
    elif c.kind == "tree" and c.func and (tp := _tree_for(c, ins)):
        spec, pts = tree_symbol(tp[0], c.outs, tp[1])
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    elif c.kind == "tri":
        spec, pts = tri_symbol(c.label, ins, c.outs)
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    elif c.kind == "delay" and len(ins) == 1:
        spec, in_pts, out_pt = gate_symbol("not" if re.search(r"inv", _base(c.label)) else "buf", 1)
        spec.children = [_label(0.24, spec.h / 2, "DLY", 1, size=5, w=0.3, h=0.12)]
        pts = {ins[0]: in_pts[0], **{o: out_pt for o in c.outs}}
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    elif c.kind == "tie" and not ins:
        spec, pts = tie_symbol(c.label, c.outs)
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    elif c.kind in ("maj", "maji", "mux2i", "muxn"):
        name = {"maj": "MAJ", "maji": "MAJ (inv)", "mux2i": "MUX2 (inv)"}.get(c.kind, "")
        title = f"{name}\n{c.label}" if name else c.label.upper()
        sel = [p for p in ins if re.match(r"^(s\d*|sel\d*)$", p, re.I)]
        spec, pts = box_symbol(title, [(p, p) for p in ins if p not in sel] + [(p, p) for p in sel],
                               [(p, p) for p in c.outs], [], [], set())
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    elif c.kind == "icg":
        spec, pts = icg_symbol(c.label, ins, c.outs)
        spec.text, spec.text_below, spec.font_pt = c.name, True, 7
    elif c.kind == "adder":
        fam = "HA" if re.match(r"^(ha|addh|hadd|halfadd)", _base(c.label)) else \
            "4:2" if re.match(r"^(cmpr|cmpe)", _base(c.label)) else "FA"
        carry_in = [p for p in ins if re.match(r"^(ci|cin|c|ici|cx)$", p, re.I)]
        left = [(p, p) for p in ins if p not in carry_in] + [(p, p) for p in carry_in]
        sums = [p for p in c.outs if re.match(r"^(s|sum|s\d|sn)$", p, re.I)]
        right = [(p, p) for p in sums] + [(p, p) for p in c.outs if p not in sums]
        spec, pts = box_symbol(f"Σ {fam}\n{c.label}", left, right, [], [], set())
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


def _tree_for(c: Cell, ins: list[str]):
    """셀 함수 → (게이트 나무, 함수 변수 → 핀 이름). 핀이 맞지 않으면 None."""
    try:
        tree = cellfunc.merge_xor(cellfunc.to_tree(cellfunc.parse_expr(c.func)))
    except (ValueError, IndexError, KeyError):
        return None
    by_low = {p.lower(): p for p in ins}
    names = [lf.name for lf in tree.leaves()]
    if len(names) != len(set(names)) or {n.lower() for n in names} != set(by_low):
        return None
    return tree, {n: by_low[n.lower()] for n in names}


HL_COLORS = {"common": "#7B3FA0", "launch": "#D62728", "capture": "#1F77B4", "data": "#2CA02C"}
HL_TINT = {"launch": "#FDECEC", "capture": "#E8F1FB"}
HL_NAMES = {"common": "공통 클록 경로 (뿌리 → 갈림점)", "launch": "보내는(launch) 클록 가지",
            "capture": "받는(capture) 클록 가지", "data": "데이터 경로"}


def _cellname(s: str) -> str:
    """rtlna 경로 항목 'name(type)' → name."""
    return re.sub(r"\([^()]*\)$", "", s.strip()).lstrip("\\")


def skew_highlight(rec: dict) -> dict:
    """rtlna skew --json 의 한 쌍 → build_page(highlight=...) 입력."""
    cap = rec.get("capture", "")
    creg, _, cpin = cap.rpartition("/") if "/" in cap else (cap, "", "")
    trunk = [_cellname(x) for x in rec.get("clock_root_path", [])]
    return {
        "trunk": trunk,
        "launch": [_cellname(x) for x in rec.get("launch_branch", [])],
        "capture": [_cellname(x) for x in rec.get("capture_branch", [])],
        "launch_reg": rec.get("launch", ""), "capture_reg": creg, "capture_pin": cpin,
        "common_point": rec.get("common_point") or "",
        "summary": (f"{rec.get('launch')} → {cap}   skew {rec.get('skew')} "
                    f"(launch {rec.get('launch_latency')} / capture {rec.get('capture_latency')}, "
                    f"{rec.get('launch_clock')}, {rec.get('launch_edge', '')}→{rec.get('capture_edge', '')})"),
        "flags": ", ".join(rec.get("flags") or []),
    }


def _recolor(spec: ShapeSpec, color: str, tint: str | None = None, width: float = 2.0):
    if spec.line is not None and spec.line_pt is not None:
        spec.line = color
        spec.line_pt = max(spec.line_pt, width)
    if tint and spec.fill == "#FFFFFF" and spec.text:
        spec.fill = tint
    for ch in spec.children:
        _recolor(ch, color, tint, width)


def build_page(nl: Netlist, page_name: str = "", label_nets: bool = False,
               highlight: dict | None = None) -> tuple[Page, dict]:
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
    conns_by_net: dict[str, list[ConnSpec]] = {}
    conns_by_pair: dict[tuple[str, str], list] = {}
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
                        data=[("넷", net)], line_pt=1.0)
        page.connect(conn)
        conns_by_net.setdefault(net, []).append(conn)
        conns_by_pair.setdefault((dkey, lkey), []).append((conn, lpin))
        expected.append((dn.spec.id, ln.spec.id, net))
        routes_by_net.setdefault(net, []).append(route)

    # 넷 이름은 넷마다 한 번만: 가장 긴 가로 구간을 가진 선에 붙인다 (갈래마다 붙이면 겹친다)
    if label_nets:
        def _longest_h(c):
            return max((abs(b[0] - a[0]) for a, b in zip(c.route, c.route[1:]) if abs(a[1] - b[1]) < 1e-6), default=0.0)
        for net, cs in conns_by_net.items():
            max(cs, key=_longest_h).text = net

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

    if highlight:
        warnings += _apply_highlight(nl, page, nodes, conns_by_pair, highlight, width, height)

    kinds: dict[str, int] = {}
    for c in nl.cells:
        kinds[c.label.upper()] = kinds.get(c.label.upper(), 0) + 1
    info = {"cells": len(nl.cells), "kinds": kinds, "inputs": len(nl.inputs), "outputs": len(nl.outputs),
            "nets": len(set(drivers) | set(loads)), "wires": len(plans), "feedback": len(back), "dots": dots,
            "columns": len(cols), "warnings": warnings, "expected": expected, "size": (page.width, page.height)}
    return page, info


def _apply_highlight(nl: Netlist, page: Page, nodes: dict, conns_by_pair: dict, hl: dict,
                     width: float, height: float) -> list[str]:
    """스큐 경로 강조: 공통 클록 경로·launch/capture 가지·데이터 경로 색칠, 갈림점 표시, 범례."""
    warn = []
    key = {}
    for k, nd in nodes.items():
        if k.startswith("cell:"):
            key[k[5:].split("#")[0]] = k
    cells = {c.name: c for c in nl.cells}

    def keys(names):
        out = []
        for n in names:
            if n in key:
                out.append(key[n])
            else:
                warn.append(f"강조할 셀 '{n}'이(가) 그림에 없습니다")
        return out

    trunk = keys(hl.get("trunk", []))
    lreg, creg = hl.get("launch_reg", ""), hl.get("capture_reg", "")
    chains = []
    # 클록 뿌리 포트: 첫 클록 셀(공통 경로가 없으면 각 가지의 첫 셀)로 들어가는 입력 포트
    first = trunk[0] if trunk else None
    root = None
    for (a, b), cs in conns_by_pair.items():
        if a.startswith("in:") and b in ([first] if first else keys(hl.get("launch", [])[:1] + hl.get("capture", [])[:1])):
            root = a
    head = ([root] if root else []) + trunk
    if head:
        chains.append(("common", head))
    tail = head[-1:] if head else []
    lb = keys(hl.get("launch", []))
    cb = keys(hl.get("capture", []))
    chains.append(("launch", tail + lb + keys([lreg] if lreg else [])))
    chains.append(("capture", tail + cb + keys([creg] if creg else [])))
    # 데이터 경로: launch 레지스터 출력 → (조합 셀) → capture 레지스터 핀, 가장 짧은 길
    if lreg in cells and creg in cells:
        sinks: dict[str, list[tuple[str, str]]] = {}
        for c in nl.cells:
            for p, n in c.pins.items():
                if p not in c.outs:
                    sinks.setdefault(n, []).append((c.name, p))
        start = cells[lreg]
        prev = {lreg: None}
        queue = [lreg]
        found = False
        while queue and not found:
            cur = queue.pop(0)
            c = cells[cur]
            if cur != lreg and c.kind in ("dff", "latch"):
                continue
            for o in c.outs:
                for nm, p in sinks.get(c.pins[o], []):
                    if nm == creg and (not hl.get("capture_pin") or p == hl["capture_pin"]):
                        prev[nm] = cur
                        found = True
                        break
                    if nm not in prev:
                        prev[nm] = cur
                        queue.append(nm)
                if found:
                    break
        if found:
            path, n = [], creg
            while n is not None:
                path.append(n)
                n = prev[n]
            chains.append(("data", keys(path[::-1])))
        del start
    marked = set()
    for role, chain in chains:
        col = HL_COLORS[role]
        for a, b in zip(chain, chain[1:]):
            for conn, lpin in conns_by_pair.get((a, b), []):
                if role == "data" and b == chain[-1] and hl.get("capture_pin") and lpin != hl["capture_pin"]:
                    continue
                if role in ("launch", "capture") and b == chain[-1] and b.startswith("cell:"):
                    c = cells.get(b[5:].split("#")[0])
                    if c and FLOP_ROLE.get(lpin.lower()) not in ("CLK", "EN") and c.kind in ("dff", "latch"):
                        continue   # 레지스터의 클록 핀으로 들어가는 선만
                conn.line, conn.line_pt = col, 2.25
        for k in chain:
            if k.startswith("cell:") and k not in marked and k not in (keys([lreg]) + keys([creg])):
                if role == "data" and k in (head + lb + cb):
                    continue
                _recolor(nodes[k].spec, col)
                marked.add(k)
    # 강조한 선은 맨 나중에 그려 같은 넷의 다른 갈래 선에 가려지지 않게
    page.conns.sort(key=lambda c: c.line != "#000000")
    for r, role in ((lreg, "launch"), (creg, "capture")):
        if r in key:
            _recolor(nodes[key[r]].spec, HL_COLORS[role], HL_TINT[role], 2.5)
    # 갈림점(공통점) 표시: 공통 경로 마지막 셀(또는 뿌리 포트)의 출력 핀 옆 동그라미 + 글자
    if tail:
        nd = nodes[tail[0]]
        out_pin = next((p for p, v in nd.pins.items() if v[1] >= 0.99), None)
        if out_pin:
            x, y = nd.pin_xy(out_pin)
            r = 0.09
            page.add(ShapeSpec(x=x + 0.12, y=y, w=2 * r, h=2 * r, fill="#FFB000", line="#7B3FA0", line_pt=1.5,
                               geoms=[Geom().ellipse(0.5, 0.5, 0.5, 0.5)],
                               data=[("강조", "공통점 (CPPR)"), ("넷", hl.get("common_point", ""))]))
            page.add(ShapeSpec(x=x + 0.12, y=y - 0.22, w=1.8, h=0.2, text=f"공통점 {hl.get('common_point', '')}",
                               fill=None, line=None, line_pt=None, font_pt=7, bold=True, text_color="#7B3FA0"))
    # 범례
    lines = [("", hl.get("summary", ""))] + ([("", "flags: " + hl["flags"])] if hl.get("flags") else [])
    lines += [(role, HL_NAMES[role]) for role, ch in chains if len(ch) > 1 or role == "data"]
    lw, lh = max(4.6, 0.06 * max(len(x) for _, x in lines) + 0.6), 0.26 * len(lines) + 0.5
    grow = lh + 0.25                      # 범례 자리: 페이지를 위로 늘리고 제목도 함께 올린다
    page.height = height + grow
    for s in page.shapes:
        if s.bold and s.text == nl.name and s.y > height - 0.5:
            s.y += grow
    lx, ly = min(width - lw / 2 - 0.3, 0.4 + 3.2 + lw / 2), height + lh / 2 + 0.05
    page.add(ShapeSpec(x=lx, y=ly, w=lw, h=lh, fill="#FFFFFF", line="#666666", line_pt=0.75,
                       geoms=[Geom().poly([(0, 0), (1, 0), (1, 1), (0, 1)])]))
    page.add(ShapeSpec(x=lx, y=ly + lh / 2 - 0.17, w=lw - 0.2, h=0.22, text="클록 스큐 경로", fill=None, line=None,
                       line_pt=None, font_pt=8, bold=True, text_align=0))
    yy = ly + lh / 2 - 0.45
    for role, text in lines:
        if role:
            page.add(ShapeSpec(x=lx - lw / 2 + 0.35, y=yy, w=0.4, h=0.02, fill=None, line=HL_COLORS[role], line_pt=3,
                               geoms=[Geom(fill=False).move(0, 0.5).to(1, 0.5)]))
        page.add(ShapeSpec(x=lx + (0.25 if role else 0), y=yy, w=lw - (0.75 if role else 0.25), h=0.22, text=text,
                           fill=None, line=None, line_pt=None, font_pt=7, text_align=0))
        yy -= 0.26
    return list(dict.fromkeys(warn))

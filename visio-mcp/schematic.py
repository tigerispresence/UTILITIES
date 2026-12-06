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
from collections import deque
import re
from dataclasses import dataclass, field, replace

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
    width: int = 1  # 비트 폭 (버스 기호)
    src: str = ""  # 소스 파일:줄
    consts: dict[str, str] = field(default_factory=dict)  # 상수가 들어가는 핀 → 값 (작은 꼬리표로 그림)
    params: dict = field(default_factory=dict)  # RTL 셀 정보 (op, cases, module …)
    link: str = ""  # 하위 모듈 페이지 이름 (INST)


@dataclass
class Netlist:
    name: str = "schematic"
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    cells: list[Cell] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    widths: dict[str, int] = field(default_factory=dict)  # 넷 → 비트 폭 (없으면 1)
    port_label: dict[str, str] = field(default_factory=dict)  # 포트 넷 → 보이는 이름
    offin: dict[str, list[str]] = field(default_factory=dict)  # 다른 페이지에서 오는 넷 → 그 페이지들
    offout: dict[str, list[str]] = field(default_factory=dict)  # 다른 페이지로 가는 넷 → 그 페이지들
    meta: dict = field(default_factory=dict)  # 설계·모듈·인스턴스·소스 파일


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
            nl.cells[i] = replace(c, kind=kind, outs=outs or c.outs, func="", func_src="")
            continue
        funcs = {o: info["outs"][o] for o in outs if o in info["outs"]}
        named = _kind(c.label, list(c.pins))
        if named in ("tri", "delay", "muxn", "adder", "icg"):   # 전용 기호가 함수 나무보다 읽기 쉽다
            nl.cells[i] = replace(c, kind=named, outs=outs or c.outs, func="", func_src="")
            continue
        if not ins:
            nl.cells[i] = replace(c, kind="tie", outs=outs, func="", func_src="")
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
            nl.cells[i] = replace(c, kind=k, label=c.label.upper() if k in ("box", "maj", "maji", "mux2i") else c.label, outs=outs, func=f, func_src="liberty")
        elif len(outs) == 2 and ADDER.match(_base(c.label)):
            nl.cells[i] = replace(c, kind="adder", outs=outs, func="", func_src="")
        else:
            nl.cells[i] = replace(c, kind="box", label=c.label.upper(), outs=outs or c.outs, func="", func_src="")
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


MODULE_RX = re.compile(r"\bmodule\s+(\w+)\s*(?:#\s*\((?:[^()]|\([^()]*\))*\)\s*)?(?:\((.*?)\))?\s*;(.*?)\bendmodule", re.S)


def strip_comments(text: str) -> str:
    """// 와 /* */ 주석을 지운다 (한 번 훑기, 닫히지 않은 주석이 많아도 선형)."""
    out, i, n = [], 0, len(text)
    while i < n:
        a, b = text.find("//", i), text.find("/*", i)
        if a < 0 and b < 0:
            out.append(text[i:])
            break
        if b < 0 or (0 <= a < b):
            out.append(text[i:a])
            nl = text.find("\n", a)
            i = n if nl < 0 else nl
        else:
            out.append(text[i:b])
            e = text.find("*/", b + 2)
            i = n if e < 0 else e + 2
    return "".join(out)


def parse_verilog(text: str, top: str = "") -> Netlist:
    src = strip_comments(text)
    m = None
    for head in re.finditer(r"\bmodule\s+(\w+)", src):   # 모듈 머리만 찾고, 고른 모듈 하나에만 정규식을 쓴다 (선형)
        if top and head.group(1) != top:
            continue
        end = src.find("endmodule", head.end())
        if end >= 0:
            m = MODULE_RX.match(src[head.start():end + len("endmodule")])
        break
    if not m:
        if top:
            raise ValueError(f"Verilog에서 모듈 '{top}'을(를) 찾지 못했습니다.")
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


def parse(text: str, top: str = "") -> Netlist:
    t = text.strip()
    if not t:
        raise ValueError("넷리스트가 비어 있습니다.")
    try:
        return parse_json(t) if t.startswith("{") else parse_verilog(t, top)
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
               bubbles: set[str] = frozenset(), title_top: bool = False):
    """핀 이름이 붙은 상자 (플립플롭·래치·일반 셀). 각 목록은 (핀 이름, 표시 이름).
    돌려주는 pins: 핀 이름 → 비율 좌표."""
    rows = max(len(left), len(right), 2)
    title_w = max([text_w(t, 7) for t in title.split("\n")] + [0.0])
    lw = max([text_w(sh, 6.5) + 0.14 for _, sh in left] + [0.0]) + (0.08 if clock & {p for p, _ in left} else 0.0)
    rw = max([text_w(sh, 6.5) + 0.14 for _, sh in right] + [0.0])
    n_title = title.count("\n") + 1 if title else 0
    if title_top:
        # 이름은 위쪽 띠, 핀 이름은 그 아래 줄들 → 폭 = max(이름, 왼쪽+오른쪽 핀 이름)
        w = max(1.0, title_w + 0.3, lw + rw + 0.12 + 0.2)
        band = 0.16 * n_title + 0.12
        h = max(0.8, 0.24 * rows + 0.2 + band)
    else:
        w = max(1.0, title_w + 0.6, lw + rw + 0.12 + title_w + 0.2 if (left or right) else 0)
        band = 0.0
        h = max(0.8, 0.24 * rows + 0.3)
    body = ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, text=title, font_pt=7, line_pt=1.25, valign=0 if title_top else 1)
    g = Geom().poly([(0, 0), (1, 0), (1, 1), (0, 1)])
    body.geoms.append(g)
    group = ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None, children=[body])
    pins: dict[str, tuple[float, float]] = {}

    def place(items, side):
        n = len(items)
        for i, (pin, shown) in enumerate(items):
            if side in ("L", "R"):
                ry = 1 - (i + 1) / (n + 1)
                if title_top:      # 위쪽 이름 띠 아래로만 핀을 둔다
                    ry = (1 - band / h) * (1 - (i + 1) / (n + 1))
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
                lab_w = text_w(shown, 6.5) + 0.14          # 글자 폭만큼 (상자 폭은 위에서 양쪽 합으로 잡았다)
                lx = lx - 0.25 + lab_w / 2 if side == "L" else lx + 0.25 - lab_w / 2
                group.children.append(_label(lx, ry * h, shown, 0 if side == "L" else 2, w=lab_w))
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

    level(tree)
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

# ---------------------------------------------------------------- RTL 기호 (버스 단위)

CLOCK_COLOR = "#1F5FBF"
RESET_COLOR = "#B0302A"
UNKNOWN_COLOR = "#D01010"       # 구동 없음·방향 모름 (그림 불완전)
BBOX_COLOR = "#C06000"          # 정의 없는 모듈(블랙박스)
CDC_COLOR = "#B000B0"           # 클록 도메인을 넘는 선
DOMAIN_COLORS = ["#1F5FBF", "#0A8A3A", "#C07000", "#7A3FC0", "#008C9E", "#9E5A00", "#C0307A", "#4A6A00"]
OFFPAGE_FILL = "#FFF4D6"
INST_FILL = "#EAF2FB"
BUS_PT = 2.25
OP_SYMBOL = {"ADD": "+", "SUB": "-", "MUL": "×", "SHIFT": "<<", "CMP": "<", "EQ": "=="}
REDUCE_KIND = {"&": "and", "|": "or", "^": "xor", "~&": "nand", "~|": "nor", "~^": "xnor", "^~": "xnor"}
GATE_OF = {"AND": "and", "OR": "or", "XOR": "xor", "XNOR": "xnor", "NOT": "not", "BUF": "buf"}


def short(text: str, n: int) -> str:
    text = str(text)
    return text if len(text) <= n else text[:max(1, n - 1)] + "…"


def text_w(text: str, pt: float = 7) -> float:
    """글자 폭 대략 (인치). 한글·전각은 두 배."""
    units = sum(2 if ord(ch) > 0x2E80 else 1 for ch in str(text))
    return units * pt * 0.55 / 72 + 0.08


def bits_label(w: int) -> str:
    return f"[{w - 1}:0]" if w > 1 else ""


def reg_symbol(c: Cell):
    """레지스터: D·E·RV 왼쪽, 클록 삼각형(하강 에지면 동그라미), 리셋 R 왼쪽 아래, Q 오른쪽. 폭은 [n-1:0]."""
    order = {"D": 0, "E": 1, "RV": 2, "CK": 8, "R": 9, "G": 8}
    ins = [p for p in c.pins if p not in c.outs]
    left = sorted(ins, key=lambda p: (order.get(p, 5), ins.index(p)))
    base = "LATCH" if c.kind == "rlatch" else "REG"
    title = f"{base}\n{bits_label(c.width)}" if c.width > 1 else base
    clock = {p for p in ins if p == "CK"}
    bubbles = {p for p in clock if str(c.params.get("edge", "")).lower() == "neg"}
    return box_symbol(title, [(p, p) for p in left], [(p, p) for p in c.outs], [], [], clock, bubbles)


def _cut_prefix(items: list[str]) -> tuple[str, list[str]]:
    """여러 글자에 공통인 앞부분(밑줄·점 경계까지)을 뗀다: ADDR_MGR_ACTIVE, ADDR_MGR_DESC → ('ADDR_MGR_', [ACTIVE, DESC])."""
    if len(items) < 2:
        return "", items
    pre = items[0]
    for t in items[1:]:
        k = 0
        while k < min(len(pre), len(t)) and pre[k] == t[k]:
            k += 1
        pre = pre[:k]
    cut = max(pre.rfind("_"), pre.rfind("."), pre.rfind("::"))
    if cut < 2:
        return "", items
    pre = pre[:cut + 1]
    if any(len(t) <= len(pre) for t in items):
        return "", items
    return pre, [t[len(pre):] for t in items]


def distinct_labels(items: list[str], n: int = 16) -> list[str]:
    """MUX 입력(case 값) 글자를 서로 구별되게 줄인다. 이름들에 공통인 앞부분(ADDR_MGR_)은 '…'로 바꾸고, 그래도
    n자보다 길면 자르되, 잘린 글자가 서로 같아지면 끝부분(서로 다른 쪽)을 남긴다. 원래 글자는 도형 데이터('경우')에."""
    items = [str(x) for x in items]

    def toks(t: str) -> list[str]:
        return re.split(r"\s*,\s*", t) if "," in t and not t.startswith(("{", "(")) else [t]
    names = sorted({x for t in items for x in toks(t) if re.match(r"^[A-Za-z_]", x) and x != "default"})
    cnt: dict[str, int] = {}
    for x in names:                      # 밑줄 경계 앞부분마다 몇 이름이 나누는지
        for m in re.finditer(r"_", x):
            if 3 <= m.end() < len(x):
                cnt[x[:m.end()]] = cnt.get(x[:m.end()], 0) + 1
    pre = max((k for k, v in cnt.items() if v >= 2), key=lambda k: (len(k) * cnt[k], len(k)), default="")
    mark = "" if pre and cnt.get(pre, 0) == len(names) else "…"     # 모든 이름이 같은 앞부분이면 표시 없이 뗀다
    full = []
    for t in items:
        parts = [(mark + x[len(pre):]) if pre and x.startswith(pre) and len(x) > len(pre) else x for x in toks(t)]
        full.append(",".join(parts))
    out = [t if len(t) <= n else t[:n - 1] + "…" for t in full]
    if len(set(out)) < len(out):
        out = [t if len(t) <= n else "…" + t[-(n - 1):] for t in full]
    return out


def rmux_symbol(c: Cell):
    """n:1 MUX 사다리꼴: 넓은 쪽(왼쪽)에 입력, 좁아지는 아래 변에 선택 S, 오른쪽에 출력."""
    sel = [p for p in c.pins if p not in c.outs and p.upper().startswith("S")]
    data = [p for p in c.pins if p not in c.outs and p not in sel]
    cases = c.params.get("cases") if isinstance(c.params.get("cases"), list) else []
    full = []
    for i, p in enumerate(data):
        full.append(str(cases[i]) if i < len(cases) and cases[i] is not None else (p[1:] if re.fullmatch(r"D\d+", p) else p))
    labels = distinct_labels(full, 16)
    n = max(2, len(data))
    h = max(0.62, 0.24 * n + 0.2)
    lw = max([text_w(x, 6) for x in labels] + [0.2])
    w = max(0.6, lw + 0.3)
    slant = min(0.2, 0.3 / h)
    body = ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, line_pt=1.25)
    body.geoms.append(Geom().poly([(0, 0), (1, slant), (1, 1 - slant), (0, 1)]))
    kids = [body]
    pins: dict[str, tuple[float, float]] = {}
    for i, (p, lab) in enumerate(zip(data, labels)):
        ry = 1 - (i + 1) / (len(data) + 1)
        pins[p] = (0.0, ry)
        kids.append(_label(0.05 + lw / 2, ry * h, lab, 0, size=6, w=lw))
    if str(c.params.get("op", "")) == "index":
        kids.append(_label(w * 0.62, h / 2, "[ ]", 1, size=7, w=0.3))
    for k, p in enumerate(sel):
        rx = min(0.85, 0.5 + 0.18 * k)
        pins[p] = (rx, slant * rx)       # 아래 비스듬한 변 위
    for o in c.outs:
        pins[o] = (1.0, 0.5)
    return ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None, children=kids), pins


def op_symbol(c: Cell):
    """산술·비교 연산 블록: 동그라미 안에 연산 기호 (+ – × < == …), 입력 A·B 왼쪽, 출력 오른쪽."""
    op = str(c.params.get("op") or OP_SYMBOL.get(c.label, c.label))
    if c.label in ("ADD", "SUB", "MUL") and op in ("+", "-"):
        op = {"+": "+", "-": "–"}[op]
    if op == "neg":
        op = "–"
    if op == "*":
        op = "×"
    ins = [p for p in c.pins if p not in c.outs]
    d = 0.56 if len(op) <= 2 else 0.7
    w, h = d, max(d, 0.22 * len(ins) + 0.12)
    body = ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, line_pt=1.25, text=op, font_pt=11 if len(op) <= 2 else 8, bold=True)
    body.geoms.append(Geom().ellipse(0.5, 0.5, 0.5, 0.5))
    kids = [body]
    pins: dict[str, tuple[float, float]] = {}
    stubs = Geom(fill=False)
    for i, p in enumerate(ins):
        ry = 1 - (i + 1) / (len(ins) + 1)
        dy = ry - 0.5
        ex = 0.5 - (max(0.0, 0.25 - dy * dy)) ** 0.5
        pins[p] = (0.0, ry)
        if ex > 0.01:
            stubs.move(0, ry).to(ex, ry)
    if stubs.rows:
        kids.append(ShapeSpec(x=w / 2, y=h / 2, w=w, h=h, fill=None, line_pt=1.0, geoms=[stubs]))
    for o in c.outs:
        pins[o] = (1.0, 0.5)
    return ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None, children=kids), pins


def ripper_symbol(c: Cell):
    """버스 리퍼 (CONCAT·SPLIT·자르기): 굵은 막대에 가지, 가지마다 비트 범위 글자."""
    ins = [p for p in c.pins if p not in c.outs]
    labels = c.params.get("labels", {}) if isinstance(c.params.get("labels"), dict) else {}
    labels = {k: str(v).replace("$", "") for k, v in labels.items()}     # 도구가 만든 '$' 이름은 보이지 않게
    # 글자 폭은 넉넉히(+10 %, 여백 0) 잡고, 입력 쪽 글자는 막대 왼쪽에 오른쪽 맞춤, 출력 쪽은 막대 오른쪽에 왼쪽 맞춤
    # → 글자가 막대를 넘지 않는다 (Visio 기본 글자 여백 4pt 때문에 넘치던 것)
    lw_ = lambda t: text_w(t, 5.5) * 1.1 + 0.04 if t else 0.0  # noqa: E731
    lin = max([lw_(labels.get(p, "")) for p in ins] + [0.12]) if len(ins) > 1 else 0.12
    lout = max([lw_(labels.get(p, "")) for p in c.outs] + [0.12]) if len(c.outs) > 1 or len(ins) == 1 else 0.12
    n = max(len(ins), len(c.outs), 1)
    h = max(0.4, 0.22 * n + 0.12)
    bar_x, bar_w = lin + 0.04, 0.07
    w = bar_x + bar_w + lout + 0.07
    kids = [ShapeSpec(x=bar_x + bar_w / 2, y=h / 2, w=bar_w, h=h, fill="#000000", line="#000000", line_pt=0.5,
                      geoms=[Geom().poly([(0, 0), (1, 0), (1, 1), (0, 1)])])]
    segs = []
    pins: dict[str, tuple[float, float]] = {}
    for side, plist in (("L", ins), ("R", c.outs)):
        for i, p in enumerate(plist):
            ry = 1 - (i + 1) / (len(plist) + 1)
            y = ry * h
            if side == "L":
                pins[p] = (0.0, ry)
                segs.append([(0.0, y), (bar_x, y)])
                if labels.get(p):
                    lab = _label((lin - 0.02) / 2, y + 0.07, labels[p], 2, size=5.5, w=lin - 0.02, h=0.12)
                    lab.text_margin = (0.0, 0.0)
                    kids.append(lab)
            else:
                pins[p] = (1.0, ry)
                segs.append([(bar_x + bar_w, y), (w, y)])
                if labels.get(p):
                    lab = _label(bar_x + bar_w + 0.03 + lout / 2, y + 0.07, labels[p], 0, size=5.5, w=lout, h=0.12)
                    lab.text_margin = (0.0, 0.0)
                    kids.append(lab)
    kids += _wire_child(w, h, segs)
    return ShapeSpec(w=w, h=h, fill=None, line=None, line_pt=None, children=kids), pins


def tag_symbol(text: str, point_right: bool = True, color: str = "#000000", fill: str = "#FFFFFF",
               dashed: bool = False, double: bool = False, size: float = 6):
    """작은 꼬리표 (상수·클록/리셋 깃발·다른 페이지 연결): 한쪽이 뾰족한 오각형."""
    pad = 0.12 * (2 if double else 1)            # 뾰족한 끝(겹이면 두 겹) 만큼 더 넓혀 글자를 가리지 않게
    w = max(0.32, text_w(text, size) + 0.16 + pad)
    h = 0.2 if size <= 6.5 else 0.26
    s = ShapeSpec(w=w, h=h, text=text, font_pt=size, line=color, text_color=color, fill=fill, line_pt=0.9, dash=dashed)
    tip = min(0.12 / w, 0.3)
    s.text_margin = (0.04, pad + 0.02) if point_right else (pad + 0.02, 0.04)   # (왼쪽, 오른쪽) 글자 여백
    if point_right:
        s.geoms.append(Geom().poly([(0, 0), (1 - tip, 0), (1, 0.5), (1 - tip, 1), (0, 1)]))
        if double:
            s.geoms.append(Geom(fill=False).move(1 - 2 * tip, 0).to(1 - tip, 0.5).to(1 - 2 * tip, 1))
        pin = (1.0, 0.5)
    else:
        s.geoms.append(Geom().poly([(tip, 0), (1, 0), (1, 1), (tip, 1), (0, 0.5)]))
        if double:
            s.geoms.append(Geom(fill=False).move(2 * tip, 0).to(tip, 0.5).to(2 * tip, 1))
        pin = (0.0, 0.5)
    s.pins = [pin]
    return s, pin


def const_text(value, width: int = 1) -> str:
    """상수 꼬리표 글자: rtlna 값('0, 8'hFF, 1'b1 …)을 그대로, 비어 있으면 폭과 함께 '?'."""
    v = str(value or "").strip()
    if not v:
        return f"{width}'h?" if width > 1 else "?"
    return v


def inst_symbol(c: Cell):
    """하위 모듈 인스턴스: 모듈·인스턴스 이름은 상자 위쪽 띠에, 입력(·양방향) 왼쪽, 출력 오른쪽 핀 이름. 상자 폭은
    양쪽 핀 이름 폭 + 가운데 여백, 이름 띠 폭 중 큰 값 → 글자가 서로 겹치지 않는다. 겹테두리."""
    ins = [p for p in c.pins if p not in c.outs]
    title = f"{short(c.params.get('module', c.label), 40)}\n{short(c.name, 40)}"
    spec, pts = box_symbol(title, [(p, short(p, 32)) for p in ins], [(p, short(p, 32)) for p in c.outs], [], [], set(),
                           title_top=True)
    body = spec.children[0]
    body.fill = INST_FILL
    body.geoms.append(Geom(fill=False).poly([(0.03, 0.03), (0.97, 0.03), (0.97, 0.97), (0.03, 0.97)]))
    return spec, pts


def bbox_symbol(c: Cell):
    """정의를 찾지 못한 모듈(블랙박스): 주황 점선 상자, 제목 '? 모듈', 추측한 핀은 이름 뒤에 '?'."""
    ins = [p for p in c.pins if p not in c.outs]
    guessed = set(c.params.get("guessed", []))
    show = lambda p: short(p, 30) + (" ?" if p in guessed else "")  # noqa: E731
    title = f"? {short(c.params.get('module', c.label), 36)}\n(정의 없음)"
    spec, pts = box_symbol(title, [(p, show(p)) for p in ins], [(p, show(p)) for p in c.outs], [], [], set(),
                           title_top=True)
    body = spec.children[0]
    body.fill, body.line, body.dash, body.text_color = "#FFF3E6", BBOX_COLOR, True, BBOX_COLOR
    return spec, pts


def _rtl_node_spec(c: Cell):
    """RTL 셀 종류 → (도형, 핀 좌표). 해당 없으면 None."""
    ins = [p for p in c.pins if p not in c.outs]
    if c.kind in ("reg", "rlatch"):
        return reg_symbol(c)
    if c.kind == "rmux":
        return rmux_symbol(c)
    if c.kind == "op":
        return op_symbol(c)
    if c.kind == "ripper":
        return ripper_symbol(c)
    if c.kind == "inst":
        return inst_symbol(c)
    if c.kind == "const":
        lit = const_text(c.params.get("value", ""), c.width)
        spec, pin = tag_symbol(short(lit, 16), True, "#444444", "#F4F4F4", size=6)
        return spec, {o: pin for o in c.outs}
    if c.kind == "bbox":
        return bbox_symbol(c)
    if c.kind == "logic":
        op = str(c.params.get("op", "")) or "LOGIC"
        name = {"function": f"{c.params.get('function', 'f')}()", "inside": "inside", "expression": "식",
                "index_write": "[S] ← D", "loop_index": "루프 인덱스", "bitmap": f"⇄ {c.params.get('function', '비트 재배열')}"}.get(op, op)
        title = short(name, 18) + (f"\n{bits_label(c.width)}" if c.width > 1 else "")
        return box_symbol(title, [(p, p) for p in ins], [(p, p) for p in c.outs], [], [], set())
    return None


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


RTL_KINDS = ("reg", "rlatch", "rmux", "op", "ripper", "inst", "const", "logic", "bbox")


def _cell_node(c: Cell) -> Node:
    ins = [p for p in c.pins if p not in c.outs]
    if c.kind == "const":
        spec, pts = _rtl_node_spec(c)          # 꼬리표 글자 = 상숫값 (이름은 도형 데이터에)
    elif c.kind in RTL_KINDS:
        spec, pts = _rtl_node_spec(c)
        # 도구가 만든 '$' 이름은 보이는 글자에서 뺀다 (원래 이름은 도형 데이터에 남는다)
        spec.text, spec.text_below, spec.font_pt = c.name.replace("$", ""), True, 7
    elif c.kind in PRIMS:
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
    def shown(p):
        return f"{p}={c.consts[p]}" if p in c.consts else f"{p}={c.pins[p]}"
    spec.data = [("셀", c.label), ("이름", c.name),
                 ("핀", ", ".join(shown(p) for p in c.pins if p not in c.outs) + " → " +
                  ", ".join(shown(p) for p in c.outs))]
    if c.width > 1:
        spec.data.append(("폭", str(c.width)))
    if c.src:
        spec.data.append(("소스", c.src))
    if c.kind == "const":
        spec.data.append(("값", const_text(c.params.get("value", ""), c.width)))
    if c.kind == "bbox":
        spec.data.append(("블랙박스", "정의 없음 — 핀 방향 추측: " + ", ".join(
            f"{p}={'출력' if p in c.outs else '입력'}" for p in c.params.get("guessed", [])) if c.params.get("guessed")
            else "정의 없음"))
    if c.params.get("folded"):
        spec.data.append(("비트 셀 합침", str(c.params.get("folded"))))
    if c.kind == "rmux" and isinstance(c.params.get("cases"), list) and c.params["cases"]:
        data_pins = [p for p in c.pins if p not in c.outs and not p.upper().startswith("S")]
        spec.data.append(("경우", short(" | ".join(f"{p}: {v}" for p, v in zip(data_pins, c.params["cases"])), 400)))
    for k in ("op", "module", "reset_value", "edge", "function", "cell", "map"):
        if c.params.get(k) not in (None, "", [], {}):
            spec.data.append((k, short(str(c.params[k]), 120)))
    if c.link:
        spec.links = [(f"하위 모듈 {c.params.get('module', '')} 보기", c.link)]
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


CLOCK_ROLES = ("CLK",)
RESET_ROLES = ("R", "S")
BAND_H = 1.45        # 아래 띠: 범례 + 제목 칸
HEADER_H = 0.55      # 위 띠: 페이지 제목·링크


def _pin_role(c: Cell, pin: str) -> str:
    """순차 셀의 클록·리셋 핀이면 'clock'/'reset' (깃발로 그릴 후보)."""
    if c.kind in ("reg", "rlatch"):
        if pin in ("CK", "G"):
            return "clock"
        if pin == "R":
            return "reset"
        return ""
    if c.kind in ("dff", "latch"):
        role = FLOP_ROLE.get(pin.lower(), "")
        if role in ("CLK", "EN") and (c.kind == "dff" or role == "EN"):
            return "clock"
        if role in ("R", "S"):
            return "reset"
        return ""
    if c.kind == "icg" and ICG_CLK.match(pin):
        return "clock"
    return ""


LABEL_W = 1.5     # 셀 이름표 한 줄 최대 폭 (넘으면 두 줄)


def wrap_name(text: str, width: float) -> str:
    """긴 셀 이름을 '/' '_' '.' 자리에서 두 줄로 (그래도 길면 줄임). 열이 이름 때문에 넓어지지 않게."""
    if text_w(text, 7) <= width:
        return text
    per = max(8, int((width - 0.08) / (7 * 0.55 / 72)))
    cut = max((text.rfind(ch, 0, per) for ch in "/_.["), default=-1)
    if cut < per // 3:
        cut = per - 1
    first, rest = text[:cut + 1], text[cut + 1:]
    return first + "\n" + short(rest, per)


def _reorder_rippers(nl: Netlist, nodes: dict) -> bool:
    """시험 배치의 높이로 리퍼 가지 순서를 정한다 (위로 가는 선이 위쪽 가지로) → 리퍼 앞뒤 교차가 준다."""
    ys: dict[str, list[float]] = {}
    for key, nd in nodes.items():
        c = None
        if key.startswith("cell:"):
            c = next((x for x in nl.cells if x.name == key[5:].split("#")[0]), None)
        if c is not None:
            for p, n in c.pins.items():
                if n and p in nd.pins:
                    ys.setdefault(n, []).append(nd.pin_xy(p)[1])
        elif ":" in key:
            n = key.split(":", 1)[1]
            ys.setdefault(n, []).append(nd.y)
    changed = False
    for c in nl.cells:
        if c.kind != "ripper":
            continue
        ins = [p for p in c.pins if p not in c.outs]
        side = c.outs if len(c.outs) > 1 else ins if len(ins) > 1 else []
        if len(side) < 2:
            continue

        def far_y(p):
            n = c.pins[p]
            vals = [y for y in ys.get(n, [])]
            mine = nodes.get(f"cell:{c.name}")
            if mine is not None and p in mine.pins:
                own = mine.pin_xy(p)[1]
                vals = [y for y in vals if abs(y - own) > 1e-6] or vals
            return -(sum(vals) / len(vals)) if vals else 0.0
        order = sorted(side, key=far_y)
        if order != side:
            others = [p for p in c.pins if p not in side]
            c.pins = {p: c.pins[p] for p in (others + order if side is c.outs else order + others)}
            if side is c.outs:
                c.outs = order
            changed = True
    return changed


def build_page(nl: Netlist, page_name: str = "", label_nets: bool = False,
               highlight: dict | None = None, route_clocks: bool = True,
               budget=None, links: dict | None = None, probe: bool = True) -> tuple[Page, dict]:
    """넷리스트 한 장 → Visio 페이지 하나. links: {'page_no': {페이지 이름: 번호}, 'driver_page': {넷: 페이지}}."""
    from layout import Budget, LEdge, LNode, finish, layout
    budget = budget or Budget(60.0)
    links = links or {}
    if probe and any(c.kind == "ripper" for c in nl.cells):
        _, pinfo = build_page(nl, page_name, label_nets, None, route_clocks, budget, links, probe=False)
        _reorder_rippers(nl, pinfo["nodes"])
    warnings = list(nl.warnings)
    nodes: dict[str, Node] = {}
    cell_of: dict[str, Cell] = {}

    display = links.get("display", {})

    def _disp(net: str) -> str:
        import rtlview
        return rtlview.display_of(net, display)
    clock_colors = links.get("clock_colors", {})
    cdc = links.get("cdc", {})

    def add_port(key, name, is_input, dashed=False, data=None, unknown=False):
        label = nl.port_label.get(key, _disp(name))
        if unknown:
            label = "? " + label
        spec, pin = port_symbol(label, is_input, dashed)
        if unknown:   # 구동 없음: 빨간 점선 + "?" (그림이 불완전하다는 표시)
            spec.line, spec.text_color = UNKNOWN_COLOR, UNKNOWN_COLOR
        spec.data = data or [("포트", "입력" if is_input else "출력"), ("이름", label)]
        if nl.widths.get(name, 1) > 1:
            spec.data.append(("폭", str(nl.widths[name])))
        spec.data.append(("넷", name))
        spec.pins = [pin]
        nodes[key] = Node(key, "in" if is_input else "out", spec, {("OUT" if is_input else "IN"): (0, *pin)}, name)

    def add_off(key, net, pages, incoming):
        # 꼬리표 이름: 문서 전체에서 넷마다 하나, 서로 다르게 (drawing.Namer). 없으면 표시 이름.
        shown = links["tag_name"](net) if callable(links.get("tag_name")) else short(_disp(net), 28)
        arrow = "◀" if incoming else "▶"
        if pages and str(pages[0]).startswith("§"):
            # 페이지 번호는 문서를 다 나눈 뒤에 정해진다: 자리 표시(§…§)를 두고 나중에 바꾼다. 폭은 가장 긴 경우로.
            tok = str(pages[0])[1:-1]
            spec, pin = tag_symbol(f"{shown} {arrow} p000, p000–p000 …", bool(incoming), "#7A5200", OFFPAGE_FILL,
                                   double=True, size=6.5)
            spec.text = f"{shown} {arrow} §p{tok}§"
            spec.data = [("다른 페이지", "들어옴" if incoming else "나감"), ("넷", net), ("페이지", f"§a{tok}§")]
            spec.links = [(f"{shown} 페이지로 가기", f"§n{tok}§")]
        elif not pages:      # 부분 그림(스큐 경로 등): 이 문서에 그리지 않은 쪽
            spec, pin = tag_symbol(f"{shown} {arrow} 범위 밖", bool(incoming), "#7A5200", OFFPAGE_FILL, double=True,
                                   size=6.5)
            spec.data = [("다른 페이지", "범위 밖 (그리지 않음)"), ("넷", net)]
        else:
            tgt = ", ".join(f"p{links.get('page_no', {}).get(p, '?')}" for p in pages[:3]) + (" …" if len(pages) > 3 else "")
            spec, pin = tag_symbol(f"{shown} {arrow} {tgt}", bool(incoming), "#7A5200", OFFPAGE_FILL, double=True, size=6.5)
            spec.data = [("다른 페이지", "들어옴" if incoming else "나감"), ("넷", net), ("페이지", ", ".join(pages))]
            spec.links = [(f"{p} 로 가기", p) for p in pages[:8]]
        if net != shown:
            spec.data.append(("표시 이름", shown))
        nodes[key] = Node(key, "in" if incoming else "out", spec, {("OUT" if incoming else "IN"): (0, *pin)}, net)

    for name in nl.inputs:
        add_port(f"in:{name}", name, True)
    for net, pages in nl.offin.items():
        add_off(f"oi:{net}", net, pages, True)
    for c in nl.cells:
        key = f"cell:{c.name}"
        if key in nodes:
            warnings.append(f"셀 이름 중복: {c.name}")
            key += f"#{len(nodes)}"
        nodes[key] = _cell_node(c)
        nodes[key].key = key
        cell_of[key] = c
    for name in nl.outputs:
        add_port(f"out:{name}", name, False)
    for net, pages in nl.offout.items():
        add_off(f"oo:{net}", net, pages, False)

    drivers: dict[str, list[tuple[str, str]]] = {}
    loads: dict[str, list[tuple[str, str]]] = {}
    for name in nl.inputs:
        drivers.setdefault(name, []).append((f"in:{name}", "OUT"))
    for net in nl.offin:
        drivers.setdefault(net, []).append((f"oi:{net}", "OUT"))
    for name in nl.outputs:
        loads.setdefault(name, []).append((f"out:{name}", "IN"))
    for net in nl.offout:
        loads.setdefault(net, []).append((f"oo:{net}", "IN"))
    for key, c in cell_of.items():
        for p, net in c.pins.items():
            if p in c.consts or not net:
                continue
            (drivers if p in c.outs else loads).setdefault(net, []).append((key, p))
    undriven: list[str] = []
    multi_drv: list[str] = []
    undriven_out_pre: list[str] = []
    boundary: list[str] = []
    boundary_pins: dict[tuple[str, str], str] = {}       # (셀, 핀) → 경계에서 잘린 넷 (핀 옆 꼬리표)
    cut = bool(links.get("cut"))
    for net in list(loads):
        if net not in drivers:
            const = "'" in net
            if cut and not const:     # cone·depth·스큐 부분 그림: 경계에서 잘린 넷 (다른 곳에서 구동) → 회색 점선
                if len(loads[net]) <= 4 and all(k.startswith("cell:") for k, _ in loads[net]):
                    # 쓰는 핀 옆 작은 회색 점선 꼬리표 (왼쪽 열에 포트를 길게 쌓지 않는다 → 페이지가 작다)
                    for lk, lp in loads[net]:
                        boundary_pins[(lk, lp)] = net
                    loads[net] = []
                else:
                    add_port(f"in:{net}", net, True, dashed=True,
                             data=[("포트", "범위 밖 (cone·depth 경계에서 잘림)"), ("이름", net)])
                    drivers[net] = [(f"in:{net}", "OUT")]
                boundary.append(net)
                continue
            add_port(f"in:{net}", net, True, dashed=True, unknown=not const,
                     data=[("포트", "상수" if const else "구동 없음 (그림 불완전)"), ("이름", net)])
            drivers[net] = [(f"in:{net}", "OUT")]
            if not const and net in nl.outputs:
                undriven_out_pre.append(net)
                warnings.append(f"출력 '{net}' 을(를) 구동하는 곳을 입력에서 찾지 못했습니다 — 빨간 '?' 점선으로 그렸습니다 "
                                "(그림이 불완전함)")
            elif not const:
                undriven.append(net)
                warnings.append(f"넷 '{_disp(net)}' 을(를) 구동하는 곳을 입력에서 찾지 못했습니다 — 빨간 '?' 점선 "
                                "입력으로 그렸습니다 (그림이 불완전함)")
    for net, ds in drivers.items():
        if len(ds) > 1:
            multi_drv.append(net)
            warnings.append(f"넷 '{net}' 의 구동이 {len(ds)}곳입니다 ({', '.join(d[0].split(':', 1)[1] for d in ds)}) — 첫 번째만 그렸습니다")
    # rtlna 1.3.0: 한 넷에 구동이 둘 이상이면 두 번째부터 '<넷>$drvN'으로 옮겨 온다 → 빨간 '? 넷 (구동 N)' 출력으로 보인다
    for net in [n for n in drivers if "$drv" in n and n not in loads]:
        add_port(f"out:{net}", net, False, dashed=True, unknown=True,
                 data=[("포트", "같은 넷의 다른 구동 (입력 오류일 수 있음)"), ("이름", net)])
        loads[net] = [(f"out:{net}", "IN")]
        multi_drv.append(net)
        warnings.append(f"넷 '{net.split('$drv')[0]}' 을(를) 구동하는 곳이 둘 이상입니다 — 다른 구동을 빨간 '?' 출력으로 그렸습니다")
    undriven_out = undriven_out_pre + [name for name in nl.outputs if name not in drivers]
    for name in undriven_out:
        if name not in undriven_out_pre:
            warnings.append(f"출력 '{name}' 을(를) 구동하는 곳을 입력에서 찾지 못했습니다 (그림이 불완전함)")
        nd = nodes.get(f"out:{name}")
        if nd is not None:
            nd.spec.line, nd.spec.text_color, nd.spec.dash = UNKNOWN_COLOR, UNKNOWN_COLOR, True
            nd.spec.text = "? " + nd.spec.text

    # 클록·리셋: 레지스터 핀 쪽은 이름 깃발로 (선을 페이지 끝까지 끌고 다니지 않는다)
    flags_in: dict[tuple[str, str], tuple[str, str]] = {}    # (셀, 핀) → (넷, 종류)
    flags_out: dict[tuple[str, str], tuple[str, str]] = {}
    clocks = set(nl.meta.get("clocks", ())) if isinstance(nl.meta, dict) else set()
    resets = set(nl.meta.get("resets", ())) if isinstance(nl.meta, dict) else set()
    if not route_clocks:
        for net, ls in loads.items():
            keep = []
            for lk, lp in ls:
                c = cell_of.get(lk)
                role = _pin_role(c, lp) if c else ""
                if not role and c is not None and c.kind == "inst":   # 하위 모듈의 클록·리셋 포트
                    role = "clock" if net in clocks else "reset" if net in resets else ""
                if role:
                    flags_in[(lk, lp)] = (net, role)
                else:
                    keep.append((lk, lp))
            if len(keep) != len(ls):
                d = drivers.get(net, [(None, None)])[0]
                role = next(r for (k, p), (n2, r) in flags_in.items() if n2 == net)
                if d[0] and (d[0].startswith("cell:") or not keep):
                    flags_out[d] = (net, role)
                loads[net] = keep

    for (lk, lp), net in boundary_pins.items():
        flags_in[(lk, lp)] = (net, "boundary")

    # 배치 노드
    lnodes: dict[str, LNode] = {}
    for key, nd in nodes.items():
        spec = nd.spec
        pins = {p: (rx, ry) for p, (_, rx, ry) in nd.pins.items()}
        c = cell_of.get(key)
        ln = LNode(key, nd.kind, spec.w, spec.h, pins, seq=bool(c and c.kind in ("reg", "rlatch", "dff", "latch")),
                   alap=bool(c and c.kind in ("const", "tie")))
        bottoms = [p for p in pins if ln.side(p) == "B"]
        tops = [p for p in pins if ln.side(p) == "T"]
        label_h = 0.0
        if spec.text and spec.text_below:
            spec.text = wrap_name(spec.text, max(spec.w, LABEL_W))
            spec.text_w = max(spec.w, max(text_w(x, 7) for x in spec.text.split("\n")))
            ln.lw = spec.text_w
            label_h = 0.26 + 0.12 * spec.text.count("\n")
        if bottoms and spec.text_below:
            spec.text_below, spec.text_above = False, True
        bot_need = 0.0
        top_need = 0.0
        if bottoms:
            extra = 0.42 if any((key, p) in flags_in or (c and p in c.consts) for p in bottoms) else 0.0
            bot_need = max(extra, 0.18 + 0.1 * (len(bottoms) - 1) + 0.06)
        if tops:
            extra = 0.42 if any((key, p) in flags_in or (c and p in c.consts) for p in tops) else 0.0
            top_need = max(extra, 0.18 + 0.1 * (len(tops) - 1) + 0.06)
        if spec.text_above:
            top_need += label_h
        elif spec.text_below:
            bot_need += label_h
        ln.top, ln.bot = top_need, bot_need
        lnodes[key] = ln
    ledges: list[LEdge] = []
    for net, ls in loads.items():
        if net not in drivers or not ls:
            continue
        d = drivers[net][0]
        for lk, lp in ls:
            ledges.append(LEdge(net, d, (lk, lp)))
    res = layout(lnodes, ledges, budget)

    # 통로 양쪽에 둘 글자·깃발 자리
    ncols = res["ncols"]
    lres = [0.0] * ncols
    rres = [0.0] * ncols

    def out_label(net: str) -> str:
        w = nl.widths.get(net, 1)
        if label_nets:
            return f"{short(net, 18)} /{w}" if w > 1 else short(net, 18)
        return f"/{w}" if w > 1 else ""

    flag_specs = {}
    for (k, p), (net, role) in list(flags_in.items()) + list(flags_out.items()):
        if role == "boundary":
            shown = short(_disp(net), 22)
            spec, pin = tag_symbol(shown + " ◀ 범위 밖", True, "#808080", "#FFFFFF", dashed=True, size=6)
            spec.data = [("깃발", "범위 밖 (cone·depth 경계에서 잘림)"), ("넷", net)]
            flag_specs[(k, p, True)] = (spec, pin)
            continue
        color = clock_colors.get(net, CLOCK_COLOR) if role == "clock" else RESET_COLOR
        incoming = (k, p) in flags_in
        drv_page = links.get("driver_page", {}).get(net)
        shown = short(_disp(net), 22)
        if incoming and drv_page and str(drv_page).startswith("§"):
            tok = str(drv_page)[1:-1]
            spec, pin = tag_symbol(shown + " (p000)", incoming, color, "#FFFFFF", size=6)
            spec.text = f"{shown} (§p{tok}§)"
            spec.links = [(f"{shown} 구동 페이지", f"§n{tok}§")]
        else:
            text = shown + (f" (p{links.get('page_no', {}).get(drv_page, '?')})" if incoming and drv_page else "")
            spec, pin = tag_symbol(text, incoming, color, "#FFFFFF", size=6)
            if incoming and drv_page:
                spec.links = [(f"{net} 구동 페이지", drv_page)]
        spec.data = [("깃발", "클록" if role == "clock" else "리셋"), ("넷", net)]
        if role == "clock" and net in clock_colors:
            spec.data.append(("클록 도메인", net))
        flag_specs[(k, p, incoming)] = (spec, pin)
    # 레지스터 테두리를 클록 도메인 색으로 (깃발과 같은 색)
    for key, c in cell_of.items():
        if c.kind in ("reg", "rlatch", "dff", "latch", "icg"):
            ck = next((n for p2, n in c.pins.items() if _pin_role(c, p2) == "clock" and n), "")
            col = clock_colors.get(ck)
            if col and nodes[key].spec.children:
                body = nodes[key].spec.children[0]
                body.line = col
                nodes[key].spec.data.append(("클록 도메인", ck))
    for key, ln in lnodes.items():
        c = cell_of.get(key)
        col = ln.col
        for p in ln.pins:
            s = ln.side(p)
            if s == "R" and col < ncols:
                need = 0.0
                if (key, p) in flags_out:
                    need = flag_specs[(key, p, False)][0].w + 0.12
                net = c.pins.get(p) if c else (key.split(":", 1)[1] if ln.kind == "in" else None)
                if net and net in loads and loads[net]:
                    t = out_label(net)
                    if t:
                        need = max(need, text_w(t, 6) + 0.06)
                lres[col] = max(lres[col], need)
            elif s == "L" and col > 0:
                need = 0.0
                if (key, p) in flags_in:
                    need = flag_specs[(key, p, True)][0].w + 0.12
                if c and p in c.consts:
                    need = max(need, max(0.32, text_w(short(c.consts[p], 14), 6) + 0.16) + 0.12)
                rres[col - 1] = max(rres[col - 1], need)
    fin = finish(res, lnodes, ledges, lres, rres, bottom=BAND_H)
    width = fin["width"]
    height = fin["top"] + HEADER_H + 0.2
    for key, nd in nodes.items():
        ln = lnodes[key]
        nd.x, nd.y = ln.x, ln.y

    page = Page(page_name or nl.name, width, height)
    title = ShapeSpec(x=0.5 + 1.6, y=height - 0.32, w=3.2, h=0.3, text=nl.name, fill=None, line=None,
                      line_pt=None, font_pt=10, bold=True, text_align=0)
    page.add(title)
    for nd in nodes.values():
        nd.spec.x, nd.spec.y = nd.x, nd.y
        page.add(nd.spec)

    expected = []
    n_cdc_conns = 0
    conns_by_net: dict[str, list[ConnSpec]] = {}
    conns_by_pair: dict[tuple[str, str], list] = {}
    for e in ledges:
        dn, ln = nodes[e.src[0]], nodes[e.dst[0]]
        w = nl.widths.get(e.net, 1)
        cdata = [("넷", e.net)] + ([("폭", str(w))] if w > 1 else [])
        color = None
        if e.net in cdc and e.dst[0].startswith("cell:"):
            cdata.append(("CDC", cdc[e.net]))
            color = CDC_COLOR
            n_cdc_conns += 1
        elif route_clocks and e.net in clock_colors:
            color = clock_colors[e.net]
        conn = ConnSpec(route=e.route, src=(dn.spec, dn.pins[e.src[1]][0]), dst=(ln.spec, ln.pins[e.dst[1]][0]),
                        data=cdata, line_pt=BUS_PT if w > 1 else (1.5 if color == CDC_COLOR else 1.0))
        if color:
            conn.line = color
        page.connect(conn)
        conns_by_net.setdefault(e.net, []).append(conn)
        conns_by_pair.setdefault((e.src[0], e.dst[0]), []).append((conn, e.dst[1]))
        expected.append((dn.spec.id, ln.spec.id, e.net))
    # 버스 폭 /n (와 넷 이름): 넷마다 한 번, 구동 핀 바로 오른쪽 위
    for net, cs in conns_by_net.items():
        t = out_label(net)
        if not t:
            continue
        x0, y0 = cs[0].route[0]
        tw = text_w(t, 6)
        page.add(ShapeSpec(x=x0 + 0.04 + tw / 2, y=y0 + 0.085, w=tw, h=0.13, text=t, fill=None, line=None,
                           line_pt=None, font_pt=6, text_align=0, data=[("넷 이름표", net)]))
    # 깃발·상수 꼬리표: 핀 옆에 짧은 선으로 붙인다
    n_flags = n_tags = 0
    for (k, p, incoming), (spec, pin) in flag_specs.items():
        nd = nodes[k]
        px, py = nd.pin_xy(p)
        side = lnodes[k].side(p)
        if side in ("B", "T"):
            sy = -1 if side == "B" else 1
            spec.x, spec.y = px, py + sy * 0.3
            spec.pins = [(0.5, 1.0 if side == "B" else 0.0)]
            route = [(px, spec.y + sy * -spec.h / 2), (px, py)]
        elif incoming:
            spec.x, spec.y = px - 0.08 - spec.w / 2, py
            route = [(px - 0.08, py), (px, py)]
        else:
            spec.x, spec.y = px + 0.08 + spec.w / 2, py
            route = [(px, py), (px + 0.08, py)]
        page.add(spec)
        net = spec.data[1][1]
        if incoming:
            conn = ConnSpec(route=route, src=(spec, 0), dst=(nd.spec, nd.pins[p][0]), data=[("넷", net)], line_pt=1.0)
            expected.append((spec.id, nd.spec.id, net))
        else:
            conn = ConnSpec(route=route, src=(nd.spec, nd.pins[p][0]), dst=(spec, 0), data=[("넷", net)], line_pt=1.0)
            expected.append((nd.spec.id, spec.id, net))
        page.connect(conn)
        n_flags += 1
    for key, c in cell_of.items():
        nd = nodes[key]
        for p, lit in c.consts.items():
            if p not in nd.pins:
                continue
            spec, pin = tag_symbol(short(lit, 14), True, "#444444", "#F4F4F4", size=6)
            spec.data = [("상수", lit)]
            px, py = nd.pin_xy(p)
            side = lnodes[key].side(p)
            if side in ("B", "T"):
                sy = -1 if side == "B" else 1
                spec.x, spec.y = px, py + sy * 0.3
                spec.pins = [(0.5, 1.0 if side == "B" else 0.0)]
                route = [(px, spec.y - sy * spec.h / 2), (px, py)]
            else:
                spec.x, spec.y = px - 0.08 - spec.w / 2, py
                route = [(px - 0.08, py), (px, py)]
            page.add(spec)
            page.connect(ConnSpec(route=route, src=(spec, 0), dst=(nd.spec, nd.pins[p][0]),
                                  data=[("넷", lit), ("상수", "예")], line_pt=1.0))
            expected.append((spec.id, nd.spec.id, lit))
            n_tags += 1

    if label_nets:   # 넷 이름은 구동 핀 옆 글자로 이미 붙였다 (버스 폭과 함께)
        pass
    dots = 0
    for x, y in fin["dots"]:
        r = 0.035
        page.add(ShapeSpec(x=x, y=y, w=2 * r, h=2 * r, fill="#000000", line="#000000", line_pt=0.5,
                           geoms=[Geom().ellipse(0.5, 0.5, 0.5, 0.5)]))
        dots += 1

    if highlight:
        warnings += _apply_highlight(nl, page, nodes, conns_by_pair, highlight, width, height)

    kinds: dict[str, int] = {}
    for c in nl.cells:
        kinds[c.label.upper()] = kinds.get(c.label.upper(), 0) + 1
    used = {c.kind for c in nl.cells}
    info = {"cells": len(nl.cells), "kinds": kinds, "inputs": len(nl.inputs), "outputs": len(nl.outputs),
            "nets": len(set(drivers) | set(loads)), "wires": len(ledges), "feedback": len(res["back"]), "dots": dots,
            "columns": res["ncols"], "warnings": warnings, "expected": expected, "size": (page.width, page.height),
            "flags": n_flags, "tags": n_tags, "used_kinds": used, "buses": any(w > 1 for w in nl.widths.values()),
            "offpage": len(nl.offin) + len(nl.offout), "crossings_est": res["crossings_est"],
            "flag_kinds": {r for _, r in list(flags_in.values()) + list(flags_out.values()) if r != "boundary"},
            "undriven": sum(1 for k, nd in nodes.items() if nd.spec.dash and nd.spec.line != UNKNOWN_COLOR
                            and nd.kind == "in"),
            "undriven_nets": undriven, "undriven_out": undriven_out, "boundary": boundary, "multi_drv": multi_drv,
            "bbox": [c.name for c in nl.cells if c.kind == "bbox"],
            "cdc": n_cdc_conns, "clock_domains": sorted({n for n, r in list(flags_in.values()) + list(flags_out.values())
                                                         if r == "clock" and n in clock_colors}
                                                        | {e.net for e in ledges if e.net in clock_colors}),
            "nodes": nodes, "conns_by_pair": conns_by_pair}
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
    targets = [first] if first else keys(hl.get("launch", [])[:1] + hl.get("capture", [])[:1])
    cands = [a for (a, b) in conns_by_pair if a.startswith("in:") and b in targets]
    cp = str(hl.get("common_point", "")).split("/")[0]
    clock_ports = [a for a in cands if a[3:] in set(nl.meta.get("clocks", ()) if isinstance(nl.meta, dict) else ())]
    # 공통점 이름과 같은 포트 > 클록 넷 포트 > 첫 후보 (선택 신호 같은 다른 입력을 뿌리로 잡지 않게)
    root = next((a for a in cands if a[3:] == cp), None) or (clock_ports[0] if clock_ports else None) or \
        (cands[0] if len(cands) == 1 else None)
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
        prev = {lreg: None}
        queue = deque([lreg])
        found = False
        while queue and not found:
            cur = queue.popleft()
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
            path, n = [creg], prev[creg]
            while n is not None and n not in path:   # launch == capture(버스로 합친 레지스터)면 되먹임 고리
                path.append(n)
                n = prev.get(n)
            if path[-1] != lreg:
                path.append(lreg)
            chains.append(("data", keys(path[::-1])))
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

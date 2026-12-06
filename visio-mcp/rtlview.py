"""버스 단위 회로도 모델.

입력 두 가지를 같은 중간 모델(IView)로 바꾼 뒤 그릴 수 있는 넷리스트(schematic.Netlist)로 만든다.
  - rtl-netlist-analyzer `export --format schematic` 의 view (RTL: 레지스터·MUX·연산이 버스 폭 그대로)
  - 게이트 넷리스트 (구조적 Verilog·JSON) — 비트별로 나뉜 레지스터·셀(q_reg[0..7])을 한 기호로 묶는다
버스 일부만 쓰는 핀은 리퍼(SPLIT/CONCAT 막대)로 잇는다. 단순 연결 assign(BUF)은 넷 이름 하나로 합친다.
그 다음 큰 모듈을 클록 도메인·출력 콘으로 나눠 페이지마다 max_cells 이하로 만든다.

모든 단계는 셀·핀·넷 수에 대해 선형 또는 n log n (사전으로 찾기, 정렬)이다.
"""

from __future__ import annotations

import fnmatch
import re
from collections import deque
from dataclasses import dataclass, field, replace

import schematic as sch
from schematic import Cell, Netlist

SCHEMA_PREFIX = "rtlna-schematic/"
SUPPORTED_SCHEMAS = ("rtlna-schematic/1",)
TOP_KEYS = {"schema", "top", "root", "flatten", "depth", "truncated", "views", "stats", "cone"}
VIEW_KEYS = {"path", "module", "lang", "src", "ports", "nets", "cells"}
PORT_KEYS = {"name", "dir", "width", "net", "bits", "interface", "nets"}
NET_KEYS = {"name", "width", "clock", "reset", "temp", "external"}
CELL_KEYS = {"id", "name", "type", "width", "src", "pins", "params", "instance_path", "drawn"}
PIN_KEYS = {"name", "dir", "width", "net", "bits", "const", "interface", "nets", "unconnected"}
CELL_TYPES = {"DFF", "DFFR", "DFFE", "DFFRE", "LATCH", "MUX", "ADD", "SUB", "MUL", "CMP", "EQ", "AND", "OR",
              "XOR", "XNOR", "NOT", "BUF", "REDUCE", "SHIFT", "CONCAT", "SPLIT", "CONST", "LOGIC", "INST",
              "CELL", "ICG"}
MAX_BIT = 1 << 16            # 버스 비트 번호 상한 (선언 폭이 커도 비트 단위 반복이 이 안에서 끝나게)
MAX_RIPPER_PIECES = 128     # CONCAT 리퍼 하나의 입력 조각 상한 (넘으면 이름으로만 잇는다)
MAX_TOTAL_CELLS = 8000      # 한 번에 다루는 셀 수 상한 (시간·메모리 예산: 1 MB 입력 10 초 안)
MAX_PORTS = 1500            # view 하나의 포트 수 상한
MAX_CELL_PINS = 512         # 셀 하나의 핀 수 상한 (넓은 팬인)
MAX_TOTAL_PINS = 60000      # 셀 핀 수 상한 (rtlna JSON 검사)
MAX_DOC_PORTS = 4000        # 문서 전체(모든 view) 포트 수 상한
MAX_DOC_PINS = 24000        # 문서 전체 핀 + 포트 수 상한 = 그릴 연결선 예산 (저장·자체 확인까지 10 초 안)
PIN_DIRS = {"in", "out", "inout", "input", "output", "unknown"}     # 한 번에 다루는 셀 수 상한 (그 이상은 instance·cone·depth로 좁히라고 안내)
BIT_RX = re.compile(r"^(.*)\[(\d+)\]$")
RANGE_RX = re.compile(r"^(.*)\[(\d+):(\d+)\]$")
SLICE_NAME = re.compile(r"^(.*?)(?:\[(\d+)\]|_(\d+)_)$")


class SchemaError(ValueError):
    pass


# ---------------------------------------------------------------- 중간 모델

@dataclass
class IPin:
    name: str
    dir: str                 # in / out
    base: str | None = None  # 넷 이름 (버스 전체)
    hi: int = 0
    lo: int = 0
    const: str | None = None
    unconnected: bool = False

    @property
    def width(self) -> int:
        return self.hi - self.lo + 1


@dataclass
class ICell:
    name: str
    kind: str
    label: str
    pins: list[IPin]
    width: int = 1
    src: str = ""
    params: dict = field(default_factory=dict)
    func: str = ""
    func_src: str = ""
    link_path: str = ""      # INST: 하위 view 경로 (그려졌을 때)


@dataclass
class IPort:
    name: str
    dir: str                 # in / out / inout
    base: str
    hi: int
    lo: int


@dataclass
class IView:
    path: str
    module: str
    lang: str = ""
    src: str = ""
    ports: list[IPort] = field(default_factory=list)
    widths: dict[str, int] = field(default_factory=dict)
    clocks: set[str] = field(default_factory=set)
    resets: set[str] = field(default_factory=set)
    cells: list[ICell] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    alias: dict[str, str] = field(default_factory=dict)   # 합친 넷 → 남긴 넷


# ---------------------------------------------------------------- rtlna JSON 검사·변환

def _unknown(d: dict, allowed: set, where: str) -> None:
    extra = sorted(set(d) - allowed)
    if extra:
        raise SchemaError(f"rtlna schematic JSON의 {where}에 모르는 항목이 있습니다: {', '.join(extra[:8])}. "
                          "rtl-netlist-analyzer와 visio-mcp 버전이 맞는지 확인해 주세요 (지원 스키마: "
                          f"{', '.join(SUPPORTED_SCHEMAS)}).")


def validate(doc) -> None:
    """스키마 이름·버전과 항목 이름을 확인한다. 모르는 버전·항목·셀 종류는 분명한 오류로 멈춘다."""
    if not isinstance(doc, dict):
        raise SchemaError("rtlna schematic JSON의 최상위가 객체가 아닙니다.")
    schema = doc.get("schema")
    if schema not in SUPPORTED_SCHEMAS:
        raise SchemaError(f"지원하지 않는 schematic 스키마 버전입니다: {schema!r} (지원: {', '.join(SUPPORTED_SCHEMAS)}). "
                          "rtl-netlist-analyzer 또는 visio-mcp를 맞는 버전으로 바꿔 주세요.")
    _unknown(doc, TOP_KEYS, "최상위")
    views = doc.get("views")
    if not isinstance(views, list):
        raise SchemaError("rtlna schematic JSON에 views 목록이 없습니다.")
    total = 0
    total_pins = 0
    total_ports = 0

    def _name(x, what: str) -> str:
        if not isinstance(x, (str, int)) or isinstance(x, bool):
            raise SchemaError(f"{what}의 이름이 문자열이 아닙니다 ({type(x).__name__}).")
        return str(x)

    for vi, v in enumerate(views):
        if not isinstance(v, dict):
            raise SchemaError(f"views[{vi}]가 객체가 아닙니다.")
        for k in ("path", "module", "lang", "src"):
            if k in v and not isinstance(v[k], (str, type(None))):
                raise SchemaError(f"views[{vi}].{k}가 문자열이 아닙니다.")
        if len(v.get("ports", []) or []) > MAX_PORTS:
            raise SchemaError(f"views[{vi}]의 포트가 {len(v['ports'])}개로 너무 많습니다 (상한 {MAX_PORTS}).")
        _unknown(v, VIEW_KEYS, f"views[{vi}]")
        total_ports += len(v.get("ports", []) or []) if isinstance(v.get("ports", []), list) else 0
        if total_ports > MAX_DOC_PORTS:
            raise SchemaError(f"모든 view의 포트가 {MAX_DOC_PORTS}개를 넘습니다. instance·depth·cone으로 범위를 좁혀 주세요.")
        for k in ("ports", "nets", "cells"):
            if not isinstance(v.get(k, []), list):
                raise SchemaError(f"views[{vi}].{k}가 목록이 아닙니다.")
        for p in v.get("ports", []):
            if not isinstance(p, dict) or "name" not in p:
                raise SchemaError(f"views[{vi}]의 포트 항목 형식이 잘못되었습니다.")
            _name(p["name"], f"views[{vi}] 포트")
            _unknown(p, PORT_KEYS, f"views[{vi}] 포트 {p.get('name')}")
            if "net" in p:
                _name(p["net"], f"포트 {p['name']}의 넷")
        for n in v.get("nets", []):
            if not isinstance(n, dict) or "name" not in n:
                raise SchemaError(f"views[{vi}]의 넷 항목 형식이 잘못되었습니다.")
            _name(n["name"], f"views[{vi}] 넷")
            _unknown(n, NET_KEYS, f"views[{vi}] 넷 {n.get('name')}")
        for c in v.get("cells", []):
            if not isinstance(c, dict) or "name" not in c or "type" not in c:
                raise SchemaError(f"views[{vi}]의 셀 항목 형식이 잘못되었습니다.")
            _name(c["name"], f"views[{vi}] 셀")
            if not isinstance(c["type"], str):
                raise SchemaError(f"셀 {c['name']}의 type이 문자열이 아닙니다 ({type(c['type']).__name__}).")
            if "params" in c and not isinstance(c["params"], (dict, type(None))):
                raise SchemaError(f"셀 {c['name']}의 params가 객체가 아닙니다.")
            _unknown(c, CELL_KEYS, f"셀 {c.get('name')}")
            if c["type"] not in CELL_TYPES:
                raise SchemaError(f"셀 {c['name']}의 종류 '{c['type']}'을(를) 모릅니다 (지원: {', '.join(sorted(CELL_TYPES))}). "
                                  "rtl-netlist-analyzer와 visio-mcp 버전을 맞춰 주세요.")
            if not isinstance(c.get("pins", []), list):
                raise SchemaError(f"셀 {c['name']}의 pins가 목록이 아닙니다.")
            if len(c.get("pins", [])) > MAX_CELL_PINS:
                raise SchemaError(f"셀 {c['name']}의 핀이 {len(c['pins'])}개로 너무 많습니다 (상한 {MAX_CELL_PINS}).")
            total_pins += len(c.get("pins", []))
            if total_pins > MAX_TOTAL_PINS:
                raise SchemaError(f"핀이 모두 {MAX_TOTAL_PINS}개를 넘습니다. instance·depth·cone으로 범위를 좁혀 주세요.")
            if total_pins + total_ports > MAX_DOC_PINS:
                raise SchemaError(f"모든 view의 핀과 포트가 합쳐서 {MAX_DOC_PINS}개를 넘습니다 (그릴 연결선 예산). "
                                  "instance·depth·cone으로 범위를 좁혀 주세요.")
            for p in c.get("pins", []):
                if not isinstance(p, dict) or "name" not in p:
                    raise SchemaError(f"셀 {c['name']}의 핀 형식이 잘못되었습니다.")
                _name(p["name"], f"셀 {c['name']} 핀")
                if str(p.get("dir", "in")) not in PIN_DIRS:
                    raise SchemaError(f"셀 {c['name']} 핀 {p['name']}의 dir '{p.get('dir')}'을(를) 모릅니다.")
                if "net" in p:
                    _name(p["net"], f"셀 {c['name']} 핀 {p['name']}의 넷")
                _unknown(p, PIN_KEYS, f"셀 {c['name']} 핀 {p.get('name')}")
                n_src = sum(1 for k in ("net", "const", "unconnected") if k in p) + (1 if p.get("interface") else 0)
                if n_src != 1:
                    raise SchemaError(f"셀 {c['name']} 핀 {p.get('name')}: net·const·interface·unconnected 중 정확히 하나가 있어야 합니다.")
            total += 1
    if total > MAX_TOTAL_CELLS:
        raise SchemaError(f"셀이 {total}개로 너무 많습니다 (상한 {MAX_TOTAL_CELLS}). instance·depth·cone으로 범위를 좁혀 주세요.")


def check_limits(nls: list[Netlist]) -> None:
    """그릴 넷리스트(게이트 넷리스트·RTL 모두)의 크기 예산: view마다 포트 수, 셀마다 핀 수, 문서 전체 셀·포트·핀 수.
    넘으면 그리기 전에 한국어 오류로 멈춘다 (시간·메모리 예산: 1 MB 입력 10 초·500 MB 안)."""
    cells = ports = pins = 0
    for nl in nls:
        np_ = len(nl.inputs) + len(nl.outputs)
        if np_ > MAX_PORTS:
            raise SchemaError(f"모듈 {nl.name}의 포트가 {np_}개로 너무 많습니다 (상한 {MAX_PORTS}). "
                              "instance·cone으로 범위를 좁혀 주세요.")
        ports += np_
        cells += len(nl.cells)
        if cells > MAX_TOTAL_CELLS:
            raise SchemaError(f"셀이 {MAX_TOTAL_CELLS}개를 넘습니다. instance·depth·cone으로 범위를 좁혀 주세요.")
        for c in nl.cells:
            k = len(c.pins)
            if k > MAX_CELL_PINS:
                raise SchemaError(f"셀 {sch.short(c.name, 40)}의 핀이 {k}개로 너무 많습니다 (상한 {MAX_CELL_PINS}).")
            pins += k
        if ports > MAX_DOC_PORTS:
            raise SchemaError(f"포트가 모두 {MAX_DOC_PORTS}개를 넘습니다. instance·depth·cone으로 범위를 좁혀 주세요.")
        if pins + ports > MAX_DOC_PINS:
            raise SchemaError(f"핀과 포트가 합쳐서 {MAX_DOC_PINS}개를 넘습니다 (그릴 연결선 예산). "
                              "instance·depth·cone으로 범위를 좁혀 주세요.")


def _int(v, default=1) -> int:
    try:
        x = max(0, int(v))
    except (TypeError, ValueError, OverflowError):
        return default
    if x > MAX_BIT:
        raise SchemaError(f"폭·비트 번호가 너무 큽니다 ({sch.short(str(x), 20)} > {MAX_BIT}).")
    return x


def _base_src(src: str) -> str:
    """'경로/파일.vhd:42' → '파일.vhd:42' (그림에 내 PC 경로를 남기지 않는다)."""
    s = str(src or "")
    m = re.match(r"^(.*?)(:\d+)?$", s)
    path, line = (m.group(1), m.group(2) or "") if m else (s, "")
    return path.replace("\\", "/").rsplit("/", 1)[-1] + line


RTL_KIND = {"DFF": "reg", "DFFR": "reg", "DFFE": "reg", "DFFRE": "reg", "LATCH": "rlatch", "MUX": "rmux",
            "ADD": "op", "SUB": "op", "MUL": "op", "CMP": "op", "EQ": "op", "SHIFT": "op",
            "AND": "and", "OR": "or", "XOR": "xor", "XNOR": "xnor", "NOT": "not", "BUF": "buf",
            "CONCAT": "ripper", "SPLIT": "ripper", "CONST": "const", "LOGIC": "logic", "INST": "inst",
            "REDUCE": "and"}


def view_from_rtlna(v: dict) -> IView:
    iv = IView(str(v.get("path", "")), str(v.get("module", "")), str(v.get("lang", "")), _base_src(v.get("src", "")))
    for n in v.get("nets", []):
        name = str(n["name"])
        iv.widths[name] = max(1, _int(n.get("width"), 1))
        if n.get("clock"):
            iv.clocks.add(name)
        if n.get("reset"):
            iv.resets.add(name)

    def ref(p) -> tuple[str, int, int]:
        base = str(p["net"])
        w = iv.widths.setdefault(base, max(1, _int(p.get("width"), 1)))
        bits = p.get("bits")
        if isinstance(bits, list) and len(bits) == 2:
            hi, lo = _int(bits[0], 0), _int(bits[1], 0)
            hi, lo = max(hi, lo), min(hi, lo)
            if hi >= w:
                iv.widths[base] = hi + 1
            return base, hi, lo
        return base, w - 1, 0

    for p in v.get("ports", []):
        d = {"in": "in", "out": "out", "input": "in", "output": "out"}.get(str(p.get("dir")), "inout")
        if p.get("interface") or "nets" in p:
            for net in p.get("nets") or []:
                w = iv.widths.setdefault(str(net), 1)
                iv.ports.append(IPort(f"{p['name']}.{net}", "inout", str(net), w - 1, 0))
            iv.warnings.append(f"인터페이스 포트 {p['name']}은(는) 안의 신호별 양방향 포트로 그렸습니다")
            continue
        if "net" not in p:
            continue
        base, hi, lo = ref(p)
        iv.ports.append(IPort(str(p["name"]), d, base, hi, lo))
    seen_names: set[str] = set()
    bb_seen: dict[tuple[str, str], list[str]] = {}      # (모듈, 추측한 방향) → 인스턴스들 (경고는 모듈마다 한 줄)
    for c in v.get("cells", []):
        t = c["type"]
        params = c.get("params") if isinstance(c.get("params"), dict) else {}
        pins = []
        for p in c.get("pins", []):
            d = "out" if str(p.get("dir")) in ("out", "output") else "in"
            if "net" in p:
                base, hi, lo = ref(p)
                pins.append(IPin(str(p["name"]), d, base, hi, lo))
            elif "const" in p:
                pins.append(IPin(str(p["name"]), d, const=str(p["const"])))
            else:
                if p.get("interface"):
                    iv.warnings.append(f"{c['name']}.{p['name']}: 인터페이스 연결은 이름만 표시했습니다")
                pins.append(IPin(str(p["name"]), d, unconnected=True))
        name = str(c["name"])
        if name in seen_names:          # 같은 줄에서 나온 셀은 이름이 같을 수 있다 → id를 붙여 구별
            name = f"{name}_{c.get('id', len(seen_names))}"
        seen_names.add(name)
        width = max(1, _int(c.get("width"), 1))
        src = _base_src(c.get("src", ""))
        raw_dirs = {str(p.get("name")): str(p.get("dir", "in")) for p in c.get("pins", [])}
        is_bb = bool(params.get("blackbox")) or str(params.get("kind", "")) == "blackbox"
        if t == "CELL" and pins and (is_bb or any(d == "unknown" for d in raw_dirs.values())
                                     or not any(p.dir == "out" for p in pins)):
            # 정의가 없는 모듈(블랙박스): 출력이 하나도 없거나 방향이 unknown → 이름으로 방향을 추측하고 표시한다
            lib = str(params.get("cell") or "?")
            guessed = []
            new_pins = []
            for p in pins:
                d = p.dir
                if raw_dirs.get(p.name) == "unknown" or not any(q.dir == "out" for q in pins):
                    d = guess_dir(p.name)
                    guessed.append(p.name)
                elif is_bb:
                    guessed.append(p.name)       # rtlna가 이름으로 추측한 방향
                new_pins.append(IPin(p.name, d, p.base, p.hi, p.lo, p.const, p.unconnected))
            pins = new_pins
            bp = dict(params)
            bp.update(module=lib, guessed=guessed)
            ic = ICell(name, "bbox", lib, pins, width, src, bp)
            dirs = ', '.join(f'{p.name}=' + ('출력' if p.dir == 'out' else '입력') for p in pins if p.name in guessed)[:200]
            bb_seen.setdefault((lib, dirs), []).append(name)
        elif t in ("CELL", "ICG"):
            lib = str(params.get("cell") or t)
            nets = {p.name: (p.base or "") for p in pins}
            bc = sch._cell(name, lib, nets, [p.name for p in pins if p.dir == "out"])
            kind = "icg" if t == "ICG" else bc.kind
            ic = ICell(name, kind, lib if kind != "box" else lib.upper(), pins, width, src, dict(params), bc.func, bc.func_src)
        else:
            kind = RTL_KIND[t]
            label = t
            if t == "REDUCE":
                kind = sch.REDUCE_KIND.get(str(params.get("op", "&")), "and")
            if t == "CONST":
                params = dict(params)
                params.setdefault("value", next((p.const for p in pins if p.const), ""))
                pins = [p for p in pins if p.dir == "out"]
            if t in ("DFF", "DFFR", "DFFE", "DFFRE", "LATCH", "BUF", "NOT", "AND", "OR", "XOR", "XNOR") \
                    and params.get("cell"):
                label = str(params["cell"])     # 라이브러리 셀 (게이트 넷리스트): 셀 이름을 보인다
            ic = ICell(name, kind, label, pins, width, src, dict(params))
            if t == "CONCAT" and (bm := _bitmap_from_concat(ic, iv.widths)) is not None:
                ic = bm
            elif t == "CONCAT":
                for extra in _bitmap_runs(ic, iv.widths):
                    iv.cells.append(extra)
                ic.pins, labels = _compact_concat(ic.pins, iv.widths, _int(params.get("repeat"), 1))
                ic.params["labels"] = labels
            elif t == "SPLIT":
                ic.params["labels"] = {p.name: _rng(p) if p.base else sch.short(p.const or "", 10) for p in pins}
            if t == "INST":
                ic.params.setdefault("module", params.get("module", ""))
                if c.get("drawn"):
                    ic.link_path = str(c.get("instance_path", ""))
                    ic.params["_child"] = ic.link_path
        iv.cells.append(ic)
    for (lib, dirs), names in bb_seen.items():
        who = ", ".join(names[:3]) + (f" 외 {len(names) - 3}개" if len(names) > 3 else "")
        iv.warnings.append(f"블랙박스 {lib} {len(names)}개 ({who}): 정의를 찾지 못해 핀 방향을 이름으로 추측했습니다 ({dirs})")
    return iv


OUT_NAME_RX = re.compile(r"(^|_)(o|out|q|qn|y|z|dout|data_o|rdata|valid_o)$|_o$|_on$|_out$|_q$", re.I)
IN_NAME_RX = re.compile(r"(^|_)(i|in|ni|clk|clock|rst|rst_n|reset|en|d|din|a|b)$|_i$|_ni$|_in$", re.I)


def guess_dir(pin: str) -> str:
    """블랙박스 핀 방향 추측: _o/_q/out → 출력, 나머지 → 입력."""
    return "out" if OUT_NAME_RX.search(pin) and not IN_NAME_RX.search(pin) else "in"


def _rng(p: IPin) -> str:
    return f"[{p.hi}:{p.lo}]" if p.hi != p.lo else f"[{p.hi}]"


def _perm_text(src_bits: list[int], dst_bits: list[int]) -> str:
    """비트 대응을 짧게: 뒤집기/그대로/재배열."""
    pairs = sorted(zip(dst_bits, src_bits))
    s_ = [b for _, b in pairs]
    if s_ == sorted(s_, reverse=True):
        return "비트 뒤집기"
    if s_ == sorted(s_):
        return "비트 이동"
    return "비트 재배열"


def _bitmap_from_concat(ic: "ICell", widths: dict) -> "ICell | None":
    """CONCAT 입력이 모두 한 버스의 1비트들이고 그 버스의 이어진 범위를 한 번씩 덮으면(순서 바꾸기) 기호 하나로."""
    ins = [p for p in ic.pins if p.dir == "in"]
    outs = [p for p in ic.pins if p.dir == "out"]
    if len(ins) < 4 or len(outs) != 1 or any(p.base is None or p.hi != p.lo for p in ins):
        return None
    if len({p.base for p in ins}) != 1:
        return None
    bits = [p.hi for p in ins]
    if len(set(bits)) != len(bits) or max(bits) - min(bits) + 1 != len(bits):
        return None
    if [b for b in bits] == sorted(bits, reverse=True):
        return None          # 그냥 이어 붙이기 (순서 그대로) → 보통 CONCAT 정리가 맡는다
    o = outs[0]
    n = len(bits)
    dst = list(range(o.lo + n - 1, o.lo - 1, -1))      # CONCAT: 첫 입력이 최상위 비트
    text = _perm_text(bits, dst)
    base = ins[0].base
    a = IPin("A", "in", base, max(bits), min(bits))
    return ICell(ic.name, "logic", "BITS", [a, o], n, ic.src,
                 {"op": "bitmap", "function": text, "map": f"{o.base}[{o.hi}:{o.lo}] ← {base} {text}"})


def _bitmap_runs(ic: "ICell", widths: dict) -> list["ICell"]:
    """CONCAT 입력 중 한 버스의 1비트가 4개 이상 이어서 오고 그 버스의 이어진 범위를 순서만 바꿔 덮는 구간(for 문
    비트 뒤집기 등)을 비트 재배열 기호 하나 + 중간 버스 하나로 바꾼다. 바꾼 기호 목록 (ic.pins를 고친다)."""
    pins = ic.pins
    out: list[ICell] = []
    new_pins: list[IPin] = []
    i = 0
    while i < len(pins):
        p = pins[i]
        j = i
        if p.dir == "in" and p.base is not None and p.hi == p.lo:
            while j + 1 < len(pins) and pins[j + 1].dir == "in" and pins[j + 1].base == p.base \
                    and pins[j + 1].hi == pins[j + 1].lo:
                j += 1
        run = pins[i:j + 1]
        bits = [q.hi for q in run]
        if len(run) >= 4 and len(set(bits)) == len(bits) and max(bits) - min(bits) + 1 == len(bits) \
                and bits != sorted(bits, reverse=True) and len(out) < 16:
            n = len(bits)
            k = 0
            net = f"{p.base}_bits{k}"
            while net in widths:
                k += 1
                net = f"{p.base}_bits{k}"
            widths[net] = n
            text = _perm_text(bits, list(range(n - 1, -1, -1)))
            out.append(ICell(f"bits:{net}", "logic", "BITS",
                             [IPin("A", "in", p.base, max(bits), min(bits)), IPin("Y", "out", net, n - 1, 0)], n, ic.src,
                             {"op": "bitmap", "function": text,
                              "map": f"{net}[{n - 1}:0] ← {p.base}[{max(bits)}:{min(bits)}] {text}"}))
            new_pins.append(IPin(f"{run[0].name}", "in", net, n - 1, 0))
        else:
            new_pins += run
        i = j + 1
    if out:
        ic.pins = new_pins
    return out


def merge_bitmaps(iv: IView) -> int:
    """한 버스의 비트를 다른 버스로 하나씩 옮기는 1비트 BUF들(y[k] = a[31-k] 같은 for 문)을 기호 하나로 합친다."""
    groups: dict[tuple, list[int]] = {}
    for i, c in enumerate(iv.cells):
        if c.kind != "buf" or c.params.get("cell") or c.label not in ("BUF", "assign") or len(c.pins) != 2:
            continue
        a = next((p for p in c.pins if p.dir == "in"), None)
        y = next((p for p in c.pins if p.dir == "out"), None)
        if not a or not y or a.base is None or y.base is None or a.hi != a.lo or y.hi != y.lo:
            continue
        groups.setdefault((a.base, y.base), []).append(i)
    drop: set[int] = set()
    merged = 0
    for (abase, ybase), idx in groups.items():
        if len(idx) < 4:
            continue
        src = [next(p for p in iv.cells[i].pins if p.dir == "in").hi for i in idx]
        dst = [next(p for p in iv.cells[i].pins if p.dir == "out").hi for i in idx]
        if len(set(src)) != len(src) or len(set(dst)) != len(dst):
            continue
        if max(src) - min(src) + 1 != len(src) or max(dst) - min(dst) + 1 != len(dst):
            continue
        first = iv.cells[idx[0]]
        text = _perm_text(src, dst)
        cell = ICell(f"bits:{ybase}", "logic", "BITS",
                     [IPin("A", "in", abase, max(src), min(src)), IPin("Y", "out", ybase, max(dst), min(dst))],
                     len(idx), first.src, {"op": "bitmap", "function": text,
                                           "map": f"{ybase}[{max(dst)}:{min(dst)}] ← {abase}[{max(src)}:{min(src)}] {text}"})
        iv.cells[idx[0]] = cell
        drop.update(idx[1:])
        merged += 1
    if drop:
        iv.cells = [c for i, c in enumerate(iv.cells) if i not in drop]
    return merged


def _compact_concat(pins: list[IPin], widths: dict, repeat: int) -> tuple[list[IPin], dict]:
    """CONCAT 입력 정리: 같은 신호가 이어서 반복되면 {n{x}} 한 가지로, 같은 넷의 이어진 비트는 범위 하나로."""
    ins = [p for p in pins if p.dir == "in"]
    outs = [p for p in pins if p.dir == "out"]
    groups: list[list] = []          # [핀, 반복 수]
    for p in ins:
        if groups:
            g, n = groups[-1]
            same = (g.base, g.hi, g.lo, g.const, g.unconnected) == (p.base, p.hi, p.lo, p.const, p.unconnected)
            if same:
                groups[-1][1] += 1
                continue
            if n == 1 and g.base is not None and g.base == p.base and g.lo - 1 == p.hi:
                groups[-1][0] = IPin(g.name, "in", g.base, g.hi, p.lo)
                continue
        groups.append([p, 1])
    labels: dict[str, str] = {}
    new = []
    # 조각 폭을 다 알면 글자 = 출력에서 그 조각이 차지하는 자리 [hi:lo] (위쪽이 상위 비트). 모르면 원래 이름·범위.
    wid = []
    for g, n in groups:
        if g.base is not None:
            wid.append((g.hi - g.lo + 1) * n)
        else:
            m = re.match(r"^\s*(\d+)'", g.const or "")
            wid.append(int(m.group(1)) * n if m else None)
    if all(w is not None for w in wid) and groups:
        pos = sum(wid) - 1
        for (g, n), w in zip(groups, wid):
            labels[g.name] = f"[{pos}:{pos - w + 1}]" if w > 1 else f"[{pos}]"
            pos -= w
            new.append(g)
    else:
        for g, n in groups:
            what = _rng(g) if g.base else sch.short(g.const or "?", 8)
            if g.base and (g.hi, g.lo) == (widths.get(g.base, 1) - 1, 0):
                what = sch.short(g.base, 10)
            labels[g.name] = f"{{{n}{{{what}}}}}" if n > 1 else what
            new.append(g)
    for o in outs:
        labels[o.name] = f"×{repeat}" if repeat > 1 else ""
    return new + outs, labels


# ---------------------------------------------------------------- 게이트 넷리스트 → 중간 모델

def _parse_ref(s: str) -> tuple[str, int | None, int | None]:
    m = RANGE_RX.match(s)
    if m:
        a, b = _int(m.group(2), 0), _int(m.group(3), 0)
        return m.group(1), max(a, b), min(a, b)
    m = BIT_RX.match(s)
    if m:
        return m.group(1), _int(m.group(2), 0), _int(m.group(2), 0)
    return s, None, None


def view_from_netlist(nl: Netlist) -> IView:
    """구조적 넷리스트(비트 이름 넷 a[3])를 버스 넷(a, 3, 3)으로 본다."""
    iv = IView("", nl.name, "verilog")
    width: dict[str, int] = {}

    def note(s: str) -> None:
        b, hi, lo = _parse_ref(s)
        if hi is not None:
            width[b] = max(width.get(b, 1), hi + 1)
        else:
            width.setdefault(b, 1)

    for s in nl.inputs + nl.outputs:
        note(s)
    for c in nl.cells:
        for n in c.pins.values():
            if "'" not in n:
                note(n)

    def ref(s: str) -> tuple[str, int, int]:
        b, hi, lo = _parse_ref(s)
        if hi is None:
            return b, width.get(b, 1) - 1, 0
        return b, hi, lo

    for d, ports in (("in", nl.inputs), ("out", nl.outputs)):
        groups: dict[str, list[int]] = {}
        order = []
        total_bits = 0
        for s in ports:
            b, hi, lo = ref(s)
            if b not in groups:
                order.append(b)
            total_bits += hi - lo + 1
            if total_bits > 4 * MAX_BIT:
                raise SchemaError(f"포트 비트가 너무 많습니다 (> {4 * MAX_BIT}).")
            groups.setdefault(b, []).extend(range(lo, hi + 1))
        for b in order:
            bits = sorted(set(groups[b]))
            runs, start = [], bits[0]
            for x, y in zip(bits, bits[1:] + [None]):
                if y != x + 1:
                    runs.append((x, start))
                    start = y
            for hi, lo in runs:
                name = b if (hi, lo) == (width.get(b, 1) - 1, 0) else (f"{b}[{hi}:{lo}]" if hi != lo else f"{b}[{hi}]")
                iv.ports.append(IPort(name, d, b, hi, lo))
    iv.widths = dict(width)
    for c in nl.cells:
        pins = []
        for p, n in c.pins.items():
            d = "out" if p in c.outs else "in"
            if "'" in n or re.fullmatch(r"\d+", n):
                pins.append(IPin(p, d, const=n))
            else:
                b, hi, lo = ref(n)
                pins.append(IPin(p, d, b, hi, lo))
        iv.cells.append(ICell(c.name, c.kind, c.label, pins, 1, "", {}, c.func, c.func_src))
    iv.warnings = list(nl.warnings)
    return iv


# ---------------------------------------------------------------- 비트별 셀 묶기

def merge_slices(iv: IView) -> int:
    """이름이 base[i] / base_i_ 인 같은 종류 셀들의 핀이 같은 버스의 비트 i(+일정한 차)이면 한 기호로 묶는다.
    묶은 묶음 수를 돌려준다."""
    groups: dict[tuple, list[tuple[int, ICell]]] = {}
    for c in iv.cells:
        m = SLICE_NAME.match(c.name)
        if not m or c.kind in ("inst", "ripper", "const") or c.width != 1:
            continue
        idx = int(m.group(2) if m.group(2) is not None else m.group(3))
        key = (m.group(1), c.kind, c.label, c.func, tuple(p.name for p in c.pins))
        groups.setdefault(key, []).append((idx, c))
    merged = 0
    remove: set[int] = set()
    new_cells: list[tuple[int, ICell]] = []
    pos = {id(c): i for i, c in enumerate(iv.cells)}
    for key, members in groups.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda t: t[0])
        runs: list[list[tuple[int, ICell]]] = []
        cur: list[tuple[int, ICell]] = []
        cls: list | None = None

        def classify(a: ICell, b: ICell, da: int):
            """두 셀 핀 비교: 같으면 ('s',), 비트가 da만큼 차이 나면 ('v', 차), 아니면 None."""
            out = []
            for pa, pb in zip(a.pins, b.pins):
                if pa.const is not None or pb.const is not None or pa.unconnected or pb.unconnected:
                    if (pa.const, pa.unconnected) == (pb.const, pb.unconnected):
                        out.append(("s",))
                        continue
                    return None
                if (pa.base, pa.hi, pa.lo) == (pb.base, pb.hi, pb.lo):
                    out.append(("s",))
                elif pa.base == pb.base and pa.hi == pa.lo and pb.hi == pb.lo and pb.lo - pa.lo == da:
                    out.append(("v",))
                else:
                    return None
            return out if any(x[0] == "v" for x in out) else None

        for idx, c in members:
            if cur and idx == cur[-1][0] + 1:
                k = classify(cur[-1][1], c, 1)
                if k is not None and (cls is None or k == cls):
                    cls = k
                    cur.append((idx, c))
                    continue
            if len(cur) >= 2:
                runs.append(cur)
            cur, cls = [(idx, c)], None
        if len(cur) >= 2:
            runs.append(cur)
        for run in runs:
            first, last = run[0][1], run[-1][1]
            lo_i, hi_i = run[0][0], run[-1][0]
            pins = []
            for pa, pz in zip(first.pins, last.pins):
                if pa.base is not None and (pa.base, pa.hi) != (pz.base, pz.hi):
                    pins.append(IPin(pa.name, pa.dir, pa.base, pz.hi, pa.lo))
                else:
                    pins.append(IPin(pa.name, pa.dir, pa.base, pa.hi, pa.lo, pa.const, pa.unconnected))
            base = key[0]
            mc = ICell(f"{base}[{hi_i}:{lo_i}]", first.kind, first.label, pins, len(run), first.src,
                       dict(first.params, merged=", ".join(c.name for _, c in run)), first.func, first.func_src)
            for _, c in run:
                remove.add(id(c))
            new_cells.append((pos[id(first)], mc))
            merged += 1
    if merged:
        at = {p: c for p, c in new_cells}
        out = []
        for i, c in enumerate(iv.cells):
            if i in at:
                out.append(at[i])
            if id(c) not in remove:
                out.append(c)
        iv.cells = out
    return merged


# ---------------------------------------------------------------- 단순 연결(BUF) 합치기

def fold_buffers(iv: IView) -> int:
    """assign y = x (BUF, 폭 전체) → 넷 하나로. 포트끼리 바로 잇는 경우만 버퍼를 남긴다."""
    port_bases = {p.base for p in iv.ports}
    driven: dict[str, int] = {}
    for c in iv.cells:
        for p in c.pins:
            if p.dir == "out" and p.base:
                driven[p.base] = driven.get(p.base, 0) + 1
    for p in iv.ports:
        if p.dir != "out":
            driven[p.base] = driven.get(p.base, 0) + 1
    rename: dict[str, str] = {}

    def root(n: str) -> str:
        seen = 0
        while n in rename and seen < 64:
            n = rename[n]
            seen += 1
        return n

    keep = []
    folded = 0
    for c in iv.cells:
        if c.kind == "buf" and c.label in ("BUF", "assign") and not c.params.get("cell") and len(c.pins) == 2:
            a = next((p for p in c.pins if p.dir == "in"), None)
            y = next((p for p in c.pins if p.dir == "out"), None)
            if a and y and a.base and y.base:
                x, z = root(a.base), root(y.base)
                wx, wz = iv.widths.get(x, 1), iv.widths.get(z, 1)
                full = (a.hi, a.lo) == (wx - 1, 0) and (y.hi, y.lo) == (wz - 1, 0) and wx == wz
                if full and x != z and driven.get(z, 0) == 1 and "$drv" not in z:   # 두 번째 구동은 보여야 한다
                    if z not in port_bases:
                        rename[z] = x
                    elif x not in port_bases:
                        rename[x] = z
                    else:
                        keep.append(c)
                        continue
                    folded += 1
                    continue
        keep.append(c)
    if not rename:
        return 0
    iv.cells = keep
    for c in iv.cells:
        for p in c.pins:
            if p.base:
                p.base = root(p.base)
    for p in iv.ports:
        p.base = root(p.base)
    iv.clocks = {root(n) for n in iv.clocks}
    iv.resets = {root(n) for n in iv.resets}
    for k in list(rename):
        iv.alias[k] = root(k)
    return folded


# ---------------------------------------------------------------- 중간 모델 → 그릴 넷리스트 (리퍼)

def _nname(base: str, hi: int, lo: int, width: int) -> str:
    if (hi, lo) == (width - 1, 0):
        return base
    return f"{base}[{hi}]" if hi == lo else f"{base}[{hi}:{lo}]"


def resolve(iv: IView, name: str = "") -> Netlist:
    """버스 참조(넷, 상위, 하위)를 선 하나하나의 넷 이름으로 바꾼다. 일부만 쓰면 SPLIT 리퍼,
    여러 곳에서 모이면 CONCAT 리퍼를 넣는다."""
    nl = Netlist(name or iv.module)
    nl.warnings = list(iv.warnings)
    W = lambda b: iv.widths.get(b, 1)  # noqa: E731
    drivers: dict[str, list[tuple]] = {}     # base → [(hi, lo, 끝점)]
    loads: dict[str, list[tuple]] = {}
    for i, p in enumerate(iv.ports):
        ep = ("port", i)
        if p.dir in ("in", "inout"):
            drivers.setdefault(p.base, []).append((p.hi, p.lo, ep))
        else:
            loads.setdefault(p.base, []).append((p.hi, p.lo, ep))
    for ci, c in enumerate(iv.cells):
        for pi, p in enumerate(c.pins):
            if p.base is None:
                continue
            (drivers if p.dir == "out" else loads).setdefault(p.base, []).append((p.hi, p.lo, ("cell", ci, pi)))
    netname: dict[tuple, str] = {}   # 끝점 → 넷 이름
    used_names: set[str] = set()
    too_many: set[tuple] = set()
    extra: list[Cell] = []
    split_of: dict[tuple, Cell] = {}
    cat_of: dict[tuple, str] = {}

    def dname(base, d) -> str:
        hi, lo, ep = d
        n = _nname(base, hi, lo, W(base))
        netname[ep] = n
        used_names.add(n)
        return n

    def split_out(base, d, hi, lo) -> str:
        """드라이버 d의 [hi:lo] 부분 → SPLIT 리퍼 출력 넷 이름."""
        key = (base, d[2])
        rip = split_of.get(key)
        if rip is None:
            rip = Cell(f"split:{_nname(base, d[0], d[1], W(base))}", "ripper", "SPLIT", {"I": dname(base, d)}, [],
                       width=d[0] - d[1] + 1, params={"labels": {"I": ""}})
            split_of[key] = rip
            extra.append(rip)
        pin = f"[{hi}:{lo}]" if hi != lo else f"[{hi}]"
        n = f"{base}[{hi}]" if hi == lo else f"{base}[{hi}:{lo}]"
        if pin not in rip.pins:
            rip.pins[pin] = n
            rip.outs.append(pin)
            rip.params["labels"][pin] = pin
        return n

    for base in sorted(set(drivers) | set(loads)):
        ds = sorted(drivers.get(base, []), key=lambda d: -d[0])
        if len(ds) > 1:
            for a, b in zip(ds, ds[1:]):
                if b[0] >= a[1]:
                    nl.warnings.append(f"넷 '{base}' 의 비트를 여러 곳에서 구동합니다 — 겹치는 비트는 먼저 나온 것만 그렸습니다")
                    break
        for d in ds:
            dname(base, d)
        cover_of: dict[tuple, tuple] = {}      # 같은 (hi, lo)를 읽는 곳이 많아도 한 번만 계산
        for hi, lo, ep in loads.get(base, []):
            if (hi, lo) not in cover_of:
                cv = [d for d in ds if d[1] <= hi and d[0] >= lo]
                cover_of[(hi, lo)] = (cv, next((d for d in cv if (d[0], d[1]) == (hi, lo)), None))
            cover, exact = cover_of[(hi, lo)]
            if exact:
                netname[ep] = netname[exact[2]]
            elif len(cover) == 1 and cover[0][0] >= hi and cover[0][1] <= lo:
                netname[ep] = split_out(base, cover[0], hi, lo)
                used_names.add(netname[ep])
            elif not cover or len(cover) > MAX_RIPPER_PIECES:
                # 구동 없음 → 점선 입력. 조각이 너무 많으면(리퍼 하나가 페이지보다 커짐) 이름으로만 잇는다
                netname[ep] = _nname(base, hi, lo, W(base))
                if cover and (base, hi, lo) not in too_many:
                    too_many.add((base, hi, lo))
                    nl.warnings.append(f"넷 '{_nname(base, hi, lo, W(base))}' 은(는) 구동하는 조각이 {len(cover)}개로 너무 많아 "
                                       f"묶음(CONCAT) 기호 없이 이름(점선 입력)으로만 표시했습니다 (상한 {MAX_RIPPER_PIECES})")
                used_names.add(netname[ep])
            else:
                key = (base, hi, lo)
                if key not in cat_of:
                    out = _nname(base, hi, lo, W(base))
                    if out in used_names:
                        out = f"{out}·cat"
                    cat = Cell(f"cat:{out}", "ripper", "CONCAT", {}, ["Y"], width=hi - lo + 1, params={"labels": {"Y": ""}})
                    k = 0
                    b = hi
                    j = 0                     # ds는 상위 비트 순 → 한 번 훑기 (조각 수 + 드라이버 수)
                    while b >= lo:            # 상위 비트부터 조각마다 입력 하나
                        while j < len(ds) and ds[j][1] > b:
                            j += 1
                        d = ds[j] if j < len(ds) and ds[j][0] >= b else None
                        if d is None:
                            nb = max(lo, ds[j][0] + 1) if j < len(ds) else lo
                            pin = f"I{k}"
                            cat.pins[pin] = ""
                            cat.params["labels"][pin] = f"[{b}:{nb}] ?"
                            nl.warnings.append(f"넷 '{base}[{b}:{nb}]' 을(를) 구동하는 곳이 없습니다")
                            b = nb - 1
                        else:
                            plo = max(lo, d[1])
                            pin = f"I{k}"
                            if (b, plo) == (d[0], d[1]):
                                cat.pins[pin] = netname[d[2]]
                            else:
                                cat.pins[pin] = split_out(base, d, b, plo)
                            cat.params["labels"][pin] = f"[{b}:{plo}]" if b != plo else f"[{b}]"
                            b = plo - 1
                        k += 1
                    cat.pins["Y"] = out
                    extra.append(cat)
                    cat_of[key] = out
                netname[ep] = cat_of[key]
    # 셀
    for ci, c in enumerate(iv.cells):
        pins: dict[str, str] = {}
        outs: list[str] = []
        consts: dict[str, str] = {}
        for pi, p in enumerate(c.pins):
            if p.const is not None:
                consts[p.name] = p.const
                pins[p.name] = ""
            elif p.unconnected or p.base is None:
                pins[p.name] = ""
            else:
                pins[p.name] = netname.get(("cell", ci, pi), _nname(p.base, p.hi, p.lo, W(p.base)))
            if p.dir == "out":
                outs.append(p.name)
        cell = Cell(c.name, c.kind, c.label, pins, outs, c.func, c.func_src, width=c.width, src=c.src,
                    consts=consts, params=dict(c.params))
        nl.cells.append(cell)
    nl.cells += extra
    # 포트
    for i, p in enumerate(iv.ports):
        n = netname.get(("port", i), _nname(p.base, p.hi, p.lo, W(p.base)))
        if p.dir in ("in", "inout"):
            nl.inputs.append(n)
            nl.port_label[f"in:{n}"] = p.name + (" ↔" if p.dir == "inout" else "")
        else:
            nl.outputs.append(n)
            nl.port_label[f"out:{n}"] = p.name
    # 넷 폭
    for c in nl.cells:
        for p, n in c.pins.items():
            if n:
                b, hi, lo = _parse_ref(n.replace("·cat", ""))
                if hi is None:
                    nl.widths[n] = W(b)
                else:
                    nl.widths[n] = hi - lo + 1
    for n in nl.inputs + nl.outputs:
        b, hi, lo = _parse_ref(n)
        nl.widths[n] = W(b) if hi is None else hi - lo + 1
    nl.widths = {k: v for k, v in nl.widths.items() if v > 1}
    nl.meta = {"module": iv.module, "path": iv.path, "src": iv.src, "lang": iv.lang,
               "clocks": set(iv.clocks), "resets": set(iv.resets), "alias": dict(iv.alias)}
    return nl


# ---------------------------------------------------------------- 범위 좁히기 · 페이지 나누기

def _graph(nl: Netlist):
    drv: dict[str, int] = {}
    lds: dict[str, list[int]] = {}
    for i, c in enumerate(nl.cells):
        for p, n in c.pins.items():
            if not n or p in c.consts:
                continue
            if p in c.outs:
                drv.setdefault(n, i)
            else:
                lds.setdefault(n, []).append(i)
    return drv, lds


def cone(nl: Netlist, pattern: str, depth: int = 4) -> tuple[Netlist, int]:
    """이름이 pattern(글롭)에 맞는 넷의 입력 쪽(fan-in)·출력 쪽(fan-out) depth 단계 셀만 남긴다.
    레지스터는 지나가지 않는다 (시드 바로 옆 레지스터는 포함). (새 넷리스트, 시드 넷 수)."""
    drv, lds = _graph(nl)
    nets = set(drv) | set(lds) | set(nl.inputs) | set(nl.outputs)
    pats = [x.strip() for x in pattern.split(",") if x.strip()]
    seeds = {n for n in nets if any(fnmatch.fnmatchcase(n, p) or fnmatch.fnmatchcase(re.sub(r"\[.*$", "", n), p)
                                     for p in pats)}
    keep: set[int] = set()
    seq = {i for i, c in enumerate(nl.cells) if c.kind in ("reg", "rlatch", "dff", "latch")}
    q = deque()
    for n in seeds:
        if n in drv:
            q.append((drv[n], 1, "in"))
        for i in lds.get(n, []):
            q.append((i, 1, "out"))
    seen: set[tuple[int, str]] = set()
    while q:
        i, d, way = q.popleft()
        if (i, way) in seen:
            continue
        seen.add((i, way))
        keep.add(i)
        if d >= depth or (i in seq and d > 1):
            continue
        c = nl.cells[i]
        if way == "in":
            for p, n in c.pins.items():
                if p not in c.outs and n in drv:
                    q.append((drv[n], d + 1, "in"))
        else:
            for p in c.outs:
                for j in lds.get(c.pins[p], []):
                    q.append((j, d + 1, "out"))
    sub = subnetlist(nl, keep, None, nl.name)
    return sub, len(seeds)


def subnetlist(nl: Netlist, keep: set[int], page_of: dict[int, str] | None, name: str, graph=None) -> Netlist:
    """셀 일부만 담은 넷리스트. 밖에서 오는/밖으로 가는 넷은 다른 페이지 연결(offin/offout)로."""
    drv, lds = graph or _graph(nl)
    sub = Netlist(name)
    sub.cells = [nl.cells[i] for i in sorted(keep)]
    sub.widths = dict(nl.widths)
    sub.meta = dict(nl.meta)
    sub.warnings = []
    used_in: set[str] = set()
    used_out: set[str] = set()
    for i in keep:
        c = nl.cells[i]
        for p, n in c.pins.items():
            if not n or p in c.consts:
                continue
            (used_out if p in c.outs else used_in).add(n)
    ins = set(nl.inputs)
    for n in nl.inputs:
        if n in used_in:
            sub.inputs.append(n)
            sub.port_label[f"in:{n}"] = nl.port_label.get(f"in:{n}", n)
    for n in nl.outputs:
        if n in used_out or (n in ins and n in used_in):
            sub.outputs.append(n)
            sub.port_label[f"out:{n}"] = nl.port_label.get(f"out:{n}", n)
    for n in sorted(used_in):
        if n in ins or n in used_out:
            continue
        if n in drv:
            src = page_of.get(drv[n]) if page_of else None
            sub.offin[n] = [src] if src else []
    for n in sorted(used_out):
        tgts = []
        for j in lds.get(n, []):
            if j not in keep:
                t = page_of.get(j) if page_of else None
                if t and t not in tgts:
                    tgts.append(t)
                elif not page_of and "" not in tgts:
                    tgts.append("")
        if tgts:
            sub.offout[n] = [t for t in tgts if t]
    return sub


def localize_port_splits(sub: Netlist, nl: Netlist, drv: dict[str, int]) -> int:
    """입력 포트를 바로 자르는 SPLIT의 가지는 페이지 사이로 보내지 않는다: 그 가지를 쓰는 페이지마다 포트와 SPLIT을
    다시 그린다 (꼬리표 한 쌍 대신 포트 하나). 가지를 이 페이지에서 쓰지 않으면 원래 SPLIT에서도 뺀다.
    출력 포트인 가지는 그대로. 바꾼 넷 수. O(이 페이지의 핀)."""
    ins, outs = set(nl.inputs), set(nl.outputs)

    def port_split(c: Cell) -> str:
        if c.kind != "ripper" or len(c.outs) < 2 or c.consts:
            return ""
        src = [n for p, n in c.pins.items() if p not in c.outs]
        return src[0] if len(src) == 1 and src[0] in ins else ""

    need: dict[int, set[str]] = {}
    for n in list(sub.offin):
        i = drv.get(n)
        if i is not None and n not in outs and port_split(nl.cells[i]):
            need.setdefault(i, set()).add(n)
    loads: set[str] = set()
    for c in sub.cells:
        loads.update(n for p, n in c.pins.items() if n and p not in c.outs)
    changed = 0
    for k, c in enumerate(list(sub.cells)):            # 이 페이지에 있는 원래 SPLIT: 다른 페이지로만 가는 가지는 뺀다
        src = port_split(c)
        if not src:
            continue
        keep = [o for o in c.outs if c.pins[o] in loads or c.pins[o] in outs or c.pins[o] not in sub.offout]
        gone = [c.pins[o] for o in c.outs if o not in keep]
        if not gone:
            continue
        for n in gone:
            sub.offout.pop(n, None)
            changed += 1
        if keep:
            sub.cells[k] = replace(c, pins={p: n for p, n in c.pins.items() if p not in c.outs or p in keep},
                                   outs=keep, params=dict(c.params))
        else:
            sub.cells[k] = None
    sub.cells = [c for c in sub.cells if c is not None]
    for i, nets in need.items():                       # 다른 페이지의 SPLIT 가지를 쓰는 곳: 포트 + SPLIT 복사
        c = nl.cells[i]
        keep = [o for o in c.outs if c.pins[o] in nets]
        sub.cells.append(replace(c, pins={p: n for p, n in c.pins.items() if p not in c.outs or p in keep},
                                 outs=keep, params=dict(c.params)))
        src = port_split(c)
        if src not in sub.inputs:
            sub.inputs.append(src)
            sub.port_label[f"in:{src}"] = nl.port_label.get(f"in:{src}", src)
        for n in nets:
            sub.offin.pop(n, None)
            changed += 1
    return changed


def clock_of(c: Cell) -> str:
    """셀의 클록 넷. 레지스터는 클록 핀, 하위 모듈·블랙박스(동기화기 등)는 클록 이름 핀이 정확히 하나일 때 그 넷."""
    for p, n in c.pins.items():
        if sch._pin_role(c, p) == "clock" and n:
            return n
    if c.kind in ("inst", "bbox"):
        ck = {n for p, n in c.pins.items() if p not in c.outs and n and CLOCK_PIN_RX.search(p)}
        if len(ck) == 1:
            return next(iter(ck))
    return ""


def cones(nl: Netlist) -> list[tuple[str, list[int], list[str]]]:
    """셀을 출력 콘으로 묶는다: 싱크(레지스터·하위 모듈·블랙박스·출력 포트)마다 그리로 들어가는 조합 논리.
    클록 도메인 → 싱크 이름 순. 각 콘 안은 단계(level) 순. [(도메인, 셀들, 싱크 이름들)]. O(셀·핀)."""
    n = len(nl.cells)
    drv, lds = _graph(nl)
    seq = [c.kind in ("reg", "rlatch", "dff", "latch", "icg") for c in nl.cells]
    sinks: list[tuple[str, str, int | None, list[int]]] = []   # (도메인, 이름, 싱크 셀, 시작 셀)
    for i, c in enumerate(nl.cells):
        if seq[i] or c.kind in ("inst", "bbox"):
            starts = [drv[nn] for p, nn in c.pins.items() if p not in c.outs and nn in drv]
            sinks.append((clock_of(c) or "~", c.name, i, starts))
    for o in nl.outputs:
        if o in drv:
            sinks.append(("~~", o, None, [drv[o]]))
    sinks.sort(key=lambda t: (t[0], t[1]))
    owner = [-1] * n
    units: list[tuple[str, list[int], list[str]]] = []
    for si, (dom, sname, cell, starts) in enumerate(sinks):
        members = []
        if cell is not None and owner[cell] < 0:
            owner[cell] = si
            members.append(cell)
        q = deque(s for s in starts if not seq[s] and nl.cells[s].kind not in ("inst", "bbox"))
        while q:
            i = q.popleft()
            if owner[i] >= 0:
                continue
            owner[i] = si
            members.append(i)
            for p, nn in nl.cells[i].pins.items():
                if p not in nl.cells[i].outs and nn in drv:
                    j = drv[nn]
                    if owner[j] < 0 and not seq[j] and nl.cells[j].kind not in ("inst", "bbox"):
                        q.append(j)
        if members:
            units.append((dom, members, [sname]))
    rest = [i for i in range(n) if owner[i] < 0]
    if rest:
        units.append(("~~~", rest, []))
    # 콘 안 순서: 싱크에서 입력 쪽으로 깊이 우선, 뒤 순서(post-order) — 앞부분을 잘라 한 페이지에 두면 완전한
    # 부분 나무(가지 끝 → 그 가지의 뿌리)가 함께 가서, 페이지 사이를 건너는 넷이 단계(level) 순서로 자를 때보다 훨씬 적다
    for _, mem, _ in units:
        inside = set(mem)
        order: list[int] = []
        done: set[int] = set()
        for root in list(reversed(mem)):        # BFS 순서의 뒤쪽(싱크 쪽)부터 뿌리로
            if root in done:
                continue
            stack = [(root, False)]
            while stack:
                i, expanded = stack.pop()
                if expanded:
                    order.append(i)
                    continue
                if i in done:
                    continue
                done.add(i)
                stack.append((i, True))
                c = nl.cells[i]
                ins = [nn for p, nn in c.pins.items() if p not in c.outs and nn in drv]
                for nn in reversed(ins):
                    j = drv[nn]
                    if j in inside and j not in done:
                        stack.append((j, False))
        mem[:] = order
    return _order_cones(nl, units, drv, lds)


CONE_ORDER_MAX = 600     # 콘이 이보다 많으면 연결 순서로 다시 줄 세우지 않는다 (O(콘²) 상한)


def _order_cones(nl: Netlist, units: list, drv: dict, lds: dict) -> list:
    """이어진 콘끼리 이웃하게 줄 세운다 (페이지를 콘 순서로 채우므로 → 페이지 사이 꼬리표가 줄어든다).
    클록이 하나 이하면 모든 콘을 한 줄로, 여럿이면 도메인마다. 탐욕: 앞에 놓은 콘들과 넷을 가장 많이 나누는 콘을 다음에."""
    if len(units) < 3 or len(units) > CONE_ORDER_MAX:
        return units
    of = {}
    for k, (_, mem, _) in enumerate(units):
        for i in mem:
            of[i] = k
    w: list[dict[int, int]] = [dict() for _ in units]
    for net, i in drv.items():
        a = of.get(i)
        if a is None:
            continue
        for j in lds.get(net, []):
            b = of.get(j)
            if b is not None and b != a:
                w[a][b] = w[a].get(b, 0) + 1
                w[b][a] = w[b].get(a, 0) + 1
    real = {d for d, _, _ in units if not d.startswith("~")}
    pools: dict[str, list[int]] = {}
    for k, (d, _, _) in enumerate(units):
        pools.setdefault("" if len(real) <= 1 else d, []).append(k)
    out: list = []
    for key in sorted(pools):
        left = list(pools[key])
        placed: list[int] = []
        score: dict[int, float] = {k: 0.0 for k in left}
        while left:
            if not placed:
                k = left[0]
            else:
                k = max(left, key=lambda x: (score[x], -left.index(x)))
            left.remove(k)
            placed.append(k)
            for b, c in w[k].items():          # 최근에 놓은 콘과의 연결을 더 무겁게 (오래된 것은 줄인다)
                if b in score:
                    score[b] += c
            for x in left:
                score[x] *= 0.7
        out += [units[k] for k in placed]
    return out


def partition(nl: Netlist, max_cells: int) -> list[tuple[list[int], dict]]:
    """셀 번호 묶음(페이지 후보)과 그 묶음 설명. 클록 도메인 → 출력 콘(레지스터·출력 포트로 들어가는 조합 논리) 순으로
    묶고, 한 묶음이 max_cells를 넘으면 위상 순서로 자른다. 설명: {"domains": [클록 넷…], "sinks": [콘 이름…],
    "cuts": [묶음 안에서 콘이 시작하는 자리…]} — 페이지를 채울 때 콘 경계에서 자르려고."""
    n = len(nl.cells)
    if n <= max_cells:
        doms = sorted({clock_of(c) for c in nl.cells if clock_of(c)})
        return [(list(range(n)), {"domains": doms, "sinks": [], "whole": True, "cuts": [0]})]
    pieces: list[tuple[str, list[int], list[str]]] = []
    for dom, mem, names in cones(nl):
        for k in range(0, len(mem), max_cells):
            pieces.append((dom, mem[k:k + max_cells], names))
    pages: list[tuple[list[int], dict]] = []
    cur: list[int] = []
    cur_doms: list[str] = []
    cur_sinks: list[str] = []
    cur_cuts: list[int] = []
    cur_dom = None
    for dom, mem, names in pieces:
        if cur and (len(cur) + len(mem) > max_cells or (dom != cur_dom and len(cur) >= max_cells // 2)):
            pages.append((cur, {"domains": cur_doms, "sinks": cur_sinks, "cuts": cur_cuts}))
            cur, cur_doms, cur_sinks, cur_cuts = [], [], [], []
        cur_cuts.append(len(cur))
        cur += mem
        if dom not in cur_doms:
            cur_doms.append(dom)
        for nm in names:
            if nm not in cur_sinks:
                cur_sinks.append(nm)
        cur_dom = dom
    if cur:
        pages.append((cur, {"domains": cur_doms, "sinks": cur_sinks, "cuts": cur_cuts}))
    return pages


RIPPER_MAX_BRANCHES = 24     # 리퍼 하나의 가지 수 상한 (넘으면 여러 개로 접는다 → 페이지가 너무 길어지지 않게)


def fold_wide(nl: Netlist, limit: int = RIPPER_MAX_BRANCHES) -> int:
    """가지가 limit보다 많은 리퍼를 접는다. SPLIT: 같은 버스를 받는 리퍼 여러 개로 나눈다.
    CONCAT: 조각마다 작은 CONCAT → 중간 버스 → 마지막 CONCAT (두 단계). 접은 리퍼 수. O(셀·핀)."""
    out: list[Cell] = []
    folded = 0
    for c in nl.cells:
        if c.kind != "ripper":
            out.append(c)
            continue
        ins = [p for p in c.pins if p not in c.outs]
        labels = c.params.get("labels", {}) if isinstance(c.params.get("labels"), dict) else {}
        if len(ins) == 1 and len(c.outs) > limit:
            for k in range(0, len(c.outs), limit):
                part = c.outs[k:k + limit]
                cc = Cell(f"{c.name}#{k // limit + 1}", "ripper", c.label, {ins[0]: c.pins[ins[0]]}, list(part),
                          width=c.width, src=c.src, params={**c.params, "labels": {p: labels.get(p, "") for p in [ins[0]] + part}})
                for p in part:
                    cc.pins[p] = c.pins[p]
                out.append(cc)
            folded += 1
        elif len(c.outs) == 1 and len(ins) > limit:
            y = c.outs[0]
            final = Cell(c.name, "ripper", c.label, {}, [], width=c.width, src=c.src, params={**c.params, "labels": {}})
            for k in range(0, len(ins), limit):
                part = ins[k:k + limit]
                mid = f"{c.pins[y]}#{k // limit + 1}"
                wsum = sum(nl.widths.get(c.pins[p], 1) for p in part)
                nl.widths[mid] = wsum
                cc = Cell(f"{c.name}#{k // limit + 1}", "ripper", c.label, {}, ["Y"], width=wsum, src=c.src,
                          params={**c.params, "labels": {**{p: labels.get(p, "") for p in part}, "Y": ""}})
                for p in part:
                    cc.pins[p] = c.pins[p]
                cc.pins["Y"] = mid
                out.append(cc)
                first, last = labels.get(part[0], ""), labels.get(part[-1], "")
                final.pins[f"P{k // limit}"] = mid
                final.params["labels"][f"P{k // limit}"] = f"{first}…{last}" if first or last else f"#{k // limit + 1}"
            final.pins[y] = c.pins[y]
            final.outs.append(y)
            final.params["labels"][y] = labels.get(y, "")
            out.append(final)
            folded += 1
        else:
            out.append(c)
    if folded:
        nl.cells = out
    return folded


def describe(label: dict, display: dict | None = None, multi_domain: bool = True) -> tuple[str, str]:
    """묶음 설명 → (짧은 꼬리 (페이지 이름용), 긴 설명 (목차·제목용)). 클록이 하나뿐이면 이름에는 콘만."""
    display = display or {}
    doms = [d for d in label.get("domains", []) if not d.startswith("~")]
    kinds = []
    if any(d == "~~" for d in label.get("domains", [])):
        kinds.append("출력 포트")
    if any(d in ("~", "~~~") for d in label.get("domains", [])):
        kinds.append("조합·기타")
    sinks = [display_of(x, display).replace("$", "") for x in label.get("sinks", [])]
    short_dom = doms[0] if doms else (kinds[0] if kinds else "")
    short_sink = sinks[0] if sinks else ""
    if not multi_domain and short_sink and doms:
        short_dom = ""
    short_sink = re.sub(r"(_q)?_reg$", "", short_sink)
    tail = " ".join(x for x in (short_dom, short_sink) if x)
    long = []
    if doms:
        long.append("클록 " + ", ".join(doms[:3]) + (f" 외 {len(doms) - 3}" if len(doms) > 3 else ""))
    long += kinds
    if sinks:
        long.append("콘: " + ", ".join(sinks[:4]) + (f" 외 {len(sinks) - 4}" if len(sinks) > 4 else ""))
    if label.get("whole"):
        return ("", " · ".join(long))
    return tail, " · ".join(long)


NAME_MAX = 28          # 다른 페이지 꼬리표 이름 길이 상한
_OP_TXT = {"ADD": "+", "SUB": "-", "MUL": "*", "CMP": "<", "EQ": "==", "SHIFT": "<<"}
_GATE_TXT = {"and": "&", "or": "|", "xor": "^", "xnor": "~^", "nand": "~&", "nor": "~|"}
_OP_WORD = {"rmux": "mux", "ripper": "cat", "op": "op", "and": "and", "or": "or", "xor": "xor", "xnor": "xnor",
            "nand": "nand", "nor": "nor", "not": "not", "buf": "buf", "logic": "f", "const": "const"}
_ZERO = re.compile(r"^(?:'0|0+|\d*'[bhdo]0+|\d+'[bhdo]?[0_]+)$", re.I)
_IDENT = re.compile(r"^[A-Za-z_][\w.]*(\[[^\]]*\])?$")


def display_names(nl: Netlist) -> dict[str, str]:
    """도구가 만든 임시 넷 이름($mux124, $n3, $pin2 …) → 사람이 읽을 이름. RTL 신호 이름으로 만든다:
    1) 짧은 식: 피연산자가 RTL 이름·상수인 식 (state_q==IDLE, cnt+1, we?a:b, data_rdata_i[15:0]→zext32, {a,b}, x[3:0])
    2) 안 되면 가장 가까운 RTL 신호(구동하는 레지스터·포트·이름 있는 넷) + 연산: ls_fsm_cs·mux, pmp_err_q·or[3]
    3) 그래도 없으면 '구동 셀.핀'. 결과에는 '$'가 남지 않는다. 같은 이름이 여러 넷에 붙는 것은 꼬리표를 만들 때
    (drawing.Namer) 구별한다."""
    drv_cell: dict[str, tuple[Cell, str]] = {}
    load_cell: dict[str, tuple[Cell, str]] = {}
    for c in nl.cells:
        for p, nn in c.pins.items():
            if not nn or p in c.consts:
                continue
            if p in c.outs:
                drv_cell.setdefault(nn, (c, p))
            else:
                load_cell.setdefault(nn, (c, p))
    memo: dict[tuple[str, int], str | None] = {}

    def rng_of(nn: str) -> str:
        m = re.search(r"(\[[^\]]*\])$", nn)
        return m.group(1) if m else ""

    def paren(x: str) -> str:
        return x if _IDENT.match(x) or x.startswith(("{", "(")) or "'" in x and " " not in x else f"({x})"

    def cell_name(c: Cell) -> str:
        if "$" not in c.name:
            return _short_cell(re.sub(r"(_q)?_reg$", "", c.name) if c.kind in ("reg", "rlatch") else c.name)
        where = c.src.rsplit(":", 1)[-1] if c.src else ""
        return f"{c.label}@L{where}" if where.isdigit() else c.label

    def data_ins(c: Cell) -> list[str]:
        ins = [q for q in c.pins if q not in c.outs]
        if c.kind == "rmux":       # 데이터 먼저, 선택은 뒤
            ins = [q for q in ins if not q.upper().startswith("S")] + [q for q in ins if q.upper().startswith("S")]
        return ins

    def expr(nn: str, depth: int) -> str | None:
        if not nn:
            return None
        if "$" not in nn:
            return nn
        if depth <= 0:
            return None
        key = (nn, depth)
        if key in memo:
            return memo[key]
        memo[key] = None                      # 되먹임 고리 방지
        res = None
        if nn in drv_cell:
            c, p = drv_cell[nn]
            ins = [q for q in c.pins if q not in c.outs and (c.pins[q] or q in c.consts)]

            def arg(q: str) -> str | None:
                if q in c.consts:
                    return sch.short(str(c.consts[q]), 12)
                return expr(c.pins[q], depth - 1)
            args = [arg(q) for q in ins]
            ok = all(x is not None for x in args)
            labels = c.params.get("labels", {}) if isinstance(c.params.get("labels"), dict) else {}
            if c.kind == "ripper" and len(ins) == 1 and len(c.outs) >= 1 and ok:
                lab = labels.get(p, "") or rng_of(nn)
                base = args[0]
                res = (re.sub(r"\[[^\]]*\]$", "", base) if _IDENT.match(base) and rng_of(base) else paren(base)) + lab
                if _IDENT.match(base) and rng_of(base) and lab.startswith("["):
                    # 이미 자른 신호를 다시 자를 때 원래 비트 번호로: x[15:8]의 [3:0] → x[11:8]
                    m1, m2 = re.match(r"\[(\d+)(?::(\d+))?\]$", rng_of(base)), re.match(r"\[(\d+)(?::(\d+))?\]$", lab)
                    if m1 and m2:
                        lo0 = int(m1.group(2) if m1.group(2) is not None else m1.group(1))
                        h, l_ = int(m2.group(1)), int(m2.group(2) if m2.group(2) is not None else m2.group(1))
                        res = re.sub(r"\[[^\]]*\]$", "", base) + (f"[{h + lo0}:{l_ + lo0}]" if h != l_ else f"[{h + lo0}]")
            elif c.kind == "ripper" and len(c.outs) == 1 and ok and args:
                nonc = [x for q, x in zip(ins, args) if q not in c.consts and not _ZERO.match(x)]
                zeros = [x for q, x in zip(ins, args) if q in c.consts or _ZERO.match(x)]
                w = c.width if c.width > 1 else nl.widths.get(nn, 1)
                if len(nonc) == 1 and zeros and ins and (ins[0] in c.consts or _ZERO.match(args[0])):
                    res = f"{nonc[0]}→zext{w}"
                elif len(set(args)) == 1 and len(args) > 1:
                    res = f"{{{len(args)}{{{args[0]}}}}}"
                else:
                    res = "{" + ",".join(args) + "}"
            elif c.kind == "op" and ok and args:
                sym = str(c.params.get("op") or _OP_TXT.get(c.label, c.label))
                sym = sym if len(sym) <= 3 else _OP_TXT.get(c.label, c.label.lower())
                res = f"{sym}{paren(args[0])}" if len(args) == 1 else sym.join(paren(x) for x in args)
            elif c.kind in _GATE_TXT and ok and args:
                if c.label == "REDUCE" or len(args) == 1:
                    res = f"{_GATE_TXT[c.kind]}{paren(args[0])}"
                else:
                    res = _GATE_TXT[c.kind].join(paren(x) for x in args)
            elif c.kind == "not" and ok and args:
                res = "~" + paren(args[0])
            elif c.kind == "buf" and ok and args:
                res = args[0]
            elif c.kind == "rmux" and ok:
                sel = [x for q, x in zip(ins, args) if q.upper().startswith("S")]
                dat = [x for q, x in zip(ins, args) if not q.upper().startswith("S")]
                if len(sel) == 1 and len(dat) == 2:
                    res = f"{paren(sel[0])}?{paren(dat[1])}:{paren(dat[0])}" if not c.params.get("cases") else None
            elif c.kind == "const":
                res = sch.short(str(c.params.get("value") or "?"), 16)
            elif c.kind == "logic" and ok and args and c.params.get("function") and c.params.get("op") == "function":
                res = f"{c.params['function']}({','.join(args)})"
            elif c.kind in ("inst", "bbox") and "$" not in c.name:
                res = f"{_short_cell(c.name)}.{p}"
            elif c.kind in ("reg", "rlatch"):
                res = cell_name(c)
        memo[key] = res
        return res

    def nearest_real(nn: str) -> tuple[str, str] | None:
        """뒤쪽(구동 방향)으로 가장 가까운 RTL 이름 넷과 바로 앞 셀 종류. 64개 넷까지만 본다."""
        if nn not in drv_cell:
            return None
        c0, _ = drv_cell[nn]
        word = _OP_WORD.get(c0.kind, c0.label.lower())
        if c0.kind == "op":
            word = _OP_TXT.get(c0.label, c0.label.lower())
        elif c0.kind == "ripper":
            word = "cat" if len(c0.outs) == 1 else "bits"
        elif c0.kind == "logic" and c0.params.get("op") == "bitmap":
            word = "bits"
        q = deque([nn])
        seen = {nn}
        steps = 0
        while q and steps < 64:
            cur = q.popleft()
            steps += 1
            if "$" not in cur and cur != nn:
                return cur, word
            if cur in drv_cell:
                c, _ = drv_cell[cur]
                if c.kind in ("reg", "rlatch", "inst", "bbox") and "$" not in c.name and cur != nn:
                    return cell_name(c), word
                for qn in data_ins(c):
                    x = c.pins.get(qn)
                    if x and qn not in c.consts and x not in seen:
                        seen.add(x)
                        q.append(x)
        return None

    loads_all: dict[str, list[tuple[Cell, str]]] = {}
    for c in nl.cells:
        for p, x in c.pins.items():
            if x and p not in c.outs and p not in c.consts:
                loads_all.setdefault(x, []).append((c, p))
    outs_set = set(nl.outputs)

    def nearest_load(nn: str) -> tuple[str, str] | None:
        """앞쪽(쓰는 방향)으로 가장 가까운 RTL 이름 넷·레지스터·출력 포트. 64개 넷까지만."""
        c0 = drv_cell.get(nn, (None, None))[0]
        word = (c0.label.lower() if c0 is not None else "net")
        q = deque([nn])
        seen = {nn}
        steps = 0
        while q and steps < 64:
            cur = q.popleft()
            steps += 1
            if cur != nn and ("$" not in cur or cur in outs_set):
                return cur, word
            for c, p in loads_all.get(cur, []):
                if c.kind in ("reg", "rlatch", "inst", "bbox") and "$" not in c.name:
                    return f"{cell_name(c)}.{p}", word
                for o in c.outs:
                    x = c.pins.get(o)
                    if x and x not in seen:
                        seen.add(x)
                        q.append(x)
        return None

    def name_of(nn: str) -> str:
        md = re.match(r"^(.*?)\$drv(\d+)(\[[^\]]*\])?$", nn)
        if md and "$" not in md.group(1):
            # rtlna 1.3.0: 한 넷의 두 번째 이후 구동을 옮긴 넷 → '원래 넷 (구동 N)'
            return f"{md.group(1)}{md.group(3) or ''} (구동 {int(md.group(2)) + 1})"
        for d in (3, 2, 1):
            e = expr(nn, d)
            if e and len(e) <= NAME_MAX and "$" not in e:
                return e
        near = nearest_real(nn)
        if near:
            src, word = near
            tail = f"·{word}{rng_of(nn)}"
            return sch.short(src, max(6, NAME_MAX - len(tail))) + tail
        fwd = nearest_load(nn)
        if fwd:          # 앞쪽에 RTL 이름이 없으면(입력이 상수·미연결·범위 밖) 이 넷이 들어가는 RTL 신호 이름으로
            dst, word = fwd
            if nn not in drv_cell:
                return "→" + sch.short(dst, NAME_MAX - 1 - len(rng_of(nn))) + rng_of(nn)
            tail = f"←{word}{rng_of(nn)}"
            return sch.short(dst, max(6, NAME_MAX - len(tail))) + tail
        if nn in drv_cell:
            c, p = drv_cell[nn]
            return f"{cell_name(c)}.{p}{rng_of(nn)}".replace("$", "")
        if nn in load_cell:
            c, p = load_cell[nn]
            return f"→ {cell_name(c)}.{p}{rng_of(nn)}".replace("$", "")
        return nn.replace("$", "")

    out: dict[str, str] = {}
    for nn in set(drv_cell) | set(load_cell):
        if "$" in nn:
            out[nn] = name_of(nn).replace("$", "")
    for nn, t in list(out.items()):         # 버스 이름 (다른 페이지 꼬리표를 합칠 때): 비트 번호가 넷과 같을 때만
        r = rng_of(nn)
        base = nn[:-len(r)] if r else ""
        if r and t.endswith(r) and ("\0" + base) not in out:
            out["\0" + base] = t[:-len(r)] + "\0"
    return out


def undriven_nets(nl: Netlist) -> list[str]:
    """셀이 읽는데 구동하는 셀·입력 포트가 없는 넷 (상수 제외). 부분 그림에서도 입력 전체를 정직하게 세려고."""
    driven = set(nl.inputs)
    read: list[str] = []
    for c in nl.cells:
        for p, nn in c.pins.items():
            if not nn or p in c.consts:
                continue
            if p in c.outs:
                driven.add(nn)
            else:
                read.append(nn)
    out = []
    seen = set()
    for nn in read + list(nl.outputs):
        if nn not in driven and nn not in seen and "'" not in nn:
            seen.add(nn)
            out.append(nn)
    return out


def display_of(net: str, display: dict) -> str:
    """넷의 표시 이름. 합친 버스('$not388[6:0]')도 같은 버스의 다른 조각 이름으로 만든다. '$'는 남기지 않는다."""
    if net in display:
        return display[net]
    if "$" not in net:
        return net
    m = re.match(r"^(.*?)(\[[^\]]*\])?$", net)
    base, rng = (m.group(1), m.group(2) or "") if m else (net, "")
    t = display.get("\0" + base)
    if t:
        head, _, tail = t.partition("\0")
        return head + rng + tail
    return net.replace("$", "")


def _short_cell(name: str) -> str:
    return name if len(name) <= 24 else "…" + name[-23:]


CLOCK_PIN_RX = re.compile(r"(^|_)(clk|clock|ck)(_?[a-z]?\d*)?(_i|_in)?$", re.I)
RESET_PIN_RX = re.compile(r"(^|_)(rst|reset|rstn|rst_n|clr)(_?n)?(_i|_ni|_in)?$", re.I)


def domains(nl: Netlist) -> tuple[list[str], dict[str, str]]:
    """클록 도메인 (클록 넷 목록)과 CDC 넷 {넷: '보내는 클록 → 받는 클록'}.
    조합 셀의 도메인 = 입력을 만드는 레지스터들의 도메인 합 (앞으로 한 번 전파, 선형)."""
    drv, lds = _graph(nl)
    n = len(nl.cells)
    seq = [c.kind in ("reg", "rlatch", "dff", "latch") for c in nl.cells]
    clk = [clock_of(c) if seq[i] else "" for i, c in enumerate(nl.cells)]
    known = {x for x in clk if x} | set((nl.meta or {}).get("clocks", ()) if isinstance(nl.meta, dict) else ())
    # 하위 모듈·블랙박스(동기화기 등)도 클록 넷을 받으면 그 도메인의 받는 쪽으로 본다 → 그 입력으로 넘어오는 선도 CDC
    for i, c in enumerate(nl.cells):
        if c.kind in ("inst", "bbox"):
            ck = [nn for p, nn in c.pins.items() if p not in c.outs and nn and (nn in known or CLOCK_PIN_RX.search(p))
                  and nn not in (nl.meta or {}).get("resets", ())]
            if len(set(ck)) == 1:
                seq[i] = True
                clk[i] = ck[0]
    clocks = sorted({x for x in clk if x})
    dom: list[set[str]] = [({clk[i]} if seq[i] and clk[i] else set()) for i in range(n)]
    level = _levels(nl, drv)
    for i in sorted(range(n), key=lambda k: level[k]):
        if seq[i]:
            continue
        acc: set[str] = set()
        for p, nn in nl.cells[i].pins.items():
            if p not in nl.cells[i].outs and nn in drv:
                acc |= dom[drv[nn]]
        dom[i] = acc
    cdc: dict[str, str] = {}
    for i, c in enumerate(nl.cells):
        if not seq[i] or not clk[i]:
            continue
        for p, nn in c.pins.items():
            if p in c.outs or sch._pin_role(c, p) in ("clock", "reset") or nn not in drv or nn == clk[i]:
                continue
            if c.kind in ("inst", "bbox") and (RESET_PIN_RX.search(p) or nn in (nl.meta or {}).get("resets", ())):
                continue
            src = dom[drv[nn]] - {clk[i]}
            if src:
                cdc[nn] = f"{', '.join(sorted(src))} → {clk[i]}"
    return clocks, cdc


_BIT_RX = re.compile(r"^(.+)\[(\d+)(?::(\d+))?\]$")


def merge_offpage_bits(sub: Netlist, combine=None, unit_nets: set[str] | None = None) -> int:
    """같은 버스의 조각(비트·범위)별 다른 페이지 연결(offin/offout)을 버스 꼬리표 하나 + 리퍼로 합친다.
    조각이 겹치지 않을 때만. 합친 버스 이름이 원래 넷리스트(unit_nets)에 이미 있으면 합치지 않는다 (같은 이름 넷에
    구동이 둘로 보이는 거짓 경고 방지). '사다리'(조각을 나눴다가 바로 그대로 다시 모으는 것)는 만들지 않는다:
      - 들어오는 조각이 모두 CONCAT 하나로만 가서 순서 그대로 모이면 → 꼬리표가 그 CONCAT 출력 넷을 바로 받는다.
      - 나가는 조각이 모두 같은 SPLIT 하나에서 나오면 → SPLIT 입력 버스를 그대로 보낸다 (SPLIT에서 그 가지는 뺀다).
    합친 묶음 수."""
    merged = 0
    taken = {n for c in sub.cells for n in c.pins.values()} | set(sub.inputs) | set(sub.outputs)
    if unit_nets:
        taken |= unit_nets
    drv_of: dict[str, Cell] = {}
    loads_of: dict[str, list[tuple[Cell, str]]] = {}
    for c in sub.cells:
        for p, nn in c.pins.items():
            if not nn or p in c.consts:
                continue
            if p in c.outs:
                drv_of.setdefault(nn, c)
            else:
                loads_of.setdefault(nn, []).append((c, p))
    drop: set[int] = set()
    own: set[int] = set()            # 이 페이지용으로 복사한 셀 (원래 넷리스트의 셀은 고치지 않는다)
    for direction in ("in", "out"):
        table = sub.offin if direction == "in" else sub.offout
        groups: dict[str, list[tuple[int, int, str]]] = {}
        for nn in table:
            m = _BIT_RX.match(nn)
            if m:
                hi = int(m.group(2))
                lo = int(m.group(3)) if m.group(3) is not None else hi
                if hi >= lo:
                    groups.setdefault(m.group(1), []).append((hi, lo, nn))
        runs: list[tuple[str, list[tuple[int, int, str]]]] = []
        for base, parts in groups.items():
            if len(parts) < 2 or len(parts) > MAX_RIPPER_PIECES:
                continue
            parts.sort(reverse=True)
            if any(parts[k][1] <= parts[k + 1][0] for k in range(len(parts) - 1)):
                continue                      # 겹치는 조각
            # 이어진 조각끼리만 (빈 비트가 있는 버스 이름 [4:0]으로 묶으면 없는 비트까지 오는 것처럼 보인다)
            cur = [parts[0]]
            for prev, nxt in zip(parts, parts[1:]):
                if prev[1] == nxt[0] + 1:
                    cur.append(nxt)
                else:
                    if len(cur) >= 2:
                        runs.append((base, cur))
                    cur = [nxt]
            if len(cur) >= 2:
                runs.append((base, cur))
        for base, parts in runs:
            hi, lo = parts[0][0], parts[-1][1]
            nets = [nn for *_, nn in parts]
            pages = combine([table[nn] for nn in nets]) if combine else sorted({p for nn in nets for p in table[nn]})
            if direction == "in":
                # 사다리 1: 조각들이 모두 CONCAT 하나로만, 위에서부터 같은 순서로 들어가고 그 CONCAT이 조각만 모은다
                users = {id(c): c for nn in nets for c, _ in loads_of.get(nn, [])}
                only = next(iter(users.values())) if len(users) == 1 else None
                if only is not None and only.kind == "ripper" and len(only.outs) == 1 and \
                        all(len(loads_of.get(nn, [])) == 1 for nn in nets):
                    ins = [q for q in only.pins if q not in only.outs]
                    y = only.pins[only.outs[0]]
                    if [only.pins[q] for q in ins] == nets and not only.consts and y not in sub.offout and \
                            y not in table and y not in sub.outputs:
                        for nn in nets:
                            table.pop(nn)
                        table[y] = pages
                        drop.add(id(only))
                        merged += 1
                        continue
            else:
                # 사다리 2: 나가는 조각들이 모두 같은 SPLIT 하나에서 나온다 → SPLIT 입력 버스를 그대로 보낸다
                srcs = {id(drv_of[nn]): drv_of[nn] for nn in nets if nn in drv_of}
                sp = next(iter(srcs.values())) if len(srcs) == 1 and all(nn in drv_of for nn in nets) else None
                if sp is not None and sp.kind == "ripper" and len([q for q in sp.pins if q not in sp.outs]) == 1:
                    x = sp.pins[next(q for q in sp.pins if q not in sp.outs)]
                    if x and x not in sub.offin and x not in sub.inputs:
                        # 셀은 원래 넷리스트와 같은 객체 → 고치기 전에 이 페이지용 복사본으로 바꾼다
                        if id(sp) not in own:
                            k_sp = next(k for k, c in enumerate(sub.cells) if c is sp)
                            cp = replace(sp, pins=dict(sp.pins), outs=list(sp.outs), params=dict(sp.params))
                            sub.cells[k_sp] = cp
                            for q in cp.outs:
                                drv_of[cp.pins[q]] = cp
                            own.add(id(cp))
                            sp = cp
                        for nn in nets:
                            table.pop(nn)
                            if not loads_of.get(nn) and nn not in sub.outputs:     # 이 페이지에서 안 쓰는 가지는 뺀다
                                for q in [q for q in sp.outs if sp.pins.get(q) == nn]:
                                    sp.outs.remove(q)
                                    sp.pins.pop(q, None)
                        table[x] = combine([table[x], pages]) if (combine and x in table) else \
                            sorted(set(table.get(x, [])) | set(pages)) if x in table else pages
                        if not sp.outs:
                            drop.add(id(sp))
                        merged += 1
                        continue
            bus = f"{base}[{hi}:{lo}]"
            if bus in table or bus in taken:
                continue
            labels: dict[str, str] = {}
            rng = lambda h, l: f"[{h}]" if h == l else f"[{h}:{l}]"  # noqa: E731
            if direction == "in":
                cell = Cell(f"split:{bus}", "ripper", "SPLIT", {"I": bus}, [], width=hi - lo + 1, params={"labels": labels})
                labels["I"] = ""
                for h, l_, nn in parts:
                    pin = rng(h, l_)
                    cell.pins[pin] = nn
                    cell.outs.append(pin)
                    labels[pin] = pin
            else:
                cell = Cell(f"cat:{bus}", "ripper", "CONCAT", {}, [], width=hi - lo + 1, params={"labels": labels})
                for k, (h, l_, nn) in enumerate(parts):
                    cell.pins[f"I{k}"] = nn
                    labels[f"I{k}"] = rng(h, l_)
                cell.pins["Y"] = bus
                cell.outs.append("Y")
                labels["Y"] = ""
            for nn in nets:
                table.pop(nn)
            table[bus] = pages
            taken.add(bus)
            sub.widths[bus] = hi - lo + 1
            sub.cells.append(cell)
            merged += 1
    if drop:
        sub.cells = [c for c in sub.cells if id(c) not in drop]
    return merged


def loose_ports(nl: Netlist) -> tuple[list[str], list[str]]:
    """셀이 쓰지 않는 입력 포트, 셀이 구동하지 않는 출력 포트 (구동 없음 또는 입력에서 바로 이어짐).
    페이지를 나눠도 이 포트들이 빠지지 않게 한 페이지에 따로 붙인다."""
    used_in: set[str] = set()
    driven: set[str] = set()
    for c in nl.cells:
        for p, nn in c.pins.items():
            if not nn or p in c.consts:
                continue
            (driven if p in c.outs else used_in).add(nn)
    ins = [n for n in nl.inputs if n not in used_in]
    outs = [n for n in nl.outputs if n not in driven]
    return ins, outs


def merge_duplicates(nl: Netlist, rounds: int = 8) -> int:
    """같은 종류·같은 입력·같은 설정의 조합 셀이 여럿이면 하나만 그린다 (구조 해싱). RTL elaboration이 같은 식을
    여러 번 만든 것(예: 같은 비교를 case 가지마다)을 한 번만 보여 준다. 출력이 도구가 만든 넷($…)이고 포트가 아닐 때만
    합치고, 쓰던 곳은 남긴 셀의 출력에 잇는다. 합친 셀 수. 라운드마다 O(셀·핀)."""
    total = 0
    skip = ("reg", "rlatch", "dff", "latch", "inst", "bbox", "icg", "const")
    for _ in range(rounds):
        ports = set(nl.inputs) | set(nl.outputs)
        seen: dict[tuple, str] = {}
        alias: dict[str, str] = {}
        keep: list[Cell] = []
        for c in nl.cells:
            if c.kind in skip or len(c.outs) != 1:
                keep.append(c)
                continue
            o = c.pins.get(c.outs[0], "")
            key = (c.kind, c.label, c.width, tuple((p, n) for p, n in c.pins.items() if p not in c.outs),
                   tuple(sorted(c.consts.items())), repr(sorted((k, repr(v)) for k, v in c.params.items()
                                                                  if k not in ("merged", "folded"))))
            if key in seen and o and "$" in o and o not in ports and seen[key] != o:
                alias[o] = seen[key]
                continue
            seen.setdefault(key, o)
            keep.append(c)
        if not alias:
            break
        for c in keep:
            for p, n in list(c.pins.items()):
                if p not in c.outs and n in alias:
                    c.pins[p] = alias[n]
        nl.cells = keep
        total += len(alias)
    return total


def collapse_identity(nl: Netlist) -> int:
    """SPLIT 하나의 가지가 모두 CONCAT 하나로만 같은 순서로 다시 모이는 '사다리'(비트를 그대로 다시 묶기)를
    가지 없는 버스 리퍼 하나로 바꾼다 (입력 버스 → 출력 버스, 한 줄). 바꾼 수. O(셀·핀)."""
    drv: dict[str, int] = {}
    lds: dict[str, list[int]] = {}
    for i, c in enumerate(nl.cells):
        for p, nn in c.pins.items():
            if not nn or p in c.consts:
                continue
            if p in c.outs:
                drv.setdefault(nn, i)
            else:
                lds.setdefault(nn, []).append(i)
    ports = set(nl.inputs) | set(nl.outputs)
    gone: set[int] = set()
    add: list[Cell] = []
    for j, cat in enumerate(nl.cells):
        if cat.kind != "ripper" or len(cat.outs) != 1 or cat.consts or j in gone:
            continue
        ins = [q for q in cat.pins if q not in cat.outs]
        nets = [cat.pins[q] for q in ins]
        if len(ins) < 2 or not all(nets) or any(n not in drv for n in nets):
            continue
        srcs = {drv[n] for n in nets}
        if len(srcs) != 1:
            continue
        i = srcs.pop()
        sp = nl.cells[i]
        sp_in = [q for q in sp.pins if q not in sp.outs]
        if i in gone or sp.kind != "ripper" or len(sp_in) != 1 or sp.consts:
            continue
        x = sp.pins[sp_in[0]]
        y = cat.pins[cat.outs[0]]
        lab = sp.params.get("labels", {}) if isinstance(sp.params.get("labels"), dict) else {}
        out_of = {sp.pins[q]: lab.get(q, q) for q in sp.outs}
        if set(out_of) != set(nets) or len(nets) != len(sp.outs) or any(len(lds.get(n, [])) != 1 for n in nets) \
                or any(n in ports for n in nets):
            continue
        # 같은 순서·이어진 범위로 전체 폭을 덮는지 (위 비트부터)
        rngs = []
        for n in nets:
            m = re.match(r"^\[(\d+)(?::(\d+))?\]$", str(out_of[n]))
            if not m:
                rngs = None
                break
            h = int(m.group(1))
            rngs.append((h, int(m.group(2)) if m.group(2) is not None else h))
        if not rngs or any(rngs[k][1] != rngs[k + 1][0] + 1 for k in range(len(rngs) - 1)):
            continue
        w = rngs[0][0] - rngs[-1][1] + 1
        if w != nl.widths.get(x, 1) or w != nl.widths.get(y, 1) or rngs[-1][1] != 0:
            continue
        gone |= {i, j}
        add.append(Cell(f"bus:{y}", "ripper", "BUS", {"I": x, "Y": y}, ["Y"], width=w, src=cat.src,
                        params={"labels": {"I": "", "Y": f"[{w - 1}:0]"}, "map": f"{x} → {y} (비트 그대로)"}))
    if gone:
        nl.cells = [c for k, c in enumerate(nl.cells) if k not in gone] + add
    return len(add)


def page_label(nl: Netlist, cells: list[int], fallback: dict, display: dict | None = None) -> dict:
    """페이지에 실제로 그린 셀로 정한 묶음 설명 (나누거나 합친 뒤에도 이름이 내용과 맞게).
    싱크 = 이 페이지의 레지스터·하위 모듈·블랙박스, 이 페이지가 구동하는 출력 포트, 이름 있는 넷 순."""
    outs = set(nl.outputs)
    doms: list[str] = []
    sinks: list[str] = []
    named: list[str] = []
    count: dict[str, int] = {}
    for i in cells:
        c = nl.cells[i]
        ck = clock_of(c) if c.kind in ("reg", "rlatch", "dff", "latch", "icg", "inst", "bbox") else ""
        if ck:
            count[ck] = count.get(ck, 0) + 1
            if ck not in doms:
                doms.append(ck)
        if c.kind in ("reg", "rlatch", "dff", "latch", "inst", "bbox") and c.name not in sinks:
            sinks.append(c.name)
        for p in c.outs:
            nn = c.pins.get(p, "")
            if nn in outs and nn not in sinks:
                sinks.append(nn)
            elif nn and "$" not in nn and nn not in named and not nn.startswith(("split:", "cat:")):
                named.append(nn)
    lab = dict(fallback)
    doms.sort(key=lambda d: -count.get(d, 0))         # 이 페이지에 가장 많은 도메인 먼저 (이름에 쓰인다)
    if not doms:
        doms = [d for d in fallback.get("domains", [])]
    lab["domains"] = doms
    lab["sinks"] = sinks + [n for n in named if n not in sinks] or list(fallback.get("sinks", []))
    return lab


def _levels(nl: Netlist, drv: dict[str, int]) -> list[int]:
    """입력에서의 단계 (되먹임은 무시, 반복 횟수 제한으로 선형)."""
    n = len(nl.cells)
    level = [0] * n
    preds = [[drv[nn] for p, nn in c.pins.items() if p not in c.outs and nn in drv] for c in nl.cells]
    indeg = [len(set(p)) for p in preds]
    succ: list[set[int]] = [set() for _ in range(n)]
    for i, ps in enumerate(preds):
        for j in set(ps):
            succ[j].add(i)
    q = deque(i for i in range(n) if indeg[i] == 0)
    done = 0
    while q:
        i = q.popleft()
        done += 1
        for j in succ[i]:
            level[j] = max(level[j], level[i] + 1)
            indeg[j] -= 1
            if indeg[j] == 0:
                q.append(j)
    return level

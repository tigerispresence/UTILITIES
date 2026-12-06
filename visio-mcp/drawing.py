"""여러 페이지 회로도 문서 만들기: 페이지 나누기, 페이지 이름·번호, 하위 모듈 링크(양방향),
다른 페이지 연결, 페이지마다 범례와 제목 칸, 페이지가 3장보다 많으면 목차 페이지."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import rtlview
import schematic as sch
from layout import Budget
from schematic import Netlist
from vsdx_writer import Geom, Page, ShapeSpec

LINK_COLOR = "#1F5FBF"
PAGE_NAME_MAX = 40       # 페이지 이름 길이 상한 (p번호 + 내용)
MAX_PAGES = 300          # 한 문서 페이지 상한 (출력 크기 예산)


@dataclass
class Unit:
    """그릴 모듈 하나 (rtlna view 하나 또는 게이트 넷리스트 하나)."""
    nl: Netlist
    path: str = ""
    module: str = ""
    parent: str | None = None      # 부모 view 경로 (최상위면 None)
    pages: list[str] = field(default_factory=list)
    groups: list[list[int]] = field(default_factory=list)
    display: dict = field(default_factory=dict)
    n_domains: int = 0


def _uniq(name: str, used: set[str]) -> str:
    name = name.replace("/", ":")[:PAGE_NAME_MAX]
    base, k = name, 2
    while name in used:
        suf = f" ({k})"
        name = base[:PAGE_NAME_MAX - len(suf)] + suf
        k += 1
    used.add(name)
    return name


def _text(x, y, w, h, text, size=7, bold=False, align=0, color="#000000", data=None, links=None) -> ShapeSpec:
    return ShapeSpec(x=x, y=y, w=w, h=h, text=text, fill=None, line=None, line_pt=None, font_pt=size, bold=bold,
                     text_align=align, text_color=color, data=data or [], links=links or [])


def _rect(x, y, w, h, fill="#FFFFFF", line="#666666", pt=0.75) -> ShapeSpec:
    return ShapeSpec(x=x, y=y, w=w, h=h, fill=fill, line=line, line_pt=pt,
                     geoms=[Geom().poly([(0, 0), (1, 0), (1, 1), (0, 1)])])


LEGEND_ITEMS = {
    "wire": "선 = 1비트 신호",
    "bus": "굵은 선 /n = n비트 버스",
    "dot": "검은 점 = 갈림점 (같은 넷)",
    "reg": "REG/DFF: 삼각형 = 클록, R = 리셋",
    "mux": "MUX: 왼쪽 입력, 아래 S 선택",
    "op": "동그라미 = 연산 (+ - x < == 등)",
    "gate": "게이트: IEEE 모양",
    "ripper": "검은 막대 = 버스 리퍼 (비트 범위)",
    "const": "회색 꼬리표 = 상수",
    "clock": "파란 깃발 = 클록 (같은 이름끼리 연결)",
    "reset": "빨간 깃발 = 리셋",
    "offpage": "노란 꼬리표 = 다른 페이지 (클릭) · 범위 밖",
    "inst": "파란 상자 = 하위 모듈 (클릭)",
    "undriven": "점선 포트 = 범위 밖 (다른 곳에서 구동)",
    "unknown": "빨간 '?' 점선 = 구동 없음·구동 둘 이상 (그림 불완전)",
    "bbox": "주황 점선 상자 '?' = 정의 없는 모듈 (핀 방향 추측)",
    "cdc": "자주색 굵은 선 = 클록 도메인 넘김 (CDC)",
    "bitmap": "⇄ 상자 = 비트 순서 바꾸기 (뒤집기·재배열)",
}


def legend_keys(info: dict, nl: Netlist) -> list[str]:
    used = info.get("used_kinds", set())
    keys = ["wire"]
    if info.get("buses"):
        keys.append("bus")
    if info.get("dots"):
        keys.append("dot")
    if used & {"reg", "rlatch", "dff", "latch"}:
        keys.append("reg")
    if used & {"rmux", "mux2", "muxn"}:
        keys.append("mux")
    if "op" in used:
        keys.append("op")
    if used & set(sch.PRIMS) or "tree" in used:
        keys.append("gate")
    if "ripper" in used:
        keys.append("ripper")
    if info.get("tags") or "const" in used:
        keys.append("const")
    if info.get("flag_kinds", set()) & {"clock"}:
        keys.append("clock")
    if info.get("flag_kinds", set()) & {"reset"}:
        keys.append("reset")
    if info.get("offpage"):
        keys.append("offpage")
    if "inst" in used:
        keys.append("inst")
    if info.get("undriven_nets") or info.get("undriven_out") or info.get("multi_drv"):
        keys.append("unknown")
    if info.get("undriven", 0) or info.get("boundary"):
        keys.append("undriven")
    if "bbox" in used:
        keys.append("bbox")
    if info.get("cdc"):
        keys.append("cdc")
    return keys


LEG_COL_W = 2.45
LEG_ROW_H = 0.22
TB_W = 3.9
TB_H = 1.15


def add_frame(page: Page, info: dict, nl: Netlist, design: str, module: str, inst: str, sources: list[str],
              page_no: int, n_pages: int, back: tuple[str, str] | None, index: str | None,
              clock_colors: dict | None = None) -> None:
    """페이지 아래 띠에 범례·제목 칸, 위 띠에 상위·목차 링크. 클록 도메인마다 색 한 줄."""
    keys = legend_keys(info, nl)
    entries = [(LEGEND_ITEMS[k], "#000000") for k in keys if k != "clock"]
    doms = [d for d in info.get("clock_domains", []) if clock_colors and d in clock_colors]
    if doms:
        for d in doms[:6]:
            entries.append((f"클록 도메인 {sch.short(d, 22)} (깃발·REG 테두리)", clock_colors[d]))
        if len(doms) > 6:
            entries.append((f"… 클록 도메인 {len(doms) - 6}개 더", "#000000"))
    elif "clock" in keys:
        entries.append((LEGEND_ITEMS["clock"], sch.CLOCK_COLOR))
    rows = 4
    ncol = (len(entries) + rows - 1) // rows
    leg_w = ncol * LEG_COL_W + 0.2
    need_w = 0.5 + leg_w + 0.4 + TB_W + 0.5
    if page.width < need_w:
        page.width = need_w
    # 범례
    lx0, ly0 = 0.5, 0.2
    leg_h = rows * LEG_ROW_H + 0.36
    kids = [_rect(leg_w / 2, leg_h / 2, leg_w, leg_h)]
    kids.append(_text(0.1 + 0.6, leg_h - 0.15, 1.2, 0.18, "범례", 7, True))
    for i, (txt, color) in enumerate(entries):
        col, row = divmod(i, rows)
        x = 0.12 + col * LEG_COL_W
        y = leg_h - 0.38 - row * LEG_ROW_H
        kids.append(_text(x + LEG_COL_W / 2 - 0.05, y, LEG_COL_W - 0.12, 0.18, txt, 6, color=color))
    page.add(ShapeSpec(x=lx0 + leg_w / 2, y=ly0 + leg_h / 2, w=leg_w, h=leg_h, fill=None, line=None, line_pt=None,
                       children=kids, data=[("범례", ", ".join(keys + [f"clock:{d}" for d in doms]))]))
    # 제목 칸
    tx0 = page.width - 0.5 - TB_W
    src = ", ".join(sources[:3]) + (f" 외 {len(sources) - 3}개" if len(sources) > 3 else "")
    lines = [("설계", design), ("모듈", module + (f"  (인스턴스 {inst})" if inst else "")),
             ("소스", src or "-"), ("페이지", f"{page_no} / {n_pages}  —  {page.name}")]
    kids = [_rect(TB_W / 2, TB_H / 2, TB_W, TB_H, line="#333333", pt=1.0)]
    for i, (k, v) in enumerate(lines):
        y = TB_H - 0.17 - i * 0.26
        kids.append(_text(0.08 + 0.3, y, 0.6, 0.2, k, 6.5, True))
        kids.append(_text(0.75 + (TB_W - 0.85) / 2, y, TB_W - 0.85, 0.2, sch.short(v, 70), 6.5))
    page.add(ShapeSpec(x=tx0 + TB_W / 2, y=0.2 + TB_H / 2, w=TB_W, h=TB_H, fill=None, line=None, line_pt=None,
                       children=kids, data=[("제목 칸", "예"), ("설계", design), ("모듈", module), ("인스턴스", inst or "-"),
                                            ("소스", src or "-"), ("페이지", f"{page_no} / {n_pages}")]))
    # 위 띠 링크 (제목 오른쪽)
    x = 0.5 + 3.4
    if page.shapes and page.shapes[0].text and not page.shapes[0].children:   # 제목 오른쪽에
        x = max(x, page.shapes[0].x + page.shapes[0].w / 2 + 0.3)
    y = page.height - 0.32
    up = [((back[0] if back[0].startswith("▶") else "▲ 상위: " + back[0]), back[1])] if back else []
    for label, target in up + ([("≡ 목차", index)] if index else []):
        w = sch.text_w(label, 7.5) + 0.1
        page.add(_text(x + w / 2, y, w, 0.24, label, 7.5, False, 0, LINK_COLOR, [("링크", target)], [(label, target)]))
        x += w + 0.25


PAGE_TARGET = (17.0, 11.0)     # 선호 크기 (보고용). 나누는 기준은 상한 PAGE_MAX
PAGE_MAX = (22.0, 17.0)        # 절대 상한 (C 크기). 셀 하나가 이보다 크면 '큰 페이지'로 표시
INDEX_PER_COL = 60             # 목차 한 열의 줄 수
INDEX_COL_W = 5.3              # 목차 열 너비 (in) → 3열이면 16.5 in
INDEX_PER_PAGE = 3 * INDEX_PER_COL
SMALL_PAGE = 5
SMALL_TRIES = 8         # 작은 페이지 합치기: 이웃이 아닌 페이지와 그려 보는 횟수 상한 (×3 후보)
MERGE_MIN_S = 2.5              # 남은 시간 예산이 이보다 적으면 합치기를 건너뛴다 (저장·자체 확인 몫)
_TOK = re.compile(r"§([pan])(\d+)§|§u(\d+)§")


def _too_big(page: Page, n_cells: int) -> bool:
    """상한(22×17 in)을 넘을 때만 나눈다 (목표 17×11은 선호일 뿐 — 페이지를 잘게 쪼개지 않는다)."""
    return (page.width > PAGE_MAX[0] or page.height > PAGE_MAX[1]) and n_cells >= 2


def _halves(g: list[int], level: list[int], nl: Netlist, page: Page) -> list[list[int]]:
    """너무 큰 묶음을 둘로: 넓으면 열(레벨) 순서로, 높으면 같은 순서를 번갈아 (어느 쪽이든 위상 순서 유지)."""
    order = sorted(g, key=lambda i: (level[i], i))
    if page.width >= page.height * 1.3 or len(order) < 4:
        k = len(order) // 2
        return [order[:k], order[k:]]
    # 키가 크다: 출력 콘(같은 셀을 쓰는 것끼리)을 유지하려고 연결 덩어리 단위로 반씩
    drv, _ = rtlview._graph(nl)
    gs = set(g)
    parent = {i: i for i in g}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for i in g:
        for p, nn in nl.cells[i].pins.items():
            if p not in nl.cells[i].outs and nn in drv and drv[nn] in gs:
                a, b = find(i), find(drv[nn])
                if a != b:
                    parent[a] = b
    comps: dict[int, list[int]] = {}
    for i in order:
        comps.setdefault(find(i), []).append(i)
    if len(comps) == 1:
        k = len(order) // 2
        return [order[:k], order[k:]]
    left: list[int] = []
    right: list[int] = []
    for comp in sorted(comps.values(), key=len, reverse=True):
        (left if len(left) <= len(right) else right).append(comp)
    return [sorted([i for c in left for i in c], key=lambda i: (level[i], i)),
            sorted([i for c in right for i in c], key=lambda i: (level[i], i))]


def _ranges(nums: list[int]) -> str:
    """[3,4,5,9] → 'p3–p5, p9' (정렬·묶음)."""
    nums = sorted(set(nums))
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(f"p{nums[i]}" if i == j else f"p{nums[i]}–p{nums[j]}")
        i = j + 1
    return ", ".join(out)


def _natural(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def _walk(spec: ShapeSpec):
    yield spec
    for ch in spec.children:
        yield from _walk(ch)


class Namer:
    """다른 페이지 꼬리표 이름: 넷 하나에 이름 하나, 문서 전체에서 서로 다르다.
    RTL 이름 넷은 그 이름 그대로 (다른 모듈 페이지에 같은 이름이 이미 있으면 '인스턴스 경로/이름').
    도구가 만든 넷($…)은 rtlview.display_names의 식·신호 이름. 이름이 겹치면 ' #2', ' #3' … 을 붙인다 —
    같은 꼬리표 이름이 서로 다른 넷에 쓰이는 일은 없다."""

    def __init__(self):
        self.by_key: dict[tuple[int, str], str] = {}
        self.owner: dict[str, tuple[int, str]] = {}
        self.reserved: dict[int, set[str]] = {}

    def reserve(self, ui: int, nl: Netlist) -> None:
        names = {n for c in nl.cells for n in c.pins.values() if n and "$" not in n}
        self.reserved[ui] = names | {n for n in nl.inputs + nl.outputs if "$" not in n}

    def get(self, ui: int, net: str, display: dict, path: str) -> str:
        key = (ui, net)
        if key in self.by_key:
            return self.by_key[key]
        mx = rtlview.NAME_MAX
        base = rtlview.display_of(net, display)
        cand = sch.short(base, mx)

        def busy(c: str) -> bool:
            if c in self.owner and self.owner[c] != key:
                return True
            # 도구가 만든 넷의 이름이 같은 모듈의 RTL 넷 이름과 같으면 (예: 조각을 모은 버스) 그 RTL 넷에 양보
            return "$" in net and c in self.reserved.get(ui, ())
        if busy(cand) and "$" not in net and path:
            alt = sch.short(f"{path}/{base}", mx)
            if not busy(alt):
                cand = alt
        root, k = cand, 2
        while busy(cand):
            suf = f" #{k}"
            cand = sch.short(root, mx - len(suf)) + suf
            k += 1
        self.owner[cand] = key
        self.by_key[key] = cand
        return cand


@dataclass
class _Rec:
    g: list[int]
    lab: dict
    page: Page
    info: dict
    sub: Netlist


def _tail(lab: dict, display: dict, multi_domain: bool, room: int) -> str:
    """페이지 이름 꼬리: (클록이 여럿이면 도메인) + 이 페이지의 싱크 이름들. 단어 중간에서 자르지 않는다."""
    doms = [d for d in lab.get("domains", []) if not d.startswith("~")]
    sinks = [re.sub(r"(_q)?_reg$", "", rtlview.display_of(x, display).replace("$", "")) for x in lab.get("sinks", [])]
    sinks = list(dict.fromkeys(x for x in sinks if x))
    parts = []
    if multi_domain and doms:
        d0 = doms[0]
        parts.append(re.split(r"[:/](?![^\[]*\])", d0)[-1] if len(d0) > room // 3 else d0)
    if not sinks:
        kinds = lab.get("domains", [])
        parts.append("출력 포트" if "~~" in kinds else "조합 논리" if kinds else "")
    out = " ".join(x for x in parts if x)
    head = out
    for k, x in enumerate(sinks):
        sep = (" " if out else "") if k == 0 else ", "
        rest = len(sinks) - k - 1
        tail = f" 외 {rest}" if rest else ""
        if len(out) + len(sep) + len(x) + len(tail) <= room:
            out += sep + x
            continue
        if k == 0:              # 첫 이름도 안 들어가면 계층 끝 이름, 그래도 길면 줄임
            leaf = re.split(r"[:/](?![^\[]*\])", x)[-1]
            more = f" 외 {len(sinks) - 1}" if len(sinks) > 1 else ""
            fit = room - len(head) - len(sep) - len(more)
            out = head + sep + (leaf if len(leaf) <= fit else sch.short(leaf, max(4, fit))) + more
        else:                   # 앞에서 멈추고 남은 수 (이름 사이에서 끊는다)
            out += f" 외 {len(sinks) - k}"
        break
    return out.strip()


def build_document(units: list[Unit], *, design: str, sources: list[str], max_cells: int, label_nets: bool,
                   route_clocks: bool, budget: Budget, cut: bool = False) -> tuple[list[Page], dict]:
    # 최상위 먼저, 나머지는 경로의 자연 순서 (u2가 u10보다 앞)
    units = sorted(units, key=lambda u: (u.parent is not None, _natural(u.path)))
    report = {"pages": [], "warnings": [], "expected": {}, "cells": 0, "kinds": {}, "undriven": [], "undriven_out": [],
              "bbox": [], "cdc": 0, "cdc_nets": [], "domains": [], "oversize": [], "splits": 0, "merges": 0,
              "boundary": 0, "multi_drv": [], "ports_expected": {}, "page_unit": {}, "ladders": 0, "ripper_tags": []}
    # 0) 클록 도메인 색 (문서 전체에서 같은 이름 = 같은 색)
    unit_cdc = []
    all_clocks: list[str] = []
    for u in units:
        clocks, cdc = rtlview.domains(u.nl) if u.nl.cells else ([], {})
        u.n_domains = len(clocks)
        unit_cdc.append(cdc)
        for c in clocks:
            if c not in all_clocks:
                all_clocks.append(c)
        report["cdc_nets"] += [f"{u.module}: {n} ({t})" for n, t in sorted(cdc.items())]
    clock_colors = {c: sch.DOMAIN_COLORS[i % len(sch.DOMAIN_COLORS)] for i, c in enumerate(all_clocks)}
    report["domains"] = [(c, clock_colors[c]) for c in all_clocks]
    # 1) 셀 묶음 (클록 도메인·출력 콘) → 그려 보고 상한보다 크면 둘로 나눠 다시 그린다 → 작은 페이지는 이웃과 합친다
    tokens: list[tuple[int, str, list[str]]] = []      # 번호 → (unit, in/out, 넷들)
    tok_of: dict[tuple[int, str, str], int] = {}
    namer = Namer()

    def tok(ui: int, d: str, net: str) -> str:
        key = (ui, d, net)
        if key not in tok_of:
            tok_of[key] = len(tokens)
            tokens.append((ui, d, [net]))
        return f"§{tok_of[key]}§"

    def bus_tok(pages_lists: list[list[str]]) -> list[str]:
        ids = [int(p[0][1:-1]) for p in pages_lists if p]
        nets = [n for i in ids for n in tokens[i][2]]
        tokens.append((tokens[ids[0]][0], tokens[ids[0]][1], nets))
        return [f"§{len(tokens) - 1}§"]

    drawn: list[list[_Rec]] = []
    total_pages = 0
    for ui, u in enumerate(units):
        if rtlview.fold_wide(u.nl):
            report["warnings"].append(f"{u.module}: 가지가 {rtlview.RIPPER_MAX_BRANCHES}개보다 많은 버스 리퍼는 여러 개로 "
                                      "접어 그렸습니다")
        report["ladders"] += rtlview.collapse_identity(u.nl)
        display = rtlview.display_names(u.nl) if u.nl.cells else {}
        u.display = display
        namer.reserve(ui, u.nl)
        graph = rtlview._graph(u.nl)
        level = rtlview._levels(u.nl, graph[0]) if u.nl.cells else []
        unit_nets = set(graph[0]) | set(graph[1]) | set(u.nl.inputs) | set(u.nl.outputs)
        dummy = {i: "§x§" for i in range(len(u.nl.cells))}
        for c in u.nl.cells:
            if c.kind == "inst" and c.params.get("_child") is not None:
                idx = next((k for k, v in enumerate(units) if v.path == c.params["_child"]), None)
                if idx is not None:
                    c.link = f"§u{idx}§"
        links = {"display": display, "clock_colors": clock_colors, "cdc": unit_cdc[ui], "driver_page": {}, "cut": cut,
                 "tag_name": (lambda net, _ui=ui, _d=display, _p=u.path: namer.get(_ui, net, _d, _p))}
        groups = rtlview.partition(u.nl, max_cells) if u.nl.cells else [([], {"whole": True})]
        loose_in, loose_out = rtlview.loose_ports(u.nl)
        if loose_in or loose_out:
            # 셀과 이어지지 않은 포트(구동 없는 출력·안 쓰는 입력·입력에서 바로 나가는 출력)도 빠짐없이 첫 페이지에
            extra_in = loose_in + [n for n in loose_out if n in u.nl.inputs and n not in loose_in]
            groups[0] = (groups[0][0], {**groups[0][1], "extra_in": extra_in, "extra_out": loose_out})
        if total_pages + len(groups) > MAX_PAGES:     # 그리기 전에 알 수 있으면 바로 멈춘다
            raise ValueError(f"페이지가 {MAX_PAGES}장을 넘습니다. instance·cone·depth로 범위를 좁혀 주세요.")
        whole = len(groups) == 1
        report["ports_expected"][ui] = sorted({("in", n) for n in u.nl.inputs} | {("out", n) for n in u.nl.outputs})

        def draw(g: list[int], lab: dict, _u=u, _ui=ui, _links=links, _graph=graph, _whole=whole):
            budget.check()
            if _whole and len(g) == len(_u.nl.cells):
                sub = _u.nl
            else:
                sub = rtlview.subnetlist(_u.nl, set(g), dummy, _u.nl.name, _graph)
                for n in lab.get("extra_in", []):
                    if n not in sub.inputs:
                        sub.inputs.append(n)
                        sub.port_label[f"in:{n}"] = _u.nl.port_label.get(f"in:{n}", n)
                for n in lab.get("extra_out", []):
                    if n not in sub.outputs:
                        sub.outputs.append(n)
                        sub.port_label[f"out:{n}"] = _u.nl.port_label.get(f"out:{n}", n)
                rtlview.localize_port_splits(sub, _u.nl, _graph[0])
                for n in list(sub.offin):
                    sub.offin[n] = [tok(_ui, "in", n)]
                for n in list(sub.offout):
                    sub.offout[n] = [tok(_ui, "out", n)]
                rtlview.merge_offpage_bits(sub, bus_tok, unit_nets)
                rtlview.collapse_identity(sub)     # 이 페이지에서 SPLIT→CONCAT으로 비트를 그대로 다시 묶으면 버스 한 줄
                sub.warnings = []
            gs = set(g)
            # 들어오는 클록·리셋 깃발이 가리킬 페이지 (구동 셀이 이 묶음 밖일 때)
            _links["driver_page"] = {n: tok(_ui, "in", n) for n, i in _graph[0].items() if i not in gs}
            page, info = sch.build_page(sub, "", label_nets, None, route_clocks, budget, _links, probe=len(g) <= 400)
            return page, info, sub

        too_big: list[frozenset] = []
        done: list[_Rec] = []
        pmax_area = PAGE_MAX[0] * PAGE_MAX[1]

        def fits(page: Page) -> bool:
            return page.width <= PAGE_MAX[0] and page.height <= PAGE_MAX[1]

        def accept(g: list[int], lab: dict, page: Page, info: dict, sub: Netlist) -> None:
            done.append(_Rec(g, {**(rtlview.page_label(u.nl, g, lab) if g else lab),
                                 "extra_in": lab.get("extra_in", []), "extra_out": lab.get("extra_out", [])},
                             page, info, sub))
            if total_pages + len(done) > MAX_PAGES:
                raise ValueError(f"페이지가 {MAX_PAGES}장을 넘습니다. max_cells를 늘리거나 instance·cone·depth로 범위를 "
                                 "좁혀 주세요.")

        n_real = len({clock_of for clock_of in (rtlview.clock_of(c) for c in u.nl.cells) if clock_of})

        def compat(d1: list, d2: list) -> bool:
            """같은 페이지에 둘 수 있는 도메인인가: 클록이 하나뿐인 모듈이면 언제나, 아니면 겹치는 클록이 있거나 한쪽이 없을 때."""
            r1 = {d for d in d1 if not d.startswith("~")}
            r2 = {d for d in d2 if not d.startswith("~")}
            return n_real <= 1 or not r1 or not r2 or bool(r1 & r2)

        # 페이지 채우기: 콘 순서의 셀 줄에서, 상한(22×17) 안에 들어가는 가장 긴 앞부분을 한 페이지로 (max_cells까지).
        # 남은 셀은 다음 묶음(같은 도메인)과 이어서 다음 페이지를 채운다. 자를 자리는 되도록 콘 경계.
        carry: list[int] = []
        carry_cuts: list[int] = []
        carry_lab: dict = {}
        queue = list(groups)
        while queue or carry:
            small_carry = len(carry) <= SMALL_PAGE
            if carry and queue and len(carry) + len(queue[0][0]) <= max_cells + (SMALL_PAGE if small_carry else 0) and \
                    (small_carry or compat(queue[0][1].get("domains", []), carry_lab.get("domains", []))):
                g2, lab2 = queue.pop(0)
                g = carry + g2
                cuts = carry_cuts + [len(carry) + c for c in lab2.get("cuts", [0])]
                lab = {**lab2, "domains": list(dict.fromkeys(carry_lab.get("domains", []) + lab2.get("domains", []))),
                       "extra_in": carry_lab.get("extra_in", []) + lab2.get("extra_in", []),
                       "extra_out": carry_lab.get("extra_out", []) + lab2.get("extra_out", [])}
            elif carry:
                g, cuts, lab = carry, carry_cuts, carry_lab
            else:
                g, lab = queue.pop(0)
                cuts = list(lab.get("cuts", [0]))
            carry, carry_cuts, carry_lab = [], [], {}
            page, info, sub = draw(g, lab)
            if fits(page) or len(g) < 2:
                accept(g, lab, page, info, sub)
                continue
            # 너무 크다 → 들어가는 앞부분 찾기 (면적 비율로 어림 → 그려 보고 줄이기, 많아야 몇 번)
            report["splits"] += 1
            if report["splits"] > 4 * MAX_PAGES:
                raise ValueError("페이지를 나누는 횟수가 너무 많습니다. instance·cone·depth로 범위를 좁혀 주세요.")
            best = None
            n_all = len(g)
            k = n_all
            k_big = n_all                       # 가장 작은 '너무 큰' 길이
            area = page.width * page.height
            for _ in range(6):
                est = max(1, min(k - 1, int(k * pmax_area / max(area, 1e-6))))
                snap = [c for c in cuts if 0 < c <= est and c >= 0.8 * est]
                k = max(snap) if snap else est
                p2, i2, s2 = draw(g[:k], lab)
                if fits(p2):
                    best = (k, p2, i2, s2)
                    break
                k_big = min(k_big, k)
                area = p2.width * p2.height
                if k <= 1:
                    break
            if best is None:
                p2, i2, s2 = draw(g[:1], lab)
                best = (1, p2, i2, s2)
            # 들어가는 길이와 너무 큰 길이 사이를 반씩 좁혀 페이지를 더 채운다 (시간 예산이 넉넉할 때 몇 번만)
            for _ in range(3):
                k_fit = best[0]
                if k_big - k_fit <= 1 or budget.remaining() < MERGE_MIN_S + 1.0:
                    break
                mid = (k_fit + k_big + 1) // 2
                p3, i3, s3 = draw(g[:mid], lab)
                if fits(p3):
                    best = (mid, p3, i3, s3)
                else:
                    k_big = mid
            k, p2, i2, s2 = best
            too_big.append(frozenset(g))
            rest_lab = {kk: v for kk, v in lab.items() if kk not in ("extra_in", "extra_out")}
            accept(g[:k], {**lab, "whole": False}, p2, i2, s2)
            carry = g[k:]
            carry_cuts = [c - k for c in cuts if c > k] or [0]
            if carry_cuts[0] != 0:
                carry_cuts = [0] + carry_cuts
            carry_lab = {**rest_lab, "whole": False}
        # 작은 페이지(셀 SMALL_PAGE개 이하)는 이웃과, 같은 클록 도메인의 이웃끼리는 max_cells까지 합친다 (상한 안에서만)
        i = 0
        pmax_area = PAGE_MAX[0] * PAGE_MAX[1]
        while len(done) > 1 and i < len(done) - 1 and budget.remaining() > MERGE_MIN_S:
            a, b = done[i], done[i + 1]
            n = len(a.g) + len(b.g)
            small = min(len(a.g), len(b.g)) <= SMALL_PAGE
            same = compat(a.lab.get("domains", []), b.lab.get("domains", []))
            union = frozenset(a.g) | frozenset(b.g)
            area = a.page.width * a.page.height + b.page.width * b.page.height
            if n <= max_cells + (SMALL_PAGE if small else 0) and (small or same) and area <= 1.6 * pmax_area \
                    and not any(t <= union for t in too_big):
                g = sorted(union, key=lambda k: (level[k], k))
                lab = {"domains": list(dict.fromkeys(a.lab.get("domains", []) + b.lab.get("domains", []))),
                       "sinks": a.lab.get("sinks", []) + b.lab.get("sinks", []), "whole": False,
                       "extra_in": a.lab.get("extra_in", []) + b.lab.get("extra_in", []),
                       "extra_out": a.lab.get("extra_out", []) + b.lab.get("extra_out", [])}
                page, info, sub = draw(g, lab)
                if not _too_big(page, n):
                    done[i:i + 2] = [_Rec(g, {**rtlview.page_label(u.nl, g, lab), "extra_in": lab["extra_in"],
                                              "extra_out": lab["extra_out"]}, page, info, sub)]
                    report["merges"] += 1
                    if i > 0:
                        i -= 1          # 합친 페이지가 앞 페이지와 다시 합쳐질 수 있다
                    continue
                too_big.append(union)
            i += 1
        # 아직 작은 페이지는 이웃이 아니어도 신호를 가장 많이 나누는 페이지와 합쳐 본다 (후보 3개까지, 상한 안에서만)
        def nets_of(g: list[int], _nl=u.nl) -> set:
            return {n for k in g for n in _nl.cells[k].pins.values() if n}

        tries = 0
        i = 0
        while len(done) > 1 and i < len(done) and tries < 3 * SMALL_TRIES and budget.remaining() > MERGE_MIN_S:
            a = done[i]
            if len(a.g) > SMALL_PAGE:
                i += 1
                continue
            na = nets_of(a.g)
            cand = sorted((j for j in range(len(done)) if j != i
                           and compat(a.lab.get("domains", []), done[j].lab.get("domains", []))),
                          key=lambda j: (not (na & nets_of(done[j].g)),          # 신호를 나누는 페이지 먼저
                                         done[j].page.width * done[j].page.height,      # 그중 작은(빈 자리가 많은) 페이지
                                         abs(j - i)))[:3]
            merged = False
            for j in cand:
                b = done[j]
                union = frozenset(a.g) | frozenset(b.g)
                if len(union) > max_cells + SMALL_PAGE or any(t <= union for t in too_big):
                    continue
                tries += 1
                g = sorted(union, key=lambda k: (level[k], k))
                lab = {"domains": list(dict.fromkeys(b.lab.get("domains", []) + a.lab.get("domains", []))),
                       "sinks": b.lab.get("sinks", []) + a.lab.get("sinks", []), "whole": False,
                       "extra_in": b.lab.get("extra_in", []) + a.lab.get("extra_in", []),
                       "extra_out": b.lab.get("extra_out", []) + a.lab.get("extra_out", [])}
                page, info, sub = draw(g, lab)
                if fits(page):
                    done[j] = _Rec(g, {**rtlview.page_label(u.nl, g, lab), "extra_in": lab["extra_in"],
                                       "extra_out": lab["extra_out"]}, page, info, sub)
                    del done[i]
                    report["merges"] += 1
                    merged = True
                    break
                too_big.append(union)
                if budget.remaining() <= MERGE_MIN_S:
                    break
            if not merged and budget.remaining() > MERGE_MIN_S:
                # 합칠 수 없으면 이웃 페이지와 셀을 반씩 나눠 다시 그린다 (둘 다 상한 안이면, 작은 페이지가 없어진다)
                j = i + 1 if i + 1 < len(done) else i - 1
                b = done[j]
                if compat(a.lab.get("domains", []), b.lab.get("domains", [])) and len(a.g) + len(b.g) > 2 * SMALL_PAGE:
                    x, y = (b, a) if j < i else (a, b)        # 페이지 순서대로
                    both = x.g + y.g                          # 콘 순서 유지
                    half = len(both) // 2
                    lab_ab = {"domains": list(dict.fromkeys(x.lab.get("domains", []) + y.lab.get("domains", []))),
                              "sinks": x.lab.get("sinks", []) + y.lab.get("sinks", []), "whole": False,
                              "extra_in": [], "extra_out": []}
                    first_lab = {**lab_ab, "extra_in": x.lab.get("extra_in", []) + y.lab.get("extra_in", []),
                                 "extra_out": x.lab.get("extra_out", []) + y.lab.get("extra_out", [])}
                    tries += 2
                    p1, i1, s1 = draw(both[:half], first_lab)
                    p2, i2, s2 = draw(both[half:], lab_ab) if fits(p1) else (None, None, None)
                    if p2 is not None and fits(p2):
                        r1 = _Rec(both[:half], {**rtlview.page_label(u.nl, both[:half], first_lab),
                                                "extra_in": first_lab["extra_in"], "extra_out": first_lab["extra_out"]},
                                  p1, i1, s1)
                        r2 = _Rec(both[half:], {**rtlview.page_label(u.nl, both[half:], lab_ab), "extra_in": [],
                                                "extra_out": []}, p2, i2, s2)
                        lo_ = min(i, j)
                        done[lo_:lo_ + 2] = [r1, r2]
                        report["merges"] += 1
            if not merged:
                i += 1
        total_pages += len(done)
        if u.nl.warnings and done:
            done[0].info["warnings"] = list(u.nl.warnings) + [w for w in done[0].info["warnings"] if w not in u.nl.warnings]
        drawn.append(done)
    # 2) 페이지 번호 (Visio 페이지 순서 하나만 쓴다: 꼬리표 p4, 이름 'p4 …', 제목 [p4/50], 제목 칸 4 / 50)
    with_index = total_pages > 3
    n_index = (total_pages + INDEX_PER_PAGE - 1) // INDEX_PER_PAGE if with_index else 0
    if total_pages + n_index > MAX_PAGES:
        raise ValueError(f"페이지가 목차까지 {total_pages + n_index}장으로 {MAX_PAGES}장을 넘습니다. instance·cone·depth로 "
                         "범위를 좁혀 주세요.")
    n_total = total_pages + n_index
    index_names = [("p1 목차" if k == 0 else f"p{k + 1} 목차 {k + 1}") for k in range(n_index)]
    index_name = index_names[0] if with_index else None
    longs: dict[str, str] = {}
    multi_unit = len(units) > 1
    no = n_index
    for u, done in zip(units, drawn):
        u.pages = []
        for k, r in enumerate(done):
            no += 1
            pre = f"p{no} "
            leaf = u.path.rsplit("/", 1)[-1] if u.path else ""
            tail, long = rtlview.describe(r.lab, u.display, multi_domain=u.n_domains > 1)
            if len(done) == 1:
                # 한 장짜리 모듈: 'p3 demo_reg (u_hi)' — 모듈과 인스턴스
                who = f"{u.module} ({leaf})" if multi_unit and leaf else u.module
                name = pre + sch.short(who, PAGE_NAME_MAX - len(pre))
            else:
                mod = (sch.short(leaf or u.module, 14) + ": ") if multi_unit else ""
                room = PAGE_NAME_MAX - len(pre) - len(mod)
                t = _tail(r.lab, u.display, u.n_domains > 1, room) or sch.short(u.module, room)
                name = pre + mod + t
            name = name.replace("/", ":")
            u.pages.append(name)
            longs[name] = long
    order = index_names + [p for u in units for p in u.pages]
    page_no = {p: i + 1 for i, p in enumerate(order)}
    # 셀 → 최종 페이지 (토큰 풀기)
    where: list[dict[int, str]] = []
    for u, done in zip(units, drawn):
        m = {}
        for r, name in zip(done, u.pages):
            for i in r.g:
                m[i] = name
        where.append(m)
    unit_graph = [rtlview._graph(u.nl) for u in units]

    def targets(t: int, here: str) -> list[str]:
        ui, d, nets = tokens[t]
        drv, lds = unit_graph[ui]
        out: list[str] = []
        for net in nets:
            cells = [drv[net]] if d == "in" and net in drv else lds.get(net, []) if d == "out" else []
            for i in cells:
                pg = where[ui].get(i)
                if pg and pg != here and pg not in out:
                    out.append(pg)
        return sorted(out, key=lambda p: page_no[p])

    def fix(text: str, here: str) -> str:
        def rep(m):
            if m.group(3) is not None:
                ui = int(m.group(3))
                return units[ui].pages[0] if units[ui].pages else "?"
            kind, t = m.group(1), int(m.group(2))
            pg = targets(t, here)
            if kind == "p":
                return _ranges([page_no[p] for p in pg]) or "?"
            if kind == "a":
                return ", ".join(pg) or "-"
            return pg[0] if pg else here
        return _TOK.sub(rep, text) if "§" in text else text

    by_path = {u.path: u for u in units}
    pages: list[Page] = []
    for ui, (u, done) in enumerate(zip(units, drawn)):
        back = None
        if u.parent is not None and u.parent in by_path:
            pu = by_path[u.parent]
            pi = units.index(pu)
            tgt = next((where[pi][i] for i, c in enumerate(pu.nl.cells) if c.params.get("_child") == u.path
                        and i in where[pi]), pu.pages[0] if pu.pages else None)
            if tgt:
                back = (f"{pu.module} (p{page_no[tgt]})", tgt)
        for r, name in zip(done, u.pages):
            g, page, info = r.g, r.page, r.info
            if r.sub is not None:     # split→concat '사다리': 리퍼 하나가 다른 페이지의 셀 하나와 비트 4개 이상을 꼬리표로 주고받음
                udrv, ulds = unit_graph[ui]
                for c in r.sub.cells:
                    if c.kind != "ripper":
                        continue
                    peer: dict[int, set] = {}          # 다른 페이지의 셀 → 그 셀과 주고받는 서로 다른 넷
                    for p_, n in c.pins.items():
                        if not n:
                            continue
                        if p_ not in c.outs and n in r.sub.offin and n in udrv:
                            peer.setdefault(udrv[n], set()).add(n)
                        elif p_ in c.outs and n in r.sub.offout:
                            for j in set(ulds.get(n, [])):
                                peer.setdefault(j, set()).add(n)
                    k = max((len(v) for v in peer.values()), default=0)
                    if k > 3:
                        report["ripper_tags"].append((name, c.name, k))
            budget.check()
            page.name = name
            for spec in page.shapes:
                for sp in _walk(spec):
                    if sp.text and "§" in sp.text:
                        sp.text = fix(sp.text, name)
                    if sp.data:
                        sp.data = [(k, fix(str(v), name)) for k, v in sp.data]
                    if sp.links:
                        new_links = []
                        for label, target in sp.links:
                            m = _TOK.fullmatch(target)
                            if m and m.group(1) == "n":
                                for pg in targets(int(m.group(2)), name)[:8]:
                                    new_links.append((f"{pg} 로 가기", pg))
                            else:
                                new_links.append((fix(label, name), fix(target, name)))
                        sp.links = new_links
            for c in u.nl.cells:
                if c.link and "§" in c.link:
                    c.link = fix(c.link, name)
            title_txt = u.module + (f"  —  {u.path}" if u.path else "")
            title_txt += f"   [p{page_no[name]}/{n_total}]" + (f"  {longs[name]}" if len(done) > 1 and longs[name] else "")
            for sp in page.shapes[:1]:
                sp.text = title_txt
                sp.w = max(sp.w, sch.text_w(title_txt, 10) + 0.2)
                sp.x = 0.5 + sp.w / 2
            add_frame(page, info, Netlist(""), design, u.module, u.path, sources, page_no[name], n_total, back,
                      index_name, clock_colors)
            pages.append(page)
            report["page_unit"][name] = ui
            report["expected"][name] = info["expected"]
            report["warnings"] += [w for w in info["warnings"] if w not in report["warnings"]]
            report["cells"] += len(g) if g else info["cells"]
            if g:       # 설계의 셀만 센다 (페이지마다 다시 그린 포트 SPLIT 복사는 빼고)
                for i in g:
                    kk = u.nl.cells[i].label.upper()
                    report["kinds"][kk] = report["kinds"].get(kk, 0) + 1
            else:
                for k, v in info["kinds"].items():
                    report["kinds"][k] = report["kinds"].get(k, 0) + v
            report["undriven"] += [f"{name}: {rtlview.display_of(n, u.display)}" for n in info.get("undriven_nets", [])]
            report["undriven_out"] += [f"{name}: {n}" for n in info.get("undriven_out", [])]
            report["bbox"] += [b for b in info.get("bbox", []) if b not in report["bbox"]]
            report["cdc"] += info.get("cdc", 0)
            report["boundary"] += len(info.get("boundary", []))
            report["multi_drv"] += [f"{name}: {n}" for n in info.get("multi_drv", [])]
            over = page.width > PAGE_MAX[0] + 1e-6 or page.height > PAGE_MAX[1] + 1e-6
            if over:
                report["oversize"].append(name)
            report["pages"].append({"name": name, "no": page_no[name], "cells": len(g) if g else info["cells"],
                                    "module": u.module,
                                    "path": u.path, "size": (page.width, page.height), "wires": info["wires"],
                                    "flags": info["flags"], "offpage": info["offpage"], "feedback": info["feedback"],
                                    "about": longs[name], "oversize": over})
    # 문서 전체로 다시 센다: 구동 없는 출력은 어느 페이지에 그렸든 빠짐없이 (페이지에서 못 셌으면 '그리지 않은 부분')
    for ui, u in enumerate(units):
        seen = {x.split(": ", 1)[-1] for x in report["undriven_out"]}
        for nn in rtlview.undriven_nets(u.nl):
            if nn in u.nl.outputs and nn not in seen:
                report["undriven_out"].append(f"(그리지 않은 부분) {u.module}: {nn}")
    # 3) 목차 (페이지 번호 순, 한 장에 INDEX_PER_PAGE줄까지 — 넘으면 목차 2, 3 …)
    if with_index:
        rows_all = [(p, next((r for r in report["pages"] if r["name"] == p), None)) for p in order[n_index:]]
        idx_pages = []
        for k, iname in enumerate(index_names):
            rows = rows_all[k * INDEX_PER_PAGE:(k + 1) * INDEX_PER_PAGE]
            per_col = INDEX_PER_COL
            ncol = max(1, (len(rows) + per_col - 1) // per_col)
            h = min(PAGE_MAX[1], max(4.0, 1.6 + 0.22 * min(len(rows), per_col) + sch.BAND_H))
            idx = Page(iname, max(11.0, 0.6 + INDEX_COL_W * ncol), h)
            idx.add(_text(0.5 + 2.5, h - 0.35, 5.0, 0.3, f"{design}   [p{k + 1}/{n_total}]  페이지 목록" + (f" ({k + 1}/{n_index})" if n_index > 1 else ""),
                          11, True))
            for j, (p, r) in enumerate(rows):
                col, row = divmod(j, per_col)
                y = h - 0.8 - row * 0.22
                about = f"  [{r['about']}]" if r and r.get("about") else ""
                label = sch.short(p + (f"  · 셀 {r['cells']}" if r else "") + about, 80)
                w = INDEX_COL_W - 0.2
                idx.add(_text(0.6 + col * INDEX_COL_W + w / 2, y, w, 0.2, label, 6.5, False, 0, LINK_COLOR, [("링크", p)],
                              [(p, p)]))
            info = {"used_kinds": set(), "dots": 0, "tags": 0, "offpage": 0}
            nxt = index_names[k + 1] if k + 1 < n_index else None
            add_frame(idx, info, Netlist(design), design, "-", "", sources, k + 1, n_total,
                      (f"▶ 목차 {k + 2}", nxt) if nxt else None, index_names[0] if k else None)
            idx_pages.append(idx)
        for k, idx in enumerate(idx_pages):
            pages.insert(k, idx)
            report["pages"].insert(k, {"name": idx.name, "no": k + 1, "cells": 0, "module": "목차", "path": "",
                                       "size": (idx.width, idx.height), "wires": 0, "flags": 0, "offpage": 0,
                                       "feedback": 0, "about": "", "oversize": False})
    report["page_names"] = order
    report["tag_labels"] = len(namer.by_key)
    return pages, report

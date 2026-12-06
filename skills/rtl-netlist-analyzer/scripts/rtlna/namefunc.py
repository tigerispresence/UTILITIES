"""Boolean function of a standard cell guessed from its name (when no Liberty is given).

Covers TSMC/ARM/sky130 conventions: NAND/NOR/AND/OR/XOR/XNOR, AOI/OAI/AO/OA (21..2222),
AOAI211/OAOI211, inverted-input IND/INR/IIND/IINR, IAO/IOA, IAOI/IOAI, MAOI22/MOAI22, MAOI222,
and sky130 inverted-input names (a2bb2oi, a21boi, nand2b: pins ending in _N are inverted).
Returns (Liberty-syntax expression, confidence) where confidence is 'name' (industry convention)
or 'guess' (varies between libraries - confirm with the .lib). Keep in sync with visio-mcp/cellfunc.py.
"""
from __future__ import annotations

import re


def base_name(cell_type: str) -> str:
    """sky130_fd_sc_hd__a21oi_1 → a21oi_1, ND2D1BWP30P140 → nd2, CKND2BWP → ckn (소문자)."""
    t = cell_type.split("__")[-1].lower()
    if "bwp" in t:
        t = re.sub(r"(d\d+(p\d+)?)?bwp\w*$", "", t)
    return t


def _group_pins(ins: list[str], sizes: list[int]) -> list[list[str]] | None:
    """A1 A2 | B1 B2 | C 처럼 글자 순서로 묶는다."""
    if sum(sizes) != len(ins):
        return None
    pins = sorted(ins, key=lambda p: (re.sub(r"\d+$", "", p.upper()), int(re.search(r"(\d*)$", p).group(1) or 0)))
    out, k = [], 0
    for s in sizes:
        out.append(pins[k:k + s])
        k += s
    return out


def _ao(groups, inner: str, outer: str, inv_out: bool, inv_pins=()) -> str:
    j_in, j_out = (" & ", " | ") if inner == "and" else (" | ", " & ")
    terms = []
    for g in groups:
        lits = [("!" + p if p in inv_pins else p) for p in g]
        terms.append(lits[0] if len(lits) == 1 else "(" + j_in.join(lits) + ")")
    body = j_out.join(terms)
    return f"!({body})" if inv_out else f"({body})"


# (정규식, 만드는 함수, 확실도) — 확실도 'name' = 업계 관례, 'guess' = 라이브러리마다 다를 수 있음 (Liberty로 확인)
def name_function(cell_type: str, ins: list[str]) -> tuple[str, str] | None:
    """셀 이름에서 함수 식(Liberty 문법)과 확실도를 만든다. 모르면 None.
    sky130식 반전 입력(a2bb2oi, a21boi, nand2b, nor4bb: 핀 이름이 _N으로 끝남)도 다룬다."""
    neg = [p for p in ins if re.search(r"_n$", p, re.I)]
    b0 = re.sub(r"_\d+$", "", base_name(cell_type))
    if neg and re.search(r"\db{1,2}", b0):
        r = _name_function(re.sub(r"(\d)b{1,2}", r"\1", b0), ins)
        if r:
            expr = r[0]
            for p in neg:
                expr = re.sub(rf"(?<![\w!]){re.escape(p)}(?!\w)", "!" + p, expr)
            return expr, r[1]
        return None
    return _name_function(cell_type, ins)


def _name_function(cell_type: str, ins: list[str]) -> tuple[str, str] | None:
    b = base_name(cell_type)
    b = re.sub(r"(_\d+)$", "", b)            # sky130 drive
    b = re.sub(r"(hd|hs|x)$", "", b) if re.match(r"^[a-z]+\d+(hd|hs|x)$", b) else b
    n = len(ins)
    srt = sorted(ins, key=lambda p: (re.sub(r"\d+$", "", p.upper()), int(re.search(r"(\d*)$", p).group(1) or 0)))

    def simple(op, inv):
        j = {"and": " & ", "or": " | ", "xor": " ^ "}[op]
        body = "(" + j.join(srt) + ")"
        return ("!" + body) if inv else body

    m = re.match(r"^(?:ck)?(nd|nand|nr|nor|an|and|or|xor|xnr|xnor)(\d)", b)
    if m and n == int(m.group(2)):
        op = {"nd": "and", "nand": "and", "an": "and", "and": "and", "nr": "or", "nor": "or", "or": "or",
              "xor": "xor", "xnr": "xor", "xnor": "xor"}[m.group(1)]
        return simple(op, m.group(1) in ("nd", "nand", "nr", "nor", "xnr", "xnor")), "name"
    # AOI/OAI/AO/OA (TSMC·ARM) 와 sky130 a21oi·o21ai·a21o·o21a
    m = re.match(r"^(aoi|oai|ao|oa)(\d{2,4})$", b) or re.match(r"^([ao])(\d{2,4})(oi|ai|o|a)$", b)
    if m:
        if len(m.groups()) == 3:
            fam = {"oi": "aoi", "ai": "oai", "o": "ao", "a": "oa"}[m.group(3)]
            if fam[0] != m.group(1):
                return None
        else:
            fam = m.group(1)
        groups = _group_pins(ins, [int(d) for d in m.group(2)])
        if groups:
            inner = "and" if fam in ("aoi", "ao") else "or"
            return _ao(groups, inner, "", fam in ("aoi", "oai")), "name"
    # AOAI211 = !(C & (B | (A1&A2))),  OAOI211 = !(C | (B & (A1|A2)))  (특허 US9438237 FIG.442: nor(D,and(C,or(A,B))))
    m = re.match(r"^(aoai|oaoi)211$", b)
    if m:
        g = _group_pins(ins, [2, 1, 1])
        if g:
            (a1, a2), (bb,), (c,) = g
            if m.group(1) == "oaoi":
                return f"!({c} | ({bb} & ({a1} | {a2})))", "name"
            return f"!({c} & ({bb} | ({a1} & {a2})))", "name"
    # 입력 반전 NAND/NOR: IND2 = !(!A1 & B1), IIND3 = !(!A1 & !A2 & B1), INR2 = !(!A1 | B1)
    m = re.match(r"^(i{1,2})(nd|nr)(\d)$", b)
    if m and n == int(m.group(3)):
        k = len(m.group(1))
        invp = set(srt[:k])
        j = " & " if m.group(2) == "nd" else " | "
        return "!(" + j.join(("!" + p if p in invp else p) for p in srt) + ")", "name"
    # IAO21 = !((!A1 & !A2) | B), IOA21 = !((!A1 | !A2) & B), IAO22/IOA22 같은 꼴 (A 묶음 입력 반전)
    m = re.match(r"^(iao|ioa)(\d{2,3})$", b)
    if m:
        groups = _group_pins(ins, [int(d) for d in m.group(2)])
        if groups:
            inner = "and" if m.group(1) == "iao" else "or"
            # IAO21 = nor(nor(A1,A2),B) (특허 US9438237 설명과 같음), IOA는 같은 꼴로 미루어 정함
            return _ao(groups, inner, "", True, inv_pins=set(groups[0])), "name" if m.group(1) == "iao" else "guess"
    # IAOI21·IOAI21 (A1만 반전), IIAOI21·IIOAI21 (A1·A2 반전) — 라이브러리마다 다를 수 있음
    m = re.match(r"^(i{1,2})(aoi|oai)(\d{2,3})$", b)
    if m:
        groups = _group_pins(ins, [int(d) for d in m.group(3)])
        if groups:
            inner = "and" if m.group(2) == "aoi" else "or"
            return _ao(groups, inner, "", True, inv_pins=set(groups[0][:len(m.group(1))])), "guess"
    # MAOI22 = !((A1 & A2) | !(B1 | B2)),  MOAI22 = !((A1 | A2) & !(B1 & B2))  — 확인 필요
    m = re.match(r"^(maoi|moai)22$", b)
    if m:
        g = _group_pins(ins, [2, 2])
        if g:
            (a1, a2), (b1, b2) = g
            if m.group(1) == "maoi":
                return f"!(({a1} & {a2}) | !({b1} | {b2}))", "guess"
            return f"!(({a1} | {a2}) & !({b1} & {b2}))", "guess"
    if re.match(r"^maoi222$", b) and n == 3:
        a, bb, c = srt
        return f"!(({a} & {bb}) | ({bb} & {c}) | ({a} & {c}))", "name"
    return None

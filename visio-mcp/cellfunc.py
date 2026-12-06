"""표준 셀의 논리 함수 → 그릴 수 있는 게이트 나무.

함수는 Liberty의 function 속성(정확)이나, 없으면 셀 이름 규칙(TSMC·ARM·sky130 관례)에서 얻는다.
입력이 한 번씩만 나오는 함수(read-once: AOI·OAI·AO·OA·AOAI·OAOI·IND·INR·IAO·IOA·MOAI·MAOI…)는
게이트 나무로 그리고, 그 밖(MUX·다수결·가산기)은 진리표로 알아본 뒤 전용 기호로 그린다.

Liberty 식 문법: ! 와 뒤에 붙는 ' (NOT), & * 붙여쓰기 (AND), | + (OR), ^ (XOR), 괄호, 0 1.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------- 식 파서

_TOK = re.compile(r"\s*(?:([A-Za-z_][\w\[\]\.]*)|(\d)|(.))")


class _P:
    def __init__(self, text: str):
        self.t = []
        for name, digit, op in _TOK.findall(text.strip().strip('"')):
            if name:
                self.t.append(("v", name))
            elif digit:
                self.t.append(("c", int(digit)))
            elif op.strip():
                self.t.append(("o", op))
        self.i = 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self):
        x = self.peek()
        self.i += 1
        return x

    def parse(self):
        e = self.p_or()
        if self.i != len(self.t):
            raise ValueError("식 끝에 남는 글자")
        return e

    def p_or(self):
        e = self.p_xor()
        while self.peek() in (("o", "|"), ("o", "+")):
            self.take()
            e = ("|", e, self.p_xor())
        return e

    def p_xor(self):
        e = self.p_and()
        while self.peek() == ("o", "^"):
            self.take()
            e = ("^", e, self.p_and())
        return e

    def p_and(self):
        e = self.p_not()
        while True:
            x = self.peek()
            if x in (("o", "&"), ("o", "*")):
                self.take()
                e = ("&", e, self.p_not())
            elif x[0] in ("v", "c") or x in (("o", "!"), ("o", "(")):
                e = ("&", e, self.p_not())
            else:
                return e

    def p_not(self):
        if self.peek() == ("o", "!"):
            self.take()
            return ("!", self.p_not())
        e = self.p_atom()
        while self.peek() == ("o", "'"):
            self.take()
            e = ("!", e)
        return e

    def p_atom(self):
        k, v = self.take()
        if k == "v":
            return ("v", v)
        if k == "c":
            return ("c", v)
        if (k, v) == ("o", "("):
            e = self.p_or()
            if self.take() != ("o", ")"):
                raise ValueError("괄호가 닫히지 않음")
            return e
        raise ValueError(f"알 수 없는 글자 {v!r}")


def parse_expr(text: str):
    return _P(text).parse()


def variables(e, out=None) -> list[str]:
    out = [] if out is None else out
    if e[0] == "v":
        if e[1] not in out:
            out.append(e[1])
    elif e[0] != "c":
        for x in e[1:]:
            variables(x, out)
    return out


def _ev(e, env):
    op = e[0]
    if op == "v":
        return env[e[1]]
    if op == "c":
        return e[1]
    if op == "!":
        return 1 - _ev(e[1], env)
    a, b = _ev(e[1], env), _ev(e[2], env)
    return (a & b) if op == "&" else (a | b) if op == "|" else (a ^ b)


def truth(e, pins: list[str]) -> tuple:
    return tuple(_ev(e, {p: (k >> i) & 1 for i, p in enumerate(pins)}) for k in range(1 << len(pins)))


# ---------------------------------------------------------------- 게이트 나무

@dataclass
class Node:
    op: str                    # "and" | "or" | "xor" | "var"
    inv: bool = False          # 출력 반전 (게이트) / 입력 반전 (변수)
    kids: list["Node"] = field(default_factory=list)
    name: str = ""             # 변수 이름

    def leaves(self) -> list["Node"]:
        return [self] if self.op == "var" else [x for k in self.kids for x in k.leaves()]


def to_tree(e, inv: bool = False) -> Node:
    """식 → 게이트 나무. NOT은 게이트 출력 동그라미나 입력 동그라미로 흡수하고, 같은 게이트는 합친다."""
    op = e[0]
    if op == "!":
        return to_tree(e[1], not inv)
    if op == "v":
        return Node("var", inv, name=e[1])
    if op == "c":
        raise ValueError("상수")
    g = {"&": "and", "|": "or", "^": "xor"}[op]
    kids = []
    for sub in e[1:]:
        k = to_tree(sub)
        if k.op == g and not k.inv and g != "xor":
            kids += k.kids              # (a&b)&c → and(a,b,c)
        else:
            kids.append(k)
    return Node(g, inv, kids)


def merge_xor(n: Node) -> Node:
    if n.op == "var":
        return n
    n.kids = [merge_xor(k) for k in n.kids]
    if n.op == "xor":
        flat = []
        for k in n.kids:
            if k.op == "xor" and not k.inv:
                flat += k.kids
            else:
                flat.append(k)
        n.kids = flat
    return n


def read_once(n: Node) -> bool:
    names = [x.name for x in n.leaves()]
    return len(names) == len(set(names))


# ---------------------------------------------------------------- 진리표로 알아보는 특수 셀

def special_kind(e, pins: list[str]) -> str | None:
    """read-once가 아닌 함수: 'mux2' 'mux2i' 'maj' 'maji' 'xor' 'xnor' 또는 None."""
    n = len(pins)
    if n > 8:
        return None
    tt = truth(e, pins)
    par = tuple(bin(k).count("1") & 1 for k in range(1 << n))
    if tt == par:
        return "xor"
    if tt == tuple(1 - x for x in par):
        return "xnor"
    if n == 3:
        maj = tuple(1 if bin(k).count("1") >= 2 else 0 for k in range(8))
        if tt == maj:
            return "maj"
        if tt == tuple(1 - x for x in maj):
            return "maji"
        for si in range(3):
            a, b = [j for j in range(3) if j != si]
            for inv in (0, 1):
                for d in ((a, b), (b, a)):
                    if all(tt[k] == ((k >> d[k >> si & 1] & 1) ^ inv) for k in range(8)):
                        return "mux2i" if inv else "mux2"
    return None


# ---------------------------------------------------------------- 이름 → 함수 (Liberty가 없을 때)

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


# ---------------------------------------------------------------- Liberty에서 함수 읽기

_LTOK = re.compile(r'"(?:\\.|[^"\\])*"|[{}();:,]|[^\s{}();:,"\\]+')


def liberty_cells(text: str) -> dict[str, dict]:
    """Liberty 글 → {셀: {"ins": [...], "outs": {핀: 함수}, "seq": "ff"|"latch"|"icg"|None}}.
    셀 종류 판단에 필요한 만큼만 읽는다 (타이밍 표는 건너뜀)."""
    toks = _LTOK.findall(text)
    cells: dict[str, dict] = {}
    stack: list[tuple[str, str]] = []
    cell = None
    pin = None
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if t == "}":
            if stack:
                g, a = stack.pop()
                if g == "cell":
                    cell = None
                elif g in ("pin",):
                    pin = None
            i += 1
            continue
        nxt = toks[i + 1] if i + 1 < n else ""
        if nxt == "(":
            j = i + 2
            args = []
            while j < n and toks[j] != ")":
                if toks[j] != ",":
                    args.append(toks[j].strip('"'))
                j += 1
            j += 1
            if j < n and toks[j] == "{":
                stack.append((t, args[0] if args else ""))
                if t == "cell" and args:
                    cell = cells.setdefault(args[0], {"ins": [], "outs": {}, "seq": None, "dirs": {}})
                elif t == "pin" and cell is not None and args:
                    pin = args[0]
                elif cell is not None and t in ("ff", "ff_bank"):
                    cell["seq"] = cell["seq"] or "ff"
                elif cell is not None and t in ("latch", "latch_bank"):
                    cell["seq"] = cell["seq"] or "latch"
                i = j + 1
            else:
                i = j + 1 if j < n and toks[j] == ";" else j
            continue
        if nxt == ":":
            j = i + 2
            vals = []
            while j < n and toks[j] not in (";", "}"):
                vals.append(toks[j])
                j += 1
            val = " ".join(vals).strip().strip('"')
            i = j + 1 if j < n and toks[j] == ";" else j
            top = stack[-1][0] if stack else ""
            if cell is None:
                continue
            if top == "pin" and pin:
                if t == "direction":
                    cell["dirs"][pin] = val
                elif t == "function":
                    cell["outs"][pin] = val
            elif top == "cell" and t == "clock_gating_integrated_cell":
                cell["seq"] = "icg"
            continue
        i += 1
    for c in cells.values():
        c["ins"] = [p for p, d in c["dirs"].items() if d == "input"]
        c["outs"] = {p: f for p, f in c["outs"].items() if c["dirs"].get(p) in ("output", "inout")}
    return cells

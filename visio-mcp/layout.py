"""회로도 배치·배선 (층 배치 방식).

1. 되먹임 끊기: 입력 포트 → 레지스터 → 나머지 순으로 깊이 우선 탐색해 되돌아가는 선을 찾는다.
2. 단계(열): 입력에서 몇 단계인지(가장 긴 길). 레지스터·래치는 같은 단계라도 자기 열을 따로 쓴다.
   입력 포트는 맨 왼쪽, 출력 포트는 맨 오른쪽 열.
3. 열을 건너뛰는 선은 넷마다 열마다 '통과 자리'(더미)를 하나 둔다. 되먹임 선은 거꾸로 가는 통과 자리를
   만들어, 두 끝 셀의 위·아래로 돌아가게 한다.
4. 열 안 순서: 무게중심법을 여러 번 오가며, 이웃 열 사이 선 교차 수가 가장 적은 순서를 고른다.
5. 세로 위치: 순서·간격을 지키면서 이어진 핀과 높이가 같아지도록 (가중 등위 회귀, PAV).
6. 열 사이 통로: 넷마다 세로 줄기(트랙) 하나. 트랙 순서는 교차가 적고, 다른 넷의 가로선이 같은 높이에서
   겹치지 않도록 정한다.

모든 반복은 셀·넷 수에 대해 거의 선형이거나 n log n이고, 시간 예산(Budget)을 반복 안에서 확인한다.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right

import time
from dataclasses import dataclass, field

GAP_NODE = 0.26      # 셀과 셀 사이 세로 간격
GAP_DUMMY = 0.16     # 통과선과 셀 사이
GAP_DD = 0.13        # 통과선끼리
TRACK = 0.13         # 통로 안 트랙 간격
PAD = 0.18           # 통로 양쪽 여백
PRIORITY_MAX_N = 120    # 이보다 큰 열은 선형 배치
CHAIN_STEPS = 64       # 통과선 높이 찾기 단계 상한
EPS = 1e-6
NEAR = 0.07          # 다른 넷 가로선이 이보다 가까우면 이어진 것처럼 보인다
SIDE_CLEAR = 0.18    # 위·아래 핀으로 들어가는 가로선과 셀 사이




class LayoutTimeout(Exception):
    pass


class Budget:
    """호출 하나의 시간 예산. 긴 반복 안에서 check()를 부른다."""

    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise LayoutTimeout("배치 시간 제한을 넘었습니다. max_cells를 줄이거나 instance·cone으로 범위를 좁혀 주세요.")


@dataclass
class LNode:
    key: str
    kind: str                      # in, out, cell
    w: float
    h: float
    pins: dict[str, tuple[float, float]]   # 핀 → (rx, ry) 비율 좌표 (ry는 아래가 0)
    seq: bool = False              # 레지스터·래치: 자기 열
    alap: bool = False             # 상수 등 입력 없는 셀: 쓰는 곳 바로 앞 열
    top: float = 0.0               # 도형 위쪽에 더 필요한 자리 (이름 글자 등)
    bot: float = 0.0
    lw: float = 0.0                # 열 너비 계산용 (이름 글자가 도형보다 넓을 때)
    x: float = 0.0
    y: float = 0.0
    col: int = 0
    bottom_pins: list[str] = field(default_factory=list)
    top_pins: list[str] = field(default_factory=list)

    def side(self, pin: str) -> str:
        rx, ry = self.pins[pin]
        if 0.05 < rx < 0.95:
            return "T" if ry >= 0.5 else "B"
        return "L" if rx <= 0.05 else "R"

    def pin_xy(self, pin: str) -> tuple[float, float]:
        rx, ry = self.pins[pin]
        return self.x + (rx - 0.5) * self.w, self.y + (ry - 0.5) * self.h


@dataclass
class LEdge:
    net: str
    src: tuple[str, str]
    dst: tuple[str, str]
    route: list[tuple[float, float]] = field(default_factory=list)


@dataclass
class Item:
    """열 안의 한 자리: 셀(node) 또는 넷의 통과 자리(dummy)."""
    key: tuple
    node: LNode | None
    up: float        # 중심에서 위로 차지하는 길이
    down: float
    y: float = 0.0
    idx: int = 0


def _approach(nd: LNode, pin: str, side_rank: dict) -> float:
    """위·아래 핀으로 들어가는 가로선 높이."""
    k = side_rank.get((nd.key, pin), 0)
    if nd.side(pin) == "B":
        return nd.y - nd.h / 2 - SIDE_CLEAR - 0.1 * k
    return nd.y + nd.h / 2 + SIDE_CLEAR + 0.1 * k


def _pav_decreasing(t: list[float], w: list[float]) -> list[float]:
    """가중 등위 회귀: z가 감소(비증가)하도록 Σw(z-t)² 최소. 선형 시간."""
    blocks: list[list[float]] = []   # [가중 평균, 무게, 개수]
    for ti, wi in zip(t, w):
        blocks.append([ti, wi, 1])
        while len(blocks) > 1 and blocks[-2][0] < blocks[-1][0]:
            v2, w2, n2 = blocks.pop()
            v1, w1, n1 = blocks.pop()
            ww = w1 + w2
            blocks.append([(v1 * w1 + v2 * w2) / ww, ww, n1 + n2])
    out: list[float] = []
    for v, _, n in blocks:
        out += [v] * n
    return out


def _count_cross(pairs: list[tuple[float, float]]) -> int:
    """두 열 사이 선(왼쪽 위치, 오른쪽 위치) 목록의 교차 수. 정렬 + 펜윅 트리, n log n."""
    if len(pairs) < 2:
        return 0
    pairs = sorted(pairs)
    ranks = {v: i for i, v in enumerate(sorted({b for _, b in pairs}))}
    n = len(ranks)
    tree = [0] * (n + 1)
    total = 0
    seen = 0
    i = 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:   # 같은 왼쪽 끝은 서로 교차하지 않는다
            j += 1
        for a, b in pairs[i:j]:
            r = ranks[b] + 1
            s = 0
            k = r
            while k > 0:                     # b 이하인 이전 선 수
                s += tree[k]
                k -= k & -k
            total += seen - s
        for a, b in pairs[i:j]:
            k = ranks[b] + 1
            while k <= n:
                tree[k] += 1
                k += k & -k
        seen += j - i
        i = j
    return total


def layout(nodes: dict[str, LNode], edges: list[LEdge], budget: Budget, sweeps: int = 14) -> dict:
    """nodes의 x·y와 edges의 route를 정한다. 통계·갈림점·크기를 돌려준다."""
    keys = list(nodes)
    # ---------------------------------------------------------------- 그래프 · 되먹임
    succ: dict[str, list[str]] = {k: [] for k in keys}
    pred: dict[str, list[str]] = {k: [] for k in keys}
    sset: set[tuple[str, str]] = set()
    for e in edges:
        a, b = e.src[0], e.dst[0]
        if (a, b) not in sset:
            sset.add((a, b))
            succ[a].append(b)
            pred[b].append(a)
    back: set[tuple[str, str]] = set()
    state: dict[str, int] = {}
    roots = ([k for k in keys if nodes[k].kind == "in"] + [k for k in keys if nodes[k].seq]
             + [k for k in keys if nodes[k].kind != "in" and not nodes[k].seq])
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
    budget.check()
    # ---------------------------------------------------------------- 단계
    level = {k: 0 for k in keys}
    indeg = {k: sum(1 for p in pred[k] if (p, k) not in back) for k in keys}
    queue = [k for k in keys if indeg[k] == 0]
    order_topo = []
    qi = 0
    while qi < len(queue):
        v = queue[qi]
        qi += 1
        order_topo.append(v)
        for s in succ[v]:
            if (v, s) in back:
                continue
            level[s] = max(level[s], level[v] + 1)
            indeg[s] -= 1
            if indeg[s] == 0:
                queue.append(s)
    for k in keys:
        if nodes[k].kind == "cell":
            level[k] = max(1, level[k])
    # 입력 없는 셀(상수 등)은 쓰는 곳 바로 앞 열로
    for k in reversed(order_topo):
        nd = nodes[k]
        if nd.kind == "cell" and (nd.alap or not [p for p in pred[k] if nodes[p].kind != "in"]):
            outs = [level[s] for s in succ[k] if (k, s) not in back and nodes[s].kind == "cell"]
            if outs and min(outs) - 1 > level[k] and (nd.alap or not pred[k]):
                level[k] = min(outs) - 1
    maxl = max([level[k] for k in keys if nodes[k].kind == "cell"] + [0])
    col_comb: dict[int, int] = {}
    col_seq: dict[int, int] = {}
    c = 1
    by_level: dict[int, list[str]] = {}
    for k in keys:
        if nodes[k].kind == "cell":
            by_level.setdefault(level[k], []).append(k)
    for lv in range(1, maxl + 1):
        members = by_level.get(lv, [])
        if any(not nodes[k].seq for k in members):
            col_comb[lv] = c
            c += 1
        if any(nodes[k].seq for k in members):
            col_seq[lv] = c
            c += 1
    last = c
    for k in keys:
        nd = nodes[k]
        if nd.kind == "in":
            nd.col = 0
        elif nd.kind == "out":
            nd.col = last
        else:
            nd.col = (col_seq if nd.seq else col_comb)[level[k]]
    ncols = last + 1
    budget.check()

    # ---------------------------------------------------------------- 넷 구조 · 통과 자리
    nets: dict[str, dict] = {}
    for e in edges:
        n = nets.setdefault(e.net, {"drv": e.src, "loads": []})
        n["loads"].append(e)
    cols: list[list[Item]] = [[] for _ in range(ncols)]
    item_of: dict[tuple, Item] = {}
    for k in keys:
        nd = nodes[k]
        it = Item(("n", k), nd, nd.h / 2 + nd.top, nd.h / 2 + nd.bot)
        cols[nd.col].append(it)
        item_of[it.key] = it
    chan: list[dict[str, dict]] = [dict() for _ in range(ncols)]   # 통로 c → 넷 → {"L": [...], "R": [...]}
    side_rank: dict[tuple[str, str], int] = {}
    for nd in nodes.values():
        for side in ("B", "T"):
            ps = sorted((p for p in nd.pins if nd.side(p) == side), key=lambda p: nd.pins[p][0])
            for i, p in enumerate(ps):
                side_rank[(nd.key, p)] = i
    for net, n in nets.items():
        dkey, dpin = n["drv"]
        cd = nodes[dkey].col
        fwd = [e for e in n["loads"] if nodes[e.dst[0]].col > cd]
        bwd = [e for e in n["loads"] if nodes[e.dst[0]].col <= cd]
        n["fwd"], n["bwd"] = fwd, bwd
        maxf = max((nodes[e.dst[0]].col for e in fwd), default=cd)
        minb = min((nodes[e.dst[0]].col for e in bwd), default=cd + 1)
        n["maxf"], n["minb"] = maxf, minb
        for cc in range(cd + 1, maxf):
            it = Item(("d", net, cc), None, 0.0, 0.0)
            cols[cc].append(it)
            item_of[it.key] = it
        for cc in range(minb, cd + 1):
            it = Item(("b", net, cc), None, 0.0, 0.0)
            cols[cc].append(it)
            item_of[it.key] = it
        # 통로별 끝점: (아이템 키, 핀 또는 None)
        lo_ch = min(cd, minb - 1)
        hi_ch = max(cd, maxf - 1)
        loads_at: dict[int, list] = {}
        for e in n["loads"]:
            loads_at.setdefault(nodes[e.dst[0]].col, []).append(e)
        for cc in range(lo_ch, hi_ch + 1):
            L, R = [], []
            if cc == cd:
                L.append((("n", dkey), dpin))
            if ("d", net, cc) in item_of:
                L.append((("d", net, cc), None))
            if ("b", net, cc) in item_of:
                L.append((("b", net, cc), None))
            if ("d", net, cc + 1) in item_of:
                R.append((("d", net, cc + 1), None))
            if ("b", net, cc + 1) in item_of:
                R.append((("b", net, cc + 1), None))
            for e in loads_at.get(cc + 1, ()):
                R.append((("n", e.dst[0]), e.dst[1]))
            if L or R:
                chan[cc][net] = {"L": L, "R": R}
        n["anchor_drv"] = ("b", net, cd) if bwd else None
        n["anchor_load"] = [("n", e.dst[0]) for e in bwd if nodes[e.dst[0]].col == minb] if bwd else []
    budget.check()

    # ---------------------------------------------------------------- 열 안 순서 (교차 줄이기)
    def frac(it: Item, pin) -> float:
        if it.node is None or pin is None:
            return 0.45
        nd = it.node
        s = nd.side(pin)
        if s == "B":
            return 0.98
        if s == "T":
            return 0.02
        return (1 - nd.pins[pin][1]) * 0.9

    def pos(key, pin) -> float:
        it = item_of[key]
        return it.idx + frac(it, pin)

    nbr_left: dict[tuple, list] = {}    # 아이템 → [(이웃 아이템 키, 이웃 핀, 내 핀)]
    nbr_right: dict[tuple, list] = {}
    same: dict[tuple, list] = {}        # 같은 열의 끌림 (되먹임 통과 자리 ↔ 드라이버·로드)
    for cc in range(ncols):
        for net, d in chan[cc].items():
            for lk, lp in d["L"]:
                for rk, rp in d["R"]:
                    nbr_right.setdefault(lk, []).append((rk, rp, lp))
                    nbr_left.setdefault(rk, []).append((lk, lp, rp))
    for net, n in nets.items():
        if n["anchor_drv"]:
            same.setdefault(n["anchor_drv"], []).append((("n", n["drv"][0]), n["drv"][1], None))
            bk = ("b", net, n["minb"])
            for e in n["bwd"]:
                if nodes[e.dst[0]].col == n["minb"]:
                    same.setdefault(bk, []).append((("n", e.dst[0]), e.dst[1], None))

    def reindex(col: list[Item]) -> None:
        for i, it in enumerate(col):
            it.idx = i

    for col in cols:
        reindex(col)

    def bary(it: Item, which: dict) -> float | None:
        ns = which.get(it.key, []) + same.get(it.key, [])
        if not ns:
            return None
        return sum(pos(k, p) - frac(it, mp) for k, p, mp in ns) / len(ns)

    def sweep(c_range, which):
        for cc in c_range:
            col = cols[cc]
            if len(col) < 2:
                continue
            keyed = []
            for it in col:
                b = bary(it, which)
                keyed.append((it.idx if b is None else b, it.idx, it))
            keyed.sort(key=lambda t: (t[0], t[1]))
            cols[cc] = [t[2] for t in keyed]
            reindex(cols[cc])
            budget.check()

    def total_cross() -> int:
        tot = 0
        for cc in range(ncols):
            pairs = []
            for net, d in chan[cc].items():
                for lk, lp in d["L"]:
                    for rk, rp in d["R"]:
                        pairs.append((pos(lk, lp), pos(rk, rp)))
            tot += _count_cross(pairs)
        return tot

    # 첫 순서: 입력은 선언 순서, 나머지는 왼쪽 이웃 무게중심
    sweep(range(1, ncols), nbr_left)
    best = total_cross()
    best_order = [list(col) for col in cols]
    for s in range(sweeps):
        if s % 2 == 0:
            sweep(range(ncols - 2, -1, -1), nbr_right)
        else:
            sweep(range(1, ncols), nbr_left)
        cur = total_cross()
        if cur < best:
            best = cur
            best_order = [list(col) for col in cols]
        if best == 0:
            break
    cols = best_order
    for col in cols:
        reindex(col)
    budget.check()

    # ---------------------------------------------------------------- 세로 위치 (가중 등위 회귀)
    def offset(it: Item, pin) -> float:
        """아이템 중심에서 끝점(핀)까지 세로 거리."""
        if it.node is None or pin is None:
            return 0.0
        nd = it.node
        s = nd.side(pin)
        if s in ("B", "T"):
            k = side_rank.get((nd.key, pin), 0)
            return (-1 if s == "B" else 1) * (nd.h / 2 + SIDE_CLEAR + 0.1 * k)
        return (nd.pins[pin][1] - 0.5) * nd.h

    def gap(a: Item, b: Item) -> float:
        if a.node is not None and b.node is not None:
            return GAP_NODE
        if a.node is None and b.node is None:
            return GAP_DD
        return GAP_DUMMY

    def place(col: list[Item], targets: list[float], weights: list[float]) -> None:
        if not col:
            return
        offs = [0.0]
        for a, b in zip(col, col[1:]):
            offs.append(offs[-1] + a.down + gap(a, b) + b.up)
        z = _pav_decreasing([t + o for t, o in zip(targets, offs)], weights)
        for it, zi, o in zip(col, z, offs):
            it.y = zi - o

    for col in cols:   # 처음: 위에서부터 쌓기
        place(col, [0.0] * len(col), [1.0] * len(col))

    def place_priority(col: list[Item], targets: list[float], prio: list[float]) -> None:
        """우선순위 방식: 우선순위가 높은 자리부터 원하는 높이로 옮기고, 낮은 자리는 밀려난다.
        이미 놓인 높은 우선순위 자리는 움직이지 않는다 → 긴 통과선이 곧게 남는다. 열 하나 O(n²) 이하."""
        n = len(col)
        if n == 0:
            return
        sep = [0.0]                     # sep[i] = 0번 중심에서 i번 중심까지 최소 거리
        for a, b in zip(col, col[1:]):
            sep.append(sep[-1] + a.down + gap(a, b) + b.up)
        y = [it.y for it in col]
        for i in range(1, n):          # 시작 상태가 간격을 지키게
            y[i] = min(y[i], y[i - 1] - (sep[i] - sep[i - 1]))
        if n > PRIORITY_MAX_N:
            # 큰 열: 가중 등위 회귀(선형)로 대신한다 (우선순위 = 무게)
            place(col, targets, [max(1e-3, float(p)) for p in prio])
            return
        placed = [False] * n
        for i in sorted(range(n), key=lambda k: -prio[k]):
            d = targets[i]
            if d > y[i]:
                j = next((k for k in range(i - 1, -1, -1) if placed[k]), None)
                if j is not None:
                    d = min(d, y[j] - (sep[i] - sep[j]))
                y[i] = max(y[i], d)
                for k in range(i - 1, -1 if j is None else j, -1):
                    y[k] = max(y[k], y[k + 1] + (sep[k + 1] - sep[k]))
            elif d < y[i]:
                j = next((k for k in range(i + 1, n) if placed[k]), None)
                if j is not None:
                    d = max(d, y[j] + (sep[j] - sep[i]))
                y[i] = min(y[i], d)
                for k in range(i + 1, n if j is None else j):
                    y[k] = min(y[k], y[k - 1] - (sep[k] - sep[k - 1]))
            placed[i] = True
        for it, yi in zip(col, y):
            it.y = yi

    def ypos(key, pin) -> float:
        it = item_of[key]
        return it.y + offset(it, pin)

    def desired(it: Item, which: list[dict]) -> tuple[float, float]:
        num = den = 0.0
        if it.node is None and it.key[0] == "d":
            # 앞으로 가는 통과 자리는 드라이버 핀 높이에 맞춘다 → 긴 선이 곧게 간다 (꺾임 2번 이하)
            n = nets[it.key[1]]
            ty = ypos(("n", n["drv"][0]), n["drv"][1])
            num += 40.0 * ty
            den += 40.0
        vals = []
        for d in which:
            for k, p, mp in d.get(it.key, []):
                other = item_of[k]
                wgt = 1.0
                if it.node is None and other.node is None:
                    wgt = 6.0
                elif it.node is None or other.node is None:
                    wgt = 2.5
                v = ypos(k, p) - offset(it, mp)
                vals.append((v, wgt))
                num += wgt * v
                den += wgt
        if den == 0:
            return it.y, 0.05
        if it.node is not None and vals:
            # 셀은 가중 중앙값: 이웃 하나와 정확히 같은 높이가 되어 그 선이 곧게 간다
            vals.sort()
            half, acc = den / 2, 0.0
            for v, w in vals:
                acc += w
                if acc >= half - EPS:
                    return v, den
        return num / den, den

    def node_sweeps(rounds: int, fixed_dummies: bool) -> None:
        for s in range(rounds):
            rng = range(ncols) if s % 2 == 0 else range(ncols - 1, -1, -1)
            which = [nbr_left, same] if s % 3 == 0 else [nbr_right, same] if s % 3 == 1 else [nbr_left, nbr_right, same]
            for cc in rng:
                col = cols[cc]
                ts, pr = [], []
                for it in col:
                    if it.node is None and fixed_dummies:
                        ts.append(it.y)
                        pr.append(1e7)
                        continue
                    t, w = desired(it, which)
                    ts.append(t)
                    if it.node is None:
                        pr.append(1e6 if it.key[0] == "d" else 1e5)
                    else:
                        pr.append(len(nbr_left.get(it.key, [])) + len(nbr_right.get(it.key, [])) + (0.5 if it.node.seq else 0))
                place_priority(col, ts, pr)
            budget.check()

    node_sweeps(8, False)

    def nudge_and_straighten() -> None:
        # 다른 넷의 가로선이 거의 같은 높이로 마주 보면 (이어진 것처럼 보임) 오른쪽 셀을 조금 내린다
        for _ in range(6):
            moved = False
            for cc in range(ncols - 1):
                lefts = [(ypos(k, p), net) for net, d in chan[cc].items() for k, p in d["L"]]
                rights = [(ypos(k, p), net, k) for net, d in chan[cc].items() for k, p in d["R"]]
                lefts.sort()
                lys = [t[0] for t in lefts]
                for y, net, k in rights:
                    if k[0] != "n":
                        continue
                    # 정렬된 왼쪽 핀 높이에서 y ± NEAR 구간만 본다 (이진 탐색: 통로 크기에 선형이 아니라 로그)
                    win = lefts[bisect_left(lys, y - NEAR):bisect_right(lys, y + NEAR)][:64]
                    bad = any(abs(y - y2) < NEAR and n2 != net for y2, n2 in win)
                    if bad:
                        same_net_straight = any(abs(y - y2) < EPS and n2 == net for y2, n2 in win)
                        if same_net_straight:
                            continue
                        it = item_of[k]
                        col = cols[cc + 1]
                        ts = [x.y for x in col]
                        ts[it.idx] -= NEAR * 2
                        place_priority(col, ts, [1e7 if x is it else (1e6 if x.node is None else 1) for x in col])
                        moved = True
            budget.check()
            if not moved:
                break

        # ---------------------------------------------------------------- 통과선 곧게 펴기
        # 셀 높이는 그대로 두고, 앞으로 가는 통과 자리를 드라이버 핀 높이(막히면 가장 가까운 빈 높이)에 다시 놓는다.
        pin_net: dict[tuple[str, str], str] = {}
        for net, n in nets.items():
            pin_net[n["drv"]] = net
            for e in n["loads"]:
                pin_net[e.dst] = net

        def facing_pins(cc: int) -> list[tuple[float, str]]:
            """열 cc 통과선과 마주 보는 핀 높이: 왼쪽 열의 오른쪽 핀, 오른쪽 열의 왼쪽 핀."""
            out = []
            for c2, side in ((cc - 1, "R"), (cc + 1, "L")):
                if 0 <= c2 < ncols:
                    for it in cols[c2]:
                        if it.node is None:
                            continue
                        for p in it.node.pins:
                            if it.node.side(p) == side:
                                out.append((it.y + offset(it, p), pin_net.get((it.node.key, p), "")))
            return out

        # 열마다 막힌 구간: 셀 띠(모든 넷을 막음, 합쳐서 정렬) + 마주 보는 핀 둘레(폭이 같은 띠, 그 넷만 통과 가능,
        # 중심으로 정렬). 둘 다 이진 탐색으로 찾는다.
        col_segs: list[tuple[list[float], list[float]]] = []
        col_pins: list[tuple[list[float], list[str]]] = []
        for cc in range(ncols):
            raw = sorted((it.y - it.down - GAP_DUMMY, it.y + it.up + GAP_DUMMY) for it in cols[cc] if it.node is not None)
            los, his = [], []
            for lo, hi in raw:
                if los and lo < his[-1]:
                    his[-1] = max(his[-1], hi)
                else:
                    los.append(lo)
                    his.append(hi)
            col_segs.append((los, his))
            fp = sorted(facing_pins(cc))
            col_pins.append(([y for y, _ in fp], [n2 for _, n2 in fp]))
        col_placed: list[tuple[list[float], list[str]]] = [([], []) for _ in range(ncols)]

        def _window(qs: list[float], ns: list[str], y: float, r: float, net: str) -> tuple[float, float] | None:
            j = bisect_left(qs, y - r + EPS)
            k = 0
            while j < len(qs) and qs[j] < y + r - EPS and k < 64:
                if ns[j] != net:
                    return qs[j] - r, qs[j] + r
                j += 1
                k += 1
            return None

        def blocker(cc: int, y: float, net: str) -> tuple[float, float] | None:
            """y가 열 cc에서 막혀 있으면 막는 구간 (lo, hi), 아니면 None."""
            los, his = col_segs[cc]
            i = bisect_right(los, y) - 1
            if i >= 0 and y < his[i]:
                return los[i], his[i]
            blk = _window(*col_pins[cc], y, NEAR, net)
            if blk is not None:
                return blk
            return _window(*col_placed[cc], y, GAP_DD, net)

        def free_all(ccs: list[int], y: float, net: str) -> tuple[float, float] | None:
            for cc in ccs:
                blk = blocker(cc, y, net)
                if blk is not None:
                    return blk
            return None

        def chain_y(net: str, ccs: list[int], prefer: list[float], fallback: float) -> float:
            """통과 자리 묶음(한 넷, 여러 열)을 모든 열에서 비어 있는 한 높이에 둔다. 선호 높이 → 가장 가까운 빈 높이
            (위·아래로 막는 구간을 건너뛰며 찾기, 단계 수 상한)."""
            for y in prefer[:8]:
                if free_all(ccs, y, net) is None:
                    return y
            target = prefer[0] if prefer else fallback
            best = []
            for direction in (1, -1):
                y = target
                for _ in range(CHAIN_STEPS):
                    blk = free_all(ccs, y, net)
                    if blk is None:
                        best.append(y)
                        break
                    y = blk[1] + 2 * EPS if direction > 0 else blk[0] - 2 * EPS
            return min(best, key=lambda v: abs(v - target)) if best else target

        chains = []
        dcols: dict[str, list[int]] = {}
        bcols_of: dict[str, list[int]] = {}
        for key in item_of:
            if key[0] == "d":
                dcols.setdefault(key[1], []).append(key[2])
            elif key[0] == "b":
                bcols_of.setdefault(key[1], []).append(key[2])
        for net, n in nets.items():
            fcols = sorted(dcols.get(net, []))
            bcols = sorted(bcols_of.get(net, []))
            if fcols:
                dy = ypos(("n", n["drv"][0]), n["drv"][1])
                ends = sorted({ypos(("n", e.dst[0]), e.dst[1]) for e in n["fwd"]}, key=lambda y: abs(y - dy))
                chains.append((0, -len(fcols), net, "d", fcols, [dy] + ends, dy))
            if bcols:
                cur = sum(item_of[("b", net, cc)].y for cc in bcols) / len(bcols)
                chains.append((1, -len(bcols), net, "b", bcols, [], cur))
        chains.sort(key=lambda t: (t[0], t[1], t[2]))
        for _, _, net, kind, ccs, prefer, fb in chains:
            y = chain_y(net, ccs, prefer, fb)
            for cc in ccs:
                item_of[(kind, net, cc)].y = y
                qs, ns = col_placed[cc]
                j = bisect_left(qs, y)
                qs.insert(j, y)
                ns.insert(j, net)
            budget.check()
        for col in cols:
            col.sort(key=lambda it: -it.y)
            reindex(col)


    nudge_and_straighten()
    for _ in range(3):
        node_sweeps(4, True)
        nudge_and_straighten()

    # ---------------------------------------------------------------- 통로 트랙
    tracks: dict[tuple[int, str], int] = {}
    ntracks = [0] * ncols
    straight: set[tuple[int, str]] = set()
    for cc in range(ncols):
        info = {}
        for net, d in chan[cc].items():
            ly = [ypos(k, p) for k, p in d["L"]]
            ry = [ypos(k, p) for k, p in d["R"]]
            if len(ly) == 1 and len(ry) == 1 and abs(ly[0] - ry[0]) < EPS:
                straight.add((cc, net))
                continue
            ys = ly + ry
            info[net] = (ly, ry, min(ys), max(ys))
        names = sorted(info, key=lambda n: (-info[n][3], n))
        info_sorted = {n: sorted(info[n][0]) for n in info}
        m = len(names)
        if m == 0:
            continue

        def cost(a: str, b: str) -> float:
            """a 트랙이 b 트랙보다 왼쪽일 때의 교차(+ 겹침 벌점)."""
            la, ra, lo_a, hi_a = info[a]
            lb, rb, lo_b, hi_b = info[b]
            c_ = sum(1 for y in ra if lo_b - EPS < y < hi_b + EPS)
            c_ += sum(1 for y in lb if lo_a - EPS < y < hi_a + EPS)
            lbs = info_sorted[b]
            c_ += 1000 * sum(bisect_left(lbs, y + NEAR) - bisect_right(lbs, y - NEAR) for y in ra)
            return c_

        if m > 1:
            score = {n: 0.0 for n in names}
            cmat: dict[tuple[str, str], float] = {}
            if m <= 160:
                for i in range(m):
                    for j in range(i + 1, m):
                        a, b = names[i], names[j]
                        cab, cba = cost(a, b), cost(b, a)
                        cmat[(a, b)], cmat[(b, a)] = cab, cba
                        score[a] += cba - cab
                        score[b] += cab - cba
                    budget.check()
                names.sort(key=lambda n: -score[n])
                for _ in range(min(m, 12)):   # 이웃끼리 바꿔 보기
                    better = False
                    for i in range(m - 1):
                        a, b = names[i], names[i + 1]
                        if cmat[(b, a)] < cmat[(a, b)]:
                            names[i], names[i + 1] = b, a
                            better = True
                    if not better:
                        break
            # (아주 큰 통로는 높이 순서 그대로: 계산량을 묶어 둔다)
        for i, n in enumerate(names):
            tracks[(cc, n)] = i
        ntracks[cc] = m

    return {"cols": cols, "ncols": ncols, "chan": chan, "tracks": tracks, "ntracks": ntracks,
            "straight": straight, "nets": nets, "item_of": item_of, "back": back,
            "offset": offset, "ypos": ypos, "side_rank": side_rank, "crossings_est": best}


COMPACT_KEEP = 0.5     # 아무것도 없는 가로 띠는 이 높이까지 줄인다 (in)


def _compact(items: list) -> None:
    """도형·통과 자리가 하나도 없는 가로 빈 띠를 COMPACT_KEEP으로 줄인다 (선 없는 포트가 위에 홀로 남아 페이지가
    길어지는 것 방지). 순서는 그대로, 세로선은 짧아지기만 한다. O(n log n)."""
    if len(items) < 2:
        return
    iv = sorted((it.y - it.down, it.y + it.up) for it in items)
    gaps = []                     # (빈 띠 위쪽 끝 = 위 도형의 아래 끝, 줄일 길이)
    hi = iv[0][1]
    for a, b in iv[1:]:
        if a - hi > COMPACT_KEEP:
            gaps.append((a, a - hi - COMPACT_KEEP))
        hi = max(hi, b)
    if not gaps:
        return
    tops = [g[0] for g in gaps]
    pref = [0.0]
    for _, d in gaps:
        pref.append(pref[-1] + d)
    for it in items:
        k = bisect_right(tops, it.y - it.down + 1e-9)     # 이 도형 아래에 있는 빈 띠 수
        it.y -= pref[k]


def finish(res: dict, nodes: dict[str, LNode], edges: list[LEdge], lres: list[float], rres: list[float],
           margin: float = 0.5, bottom: float = 0.0) -> dict:
    """열 너비·통로 너비로 x를 정하고, 모든 선의 경로와 갈림점을 만든다.
    lres[c]: 통로 c 왼쪽(열 c 출력 핀 옆)에 둘 글자·깃발 자리, rres[c]: 통로 c 오른쪽(열 c+1 입력 핀 앞) 자리.
    bottom: 그림 아래에 비워 둘 높이 (제목 칸·범례 자리)."""
    cols, ncols, chan = res["cols"], res["ncols"], res["chan"]
    tracks, ntracks, straight = res["tracks"], res["ntracks"], res["straight"]
    ypos = res["ypos"]
    all_items = [it for col in cols for it in col]
    _compact(all_items)
    lo = min((it.y - it.down for it in all_items), default=0.0)
    shift = margin + bottom - lo
    for it in all_items:
        it.y += shift
    top = max((it.y + it.up for it in all_items), default=margin + bottom)
    colw = []
    for col in cols:
        ws = [max(it.node.w, it.node.lw) for it in col if it.node is not None]
        colw.append(max(ws) if ws else 0.3)
    chanw = [max(0.55, lres[c] + 2 * PAD + max(0, ntracks[c] - 1) * TRACK + rres[c]) for c in range(ncols)]
    xleft = [margin]
    for c in range(1, ncols):
        xleft.append(xleft[c - 1] + colw[c - 1] + chanw[c - 1])
    for col, c in zip(cols, range(ncols)):
        for it in col:
            if it.node is not None:
                it.node.x = xleft[c] + colw[c] / 2
                it.node.y = it.y

    def tx(c: int, net: str) -> float:
        return xleft[c] + colw[c] + lres[c] + PAD + tracks.get((c, net), 0) * TRACK

    # 경로
    nets = res["nets"]
    side_rank = res["side_rank"]
    for e in edges:
        n = nets[e.net]
        dkey, dpin = n["drv"]
        dn, ln = nodes[dkey], nodes[e.dst[0]]
        cd, cl = dn.col, ln.col
        hops: list[tuple[int, float, float]] = []
        if cl > cd:
            for c in range(cd, cl):
                yi = ypos(("n", dkey), dpin) if c == cd else ypos(("d", e.net, c), None)
                yo = ypos(("n", ln.key), e.dst[1]) if c == cl - 1 else ypos(("d", e.net, c + 1), None)
                hops.append((c, yi, yo))
        else:
            hops.append((cd, ypos(("n", dkey), dpin), ypos(("b", e.net, cd), None)))
            for c in range(cd - 1, cl - 2, -1):
                yi = ypos(("b", e.net, c + 1), None)
                yo = ypos(("n", ln.key), e.dst[1]) if c == cl - 1 else ypos(("b", e.net, c), None)
                hops.append((c, yi, yo))
        p0 = dn.pin_xy(dpin)
        pts = [p0]
        for c, yi, yo in hops:
            if (c, e.net) in straight:
                continue
            x = tx(c, e.net)
            pts += [(x, yi), (x, yo)]
        p1 = ln.pin_xy(e.dst[1])
        if ln.side(e.dst[1]) in ("B", "T"):
            pts.append((p1[0], _approach(ln, e.dst[1], side_rank)))
        pts.append(p1)
        clean = [pts[0]]
        for p in pts[1:]:
            if abs(p[0] - clean[-1][0]) > EPS or abs(p[1] - clean[-1][1]) > EPS:
                clean.append(p)
        route = [clean[0]]
        for i in range(1, len(clean) - 1):
            a, b, c2 = route[-1], clean[i], clean[i + 1]
            if (abs(a[0] - b[0]) < EPS and abs(b[0] - c2[0]) < EPS) or (abs(a[1] - b[1]) < EPS and abs(b[1] - c2[1]) < EPS):
                continue
            route.append(b)
        route.append(clean[-1])
        e.route = route

    # 갈림점: 통로 줄기에서 세 방향 이상으로 갈라지는 곳
    dots = []
    for c in range(ncols):
        for net, d in chan[c].items():
            if (c, net) in straight:
                continue
            ly = [ypos(k, p) for k, p in d["L"]]
            ry = [ypos(k, p) for k, p in d["R"]]
            ys = ly + ry
            lo, hi = min(ys), max(ys)
            x = tx(c, net)
            seen = set()
            for y in ys:
                ky = round(y, 4)
                if ky in seen:
                    continue
                seen.add(ky)
                inner = lo + EPS < y < hi - EPS
                both = any(abs(y - a) < EPS for a in ly) and any(abs(y - b) < EPS for b in ry)
                if inner or (both and hi - lo > EPS):
                    dots.append((x, y))
    width = xleft[-1] + colw[-1] + margin
    return {"xleft": xleft, "colw": colw, "chanw": chanw, "dots": dots, "width": width, "top": top,
            "tx": tx}

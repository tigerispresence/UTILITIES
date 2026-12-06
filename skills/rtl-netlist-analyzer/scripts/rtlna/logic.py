"""Liberty boolean functions: parse, evaluate, per-pin unateness and gate-class recognition.

Liberty syntax: ! and postfix ' (not), & * and juxtaposition (and), | + (or), ^ (xor), ( ), 0 1.
Classes are named the way standard-cell libraries name them, independent of the vendor's cell name:
INV BUF NAND2 NOR3 AND2 OR4 XOR2 XNOR3 AOI21 OAI221 AO22 OA211 MUX2 MUX2I MAJ3 MAJ3I FA HA,
with "+<k>INV" when k inputs are inverted inside the cell (e.g. TSMC IND2 -> NAND2+1INV).
"""
import itertools
import re

MAX_INPUTS = 10           # 2**10 rows; bigger functions are left unclassified

_TOK = re.compile(r"\s*(?:([A-Za-z_][\w\[\]\.]*)|(\d)|(.))")


class _Parser:
    def __init__(self, text):
        self.toks = []
        for name, digit, op in _TOK.findall(text.strip().strip('"')):
            if name:
                self.toks.append(('v', name))
            elif digit:
                self.toks.append(('c', int(digit)))
            elif op.strip():
                self.toks.append(('o', op))
        self.i = 0
        self.vars = []

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self):
        t = self.peek()
        self.i += 1
        return t

    def parse(self):
        e = self.p_or()
        if self.i != len(self.toks):
            raise ValueError('trailing tokens')
        return e

    def p_or(self):
        e = self.p_xor()
        while self.peek() in (('o', '|'), ('o', '+')):
            self.take()
            e = ('|', e, self.p_xor())
        return e

    def p_xor(self):
        e = self.p_and()
        while self.peek() == ('o', '^'):
            self.take()
            e = ('^', e, self.p_and())
        return e

    def p_and(self):
        e = self.p_not()
        while True:
            t = self.peek()
            if t in (('o', '&'), ('o', '*')):
                self.take()
                e = ('&', e, self.p_not())
            elif t[0] in ('v', 'c') or t in (('o', '!'), ('o', '(')):   # juxtaposition = AND
                e = ('&', e, self.p_not())
            else:
                return e

    def p_not(self):
        if self.peek() == ('o', '!'):
            self.take()
            return ('!', self.p_not())
        e = self.p_atom()
        while self.peek() == ('o', "'"):
            self.take()
            e = ('!', e)
        return e

    def p_atom(self):
        k, v = self.take()
        if k == 'v':
            if v not in self.vars:
                self.vars.append(v)
            return ('v', v)
        if k == 'c':
            return ('c', v)
        if (k, v) == ('o', '('):
            e = self.p_or()
            if self.take() != ('o', ')'):
                raise ValueError('missing )')
            return e
        raise ValueError('unexpected token %r' % (v,))


def parse(text):
    """-> (expr tree, [variables in order of appearance]); raises ValueError."""
    p = _Parser(text)
    return p.parse(), p.vars


def _ev(e, env):
    op = e[0]
    if op == 'v':
        return env[e[1]]
    if op == 'c':
        return e[1]
    if op == '!':
        return 1 - _ev(e[1], env)
    a, b = _ev(e[1], env), _ev(e[2], env)
    return (a & b) if op == '&' else (a | b) if op == '|' else (a ^ b)


def truth(expr, pins):
    """Truth table as a tuple indexed by the input bits (pins[0] = LSB)."""
    n = len(pins)
    rows = []
    for k in range(1 << n):
        env = {p: (k >> i) & 1 for i, p in enumerate(pins)}
        rows.append(_ev(expr, env))
    return tuple(rows)


def unateness(tt, n):
    """Per input index: 'pos', 'neg', 'non' or None (does not depend on it)."""
    out = []
    for i in range(n):
        bit = 1 << i
        up = down = False
        for k in range(1 << n):
            if k & bit:
                continue
            a, b = tt[k], tt[k | bit]
            if b > a:
                up = True
            elif b < a:
                down = True
        out.append('non' if up and down else 'pos' if up else 'neg' if down else None)
    return out


def _min_true(tt, n):
    """Minimal true points of a monotone function = its prime implicants (as frozensets of indices)."""
    pts = [k for k in range(1 << n) if tt[k]]
    res = []
    for k in sorted(pts, key=lambda x: bin(x).count('1')):
        if not any((m & k) == m for m in res):
            res.append(k)
    return [frozenset(i for i in range(n) if k >> i & 1) for k in res]


def _monotone_name(tt, n):
    """Name of a positive monotone function over n relevant inputs, or None."""
    imps = _min_true(tt, n)
    if not imps:
        return None
    disjoint = all(not (a & b) for a, b in itertools.combinations(imps, 2))
    if disjoint and sum(len(s) for s in imps) == n:
        sizes = sorted((len(s) for s in imps), reverse=True)
        if len(sizes) == 1:
            return 'AND%d' % n if n > 1 else 'BUF'
        if all(s == 1 for s in sizes):
            return 'OR%d' % n
        return 'AO' + ''.join(str(s) for s in sizes)
    # dual: product of sums
    full = (1 << n) - 1
    dual = tuple(1 - tt[full ^ k] for k in range(1 << n))
    clauses = _min_true(dual, n)
    if all(not (a & b) for a, b in itertools.combinations(clauses, 2)) and sum(len(s) for s in clauses) == n:
        sizes = sorted((len(s) for s in clauses), reverse=True)
        if len(sizes) > 1 and not all(s == 1 for s in sizes):
            return 'OA' + ''.join(str(s) for s in sizes)
    if n == 3 and sorted(len(s) for s in imps) == [2, 2, 2] and len(imps) == 3:
        return 'MAJ3'
    return None


_INVERTED = {'AND': 'NAND', 'OR': 'NOR', 'AO': 'AOI', 'OA': 'OAI', 'BUF': 'INV', 'MAJ': 'MAJ', 'MUX': 'MUX'}


def classify_one(tt, pins):
    """Class of a single-output function and per-pin sense {pin: pos|neg|non|None}."""
    n = len(pins)
    sense = unateness(tt, n)
    sense_map = dict(zip(pins, sense))
    used = [i for i in range(n) if sense[i] is not None]
    if not used:
        return ('TIE1' if tt[0] else 'TIE0'), sense_map
    # restrict to relevant inputs
    m = len(used)
    sub = []
    for k in range(1 << m):
        full = 0
        for j, i in enumerate(used):
            if k >> j & 1:
                full |= 1 << i
        sub.append(tt[full])
    sub = tuple(sub)
    s = [sense[i] for i in used]
    if all(x == 'non' for x in s):
        par = tuple(bin(k).count('1') & 1 for k in range(1 << m))
        if sub == par:
            return 'XOR%d' % m, sense_map
        if sub == tuple(1 - x for x in par):
            return 'XNOR%d' % m, sense_map
    if m == 3 and s.count('non') == 1:   # 2:1 mux: select is the only binate input
        si = s.index('non')
        a, b = [j for j in range(3) if j != si]
        for inv in (0, 1):
            for d in ((a, b), (b, a)):
                if all(sub[k] == ((k >> d[k >> si & 1] & 1) ^ inv) for k in range(8)):
                    return ('MUX2I' if inv else 'MUX2'), sense_map
    if 'non' in s:
        return None, sense_map
    # unate: flip negative inputs, try both output polarities, prefer fewer inverted inputs
    best = None
    for out_inv in (1, 0):            # inverting family first on ties (CMOS-native)
        g = []
        for k in range(1 << m):
            kk = k
            for j in range(m):
                want_neg = (s[j] == 'pos') if out_inv else (s[j] == 'neg')
                if want_neg:
                    kk ^= 1 << j
            g.append(sub[kk] ^ out_inv)
        name = _monotone_name(tuple(g), m)
        if name is None:
            continue
        ninv = sum(1 for j in range(m) if (s[j] == 'pos') == bool(out_inv))
        if out_inv:
            base = re.match(r'[A-Z]+', name).group(0)
            name = name.replace(base, _INVERTED.get(base, base + 'I'), 1)
            if name.startswith('MAJ'):
                name += 'I'
        if best is None or ninv < best[1]:
            best = (name, ninv)
    if best is None:
        return None, sense_map
    name, ninv = best
    return (name + ('+%dINV' % ninv if ninv else '')), sense_map


def classify_cell(funcs):
    """funcs: {out_pin: function text}. -> (class or None, {out: {in: sense}}, warnings)."""
    parsed, pins = {}, []
    for o, f in funcs.items():
        try:
            e, vs = parse(f)
        except (ValueError, IndexError):
            continue
        parsed[o] = e
        for v in vs:
            if v not in pins:
                pins.append(v)
    if not parsed or len(pins) > MAX_INPUTS:
        return None, {}, []
    tts = {o: truth(e, pins) for o, e in parsed.items()}
    classes, senses = {}, {}
    for o, tt in tts.items():
        c, sm = classify_one(tt, pins)
        classes[o] = c
        senses[o] = {p: v for p, v in sm.items() if v is not None}
    if len(tts) == 1:
        return next(iter(classes.values())), senses, []
    vals = sorted(c or '?' for c in classes.values())
    norm = [re.sub(r'\+\d+INV$', '', v) for v in vals]
    if len(vals) == 2 and {'XOR3', 'XNOR3'} & set(norm) and {'MAJ3', 'MAJ3I'} & set(norm):
        return 'FA', senses, []
    if len(vals) == 2 and {'XOR2', 'XNOR2'} & set(norm) and {'AND2', 'NAND2'} & set(norm):
        return 'HA', senses, []
    return '+'.join(vals), senses, []

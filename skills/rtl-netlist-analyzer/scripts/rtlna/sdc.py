"""SDC reader: a small Tcl subset plus design-object queries against the flat Netlist.

Objects are tuples:
  ('port', bit_name) ('cell', leaf_cell_name) ('hcell', hier_inst) ('pin', cell, pin)
  ('net', net_id) ('clock', clock_name) ('clockregs', clock_name, which)
"""
import re
from collections import defaultdict



MAX_VAR_CHARS = 1 << 20        # Tcl variable / substituted string budget
_ARITH_TOK = re.compile(r'\s*(?:(\d+\.\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+|\d+)|(\*\*|[-+*/%()]))')


class ExprError(ValueError):
    """`expr` could not be evaluated (reported as a WARN like any other evaluation failure)."""


def arith_eval(text):
    """Tcl `expr` subset without eval(): numbers, + - * / % ** ( ) and unary +/-.  Integer results are
    limited to 4096 bits and exponents to 4096, so a hostile `9**9**9**9` fails fast."""
    toks = []
    pos, n = 0, len(text)
    while pos < n:
        m = _ARITH_TOK.match(text, pos)
        if not m or m.end() == pos:
            if text[pos:].strip() == '':
                break
            raise TclError('unsupported expr: %s' % text[:80])
        num, op = m.group(1), m.group(2)
        toks.append(('n', float(num) if any(c in num for c in '.eE') else int(num)) if num is not None else ('o', op))
        pos = m.end()
        if len(toks) > 100000:
            raise ExprError('expr too long')
    p = [0]

    def chk(v):
        if isinstance(v, int) and v.bit_length() > 4096:
            raise ExprError('expr result too large')
        if isinstance(v, float) and v != v:
            raise ExprError('expr result is not a number')
        return v

    def peek():
        return toks[p[0]] if p[0] < len(toks) else (None, None)

    def primary(depth):
        if depth > 200:
            raise ExprError('expr nested too deeply')
        k, v = peek()
        if k == 'n':
            p[0] += 1
            return v
        if v in ('-', '+'):
            p[0] += 1
            x = unary_pow(depth + 1)
            return -x if v == '-' else x
        if v == '(':
            p[0] += 1
            x = add(depth + 1)
            if peek()[1] != ')':
                raise ExprError('expr: missing )')
            p[0] += 1
            return x
        raise ExprError('expr: unexpected %r' % (v,))

    def unary_pow(depth):
        base = primary(depth)
        if peek()[1] == '**':
            p[0] += 1
            e = unary_pow(depth + 1)              # right associative
            if abs(e) > 4096:
                raise ExprError('expr: exponent too large (%s)' % e)
            try:
                if isinstance(base, int) and isinstance(e, int) and e >= 0 and \
                        abs(base).bit_length() * e > 4096:
                    raise ExprError('expr result too large')
                return chk(base ** e)
            except (OverflowError, ZeroDivisionError) as x:
                raise ExprError(str(x))
        return base

    def mul(depth):
        x = unary_pow(depth)
        while peek()[1] in ('*', '/', '%'):
            op = peek()[1]
            p[0] += 1
            y = unary_pow(depth)
            try:
                if op == '*':
                    if isinstance(x, int) and isinstance(y, int) and x.bit_length() + y.bit_length() > 4096:
                        raise ExprError('expr result too large')
                    x = x * y
                elif op == '/':
                    x = x / y
                else:
                    x = x % y
            except (ZeroDivisionError, OverflowError) as e:
                raise ExprError(str(e))
            x = chk(x)
        return x

    def add(depth):
        x = mul(depth)
        while peek()[1] in ('+', '-'):
            op = peek()[1]
            p[0] += 1
            y = mul(depth)
            x = chk(x + y if op == '+' else x - y)
        return x

    if not toks:
        raise TclError('empty expr')
    v = add(0)
    if p[0] != len(toks):
        raise TclError('unsupported expr: %s' % text[:80])
    if isinstance(v, float) and (v in (float('inf'), float('-inf'))):
        raise ExprError('expr result too large')
    return v

class ObjList(list):
    pass


VALUE_OPTS = {
    '-name', '-period', '-waveform', '-source', '-divide_by', '-multiply_by', '-edges', '-edge_shift',
    '-master_clock', '-from', '-to', '-through', '-rise_from', '-fall_from', '-rise_to', '-fall_to',
    '-rise_through', '-fall_through', '-group', '-clock', '-reference_pin', '-filter', '-of_objects',
    '-comment', '-duty_cycle', '-library', '-lib_cell', '-pin', '-value', '-hsc', '-include_generated_clocks',
}
FLAG_OVERRIDE = {('all_registers', '-clock'): True}


class Clock:
    def __init__(self, name, line):
        self.name = name
        self.line = line
        self.period = None
        self.waveform = None
        self.sources = ObjList()
        self.generated = False
        self.master_src = ObjList()
        self.master_clock = None
        self.divide = None
        self.multiply = None
        self.invert = False
        self.edges = None
        self.add = False
        self.virtual = False
        self.combinational = False


class Exception_:
    def __init__(self, kind, line, text):
        self.kind = kind              # false | mcp | max | min
        self.line = line
        self.text = text
        self.value = None
        self.setup = True
        self.hold = False
        self.start = False
        self.end = False
        self.frm = ObjList()
        self.to = ObjList()
        self.thr = []                 # list of ObjList
        self.from_given = self.to_given = self.thr_given = False
        self.dropped = False


class SDC:
    def __init__(self):
        self.clocks = {}
        self.clock_order = []
        self.groups = []              # (kind, [set(clock names)], line)
        self.exceptions = []
        self.io = []                  # dict(kind, clock, value, minmax, objs, line, fall)
        self.case = []                # (value, objs, line)
        self.disable = []             # (objs, from, to, line)
        self.uncertainty = []
        self.latency = []
        self.other = defaultdict(int)
        self.findings = []            # (severity, line, message)
        self.lines = 0

    def note(self, sev, line, msg):
        self.findings.append((sev, line, msg))


# --------------------------------------------------------------------------- pattern utils

MAX_REGEX_LEN = 256          # -regexp pattern length
MAX_REGEX_QUANT = 3          # variable quantifiers (* + ? {m,n} {m,}) in one -regexp pattern
MAX_REGEX_SUBJECT = 512      # names longer than this are not tried against a -regexp pattern
_QUANT = set('*+?{')


def _regex_guard(pat):
    """Reject -regexp / =~ patterns that can backtrack exponentially (a deadline cannot interrupt re)."""
    if len(pat) > MAX_REGEX_LEN:
        raise TclError('-regexp pattern longer than %d characters' % MAX_REGEX_LEN)
    if re.search(r'\\[1-9]|\(\?[=!<]|\(\?P=|\\g<', pat):
        raise TclError('-regexp pattern with a back-reference or look-around is not supported')
    stack = [[False, False]]          # per group: contains a quantifier, contains an alternation
    nq = 0
    i, n = 0, len(pat)
    in_class = False
    while i < n:
        c = pat[i]
        if c == '\\':
            i += 2
            continue
        if in_class:
            in_class = c != ']'
            i += 1
            continue
        if c == '[':
            in_class = True
        elif c == '(':
            stack.append([False, False])
        elif c == ')' and len(stack) > 1:
            q, alt = stack.pop()
            if i + 1 < n and pat[i + 1] in _QUANT and (q or alt):
                raise TclError('-regexp pattern with a nested quantifier (e.g. (a+)+ or (a|aa)*) is not supported')
            if q:
                stack[-1][0] = True
        elif c == '|':
            stack[-1][1] = True
        elif c in _QUANT:
            if c == '?' and i > 0 and pat[i - 1] in '*+?}(':       # lazy marker or (?: group syntax
                i += 1                                  # lazy / possessive marker, not a quantifier
                continue
            stack[-1][0] = True
            m = re.match(r'\{(\d*)(,?)(\d*)\}', pat[i:i + 24]) if c == '{' else None
            if c in '*+?' or (m and (m.group(2) and m.group(1) != m.group(3))):
                nq += 1                                 # variable-length repetition: a backtracking point
        i += 1
    if nq > MAX_REGEX_QUANT:
        raise TclError('-regexp pattern with more than %d variable quantifiers (* + ? {m,n}) is not supported'
                       % MAX_REGEX_QUANT)


def _glob_tokens(pat):
    out = []
    i = 0
    while i < len(pat):
        c = pat[i]
        if c == '\\' and i + 1 < len(pat):
            out.append(('c', pat[i + 1]))
            i += 2
            continue
        out.append(('*',) if c == '*' else ('?',) if c == '?' else ('c', c))
        i += 1
    return out


def _seg_match(p, s, nocase):
    """Wildcard match of one '/'-free segment: two pointers, back to the last '*' (O(len(p) * len(s)))."""
    i = j = 0
    star, mark = -1, 0
    while j < len(s):
        if i < len(p) and p[i][0] == '*':
            star, mark = i, j
            i += 1
        elif i < len(p) and (p[i][0] == '?' or p[i][1] == s[j] or
                             (nocase and p[i][1].lower() == s[j].lower())):
            i += 1
            j += 1
        elif star >= 0:
            WORK[0] += i - star
            if WORK[0] & ~0xFFFF != (WORK[0] - i + star) & ~0xFFFF:
                from .vparse import check_deadline
                check_deadline('matching SDC patterns')     # cooperative stop (no SIGALRM needed)
            i = star + 1
            mark += 1
            j = mark
        else:
            return False
    while i < len(p) and p[i][0] == '*':
        i += 1
    return i == len(p)


class _Glob:
    """Compiled glob (`*` and `?` do not match `/`) with the .match(name) interface of a regex."""
    __slots__ = ('segs', 'hier', 'nocase')

    def __init__(self, pat, hier, nocase):
        toks = _glob_tokens(pat)
        segs, cur = [], []
        for t in toks:
            if t == ('c', '/'):
                segs.append(cur)
                cur = []
            else:
                cur.append(t)
        segs.append(cur)
        self.segs, self.hier, self.nocase = segs, hier, nocase

    def match(self, name):
        WORK[0] += len(name) + 1
        if not WORK[0] & 0xFFFF:
            from .vparse import check_deadline
            check_deadline('matching SDC patterns')
        parts = name.split('/')
        k = len(self.segs)
        starts = range(len(parts) - k + 1) if self.hier else (0,)
        for st in starts:
            if len(parts) - st != k:
                continue
            if all(_seg_match(p, q, self.nocase) for p, q in zip(self.segs, parts[st:])):
                return True
        return False


class _Regex:
    __slots__ = ('rx',)

    def __init__(self, pat, hier, nocase):
        _regex_guard(pat)
        try:
            self.rx = re.compile(('(?:^|.*/)' if hier else '^') + '(?:' + pat + ')$', re.I if nocase else 0)
        except re.error as e:
            raise TclError('bad -regexp pattern: %s' % e)

    def match(self, name):
        WORK[0] += len(name) + 1
        if len(name) > MAX_REGEX_SUBJECT:
            return False
        return bool(self.rx.match(name))


WORK = [0]           # characters compared by SDC pattern matching in this run (deadline check cadence)


def glob_rx(pat, hier=False, nocase=False, regexp=False):
    return _Regex(pat, hier, nocase) if regexp else _Glob(pat, hier, nocase)


def is_pattern(s):
    return any(ch in s for ch in '*?')


class Resolver:
    def __init__(self, nl):
        self.nl = nl
        self.port_bits = {}
        self.port_dir = {}
        for name, direc, bits, ids in nl.ports:
            self.port_bits[name] = bits
            self.port_dir[name] = direc
            for b in bits:
                self.port_dir[b] = direc
        self.all_port_bits = [b for _, _, bits, _ in nl.ports for b in bits]
        self.cell_names = [c.name for c in nl.cells]
        self.hier_names = [h for h, _ in nl.design.hier]
        self.hier_set = set(self.hier_names)
        self.net_alias_names = None
        mods = getattr(getattr(nl, 'design', None), 'modules', {}) or {}
        self.vhdl = any(getattr(m, 'lang', '') == 'vhdl' for m in mods.values())

    def _bus_index(self):
        """bus base name -> net ids of its bits (`name[3]` etc.), built once."""
        bi = getattr(self, '_bi', None)
        if bi is None:
            bi = self._bi = {}
            for n, i in self.nl.alias.items():
                if n.endswith(']'):
                    k = n.rfind('[')
                    if k > 0 and '/' not in n[k:]:
                        bi.setdefault(n[:k], []).append(i)
        return bi

    # -- object families
    def ports(self, pats, hier=False, nocase=False, regexp=False):
        out = ObjList()
        for p in pats:
            if not is_pattern(p) and not regexp:
                if p in self.port_bits:
                    out += [('port', b) for b in self.port_bits[p]]
                    continue
                if p in self.port_dir:
                    out.append(('port', p))
                    continue
                if not nocase:
                    continue                      # a plain name that is not a port
            rx = glob_rx(p, False, nocase, regexp)
            for name, bits in self.port_bits.items():
                if rx.match(name):
                    out += [('port', b) for b in bits]
                else:
                    out += [('port', b) for b in bits if b != name and rx.match(b)]
        return _dedup(out)

    def cells(self, pats, hier=False, nocase=False, regexp=False):
        out = ObjList()
        nl = self.nl
        for p in pats:
            if not is_pattern(p) and not regexp and not hier:
                if p in nl.cell_index:
                    out.append(('cell', p))
                    continue
                if p in self.hier_set:
                    out.append(('hcell', p))
                    continue
                q = p.replace('\\', '')
                if q in nl.cell_index:
                    out.append(('cell', q))
                    continue
                if not nocase and '\\' not in p:
                    continue                      # a plain name that is not a cell: nothing to scan for
            rx = glob_rx(p, hier, nocase, regexp)
            out += [('cell', n) for n in self.cell_names if rx.match(n)]
            out += [('hcell', n) for n in self.hier_names if rx.match(n)]
        return _dedup(out)

    def cell_pins(self, cname):
        c = self.nl.cells[self.nl.cell_index[cname]]
        return list(dict.fromkeys(list(c.info.pin_dir) + list(c.pins)))

    def pins(self, pats, hier=False, nocase=False, regexp=False):
        out = ObjList()
        for p in pats:
            if '/' not in p:
                continue
            cpat, ppat = p.rsplit('/', 1)
            cells = [o for o in self.cells([cpat], hier, nocase, regexp) if o[0] == 'cell']
            if not cells and not is_pattern(cpat):
                # hierarchical boundary pin (u_core/clk): resolve to the net of that name
                nid = self.nl.net_id(p)
                if nid is not None:
                    out.append(('net', nid))
                continue
            prx = glob_rx(ppat, False, nocase, regexp)
            for _, cn in cells:
                for pin in self.cell_pins(cn):
                    if prx.match(pin):
                        out.append(('pin', cn, pin))
            if hier and not cells:
                pass
        return _dedup(out)

    def nets(self, pats, hier=False, nocase=False, regexp=False):
        out = ObjList()
        nl = self.nl
        for p in pats:
            if not is_pattern(p) and not regexp and not hier:
                nid = nl.net_id(p)
                if nid is None:
                    nid = nl.net_id(p.replace('\\', ''))
                if nid is not None:
                    out.append(('net', nid))
                    continue
                if nocase:
                    rx = glob_rx(p + '[*]', False, nocase)      # bus name
                    out += [('net', i) for n, i in nl.alias.items() if rx.match(n)]
                else:
                    out += [('net', i) for i in self._bus_index().get(p.replace('\\', ''), ())]
                continue
            rx = glob_rx(p, hier, nocase, regexp)
            out += [('net', i) for n, i in nl.alias.items() if rx.match(n)]
        return _dedup(out)

    # -- conversions
    def obj_nets(self, o):
        nl = self.nl
        t = o[0]
        if t == 'port':
            i = nl.net_id(o[1])
            return [i] if i is not None else []
        if t == 'net':
            return [o[1]]
        if t == 'pin':
            c = nl.cells[nl.cell_index[o[1]]]
            return list(c.pins.get(o[2], []))
        if t == 'cell':
            c = nl.cells[nl.cell_index[o[1]]]
            outs = [n for p, ns in c.pins.items() if c.info.pin_dir.get(p) == 'output' for n in ns]
            return outs
        return []

    def describe(self, o):
        t = o[0]
        if t == 'pin':
            return '%s/%s' % (o[1], o[2])
        if t == 'net':
            return self.nl.name(o[1])
        if t == 'clockregs':
            return 'all_registers(-clock %s)' % o[1]
        return str(o[1])

    def attr(self, o, a):
        nl = self.nl
        t = o[0]
        if a in ('full_name', 'name'):
            s = self.describe(o)
            return s.rsplit('/', 1)[-1] if a == 'name' else s
        if t == 'cell':
            c = nl.cells[nl.cell_index[o[1]]]
            if a in ('ref_name', 'lib_cell_name'):
                return c.ctype
            if a == 'is_sequential':
                return str(c.info.kind in ('flop', 'latch', 'macro')).lower()
            if a == 'is_combinational':
                return str(c.info.kind in ('comb', 'buf', 'inv', 'mux')).lower()
            if a == 'is_integrated_clock_gating_cell':
                return str(c.info.kind == 'icg').lower()
            if a == 'is_hierarchical':
                return 'false'
            if a == 'is_macro_cell':
                return str(c.info.kind == 'macro').lower()
        if t == 'hcell':
            if a == 'is_hierarchical':
                return 'true'
            if a == 'ref_name':
                return dict(nl.design.hier).get(o[1], '')
        if t == 'pin':
            c = nl.cells[nl.cell_index[o[1]]]
            if a in ('direction', 'pin_direction'):
                d = c.info.pin_dir.get(o[2], 'input')
                return {'input': 'in', 'output': 'out', 'inout': 'inout'}[d]
            if a == 'is_clock_pin':
                return str(o[2] in c.info.clock_pins).lower()
            if a == 'is_async_pin':
                return str(o[2] in c.info.async_pins).lower()
            if a == 'is_data_pin':
                return str(c.info.pin_dir.get(o[2]) == 'input' and o[2] not in c.info.clock_pins).lower()
            if a == 'ref_name':
                return c.ctype
        if t == 'port' and a in ('direction', 'port_direction'):
            d = self.port_dir.get(o[1], 'input')
            return {'input': 'in', 'output': 'out', 'inout': 'inout'}[d]
        return ''


def _dedup(lst):
    return ObjList(dict.fromkeys(lst))


# --------------------------------------------------------------------------- filter expressions

_FTOK = re.compile(r'\s*(&&|\|\||==|!=|=~|!~|\(|\)|"[^"]*"|[^\s()&|=!~"]+)')


def make_filter(expr):
    toks = _FTOK.findall(expr)
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def nxt():
        pos[0] += 1
        return toks[pos[0] - 1]

    def atom():
        t = nxt()
        if t == '(':
            f = orexp()
            nxt()
            return f
        if t.startswith('!') and t != '!=':
            inner = t[1:]
            return lambda o, r: r.attr(o, inner) != 'true'
        attr = t
        op = peek()
        if op in ('==', '!=', '=~', '!~'):
            nxt()
            val = nxt().strip('"')
            if op in ('=~', '!~'):
                rx = glob_rx(val, False, False)
                if op == '=~':
                    return lambda o, r: bool(rx.match(r.attr(o, attr)))
                return lambda o, r: not rx.match(r.attr(o, attr))
            if op == '==':
                return lambda o, r: r.attr(o, attr).lower() == val.lower()
            return lambda o, r: r.attr(o, attr).lower() != val.lower()
        return lambda o, r: r.attr(o, attr) == 'true'

    def andexp():
        f = atom()
        while peek() == '&&':
            nxt()
            g = atom()
            f = (lambda a, b: lambda o, r: a(o, r) and b(o, r))(f, g)
        return f

    def orexp():
        f = andexp()
        while peek() == '||':
            nxt()
            g = andexp()
            f = (lambda a, b: lambda o, r: a(o, r) or b(o, r))(f, g)
        return f

    return orexp()


# --------------------------------------------------------------------------- Tcl-lite

class TclError(Exception):
    pass


_END = object()


def split_commands(text):
    """Yield (list of (kind, text) words, line)."""
    i = 0
    n = len(text)
    line = 1
    while i < n:
        while i < n and text[i] in ' \t\r\n;':
            if text[i] == '\n':
                line += 1
            i += 1
        if i >= n:
            break
        if text[i] == '#':
            while i < n and text[i] != '\n':
                i += 1
            continue
        start_line = line
        words = []
        while i < n and text[i] not in '\n;':
            c = text[i]
            if c in ' \t\r':
                i += 1
                continue
            if c == '\\' and i + 1 < n and text[i + 1] in '\r\n':
                i += 2 if text[i + 1] == '\n' else 3
                line += 1
                continue
            if c == '{':
                d = 0
                j = i
                while j < n:
                    if text[j] == '\\':
                        j += 2
                        continue
                    if text[j] == '{':
                        d += 1
                    elif text[j] == '}':
                        d -= 1
                        if d == 0:
                            break
                    elif text[j] == '\n':
                        line += 1
                    j += 1
                words.append(('brace', text[i + 1:j]))
                i = j + 1
            elif c == '"':
                j = i + 1
                while j < n and text[j] != '"':
                    if text[j] == '\\':
                        j += 1
                    elif text[j] == '\n':
                        line += 1
                    j += 1
                words.append(('quote', text[i + 1:j]))
                i = j + 1
            else:
                j = i
                d = 0
                while j < n:
                    ch = text[j]
                    if ch == '\\' and j + 1 < n:
                        if text[j + 1] == '\n' and d == 0:
                            break
                        j += 2
                        continue
                    if ch == '[':
                        d += 1
                    elif ch == ']':
                        d -= 1
                    elif d == 0 and ch in ' \t\r\n;':
                        break
                    elif d > 0 and ch == '\n':
                        line += 1
                    j += 1
                words.append(('bare', text[i:j]))
                i = j
        yield words, start_line


def tcl_list(s):
    """Split a Tcl list string."""
    if isinstance(s, (list, tuple)):
        return list(s)
    out = []
    for w, _ in split_commands_list(s):
        out.append(w)
    return out


def split_commands_list(s):
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i] in ' \t\r\n':
            i += 1
        if i >= n:
            break
        if s[i] == '{':
            d = 0
            j = i
            while j < n:
                if s[j] == '{':
                    d += 1
                elif s[j] == '}':
                    d -= 1
                    if d == 0:
                        break
                j += 1
            yield s[i + 1:j], 'brace'
            i = j + 1
        elif s[i] == '"':
            j = s.find('"', i + 1)
            j = n if j < 0 else j
            yield s[i + 1:j], 'quote'
            i = j + 1
        else:
            j = i
            while j < n and s[j] not in ' \t\r\n':
                j += 1
            yield s[i:j], 'bare'
            i = j


MAX_LIST = 200000              # elements of one Tcl list value (list / concat / substituted collections)
MAX_SUBST_DEPTH = 200          # nesting of [command] and $var(index) substitution
_VAR_RX = re.compile(r'\$(?:\{([^}]*)\}|(\w+)(?:\(([^)]*)\))?)')


class TList(list):
    """A Tcl list value that knows its total number of leaf elements (nested lists share structure)."""
    __slots__ = ('n',)


def _leaves(v):
    if isinstance(v, TList):
        return v.n
    if isinstance(v, list):
        return sum(_leaves(x) if isinstance(x, TList) else 1 for x in v) if len(v) < 4096 else len(v)
    return 1


def _tlist(items):
    n = 0
    for x in items:
        n += _leaves(x) if isinstance(x, list) else 1
        if n > MAX_LIST:
            raise TclError('list value too large (more than %d elements)' % MAX_LIST)
    t = TList(items)
    t.n = n
    return t


class SDCReader:
    def __init__(self, nl, warn=None):
        self.nl = nl
        self.r = Resolver(nl)
        self.sdc = SDC()
        self.vars = {}
        self.warn = warn or (lambda m: None)
        self.cur_line = 0
        self.cur_text = ''
        self._depth = 0
        self.work = 0                 # objects matched / stored by SDC commands in this run
        self.max_work = max(1000000, 10 * (len(nl.cells) + nl.N))
        self.stopped = False

    def charge(self, n):
        self.work += n
        if self.work > self.max_work:
            self.stopped = True
            raise TclError('SDC work budget exceeded: the commands so far matched or stored more than %d objects '
                           '(10 x the design size); the rest of the SDC is ignored' % self.max_work)

    # -- evaluation
    def read(self, path):
        from .vparse import read_text
        text = read_text(path, limit=64 << 20)
        self.run(text)
        return self.sdc

    def run(self, text):
        from .vparse import check_deadline
        for words, line in split_commands(text):
            check_deadline('reading the SDC')
            if self.stopped:
                break
            self.cur_line = line
            self.cur_text = ' '.join(w for _, w in words)[:200]
            try:
                self.eval_words(words)
            except TclError as e:
                self.sdc.note('ERROR', line, str(e))
            except Exception as e:      # keep going on anything odd
                self.sdc.note('WARN', line, 'could not evaluate: %s (%s)' % (self.cur_text, e))
        return self.sdc

    def subst(self, s):
        self._depth += 1
        try:
            if self._depth > MAX_SUBST_DEPTH:
                raise TclError('command / variable substitution nested more than %d levels' % MAX_SUBST_DEPTH)
            return self._subst(s)
        finally:
            self._depth -= 1

    def _subst(self, s):
        parts = []
        i = 0
        n = len(s)
        while i < n:
            c = s[i]
            if c == '\\' and i + 1 < n:
                parts.append(s[i + 1])
                i += 2
            elif c == '$':
                m = _VAR_RX.match(s, i)
                if not m:
                    parts.append(c)
                    i += 1
                    continue
                name = m.group(1) or m.group(2)
                if m.group(3) is not None:
                    name = '%s(%s)' % (name, self.subst(m.group(3)))
                if name not in self.vars:
                    raise TclError('undefined variable $%s' % name[:60])
                parts.append(self.vars[name])
                i = m.end()
            elif c == '[':
                d = 0
                j = i
                while j < n:
                    if s[j] == '\\':
                        j += 2
                        continue
                    if s[j] == '[':
                        d += 1
                        if d + self._depth > MAX_SUBST_DEPTH:
                            raise TclError('command substitution nested more than %d levels' % MAX_SUBST_DEPTH)
                    elif s[j] == ']':
                        d -= 1
                        if d == 0:
                            break
                    j += 1
                inner = s[i + 1:j]
                val = self.eval_script(inner)
                if val is _LITERAL:
                    parts.append('[' + inner + ']')
                else:
                    parts.append(val)
                i = j + 1
            else:
                j = i
                while j < n and s[j] not in '\\$[':
                    j += 1
                parts.append(s[i:j])
                i = j
        if len(parts) == 1 and not isinstance(parts[0], str):
            return parts[0]
        out, tot = [], 0
        for p in parts:
            t = self.to_str(p)
            tot += len(t)
            if tot > MAX_VAR_CHARS:
                raise TclError('substituted text longer than %d characters' % MAX_VAR_CHARS)
            out.append(t)
        return ''.join(out)

    def to_str(self, v):
        """Text of a value; at most MAX_VAR_CHARS characters (lists share structure, so they are walked with a
        running count instead of being expanded first)."""
        if v is None:
            return ''
        if not isinstance(v, list):
            return str(v)
        out, tot = [], 0
        stack = [iter([v])]
        while stack:
            x = next(stack[-1], _END)
            if x is _END:
                stack.pop()
                continue
            if isinstance(x, ObjList):
                for o in x:
                    t = self.r.describe(o)
                    tot += len(t) + 1
                    if tot > MAX_VAR_CHARS:
                        raise TclError('value longer than %d characters' % MAX_VAR_CHARS)
                    out.append(t)
            elif isinstance(x, list):
                if len(stack) > MAX_SUBST_DEPTH:
                    raise TclError('list nested more than %d levels' % MAX_SUBST_DEPTH)
                stack.append(iter(x))
            else:
                t = str(x)
                tot += len(t) + 1
                if tot > MAX_VAR_CHARS:
                    raise TclError('value longer than %d characters' % MAX_VAR_CHARS)
                out.append(t)
        return ' '.join(out)

    def eval_script(self, text):
        self._depth += 1
        try:
            if self._depth > MAX_SUBST_DEPTH:
                raise TclError('command substitution nested more than %d levels' % MAX_SUBST_DEPTH)
            return self._eval_script(text)
        finally:
            self._depth -= 1

    def _eval_script(self, text):
        res = None
        cmds = list(split_commands(text))
        if len(cmds) == 1 and cmds[0][0] and cmds[0][0][0][0] == 'bare':
            first = cmds[0][0][0][1]
            if re.fullmatch(r'[\d*:?,_\-]+', first):      # bus index like data[3] / data[*]
                return _LITERAL
        for words, _ in cmds:
            res = self.eval_words(words)
        return res

    def eval_words(self, words):
        if not words:
            return None
        vals = []
        for kind, w in words:
            if kind == 'brace':
                vals.append(w)
            else:
                vals.append(self.subst(w))
        name = vals[0] if isinstance(vals[0], str) else ''
        res = self.dispatch(name, vals[1:])
        if isinstance(res, list):
            self.charge(_leaves(res))
        return res

    def known_commands(self):
        return _COMMANDS

    # -- option parsing
    def opts(self, cmd, args, multi=('-group', '-through', '-rise_through', '-fall_through')):
        o = {}
        pos = []
        i = 0
        while i < len(args):
            a = args[i]
            if isinstance(a, str) and a.startswith('-') and len(a) > 1 and not re.match(r'^-[\d.]', a):
                takes = a in VALUE_OPTS and not (cmd, a) in FLAG_OVERRIDE
                if cmd == 'all_registers' and a == '-clock':
                    takes = True
                if takes and i + 1 < len(args):
                    v = args[i + 1]
                    if a in multi:
                        o.setdefault(a, []).append(v)
                    else:
                        o[a] = v
                    i += 2
                    continue
                o[a] = True
                i += 1
                continue
            pos.append(a)
            i += 1
        return o, pos

    def strings(self, v):
        if isinstance(v, ObjList):
            return [self.r.describe(o) for o in v]
        if isinstance(v, list):
            if _leaves(v) > MAX_LIST:
                raise TclError('list value too large (more than %d elements)' % MAX_LIST)
            out = []
            for x in v:
                out += self.strings(x)
            return out
        return [w for w, _ in split_commands_list(str(v))]

    def objects(self, v, families=('port', 'pin', 'cell', 'clock', 'net')):
        """Turn a value (ObjList or names) into objects, resolving plain names implicitly."""
        if isinstance(v, ObjList):
            return v
        if isinstance(v, list):
            out = ObjList()
            for x in v:
                out += self.objects(x, families)
            return out
        out = ObjList()
        for name in self.strings(v):
            found = ObjList()
            for fam in families:
                if fam == 'port':
                    found = self.r.ports([name])
                elif fam == 'pin':
                    found = self.r.pins([name])
                elif fam == 'cell':
                    found = self.r.cells([name])
                elif fam == 'net':
                    found = self.r.nets([name])
                elif fam == 'clock':
                    found = self.get_clocks([name], quiet=True)
                if found:
                    break
            if not found:
                self._missing = getattr(self, '_missing', {})
                k = self._missing.get(self.cur_line, 0) + 1
                self._missing[self.cur_line] = k
                if k <= 20:
                    self.sdc.note('ERROR', self.cur_line, 'object "%s" not found in design' % name[:200])
                elif k == 21:
                    self.sdc.note('ERROR', self.cur_line, 'more objects not found on this line (not listed)')
            self.charge(len(found) + 1)
            out += found
        return out

    def get_clocks(self, pats, quiet=False):
        out = ObjList()
        for p in pats:
            rx = glob_rx(p)
            m = [('clock', c) for c in self.sdc.clock_order if rx.match(c)]
            if not m and not quiet:
                self.sdc.note('ERROR', self.cur_line, 'get_clocks %s matches no defined clock' % p)
            out += m
        return out

    # -- command dispatch
    def dispatch(self, cmd, args):
        s = self.sdc
        line = self.cur_line
        if cmd in ('get_ports', 'get_cells', 'get_pins', 'get_nets', 'get_clocks', 'get_generated_clocks'):
            o, pos = self.opts(cmd, args)
            pats = []
            for p in pos:
                pats += self.strings(p)
            hier = bool(o.get('-hierarchical') or o.get('-hier'))
            nocase = bool(o.get('-nocase'))
            regexp = bool(o.get('-regexp'))
            if '-of_objects' in o:
                res = self.of_objects(cmd, self.objects(o['-of_objects']))
            elif cmd in ('get_clocks', 'get_generated_clocks'):
                res = self.get_clocks(pats or ['*'], quiet=bool(o.get('-quiet')))
                if cmd == 'get_generated_clocks':
                    res = ObjList(c for c in res if s.clocks[c[1]].generated)
            else:
                fn = {'get_ports': self.r.ports, 'get_cells': self.r.cells,
                      'get_pins': self.r.pins, 'get_nets': self.r.nets}[cmd]
                res = fn(pats or ['*'], hier, nocase, regexp)
                if not res and not o.get('-quiet'):
                    s.note('ERROR', line, '%s %s%s matches nothing' % (cmd, '-hier ' if hier else '', ' '.join(pats)))
            if '-filter' in o:
                f = make_filter(self.to_str(o['-filter']))
                res = ObjList(x for x in res if f(x, self.r))
            return res
        if cmd == 'all_inputs':
            o, _ = self.opts(cmd, args)
            res = ObjList(('port', b) for b in self.r.all_port_bits if self.r.port_dir.get(b) in ('input', 'inout'))
            if o.get('-no_clocks'):
                cn = {n for c in s.clocks.values() for x in c.sources for n in self.r.obj_nets(x)}
                res = ObjList(x for x in res if self.nl.net_id(x[1]) not in cn)
            return res
        if cmd == 'all_outputs':
            return ObjList(('port', b) for b in self.r.all_port_bits if self.r.port_dir.get(b) in ('output', 'inout'))
        if cmd == 'all_clocks':
            return ObjList(('clock', c) for c in s.clock_order)
        if cmd == 'all_registers':
            o, _ = self.opts(cmd, args)
            which = 'cells'
            for k in ('-clock_pins', '-data_pins', '-output_pins', '-async_pins'):
                if o.get(k):
                    which = k[1:]
            kinds = ('flop', 'latch', 'macro')
            if o.get('-edge_triggered'):
                kinds = ('flop', 'macro')
            if o.get('-level_sensitive'):
                kinds = ('latch',)
            if '-clock' in o:
                clks = [c[1] for c in self.objects(o['-clock'], ('clock',))]
                return ObjList(('clockregs', c, which, kinds) for c in clks)
            res = ObjList()
            for r in self.nl.regs:
                if r.kind not in kinds:
                    continue
                res += self._reg_objs(r, which)
            return res
        if cmd == 'set':
            if len(args) >= 2 and isinstance(args[1], str) and len(args[1]) > MAX_VAR_CHARS:
                raise TclError('set %s: value longer than %d characters' % (self.to_str(args[0])[:40], MAX_VAR_CHARS))
            if len(args) >= 2:
                self.vars[self.to_str(args[0])] = args[1]
                return args[1]
            return self.vars.get(self.to_str(args[0]), '') if args else None
        if cmd == 'unset':
            for a in args:
                self.vars.pop(self.to_str(a), None)
            return None
        if cmd == 'expr':
            e = ' '.join(self.to_str(a) for a in args)
            e = self.subst(e) if '$' in e or '[' in e else e
            v = arith_eval(str(e))
            return str(int(v)) if float(v).is_integer() else str(v)
        if cmd == 'list':
            return _tlist(list(args))
        if cmd in ('concat',):
            n = sum(_leaves(a) if isinstance(a, list) else 1 for a in args)
            if n > MAX_LIST:
                raise TclError('list value too large (more than %d elements)' % MAX_LIST)
            out = []
            for a in args:
                out += tcl_list(a) if isinstance(a, str) else list(a)
                if len(out) > MAX_LIST:
                    raise TclError('list value too large (more than %d elements)' % MAX_LIST)
            return _tlist(out)
        if cmd == 'remove_from_collection':
            o, pos = self.opts(cmd, args)
            if len(pos) >= 2:
                base = self.objects(pos[0])
                rem = set(self.objects(pos[1]))
                return ObjList(x for x in base if x not in rem)
            return ObjList()
        if cmd == 'get_object_name':
            return ' '.join(self.strings(args[0])) if args else ''
        if cmd == 'sizeof_collection':
            return str(len(args[0])) if args and isinstance(args[0], list) else '0'
        if cmd == 'filter_collection':
            if len(args) >= 2 and isinstance(args[0], ObjList):
                f = make_filter(self.to_str(args[1]))
                return ObjList(x for x in args[0] if f(x, self.r))
            return ObjList()
        if cmd in ('get_lib_cells', 'get_libs'):
            return ObjList()
        if cmd == 'add_to_collection':
            out = ObjList()
            for a in args:
                if isinstance(a, ObjList):
                    out += a
            return _dedup(out)
        if cmd in ('puts', 'echo', 'current_design', 'current_instance', 'set_units', 'set_load',
                   'set_driving_cell', 'set_drive', 'set_max_transition', 'set_max_fanout', 'set_max_capacitance',
                   'set_wire_load_model', 'set_wire_load_mode', 'set_operating_conditions', 'set_timing_derate',
                   'set_propagated_clock', 'set_clock_transition', 'set_ideal_network', 'set_dont_touch_network',
                   'set_dont_touch', 'group_path', 'set_max_area', 'set_input_transition', 'set_fanout_load',
                   'set_min_capacitance', 'set_port_fanout_number', 'set_resistance', 'set_ideal_latency',
                   'set_ideal_transition', 'set_max_dynamic_power', 'set_max_leakage_power', 'set_clock_gating_check',
                   'set_sense', 'set_clock_sense', 'set_data_check', 'set_max_time_borrow', 'set_min_pulse_width',
                   'set_voltage', 'set_level_shifter_strategy', 'set_level_shifter_threshold', 'set_logic_dc',
                   'set_logic_one', 'set_logic_zero', 'set_hierarchy_separator', 'sdc_version', 'set_load_unit',
                   'set_time_unit', 'set_case_sensitive', 'suppress_message', 'set_app_var', 'set_dont_use',
                   'set_clock_groups_options', 'set_annotated_delay', 'set_annotated_transition',
                   'set_min_delay_options', 'create_voltage_area', 'set_input_parasitics'):
            s.other[cmd] += 1
            if cmd == 'set_clock_sense':
                s.note('INFO', line, 'set_clock_sense present (not modelled): %s' % self.cur_text)
            return None
        if cmd == 'source':
            s.note('WARN', line, 'source not followed: %s' % self.cur_text)
            return None
        if cmd in ('if', 'foreach', 'for', 'while', 'proc', 'switch'):
            s.note('WARN', line, 'Tcl control flow "%s" not evaluated (flatten the SDC with write_sdc)' % cmd)
            return None
        if cmd == 'create_clock':
            return self.create_clock(args, line, False)
        if cmd == 'create_generated_clock':
            return self.create_clock(args, line, True)
        if cmd == 'set_clock_groups':
            o, _ = self.opts(cmd, args)
            kind = 'asynchronous'
            for k in ('-logically_exclusive', '-physically_exclusive', '-asynchronous'):
                if o.get(k):
                    kind = k[1:]
            groups = []
            for g in o.get('-group', []):
                groups.append({c[1] for c in self.objects(g, ('clock',)) if c[0] == 'clock'})
            if len(groups) == 1:
                groups.append(set(s.clock_order) - groups[0])
            s.groups.append((kind, groups, line))
            return None
        if cmd in ('set_false_path', 'set_multicycle_path', 'set_max_delay', 'set_min_delay'):
            return self.exception(cmd, args, line)
        if cmd in ('set_input_delay', 'set_output_delay'):
            o, pos = self.opts(cmd, args)
            val = pos[0] if pos else None
            objs = self.objects(pos[1:], ('port', 'pin')) if len(pos) > 1 else ObjList()
            clk = None
            if '-clock' in o:
                cl = self.objects(o['-clock'], ('clock',))
                clk = cl[0][1] if cl else None
            mm = 'max' if o.get('-max') else 'min' if o.get('-min') else 'both'
            s.io.append(dict(kind='input' if 'input' in cmd else 'output', clock=clk, value=_num(val),
                             minmax=mm, objs=objs, line=line, fall=bool(o.get('-clock_fall'))))
            return None
        if cmd == 'set_case_analysis':
            _, pos = self.opts(cmd, args)
            if len(pos) >= 2:
                s.case.append((self.to_str(pos[0]), self.objects(pos[1:], ('port', 'pin', 'net')), line))
            return None
        if cmd == 'set_disable_timing':
            o, pos = self.opts(cmd, args)
            s.disable.append((self.objects(pos, ('cell', 'pin', 'port')), o.get('-from'), o.get('-to'), line))
            return None
        if cmd == 'set_clock_uncertainty':
            o, pos = self.opts(cmd, args)
            s.uncertainty.append((pos[0] if pos else None, o, line))
            return None
        if cmd == 'set_clock_latency':
            o, pos = self.opts(cmd, args)
            s.latency.append((pos[0] if pos else None, self.objects(pos[1:], ('clock', 'port', 'pin')) if len(pos) > 1
                              else ObjList(), bool(o.get('-source')), line))
            return None
        s.other[cmd] += 1
        if cmd and not cmd.startswith('#'):
            s.note('INFO', line, 'unhandled command "%s"' % cmd)
        return None

    def _reg_objs(self, r, which):
        if which == 'cells':
            return [('cell', r.name)]
        if which == 'clock_pins':
            return [('pin', r.name, p) for p, _ in r.clk]
        if which == 'data_pins':
            return list(dict.fromkeys(('pin', r.name, p) for p, _ in r.data))
        if which == 'async_pins':
            return list(dict.fromkeys(('pin', r.name, p) for p, _ in r.async_))
        return list(dict.fromkeys(('pin', r.name, p) for p, _ in r.outs))

    def of_objects(self, cmd, objs):
        nl = self.nl
        out = ObjList()
        for o in objs:
            if cmd == 'get_pins':
                if o[0] == 'cell':
                    out += [('pin', o[1], p) for p in self.r.cell_pins(o[1])]
                elif o[0] == 'net':
                    for ci, p in nl.drivers.get(o[1], []) + nl.loads.get(o[1], []):
                        out.append(('pin', nl.cells[ci].name, p))
            elif cmd == 'get_cells':
                if o[0] == 'pin':
                    out.append(('cell', o[1]))
                elif o[0] == 'net':
                    for ci, p in nl.drivers.get(o[1], []) + nl.loads.get(o[1], []):
                        out.append(('cell', nl.cells[ci].name))
            elif cmd == 'get_nets':
                if o[0] in ('pin', 'port'):
                    out += [('net', n) for n in self.r.obj_nets(o)] if o[0] == 'port' else \
                        [('net', n) for n in nl.cells[nl.cell_index[o[1]]].pins.get(o[2], [])]
                elif o[0] == 'cell':
                    c = nl.cells[nl.cell_index[o[1]]]
                    out += [('net', n) for ns in c.pins.values() for n in ns]
            elif cmd == 'get_ports' and o[0] == 'net':
                b = nl.port_of_net.get(o[1])
                if b:
                    out.append(('port', b))
            elif cmd == 'get_clocks':
                pass
        return _dedup(out)

    def create_clock(self, args, line, generated):
        s = self.sdc
        o, pos = self.opts('create_clock', args)
        srcs = self.objects(pos, ('port', 'pin', 'net')) if pos else ObjList()
        name = self.to_str(o.get('-name')) if '-name' in o else None
        if not name:
            if srcs:
                name = self.r.describe(srcs[0])
            else:
                s.note('ERROR', line, 'clock without -name and without source')
                return None
        c = Clock(name, line)
        c.sources = srcs
        c.generated = generated
        c.add = bool(o.get('-add'))
        c.virtual = not srcs
        c.combinational = bool(o.get('-combinational'))
        if '-period' in o:
            c.period = _num(o['-period'])
        if '-waveform' in o:
            c.waveform = [_num(x) for x in self.strings(o['-waveform'])]
        if generated:
            if '-source' in o:
                c.master_src = self.objects(o['-source'], ('port', 'pin', 'net'))
            else:
                s.note('ERROR', line, 'create_generated_clock %s has no -source' % name)
            if '-master_clock' in o:
                mc = self.objects(o['-master_clock'], ('clock',))
                c.master_clock = mc[0][1] if mc else None
            c.divide = _num(o.get('-divide_by')) if '-divide_by' in o else None
            c.multiply = _num(o.get('-multiply_by')) if '-multiply_by' in o else None
            c.invert = bool(o.get('-invert'))
            if '-edges' in o:
                c.edges = self.strings(o['-edges'])
            if not srcs:
                s.note('ERROR', line, 'create_generated_clock %s has no target object' % name)
        else:
            if c.period is None:
                s.note('ERROR', line, 'create_clock %s has no -period' % name)
        if name in s.clocks:
            if s.clocks[name].sources and not c.add:
                s.note('WARN', line, 'clock %s redefined (previous at line %d) - previous definition replaced'
                       % (name, s.clocks[name].line))
        else:
            s.clock_order.append(name)
        if not c.add and srcs:
            for other in list(s.clock_order):
                oc = s.clocks.get(other)
                if oc and other != name and set(map(tuple, oc.sources)) & set(map(tuple, srcs)):
                    s.note('WARN', line, 'clock %s overrides %s on the same source without -add' % (name, other))
        s.clocks[name] = c
        return ObjList([('clock', name)])

    def exception(self, cmd, args, line):
        o, pos = self.opts(cmd, args)
        kind = {'set_false_path': 'false', 'set_multicycle_path': 'mcp',
                'set_max_delay': 'max', 'set_min_delay': 'min'}[cmd]
        e = Exception_(kind, line, self.cur_text)
        if kind != 'false':
            e.value = _num(pos[0]) if pos else None
            if e.value is None:
                self.sdc.note('ERROR', line, '%s without a value' % cmd)
        e.hold = bool(o.get('-hold'))
        e.setup = bool(o.get('-setup')) or not e.hold
        if kind == 'false' and not o.get('-setup') and not o.get('-hold'):
            e.setup = e.hold = True
        e.start = bool(o.get('-start'))
        e.end = bool(o.get('-end'))
        fams = ('clock', 'port', 'pin', 'cell')
        e.from_given = any(k in o for k in ('-from', '-rise_from', '-fall_from'))
        e.to_given = any(k in o for k in ('-to', '-rise_to', '-fall_to'))
        e.thr_given = any(k in o for k in ('-through', '-rise_through', '-fall_through'))
        for k in ('-from', '-rise_from', '-fall_from'):
            if k in o:
                e.frm += self.objects(o[k], fams)
        for k in ('-to', '-rise_to', '-fall_to'):
            if k in o:
                e.to += self.objects(o[k], fams)
        for k in ('-through', '-rise_through', '-fall_through'):
            for v in o.get(k, []):
                e.thr.append(self.objects(v, ('pin', 'net', 'port', 'cell')))
        if (e.from_given and not e.frm) or (e.to_given and not e.to) or \
                (e.thr_given and not all(e.thr)):
            e.dropped = True
            self.sdc.note('ERROR', line, '%s ignored: a -from/-to/-through object list is empty '
                                         '(STA tools reject the command)' % cmd)
        elif not e.frm and not e.to and not e.thr:
            self.sdc.note('WARN', line, '%s with no -from/-to/-through applies to every path' % cmd)
        self.sdc.exceptions.append(e)
        return None


class _Literal:
    pass


_LITERAL = _Literal()

_COMMANDS = {
    'get_ports', 'get_cells', 'get_pins', 'get_nets', 'get_clocks', 'get_generated_clocks', 'all_inputs',
    'all_outputs', 'all_clocks', 'all_registers', 'set', 'expr', 'list', 'concat', 'add_to_collection',
    'get_lib_cells', 'get_libs', 'get_object_name', 'sizeof_collection', 'index_collection', 'filter_collection',
    'remove_from_collection',
}


def _num(v):
    if v is None:
        return None
    try:
        return float(v if isinstance(v, str) else v[0] if isinstance(v, list) and v else v)
    except (TypeError, ValueError):
        return None


def _nocase_fallback(fn):
    """VHDL identifiers are case-insensitive and stored in lower case: when the design contains VHDL and a
    pattern finds nothing, retry it case-insensitively (and lower-cased, for exact hierarchical-pin lookups)."""
    def wrapper(self, pats, hier=False, nocase=False, regexp=False):
        if not self.vhdl or nocase:
            return fn(self, pats, hier, nocase, regexp)
        out = ObjList()
        for p in pats:
            r = fn(self, [p], hier, False, regexp)
            if not r:
                r = fn(self, [p], hier, True, regexp)
            if not r and p != p.lower():
                r = fn(self, [p.lower()], hier, True, regexp)
            out += r
        return _dedup(out)
    wrapper.__doc__ = fn.__doc__
    return wrapper


for _m in ('ports', 'cells', 'pins', 'nets'):
    setattr(Resolver, _m, _nocase_fallback(getattr(Resolver, _m)))

"""Verilog / SystemVerilog structural parser for RTL and gate-level netlists.

This is not a full SV front-end.  It extracts what connectivity and
timing-structure analysis needs -- ports, nets, parameters, continuous
assigns, always blocks, module/cell instances, gate primitives, generate
for/if blocks -- and skips everything else tolerantly.
"""
import gzip
import os
import re

KEYWORDS = set('''
always always_comb always_ff always_latch and assign automatic begin buf bufif0 bufif1 case casex casez
cmos deassign default defparam disable edge else end endcase endfunction endgenerate endmodule endprimitive
endspecify endtable endtask event for force forever fork function generate genvar highz0 highz1 if ifnone
initial inout input integer join join_any join_none large localparam logic macromodule medium module nand
negedge nmos nor not notif0 notif1 or output parameter pmos posedge primitive pull0 pull1 pulldown pullup
rcmos real realtime reg release repeat rnmos rpmos rtran rtranif0 rtranif1 scalared signed small specify
specparam strong0 strong1 supply0 supply1 table task time tran tranif0 tranif1 tri tri0 tri1 triand trior
trireg unsigned vectored wait wand weak0 weak1 while wire wor xnor xor bit byte int shortint longint unique
unique0 priority var typedef enum struct packed union import export interface endinterface package
endpackage const static void return break continue do foreach final iff inside uwire interconnect
'''.split())

GATE_PRIMS = {'and', 'nand', 'or', 'nor', 'xor', 'xnor', 'not', 'buf', 'bufif0', 'bufif1',
              'notif0', 'notif1'}
SKIP_PRIMS = {'pullup', 'pulldown', 'tran', 'tranif0', 'tranif1', 'rtran', 'rtranif0', 'rtranif1',
              'nmos', 'pmos', 'cmos', 'rnmos', 'rpmos', 'rcmos'}
DIRECTIONS = {'input', 'output', 'inout'}
NET_KW = {'wire', 'reg', 'logic', 'tri', 'tri0', 'tri1', 'triand', 'trior', 'trireg', 'wand', 'wor',
          'supply0', 'supply1', 'uwire', 'bit', 'var', 'interconnect'}
VAR_KW = {'integer', 'int', 'genvar', 'real', 'realtime', 'time', 'shortint', 'longint', 'byte'}
TYPE_MODS = {'signed', 'unsigned', 'scalared', 'vectored', 'const', 'static', 'automatic'}
ID_KINDS = ('id', 'esc')


class ParseError(Exception):
    pass


def read_text(path):
    if path.endswith('.gz'):
        with gzip.open(path, 'rt', errors='replace') as f:
            return f.read()
    with open(path, 'r', errors='replace') as f:
        return f.read()


_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*.*?\*/|\\\S+', re.S)


def strip_comments(text):
    def rep(m):
        s = m.group(0)
        if s.startswith('//'):
            return ''
        if s.startswith('/*'):
            return '\n' * s.count('\n')
        return s
    return _COMMENT_RE.sub(rep, text)


# ----------------------------------------------------------------------------- preprocessor

_KNOWN_DIRECTIVES = {'define', 'undef', 'ifdef', 'ifndef', 'elsif', 'else', 'endif', 'include',
                     'timescale', 'default_nettype', 'resetall', 'celldefine', 'endcelldefine',
                     'nounconnected_drive', 'unconnected_drive', 'pragma', 'line', 'begin_keywords',
                     'end_keywords', 'protect', 'endprotect', 'suppress_faults', 'enable_portfaults',
                     'disable_portfaults', 'nosuppress_faults', 'delay_mode_path', 'delay_mode_zero',
                     'delay_mode_unit', 'delay_mode_distributed', 'undefineall'}


class Preprocessor:
    def __init__(self, defines=None, incdirs=None, warn=None):
        self.defines = {}
        for k, v in (defines or {}).items():
            self.defines[k] = (None, '' if v is None else str(v))
        self.incdirs = list(incdirs or [])
        self.warn = warn or (lambda m: None)
        self._depth = 0

    def process_file(self, path):
        return self.process(strip_comments(read_text(path)), os.path.dirname(os.path.abspath(path)))

    def _find_include(self, name, curdir):
        for d in [curdir] + self.incdirs:
            p = os.path.join(d, name)
            if os.path.isfile(p):
                return p
        return None

    def process(self, text, curdir):
        lines = text.split('\n')
        out = []
        stack = []          # [parent_active, active, taken]
        active = True
        i = 0
        n = len(lines)
        while i < n:
            line = lines[i]
            i += 1
            s = line.lstrip()
            m = re.match(r'`(\w+)', s) if s.startswith('`') else None
            if m and m.group(1) in _KNOWN_DIRECTIVES:
                d = m.group(1)
                rest = s[m.end():].strip()
                arg = rest.split()[0] if rest.split() else ''
                if d in ('ifdef', 'ifndef'):
                    cond = (arg in self.defines) == (d == 'ifdef')
                    stack.append([active, active and cond, cond])
                    active = active and cond
                elif d == 'elsif':
                    if stack:
                        parent, _, taken = stack[-1]
                        cond = arg in self.defines
                        act = parent and not taken and cond
                        stack[-1] = [parent, act, taken or cond]
                        active = act
                elif d == 'else':
                    if stack:
                        parent, _, taken = stack[-1]
                        act = parent and not taken
                        stack[-1] = [parent, act, True]
                        active = act
                elif d == 'endif':
                    if stack:
                        active = stack.pop()[0]
                elif not active:
                    pass
                elif d == 'define':
                    body = rest
                    while body.endswith('\\') and i < n:
                        body = body[:-1] + ' ' + lines[i]
                        i += 1
                        out.append('')
                    m2 = re.match(r'(\w+)(\([^)]*\))?\s*(.*)', body, re.S)
                    if m2:
                        params = None
                        if m2.group(2):
                            params = [p.strip().split('=')[0].strip() for p in m2.group(2)[1:-1].split(',')]
                        self.defines[m2.group(1)] = (params, m2.group(3).strip())
                elif d == 'undef':
                    self.defines.pop(arg, None)
                elif d == 'undefineall':
                    self.defines.clear()
                elif d == 'include':
                    mm = re.search(r'["<]([^">]+)[">]', rest)
                    p = self._find_include(mm.group(1), curdir) if mm else None
                    if p and self._depth < 32:
                        self._depth += 1
                        out.append(self.process(strip_comments(read_text(p)), os.path.dirname(p)))
                        self._depth -= 1
                        continue
                    self.warn('include not found: %s' % rest)
                elif d in ('celldefine', 'endcelldefine'):
                    out.append('`' + d)
                    continue
                out.append('')
                continue
            if not active:
                out.append('')
                continue
            if '`' in line:
                line = self.expand(line)
            out.append(line)
        return '\n'.join(out)

    def expand(self, line, depth=0):
        if depth > 16 or '`' not in line:
            return line
        res = []
        pos = 0
        changed = False
        for m in re.finditer(r'`(\w+)', line):
            if m.start() < pos:
                continue
            name = m.group(1)
            res.append(line[pos:m.start()])
            pos = m.end()
            if name in self.defines:
                params, body = self.defines[name]
                if params is not None:
                    j = pos
                    while j < len(line) and line[j] in ' \t':
                        j += 1
                    if j < len(line) and line[j] == '(':
                        dep = 0
                        k = j
                        args = []
                        cur = ''
                        while k < len(line):
                            c = line[k]
                            if c in '([{':
                                dep += 1
                                if dep > 1:
                                    cur += c
                            elif c in ')]}':
                                dep -= 1
                                if dep == 0:
                                    args.append(cur)
                                    break
                                cur += c
                            elif c == ',' and dep == 1:
                                args.append(cur)
                                cur = ''
                            else:
                                cur += c
                            k += 1
                        pos = k + 1
                        b = body
                        for p, a in zip(params, args):
                            b = re.sub(r'\b%s\b' % re.escape(p), a.strip(), b)
                        res.append(b)
                    else:
                        res.append(body)
                else:
                    res.append(body)
                changed = True
            elif name in ('__FILE__', '__LINE__'):
                res.append('0')
            else:
                changed = True   # unknown macro: drop it
        res.append(line[pos:])
        out = ''.join(res)
        return self.expand(out, depth + 1) if changed else out


# ----------------------------------------------------------------------------- tokenizer

_TOKEN_RE = re.compile(r'''
 (?P<ws>\s+)
|(?P<esc>\\\S+)
|(?P<dir>`[A-Za-z_]\w*)
|(?P<str>"(?:\\.|[^"\\])*")
|(?P<num>(?:\d[\d_]*\s*)?'[sS]?[bBoOdDhH]\s*[0-9a-fA-FxXzZ?_]+|\d[\d_]*\.\d[\d_]*(?:[eE][+-]?\d+)?|\d[\d_]*(?:[eE][+-]?\d+)?|'[01xXzZ](?![\w']))
|(?P<id>[A-Za-z_$][\w$]*)
|(?P<op><<<=|>>>=|<<<|>>>|===|!==|==\?|!=\?|<<=|>>=|==|!=|<=|>=|&&|\|\||<<|>>|\*\*|->|::|\+:|-:|~&|~\||~\^|\^~|\+\+|--|\+=|-=|\*=|/=|\|=|&=|\^=|'\{|[-+*/%&|^~!<>=?:;,.#@(){}\[\]'])
''', re.X)


def tokenize(text):
    toks = []
    app = toks.append
    pos = 0
    n = len(text)
    match = _TOKEN_RE.match
    while pos < n:
        m = match(text, pos)
        if m is None:
            pos += 1
            continue
        kind = m.lastgroup
        if kind != 'ws':
            v = m.group(kind)
            if kind == 'esc':
                v = v[1:]
            elif kind == 'num':
                v = v.replace(' ', '').replace('\t', '')
            app((kind, v, pos))
        pos = m.end()
    return toks


_NUM_RE = re.compile(r"^(\d[\d_]*)?'[sS]?([bBoOdDhH])([0-9a-fA-FxXzZ?_]+)$")


def parse_number(s):
    """Return (value, width or None)."""
    s = s.replace('_', '')
    m = _NUM_RE.match(s)
    if m:
        width = int(m.group(1)) if m.group(1) else None
        base = {'b': 2, 'o': 8, 'd': 10, 'h': 16}[m.group(2).lower()]
        digits = re.sub(r'[xXzZ?]', '0', m.group(3))
        return int(digits, base), width
    if s.startswith("'") and len(s) == 2:
        return (1 if s[1] == '1' else 0), 1
    try:
        return int(s), None
    except ValueError:
        return int(float(s)), None


# ----------------------------------------------------------------------------- const eval

class ConstError(Exception):
    pass


_BIN_PREC = {'||': 1, '&&': 2, '|': 3, '^': 4, '~^': 4, '^~': 4, '&': 5, '==': 6, '!=': 6, '===': 6,
             '!==': 6, '<': 7, '<=': 7, '>': 7, '>=': 7, '<<': 8, '>>': 8, '<<<': 8, '>>>': 8,
             '+': 9, '-': 9, '*': 10, '/': 10, '%': 10, '**': 11}


def _apply(op, a, b):
    if op == '+': return a + b
    if op == '-': return a - b
    if op == '*': return a * b
    if op == '/': return a // b if b else 0
    if op == '%': return a % b if b else 0
    if op == '**': return a ** b
    if op in ('<<', '<<<'): return a << b
    if op in ('>>', '>>>'): return a >> b
    if op == '&': return a & b
    if op == '|': return a | b
    if op == '^': return a ^ b
    if op in ('~^', '^~'): return ~(a ^ b)
    if op == '&&': return int(bool(a) and bool(b))
    if op == '||': return int(bool(a) or bool(b))
    if op in ('==', '==='): return int(a == b)
    if op in ('!=', '!=='): return int(a != b)
    if op == '<': return int(a < b)
    if op == '<=': return int(a <= b)
    if op == '>': return int(a > b)
    if op == '>=': return int(a >= b)
    raise ConstError(op)


PACKAGES = {}       # package -> {name: int | value tokens}, filled by Parser.parse_package
TYPEDEFS = {}       # package (or '$unit') -> {typedef name: type spec}, see parse_data_type
VAR_WIDTH = {'integer': 32, 'int': 32, 'shortint': 16, 'longint': 64, 'byte': 8, 'time': 64}


def pkg_value(name, pkg=None, _busy=None):
    """Value of a package constant: 'pkg::NAME', or a bare NAME searched in pkg then in all packages."""
    if '::' in name:
        pkg, name = name.split('::', 1)
    tabs = [PACKAGES[pkg]] if pkg in PACKAGES else []
    tabs += [t for k, t in PACKAGES.items() if k != pkg]
    busy = _busy or set()
    for tab in tabs:
        if name in tab:
            v = tab[name]
            if isinstance(v, int):
                return v
            key = (id(tab), name)
            if key in busy:
                return None
            busy.add(key)
            owner = next((k for k, t in PACKAGES.items() if t is tab), None)
            try:
                r = const_eval(v, lambda nm: pkg_value(nm, owner, busy))
            except (ConstError, ZeroDivisionError, ValueError, OverflowError):
                return None
            tab[name] = r
            return r
    return None


def split_top(toks, sep):
    out, cur, d = [], [], 0
    for t in toks:
        if t[0] == 'op' and t[1] in _OPEN:
            d += 1
        elif t[0] == 'op' and t[1] in (')', ']', '}'):
            d -= 1
        if d == 0 and t[1] == sep:
            out.append(cur)
            cur = []
        else:
            cur.append(t)
    out.append(cur)
    return out


def const_eval(toks, lookup):
    """Evaluate a constant integer expression.  lookup(name) -> int or None."""
    if not toks:
        raise ConstError('empty')
    pos = [0]
    n = len(toks)

    def peek():
        return toks[pos[0]][1] if pos[0] < n else None

    def expect(v):
        if peek() != v:
            raise ConstError('expected ' + v)
        pos[0] += 1

    def unary():
        if pos[0] >= n:
            raise ConstError('eof')
        k, v, _ = toks[pos[0]]
        pos[0] += 1
        if v == '(' and k == 'op':
            r = ternary()
            expect(')')
            return r
        if k == 'op' and v in ('-', '+', '!', '~'):
            x = unary()
            return {'-': -x, '+': x, '!': int(not x), '~': ~x}[v]
        if k == 'num':
            return parse_number(v)[0]
        if k in ID_KINDS:
            if v in ('$clog2', '$unsigned', '$signed'):
                expect('(')
                x = ternary()
                expect(')')
                if v == '$clog2':
                    return max(0, int(x - 1).bit_length())
                return x
            if pos[0] + 1 < n and toks[pos[0]][1] == '::':      # pkg::NAME
                v = v + '::' + toks[pos[0] + 1][1]
                pos[0] += 2
            val = lookup(v)
            if val is None:
                val = pkg_value(v)
            if val is None:
                raise ConstError('unknown ' + v)
            return val
        raise ConstError('bad token ' + v)

    def binary(minp):
        left = unary()
        while True:
            op = peek()
            p = _BIN_PREC.get(op)
            if p is None or p < minp:
                return left
            pos[0] += 1
            right = binary(p if op == '**' else p + 1)
            left = _apply(op, left, right)

    def ternary():
        c = binary(1)
        if peek() == '?':
            pos[0] += 1
            a = ternary()
            expect(':')
            b = ternary()
            return a if c else b
        return c

    r = ternary()
    if pos[0] != n:
        raise ConstError('trailing tokens')
    return r


# ----------------------------------------------------------------------------- data types

def parse_data_type(toks, j=0):
    """Parse the data type of a declaration starting at toks[j].

    Returns (spec, j_name, is_var, had_type).  spec is None (plain 1-bit, no packed dims) or
    ('t', base, dims): dims = packed range token lists, outermost first; base is None (logic/bit/reg/wire),
    ('atom', width) (int, byte, ...), ('user', pkg or None, name), ('struct', [(member spec, count)], is_union)
    or ('enum', base spec or None, member tokens).  Widths are computed at elaboration (they may use parameters)."""
    n = len(toks)
    base, dims, is_var, had = None, [], False, False
    while j < n:
        k, v, _ = toks[j]
        if k == 'id' and (v in NET_KW or v in TYPE_MODS):
            had = True
            j += 1
        elif k == 'id' and v in VAR_KW:
            had = True
            if v in VAR_WIDTH:
                base = ('atom', VAR_WIDTH[v])
            if v != 'byte':
                is_var = True
            j += 1
        elif k == 'id' and v in ('struct', 'union') and base is None:
            had = True
            j += 1
            while j < n and toks[j][1] in ('packed', 'signed', 'unsigned', 'tagged'):
                j += 1
            if j >= n or toks[j][1] != '{':
                break
            e = match_close(toks, j)
            base = ('struct', _parse_members(toks[j + 1:e]), v == 'union')
            j = e + 1
        elif k == 'id' and v == 'enum' and base is None:
            had = True
            j += 1
            b = j
            while j < n and toks[j][1] != '{':
                j += 1
            sub = parse_data_type(toks[b:j])[0] if j > b else None
            members = []
            if j < n:
                e = match_close(toks, j)
                members = toks[j + 1:e]
                j = e + 1
            base = ('enum', sub, members)
        elif k == 'op' and v == '[':
            e = match_close(toks, j)
            dims.append(toks[j + 1:e])
            had = True
            j = e + 1
        elif k == 'op' and v == '(':                 # drive strength
            j = match_close(toks, j) + 1
        elif k == 'op' and v == '#':                 # delay
            j += 1
            if j < n and toks[j][1] == '(':
                j = match_close(toks, j) + 1
            else:
                j += 1
        elif k in ID_KINDS and base is None and not dims and (k == 'esc' or v not in KEYWORDS):
            if j + 2 < n and toks[j + 1][1] == '::' and toks[j + 2][0] in ID_KINDS:
                base = ('user', v, toks[j + 2][1])          # pkg::type_t
                j += 3
                had = True
                continue
            m = j + 1
            while m < n and toks[m][1] == '[':
                m = match_close(toks, m) + 1
            if m < n and toks[m][0] in ID_KINDS:            # type_t [dims] name
                base = ('user', None, v)
                j += 1
                had = True
                continue
            break
        else:
            break
    spec = ('t', base, dims) if (base is not None or dims) else None
    return spec, j, is_var, had


def _parse_members(toks):
    """Members of a struct/union body: [(spec, number of names)]."""
    out = []
    for part in split_top(toks, ';'):
        if not part:
            continue
        spec, j, _, _ = parse_data_type(part)
        cnt = sum(1 for q in split_top(part[j:], ',') if q and q[0][0] in ID_KINDS)
        if cnt:
            out.append((spec, cnt))
    return out


def parse_typedef(st):
    """`typedef <type> name;` statement tokens (starting at 'typedef') -> (name, spec) or None (forward decl)."""
    spec, j, _, had = parse_data_type(st, 1)
    if j < len(st) and st[j][0] in ID_KINDS and (spec is not None or had):
        if j + 1 < len(st) and st[j + 1][1] == '[':
            return st[j][1], ('mem',)           # unpacked typedef (memory type): not a packed width
        return st[j][1], spec or ('t', None, [])
    return None


# ----------------------------------------------------------------------------- helpers

_OPEN = {'(': ')', '[': ']', '{': '}', "'{": '}'}


def match_close(toks, j):
    """Index of the bracket closing the one at toks[j]."""
    o = toks[j][1]
    c = _OPEN[o]
    d = 0
    for k in range(j, len(toks)):
        kk, v, _ = toks[k]
        if kk != 'op':
            continue
        if v in _OPEN:
            if _OPEN[v] == c:
                d += 1
        elif v == c:
            d -= 1
            if d == 0:
                return k
    raise ParseError('unbalanced %s' % o)


def split_top(toks, sep=','):
    parts = [[]]
    d = 0
    for t in toks:
        if t[0] == 'op':
            v = t[1]
            if v in _OPEN:
                d += 1
            elif v in (')', ']', '}'):
                d -= 1
            elif v == sep and d == 0:
                parts.append([])
                continue
        parts[-1].append(t)
    return parts


def find_top(toks, values):
    d = 0
    for i, t in enumerate(toks):
        if t[0] == 'op':
            v = t[1]
            if v in _OPEN:
                d += 1
            elif v in (')', ']', '}'):
                d -= 1
            elif d == 0 and v in values:
                return i
    return -1


# ----------------------------------------------------------------------------- data model

class Module:
    def __init__(self, name, file, line, celldefine=False):
        self.name = name
        self.file = file
        self.line = line
        self.celldefine = celldefine
        self.port_order = []
        self.port_dir = {}
        self.header_params = []     # names, in order (for positional overrides)
        self.items = []
        self.functions = set()
        self.imports = []           # packages named in `import pkg::...;` (header or body)
        self.n_insts = 0
        self.has_logic = False

    def __repr__(self):
        return '<Module %s>' % self.name


class Parser:
    def __init__(self, text, fname, warn=None):
        self.toks = tokenize(text)
        self.text = text
        self.fname = fname
        self.i = 0
        self.n = len(self.toks)
        self.modules = []
        self.celldefine = False
        self.warn = warn or (lambda m: None)
        self._nl = None

    # -- utilities
    def line_of(self, pos):
        if self._nl is None:
            self._nl = [m.start() for m in re.finditer('\n', self.text)]
        import bisect
        return bisect.bisect_right(self._nl, pos) + 1

    def peek(self, k=0):
        j = self.i + k
        return self.toks[j][1] if j < self.n else None

    def peek_kind(self, k=0):
        j = self.i + k
        return self.toks[j][0] if j < self.n else None

    def next(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def expect(self, v):
        if self.peek() != v:
            raise ParseError('%s:%d: expected %r got %r' % (
                self.fname, self.line_of(self.toks[min(self.i, self.n - 1)][2]), v, self.peek()))
        return self.next()

    def group(self):
        """Consume a bracket group starting at current token; return inner tokens."""
        j = match_close(self.toks, self.i)
        inner = self.toks[self.i + 1:j]
        self.i = j + 1
        return inner

    def until(self, v=';'):
        """Tokens up to top-level v (consumed, not returned)."""
        start = self.i
        d = 0
        while self.i < self.n:
            k, t, _ = self.toks[self.i]
            if k == 'op':
                if t in _OPEN:
                    d += 1
                elif t in (')', ']', '}'):
                    d -= 1
                elif t == v and d <= 0:
                    out = self.toks[start:self.i]
                    self.i += 1
                    return out
            self.i += 1
        return self.toks[start:]

    def skip_to_kw(self, kw):
        while self.i < self.n and self.toks[self.i][1] != kw:
            self.i += 1
        self.i += 1
        if self.peek() == ':':
            self.i += 2

    def skip_label(self):
        if self.peek() == ':' and self.peek_kind(1) in ID_KINDS:
            self.i += 2
            return self.toks[self.i - 1][1]
        return None

    # -- top level
    def parse(self):
        while self.i < self.n:
            k, v, pos = self.toks[self.i]
            if k == 'dir':
                if v == '`celldefine':
                    self.celldefine = True
                elif v == '`endcelldefine':
                    self.celldefine = False
                self.i += 1
            elif k == 'id' and v in ('module', 'macromodule'):
                try:
                    self.parse_module()
                except ParseError as e:
                    self.warn(str(e))
                    self.skip_to_kw('endmodule')
            elif k == 'id' and v == 'primitive':
                self.skip_to_kw('endprimitive')
            elif k == 'id' and v == 'package':
                try:
                    self.parse_package()
                except (ParseError, IndexError) as e:
                    self.warn('package: %s' % e)
                    self.skip_to_kw('endpackage')
            elif k == 'id' and v in ('interface', 'program', 'class', 'config'):
                self.skip_to_kw('end' + v)
            elif k == 'id' and v == 'typedef':
                td = parse_typedef(self.until(';'))
                if td:
                    TYPEDEFS.setdefault('$unit', {})[td[0]] = td[1]
            else:
                self.i += 1
        return self.modules

    def parse_package(self):
        """Collect parameter/localparam values and enum members of a package (for pkg::NAME and imports)."""
        self.next()
        while self.peek() in ('static', 'automatic'):
            self.i += 1
        pkg = self.next()[1]
        self.until(';')
        tab = PACKAGES.setdefault(pkg, {})
        while self.i < self.n and self.peek() != 'endpackage':
            v = self.peek()
            if v in ('function', 'task', 'class', 'covergroup', 'property', 'sequence'):
                self.skip_to_kw('end' + v)
                continue
            st = self.until(';')
            if not st:
                continue
            head = st[0][1]
            if head in ('parameter', 'localparam'):
                body = [x for x in st[1:] if x[1] != 'type']
                for part in split_top(body, ','):
                    eq = find_top(part, ('=',))
                    if eq <= 0:
                        continue
                    names = [x[1] for x in part[:eq] if x[0] in ID_KINDS and x[1] not in KEYWORDS]
                    if names:
                        tab[names[-1]] = part[eq + 1:]
            if head == 'typedef':
                td = parse_typedef(st)
                if td:
                    TYPEDEFS.setdefault(pkg, {})[td[0]] = td[1]
            if head == 'typedef' and any(x[1] == 'enum' for x in st):
                k = next((q for q, x in enumerate(st) if x[1] == '{'), -1)
                if k < 0:
                    continue
                inner = st[k + 1:match_close(st, k)]
                val = 0
                for part in split_top(inner, ','):
                    if not part:
                        continue
                    eq = find_top(part, ('=',))
                    if eq > 0:
                        try:
                            val = const_eval(part[eq + 1:], lambda nm: pkg_value(nm, pkg))
                        except (ConstError, ZeroDivisionError, ValueError):
                            pass
                    tab[part[0][1]] = val
                    val += 1
        self.i += 1
        if self.peek() == ':':
            self.i += 2

    def parse_module(self):
        start = self.next()
        line = self.line_of(start[2])
        while self.peek() in ('static', 'automatic'):
            self.i += 1
        name = self.next()[1]
        mod = Module(name, self.fname, line, self.celldefine)
        while self.peek() == 'import':
            self._import(self.until(';'), mod)
        if self.peek() == '#':
            self.i += 1
            if self.peek() == '(':
                for part in split_top(self.group()):
                    self._param_decl(part, mod, header=True)
        if self.peek() == '(':
            self._port_list(self.group(), mod)
        self.until(';')
        mod.items = mod.items + self.parse_items(mod, {'endmodule'})
        if self.peek() == 'endmodule':
            self.i += 1
            self.skip_label()
        self.modules.append(mod)

    @staticmethod
    def _import(toks, mod):
        for q, t in enumerate(toks):
            if t[1] == '::' and q > 0 and toks[q - 1][0] in ID_KINDS and toks[q - 1][1] not in mod.imports:
                mod.imports.append(toks[q - 1][1])

    def _param_decl(self, toks, mod, header=False, local=False, items=None):
        toks = [t for t in toks if t[1] not in ('parameter', 'localparam', 'type')]
        if not toks:
            return
        eq = find_top(toks, ('=',))
        if eq < 0:          # SV header parameter without a default (`parameter int unsigned N`): value must come
            eq = len(toks)  # from the instantiation, positional or named - keep the name so the override applies
        lhs = toks[:eq]
        # name is last identifier before '=' (skip type, range)
        names = [t[1] for t in lhs if t[0] in ID_KINDS and t[1] not in KEYWORDS]
        if not names:
            return
        pname = names[-1]
        it = ('param', pname, toks[eq + 1:], local)
        if header:
            mod.header_params.append(pname)
            mod.items.append(it)
        elif items is not None:
            items.append(it)

    def _port_list(self, toks, mod):
        parts = split_top(toks)
        ansi = any(t[1] in DIRECTIONS for p in parts for t in p[:3])
        if not ansi:
            for p in parts:
                if not p:
                    continue
                if p[0][1] == '.' and len(p) > 1:       # .name(expr) style
                    mod.port_order.append(p[1][1])
                    continue
                ids = [t[1] for t in p if t[0] in ID_KINDS]
                if ids:
                    mod.port_order.append(ids[0])
            return
        cur_dir, cur_rng = 'input', None
        for p in parts:
            if not p:
                continue
            j = 0
            had_type = False
            if p[0][1] in DIRECTIONS:
                cur_dir = p[0][1]
                cur_rng = None
                j = 1
                had_type = True
            # interface port: id '.' id name
            if j + 2 < len(p) and p[j + 1][1] == '.' and p[j][1] not in KEYWORDS:
                mod.port_order.append(p[-1][1])
                continue
            rng, j, _, had = parse_data_type(p, j)
            had_type = had_type or had
            if j >= len(p):
                continue
            name = p[j][1]
            if had_type:
                cur_rng = rng
            unpacked = j + 1 < len(p) and p[j + 1][1] == '['
            mod.port_order.append(name)
            mod.port_dir[name] = cur_dir
            mod.items.append(('net', name, cur_rng, unpacked, self.line_of(p[j][2])))
            eq = find_top(p, ('=',))
            if eq > 0 and cur_dir == 'output':
                mod.items.append(('assign', [p[j]], p[eq + 1:], self.line_of(p[j][2])))

    # -- module items
    def parse_items(self, mod, terminators):
        items = []
        while self.i < self.n and self.peek() not in terminators:
            before = self.i
            try:
                self.parse_item(mod, items)
            except ParseError as e:
                self.warn(str(e))
                self.until(';')
            if self.i == before:
                self.i += 1
        return items

    def parse_block(self, mod):
        """generate block: begin [:label] items end, or a single item."""
        if self.peek() == 'begin':
            self.i += 1
            label = self.skip_label()
            items = self.parse_items(mod, {'end', 'endmodule'})
            if self.peek() == 'end':
                self.i += 1
                lab2 = self.skip_label()
                label = label or lab2
            return label, items
        items = []
        self.parse_item(mod, items)
        return None, items

    def parse_item(self, mod, items):
        k, v, pos = self.toks[self.i]
        line = self.line_of(pos)
        if k == 'dir':
            self.i += 1
            return
        if v == ';':
            self.i += 1
            return
        if k == 'op' and v == '(' and self.peek(-1) == 'end':
            self.i += 1
            return
        if k not in ID_KINDS:
            self.until(';')
            return
        if k == 'id' and v in DIRECTIONS:
            self.i += 1
            self._decl(mod, items, self.until(';'), v, line)
        elif k == 'id' and (v in NET_KW or v in VAR_KW):
            self._decl(mod, items, self.until(';'), None, line)
        elif v in ('parameter', 'localparam', 'specparam'):
            for part in split_top(self.until(';')):
                self._param_decl(part, mod, local=(v != 'parameter'), items=items)
        elif v == 'assign':
            self.i += 1
            body = self.until(';')
            # skip strength/delay
            while body and body[0][1] == '#':
                if len(body) > 1 and body[1][1] == '(':
                    body = body[match_close(body, 1) + 1:]
                else:
                    body = body[2:]
            if body and body[0][1] == '(' and find_top(body, ('=',)) < 0:
                body = body[match_close(body, 0) + 1:]
            for part in split_top(body):
                eq = find_top(part, ('=',))
                if eq > 0:
                    items.append(('assign', part[:eq], part[eq + 1:], line))
            mod.has_logic = True
        elif v in ('always', 'always_ff', 'always_comb', 'always_latch'):
            self.i += 1
            self._always(mod, items, v, line)
        elif v in ('initial', 'final'):
            self.i += 1
            self.skip_stmt()
        elif v in ('function', 'task'):
            self.i += 1
            hdr = []
            while self.i < self.n and self.peek() not in (';', '('):
                hdr.append(self.next())
            ids = [t[1] for t in hdr if t[0] in ID_KINDS and t[1] not in KEYWORDS]
            if ids:
                mod.functions.add(ids[-1].split('.')[-1])
            self.skip_to_kw('end' + v)
        elif v == 'specify':
            self.skip_to_kw('endspecify')
        elif v in ('generate', 'endgenerate'):
            self.i += 1
        elif v == 'for':
            self._gen_for(mod, items, line)
        elif v == 'if':
            self._gen_if(mod, items, line)
        elif v == 'begin':
            label, sub = self.parse_block(mod)
            items.append(('genblk', label, sub, line))
        elif v == 'case':
            self.warn('%s:%d: generate-case not elaborated (skipped)' % (self.fname, line))
            self.skip_to_kw('endcase')
        elif k == 'id' and v in ('struct', 'union', 'enum'):
            self._decl(mod, items, self.until(';'), None, line)       # anonymous struct/enum variable
        elif v == 'typedef':
            td = parse_typedef(self.until(';'))
            if td:
                items.append(('typedef', td[0], td[1], line))
        elif v == 'import':
            self._import(self.until(';'), mod)
        elif v in ('export', 'timeunit', 'timeprecision', 'defparam', 'bind',
                   'default', 'let', 'alias', 'nettype', 'modport', 'clocking'):
            if v == 'defparam':
                self.warn('%s:%d: defparam ignored' % (self.fname, line))
            self.until(';')
        elif v in ('assert', 'assume', 'cover', 'property', 'sequence', 'covergroup', 'checker'):
            if v in ('property', 'sequence', 'covergroup', 'checker'):
                self.skip_to_kw('end' + v)
            else:
                self.skip_stmt_from_here()
        elif v in GATE_PRIMS:
            self.i += 1
            self._gate(mod, items, v, line)
        elif v in SKIP_PRIMS:
            self.until(';')
        elif v == 'end' or v == 'else':
            self.i += 1
        elif v in KEYWORDS:
            self.until(';')
        else:
            self._instance_or_decl(mod, items, line)

    def skip_stmt_from_here(self):
        self.until(';')

    def _decl(self, mod, items, toks, direction, line):
        rng, j, is_var, _ = parse_data_type(toks)
        for part in split_top(toks[j:]):
            if not part or part[0][0] not in ID_KINDS:
                continue
            name = part[0][1]
            unpacked = len(part) > 1 and part[1][1] == '['
            if direction:
                mod.port_dir[name] = direction
                if name not in mod.port_order:
                    mod.port_order.append(name)
            if is_var and not direction:
                items.append(('excl', name))
                continue
            items.append(('net', name, rng, unpacked, line))
            eq = find_top(part, ('=',))
            if eq > 0:
                items.append(('assign', part[:1], part[eq + 1:], line))
                mod.has_logic = True

    def skip_stmt(self):
        self.i = stmt_end(self.toks, self.i)

    def _always(self, mod, items, kw, line):
        sens = None
        if self.peek() == '@':
            self.i += 1
            if self.peek() == '*':
                self.i += 1
                sens = '*'
            elif self.peek() == '(':
                inner = self.group()
                if len(inner) == 1 and inner[0][1] == '*':
                    sens = '*'
                else:
                    sens = []
                    cur = []
                    for t in inner + [('id', 'or', 0)]:
                        if t[1] in ('or', ',') and t[0] in ('id', 'op'):
                            if cur:
                                edge = None
                                if cur[0][1] in ('posedge', 'negedge', 'edge'):
                                    edge = cur[0][1]
                                    cur = cur[1:]
                                iff = find_top(cur, ('iff',))
                                if iff >= 0:
                                    cur = cur[:iff]
                                sens.append((edge, cur))
                            cur = []
                        else:
                            cur.append(t)
            else:
                self.i += 1
        elif self.peek() == '#':
            # testbench clock generator etc.
            self.skip_stmt()
            return
        start = self.i
        self.skip_stmt()
        body = self.toks[start:self.i]
        kind = {'always_ff': 'ff', 'always_comb': 'comb', 'always_latch': 'latch'}.get(kw)
        if kind is None:
            if isinstance(sens, list) and any(e for e, _ in sens):
                kind = 'ff'
            else:
                kind = 'comb'
        items.append(('always', kind, sens, body, line))
        mod.has_logic = True

    def _gate(self, mod, items, prim, line):
        while self.peek() == '(' and self.peek_kind(1) == 'id' and self.peek(1) in (
                'strong0', 'strong1', 'weak0', 'weak1', 'pull0', 'pull1', 'supply0', 'supply1', 'highz0', 'highz1'):
            self.group()
        if self.peek() == '#':
            self.i += 1
            if self.peek() == '(':
                self.group()
            else:
                self.i += 1
        idx = 0
        while self.i < self.n:
            name = None
            if self.peek_kind() in ID_KINDS:
                name = self.next()[1]
                if self.peek() == '[':
                    self.group()
            if self.peek() != '(':
                self.until(';')
                return
            conns = split_top(self.group())
            items.append(('gate', prim, name or '%s_L%d_%d' % (prim, line, idx), conns, line))
            idx += 1
            mod.has_logic = True
            if self.peek() == ',':
                self.i += 1
                continue
            if self.peek() == ';':
                self.i += 1
            return

    def _instance_or_decl(self, mod, items, line):
        save = self.i
        mtype = self.next()[1]
        if self.peek() in ('::', '[', '.'):
            # pkg::type_t name;  /  type_t [N:0] name;  (anything else: skipped)
            self.i = save
            toks = self.until(';')
            spec, j, _, _ = parse_data_type(toks)
            if spec is not None and spec[1] is not None and spec[1][0] == 'user':
                self._typed_names(toks[j:], spec, items, line)
            return
        params = None
        if self.peek() == '#':
            self.i += 1
            if self.peek() == '(':
                params = self._conn_list(self.group())
            else:
                self.i += 1
        while self.i < self.n:
            if self.peek_kind() not in ID_KINDS:
                self.until(';')
                return
            iname = self.next()[1]
            arr = None
            while self.peek() == '[':
                arr = self.group()
            if self.peek() != '(':
                # user-typed declaration:  type_t a, b;
                self.i = save
                toks = self.until(';')
                spec, j, _, _ = parse_data_type(toks)
                if spec is None or j < 1:
                    spec, j = ('t', ('user', None, mtype), []), 1
                self._typed_names(toks[j:], spec, items, line)
                return
            conns = self._conn_list(self.group())
            items.append(('inst', mtype, iname, params, conns, line, arr))
            mod.n_insts += 1
            if self.peek() == ',':
                self.i += 1
                continue
            if self.peek() == ';':
                self.i += 1
            return

    @staticmethod
    def _typed_names(toks, spec, items, line):
        for part in split_top(toks):
            if part and part[0][0] in ID_KINDS:
                items.append(('net', part[0][1], spec, len(part) > 1 and part[1][1] == '[', line))

    @staticmethod
    def _conn_list(toks):
        parts = split_top(toks)
        if any(p and p[0][1] == '.' for p in parts):
            named = {}
            for p in parts:
                if not p or p[0][1] != '.':
                    continue
                if len(p) >= 2 and p[1][1] == '*':
                    named['.*'] = None
                    continue
                pin = p[1][1]
                if len(p) > 2 and p[2][1] == '(':
                    k = match_close(p, 2)
                    named[pin] = p[3:k]
                else:
                    named[pin] = 'implicit'
            return named
        if len(parts) == 1 and not parts[0]:
            return []
        return parts

    def _gen_for(self, mod, items, line):
        self.i += 1
        hdr = self.group()
        segs = split_top(hdr, ';')
        if len(segs) != 3:
            self.warn('%s:%d: unsupported generate-for header' % (self.fname, line))
            self.parse_block(mod)
            return
        init = [t for t in segs[0] if t[1] not in ('genvar', 'int', 'integer')]
        eq = find_top(init, ('=',))
        var = init[0][1] if init else '?'
        label, sub = self.parse_block(mod)
        items.append(('genfor', var, init[eq + 1:] if eq > 0 else [], segs[1], segs[2], label, sub, line))

    def _gen_if(self, mod, items, line):
        self.i += 1
        cond = self.group()
        label, then_items = self.parse_block(mod)
        else_items = []
        else_label = None
        if self.peek() == 'else':
            self.i += 1
            if self.peek() == 'if':
                sub = []
                self._gen_if(mod, sub, line)
                else_items = sub
            else:
                else_label, else_items = self.parse_block(mod)
        items.append(('genif', cond, label, then_items, else_label, else_items, line))


def stmt_end(toks, i):
    """Index just after the procedural statement starting at toks[i]."""
    n = len(toks)
    if i >= n:
        return n
    v = toks[i][1]
    if v in ('begin', 'fork'):
        d = 0
        j = i
        while j < n:
            w = toks[j][1]
            if toks[j][0] == 'id':
                if w in ('begin', 'fork'):
                    d += 1
                elif w in ('end', 'join', 'join_any', 'join_none'):
                    d -= 1
                    if d == 0:
                        j += 1
                        if j + 1 < n and toks[j][1] == ':':
                            j += 2
                        return j
            j += 1
        return n
    if v == 'if':
        j = i + 1
        if j < n and toks[j][1] == '(':
            j = match_close(toks, j) + 1
        j = stmt_end(toks, j)
        if j < n and toks[j][1] == 'else':
            j = stmt_end(toks, j + 1)
        return j
    if v in ('unique', 'priority', 'unique0', 'forever'):
        return stmt_end(toks, i + 1)
    if v in ('case', 'casex', 'casez', 'randcase'):
        d = 0
        j = i
        while j < n:
            w = toks[j][1]
            if toks[j][0] == 'id':
                if w in ('case', 'casex', 'casez', 'randcase'):
                    d += 1
                elif w == 'endcase':
                    d -= 1
                    if d == 0:
                        return j + 1
            j += 1
        return n
    if v in ('for', 'while', 'repeat', 'foreach', 'wait'):
        j = i + 1
        if j < n and toks[j][1] == '(':
            j = match_close(toks, j) + 1
        return stmt_end(toks, j)
    if v in ('@', '#'):
        j = i + 1
        if j < n and toks[j][1] == '(':
            j = match_close(toks, j) + 1
        else:
            j += 1
        if j < n and toks[j][1] == ';':
            return j + 1
        return stmt_end(toks, j)
    d = 0
    j = i
    while j < n:
        k, w, _ = toks[j]
        if k == 'op':
            if w in _OPEN:
                d += 1
            elif w in (')', ']', '}'):
                d -= 1
            elif w == ';' and d <= 0:
                return j + 1
        j += 1
    return n


_ASSIGN_OPS = {'=', '<=', '+=', '-=', '*=', '/=', '|=', '&=', '^=', '<<=', '>>=', '<<<=', '>>>='}
_CTRL = {'if', 'case', 'casez', 'casex', 'while', 'for', 'repeat', 'foreach', 'wait'}


def scan_procedural(toks):
    """Return (assignments, conditions, first_if_condition).

    assignments: list of (lhs_toks, rhs_toks, op)
    conditions:  list of token lists for if/case/while selectors
    """
    assigns = []
    conds = []
    first_if = None
    i = 0
    n = len(toks)
    stmt_start = 0
    while i < n:
        k, v, _ = toks[i]
        if k == 'id' and v in _CTRL:
            j = i + 1
            if j < n and toks[j][1] == '(':
                e = match_close(toks, j)
                c = toks[j + 1:e]
                if v != 'for':
                    conds.append(c)
                if v == 'if' and first_if is None:
                    first_if = c
                i = e + 1
            else:
                i += 1
            stmt_start = i
            continue
        if k == 'id' and v in ('unique', 'priority', 'unique0', 'forever'):
            i += 1
            stmt_start = i
            continue
        if k == 'id' and v in ('begin', 'fork', 'end', 'join', 'join_any', 'join_none', 'endcase', 'else'):
            i += 1
            if i + 1 < n and toks[i][1] == ':' and v in ('begin', 'end'):
                i += 2
            stmt_start = i
            continue
        if k == 'id' and v == 'default':
            i += 1
            if i < n and toks[i][1] == ':':
                i += 1
            stmt_start = i
            continue
        if k == 'op' and v == ';':
            i += 1
            stmt_start = i
            continue
        if k == 'op' and v in ('@', '#'):
            i += 1
            if i < n and toks[i][1] == '(':
                i = match_close(toks, i) + 1
            elif i < n:
                i += 1
            stmt_start = i
            continue
        if k == 'op' and v == ':':
            i += 1
            stmt_start = i
            continue
        if k == 'op' and v in _ASSIGN_OPS:
            lhs = toks[stmt_start:i]
            e = i + 1
            d = 0
            while e < n:
                kk, w, _ = toks[e]
                if kk == 'op':
                    if w in _OPEN:
                        d += 1
                    elif w in (')', ']', '}'):
                        d -= 1
                    elif w == ';' and d <= 0:
                        break
                e += 1
            rhs = toks[i + 1:e]
            if v != '=' and v != '<=':
                rhs = rhs + lhs
            if lhs:
                assigns.append((lhs, rhs, v))
            i = e + 1
            stmt_start = i
            continue
        if k == 'op' and v in ('++', '--'):
            i += 1
            continue
        if k == 'op' and v in _OPEN:
            i = match_close(toks, i) + 1
            continue
        i += 1
    return assigns, conds, first_if


def parse_files(paths, defines=None, incdirs=None, warn=None):
    PACKAGES.clear()
    TYPEDEFS.clear()
    pp = Preprocessor(defines, incdirs, warn)
    modules = {}
    for p in paths:
        text = pp.process_file(p)
        parser = Parser(text, p, warn)
        for m in parser.parse():
            if m.name in modules and warn:
                warn('module %s redefined in %s (previous %s)' % (m.name, p, modules[m.name].file))
            modules[m.name] = m
    return modules


def read_filelist(path, seen=None):
    """Parse a simulator-style .f file. Returns (files, incdirs, defines)."""
    files, incs, defs = [], [], {}
    seen = seen or set()
    ap = os.path.abspath(path)
    if ap in seen:
        return files, incs, defs
    seen.add(ap)
    base = os.path.dirname(ap)
    text = strip_comments(read_text(path))
    toks = text.split()
    i = 0
    while i < len(toks):
        t = os.path.expandvars(toks[i])
        if t.startswith('+incdir+'):
            for d in t[len('+incdir+'):].split('+'):
                if d:
                    incs.append(d if os.path.isabs(d) else os.path.join(base, d))
        elif t.startswith('+define+'):
            for d in t[len('+define+'):].split('+'):
                if d:
                    k, _, v = d.partition('=')
                    defs[k] = v
        elif t in ('-f', '-F'):
            i += 1
            sub = os.path.expandvars(toks[i])
            sub = sub if os.path.isabs(sub) else os.path.join(base, sub)
            f2, i2, d2 = read_filelist(sub, seen)
            files += f2
            incs += i2
            defs.update(d2)
        elif t == '-v':
            i += 1
            f = os.path.expandvars(toks[i])
            files.append(f if os.path.isabs(f) else os.path.join(base, f))
        elif t in ('-y',) or t.startswith('+libext+'):
            if t == '-y':
                i += 1
        elif t.startswith('-') or t.startswith('+'):
            pass
        else:
            files.append(t if os.path.isabs(t) else os.path.join(base, t))
        i += 1
    return files, incs, defs

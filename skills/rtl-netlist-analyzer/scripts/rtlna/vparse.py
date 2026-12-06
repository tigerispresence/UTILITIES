"""Verilog / SystemVerilog structural parser for RTL and gate-level netlists.

This is not a full SV front-end.  It extracts what connectivity and
timing-structure analysis needs -- ports, nets, parameters, continuous
assigns, always blocks, module/cell instances, gate primitives, generate
for/if blocks -- and skips everything else tolerantly.
"""
import gzip
import os
import re
import time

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


class ProcBody(list):
    """Procedural block tokens; .vars = blocking temporaries (a read sees the value written earlier in the block),
    .visible = those of them that are module signals (they still hold a value seen outside the block)."""
    vars = ()
    visible = ()


class ParseError(Exception):
    pass


MAX_FILE_BYTES = [64 * 1024 * 1024]   # one source file after decompression (gzip bombs, /dev/zero)
ALLOWED_ROOTS = []                    # --allow-root / RTLNA_ALLOWED_DIRS: every file read must be inside one


SHOWN = {}       # path after --expand-env -> the path as written (messages never echo expanded values)


def shown(path):
    return SHOWN.get(path, path)


def is_allowed(path):
    if not ALLOWED_ROOTS:
        return True
    rp = os.path.realpath(path)
    return any(rp == r or rp.startswith(r.rstrip(os.sep) + os.sep) for r in ALLOWED_ROOTS)


def check_allowed(path):
    """Refuse a path outside the allowed roots (after resolving symlinks and ..); no-op without roots."""
    if not is_allowed(path):
        raise InputBudget('%s: not allowed (outside the allowed directories, --allow-root)' % shown(path))


GZ_RUN_BYTES = [0]                  # text decompressed from .gz HDL/SDC files in this run
GZ_RUN_LIMIT = 16 << 20


def read_text(path, limit=None, gz_ratio=4, gz_floor=4 << 20):
    """Text of a source file (.gz decompressed while streaming); ValueError past `limit` bytes.  A .gz file
    may expand to max(gz_floor, gz_ratio x its size); HDL/SDC .gz files share GZ_RUN_LIMIT per run."""
    check_allowed(path)
    limit = limit or MAX_FILE_BYTES[0]
    gz = path.endswith('.gz')
    run_cap = gz and gz_ratio <= 10
    if gz:
        try:
            limit = min(limit, max(gz_floor, gz_ratio * os.path.getsize(path)))
        except OSError:
            pass
        if run_cap:
            limit = min(limit, max(0, GZ_RUN_LIMIT - GZ_RUN_BYTES[0]))
    opener = gzip.open if path.endswith('.gz') else open
    chunks, total = [], 0
    with opener(path, 'rb') as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            total += len(b)
            if total > limit:
                raise ValueError('%s: more than %s of text%s' % (
                    os.path.basename(path), '%d MB' % (limit >> 20) if limit >= 1 << 20 else '%d bytes' % limit,
                    ' after decompression (a .gz input may expand to %dx its size, at least %d MB%s: decompress it '
                    'and give the plain file)' % (gz_ratio, gz_floor >> 20, ', and all HDL/SDC .gz inputs of a run to '
                                                  '%d MB' % (GZ_RUN_LIMIT >> 20) if run_cap else '') if gz else ''))
            chunks.append(b)
    if run_cap:
        GZ_RUN_BYTES[0] += total
    return b''.join(chunks).decode('utf-8', errors='replace')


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


INCLUDE_BUDGET = 64 * 1024 * 1024
INCLUDE_MAX_COUNT = 20000           # include directives processed per run (fan-out of empty files)
DEADLINE = [None]                   # wall-clock deadline (time.time()) for the whole run, set by the CLI


class InputBudget(Exception):
    """A per-run input budget (time, size, include count) was exceeded."""


def check_deadline(what='parsing'):
    if DEADLINE[0] is not None and time.time() > DEADLINE[0]:
        raise InputBudget('time limit exceeded while %s (--time-limit)' % what)


_INLINE_COND = ('ifdef', 'ifndef', 'elsif', 'else', 'endif')


class Preprocessor:
    def __init__(self, defines=None, incdirs=None, warn=None):
        self.defines = {}
        for k, v in (defines or {}).items():
            self.defines[k] = (None, '' if v is None else str(v))
        self.incdirs = list(incdirs or [])
        self.warn = warn or (lambda m: None)
        self._depth = 0
        self._bytes = 0             # total included text (recursive include bombs)
        self._nincl = 0
        self.macro_defaults = {}    # macro -> {param: default text}

    def process_file(self, path):
        return self.process(strip_comments(read_text(path)), os.path.dirname(os.path.abspath(path)))

    def _find_include(self, name, curdir):
        for d in [curdir] + self.incdirs:
            p = os.path.join(d, name)
            if not is_allowed(p):           # outside --allow-root: not even looked at (no existence oracle)
                continue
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
                            params, defaults = [], {}
                            for p in m2.group(2)[1:-1].split(','):
                                nm, _, dv = p.partition('=')
                                params.append(nm.strip())
                                if _:
                                    defaults[nm.strip()] = dv.strip()
                            self.macro_defaults[m2.group(1)] = defaults
                        self.defines[m2.group(1)] = (params, m2.group(3).strip())
                elif d == 'undef':
                    self.defines.pop(arg, None)
                elif d == 'undefineall':
                    self.defines.clear()
                elif d == 'include':
                    mm = re.search(r'["<]([^">]+)[">]', rest)
                    p = self._find_include(mm.group(1), curdir) if mm else None
                    if p:
                        self._nincl += 1
                        check_deadline('preprocessing includes')
                        try:
                            check_allowed(p)
                        except InputBudget as e:
                            self.warn('include: %s; skipped' % e)
                            out.append('')
                            continue
                    if p and self._nincl > INCLUDE_MAX_COUNT:
                        if self._nincl == INCLUDE_MAX_COUNT + 1:
                            self.warn('include: more than %d include directives; the rest are skipped'
                                      % INCLUDE_MAX_COUNT)
                        out.append('')
                        continue
                    if p and self._bytes > INCLUDE_BUDGET:
                        self.warn('include: total included text exceeds %d MB; %s skipped (recursive include?)'
                                  % (INCLUDE_BUDGET >> 20, rest))
                        out.append('')
                        continue
                    if p and self._depth >= 32:
                        self.warn('include: nesting deeper than 32 at %s (recursive include?); skipped' % rest)
                        out.append('')
                        continue
                    if p:
                        self._bytes += max(1024, os.path.getsize(p))
                        self._depth += 1
                        # included text on the include line, so line numbers of this file stay right
                        out.append(self.process(strip_comments(read_text(p)), os.path.dirname(p)).replace('\n', ' '))
                        self._depth -= 1
                        continue
                    if ALLOWED_ROOTS:           # the same message whether it is missing or outside the roots
                        self.warn('include: %s: not found or not allowed (outside the allowed directories, '
                                  '--allow-root); skipped' % rest.strip())
                    else:
                        self.warn('include not found: %s' % rest)
                elif d in ('celldefine', 'endcelldefine'):
                    out.append('`' + d)
                    continue
                out.append('')
                continue
            if not active:
                out.append('')
                continue
            extra = 0
            if '`' in line:
                # a macro call whose argument list continues on the next lines: join them (blank lines keep
                # the line numbers of what follows)
                while i < n and extra < 200 and self._open_call(line):
                    line = line + ' ' + lines[i]
                    i += 1
                    extra += 1
                line = self.expand(line)
            out.append(line)
            out.extend([''] * extra)
        return '\n'.join(out)

    def _open_call(self, line):
        """True if a parameterised macro call on this line has an unclosed argument list."""
        for m in re.finditer(r'`(\w+)\s*\(', line):
            d = self.defines.get(m.group(1))
            if d is None or d[0] is None:
                continue
            dep = 0
            for c in line[m.end() - 1:]:
                if c in '([{':
                    dep += 1
                elif c in ')]}':
                    dep -= 1
                    if dep == 0:
                        break
            if dep > 0:
                return True
        return False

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
                        dfl = self.macro_defaults.get(name, {})
                        vals = {}
                        for q, p in enumerate(params):
                            a = args[q].strip() if q < len(args) else ''
                            vals[p] = a if a or p not in dfl else dfl[p]
                        if vals:
                            rx = re.compile(r'\b(%s)\b' % '|'.join(re.escape(p) for p in vals if p))
                            b = rx.sub(lambda mm: vals[mm.group(1)], b) if rx.pattern != r'\b()\b' else b
                        res.append(b.replace('``', ''))
                    else:
                        res.append(body)
                else:
                    res.append(body)
                changed = True
            elif name in ('__FILE__', '__LINE__'):
                res.append('0')
            elif name in _INLINE_COND:
                res.append(m.group(0))      # conditional inside a macro body: resolved below
            else:
                changed = True   # unknown macro: drop it
        res.append(line[pos:])
        out = ''.join(res)
        out = self.expand(out, depth + 1) if changed else out
        if depth == 0 and '`' in out:
            out = self._inline_cond(out)
        return out

    def _inline_cond(self, text):
        """Evaluate `ifdef/`ifndef/`elsif/`else/`endif that came out of a macro body (all on one line)."""
        if not re.search(r'`(?:ifn?def|elsif|else|endif)\b', text):
            return text
        out, stack, active, pos = [], [], True, 0
        for m in re.finditer(r'`(ifdef|ifndef|elsif)\s+(\w+)|`(else|endif)\b', text):
            if active:
                out.append(text[pos:m.start()])
            pos = m.end()
            d = m.group(1) or m.group(3)
            if d in ('ifdef', 'ifndef'):
                cond = (m.group(2) in self.defines) == (d == 'ifdef')
                stack.append([active, active and cond, cond])
                active = active and cond
            elif d == 'elsif' and stack:
                parent, _, taken = stack[-1]
                cond = m.group(2) in self.defines
                stack[-1] = [parent, parent and not taken and cond, taken or cond]
                active = stack[-1][1]
            elif d == 'else' and stack:
                parent, _, taken = stack[-1]
                stack[-1] = [parent, parent and not taken, True]
                active = stack[-1][1]
            elif d == 'endif' and stack:
                active = stack.pop()[0]
        if active:
            out.append(text[pos:])
        return ''.join(out)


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
    return _strip_attributes(toks) if '(*' in text or '( *' in text else toks


def _strip_attributes(toks):
    """Drop attribute instances `(* name = value, ... *)`; `@(*)` / `@( * )` are kept."""
    out = []
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if t[1] == '(' and t[0] == 'op' and i + 2 < n and toks[i + 1][1] == '*' and toks[i + 2][1] != ')' and \
                not (out and out[-1][1] == '@'):
            j = i + 2
            while j + 1 < n and not (toks[j][1] == '*' and toks[j + 1][1] == ')'):
                j += 1
            if j + 1 < n:
                i = j + 2
                continue
        out.append(t)
        i += 1
    return out


_NUM_RE = re.compile(r"^(\d[\d_]*)?'[sS]?([bBoOdDhH])([0-9a-fA-FxXzZ?_]+)$")


def parse_number(s):
    """Return (value, width or None)."""
    s = s.replace('_', '')
    m = _NUM_RE.match(s)
    if m:
        width = int(m.group(1)) if m.group(1) else None
        base = {'b': 2, 'o': 8, 'd': 10, 'h': 16}[m.group(2).lower()]
        digits = re.sub(r'[xXzZ?]', '0', m.group(3))
        if len(digits) * 4 > MAX_CONST_BITS + 64:
            raise ValueError('number literal too long')
        return int(digits, base), width
    if s.startswith("'") and len(s) == 2:
        return (1 if s[1] == '1' else 0), 1
    if len(s) > 20000:
        raise ValueError('number literal too long')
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


MAX_CONST_BITS = 65536      # constant values are limited to this many bits (hostile 2**4096**4096 ...)


def _big(v):
    if isinstance(v, int) and v.bit_length() > MAX_CONST_BITS:
        raise ConstError('constant too large (more than %d bits)' % MAX_CONST_BITS)
    return v


def _apply(op, a, b):
    if isinstance(a, int) and isinstance(b, int):
        return _big(_apply0(op, a, b))
    return _apply0(op, a, b)


def _apply0(op, a, b):
    if op == '+': return a + b
    if op == '-': return a - b
    if op == '*':
        if isinstance(a, int) and isinstance(b, int) and a.bit_length() + b.bit_length() > MAX_CONST_BITS + 1:
            raise ConstError('constant too large (more than %d bits)' % MAX_CONST_BITS)
        return a * b
    if op == '/': return a // b if b else 0
    if op == '%': return a % b if b else 0
    if op == '**':
        if abs(a) > 1 and (b > 4096 or b < 0):
            raise ConstError('exponent too large')
        if abs(a) > 1 and abs(a).bit_length() * b > MAX_CONST_BITS + b:
            raise ConstError('constant too large (more than %d bits)' % MAX_CONST_BITS)
        return a ** b if b >= 0 else 0
    if op in ('<<', '<<<'):
        if b > 65536 or (a and a.bit_length() + b > MAX_CONST_BITS):
            raise ConstError('shift too large')
        return a << b if b >= 0 else 0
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
FUNCDEFS = {}       # package or module name -> {function name: ([arg names], body tokens)}
VAR_WIDTH = {'integer': 32, 'int': 32, 'shortint': 16, 'longint': 64, 'byte': 8, 'time': 64}


class PkgLookup:
    """const_eval lookup inside package `pkg` (carries ctx for $bits / constant functions)."""
    __slots__ = ('ctx', 'busy')

    def __init__(self, pkg, busy=None):
        self.ctx = pkg
        self.busy = busy

    def __call__(self, name):
        return pkg_value(name, self.ctx, self.busy)


PKG_WORK = [0, 65536]           # package entries scanned by pkg_value (deadline check cadence)


def pkg_value(name, pkg=None, _busy=None):
    """Value of a package constant: 'pkg::NAME', or a bare NAME searched in pkg then in all packages."""
    if '::' in name:
        pkg, name = name.split('::', 1)
    PKG_WORK[0] += 1 + len(PACKAGES)
    if PKG_WORK[0] > PKG_WORK[1]:
        PKG_WORK[1] = PKG_WORK[0] + 65536
        check_deadline('looking up package constants')      # cooperative stop (no SIGALRM needed)
    first = PACKAGES.get(pkg)
    busy = _busy or set()
    for tab in ([first] if first is not None else []) + [t for k, t in PACKAGES.items() if k != pkg and name in t]:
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
                r = const_eval(v, PkgLookup(owner, busy))
            except (ConstError, ZeroDivisionError, ValueError, OverflowError):
                return None
            tab[name] = r
            return r
    return None


SYS_TYPE_FUNCS = {'$bits', '$size', '$high', '$low', '$left', '$right', '$dimensions', '$__vlen', '$__vhigh',
                  '$__vlow', '$__vleft', '$__vright'}
BITS_HOOK = [None]   # set by the elaborator: f(func, arg tokens, ctx) -> int or None
FUNC_HOOK = [None]   # set by the elaborator: constant user function call f(name, [int args], ctx) -> int or None


def str_value(v):
    """Integer value of a string literal (8 bits per character, as Verilog compares strings)."""
    b = v[1:-1].encode('latin-1', 'replace')[:64]
    return int.from_bytes(b, 'big') if b else 0


def range_bits(lo, hi):
    """Bits needed for an integer range lo..hi (signed if lo < 0)."""
    lo, hi = min(lo, hi), max(lo, hi)
    if lo >= 0:
        return max(1, int(hi).bit_length())
    return max(int(hi).bit_length(), int(-lo - 1).bit_length()) + 1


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
            val = parse_number(v)[0]
            return cast(val, int(v) if v.isdigit() else None)
        if k == 'str':
            return cast(str_value(v), None)
        if k in ID_KINDS:
            if v in ('$clog2', '$unsigned', '$signed', '$__rbits', '$__pow'):
                expect('(')
                x = ternary()
                y = None
                if peek() == ',':
                    pos[0] += 1
                    y = ternary()
                expect(')')
                if v == '$clog2':
                    return max(0, int(x - 1).bit_length())
                if v == '$__rbits':             # bits of an integer range x..y (VHDL `range x to y`)
                    return range_bits(x, y if y is not None else x)
                if v == '$__pow':
                    return _apply('**', x, y)
                return cast(x, None)
            if v in SYS_TYPE_FUNCS:              # $bits/$size/... of a type or signal (needs the elaborator)
                if peek() != '(':
                    raise ConstError(v)
                e = match_close(toks, pos[0])
                inner = toks[pos[0] + 1:e]
                pos[0] = e + 1
                hook = BITS_HOOK[0]
                r = hook(v, inner, getattr(lookup, 'ctx', None)) if hook else None
                if r is None:
                    raise ConstError('cannot evaluate %s' % v)
                return r
            if pos[0] + 1 < n and toks[pos[0]][1] == '::':      # pkg::NAME
                v = v + '::' + toks[pos[0] + 1][1]
                pos[0] += 2
            if v in ('signed', 'unsigned') or (peek() == "'" and pos[0] + 1 < n and toks[pos[0] + 1][1] == '('):
                if peek() == "'":                  # type_t'(x), signed'(x)
                    pos[0] += 1
                    return unary()
            if pos[0] < n and toks[pos[0]][1] == '(' and FUNC_HOOK[0] is not None:
                e = match_close(toks, pos[0])
                args = [const_eval(a, lookup) for a in split_top(toks[pos[0] + 1:e], ',') if a]
                r = FUNC_HOOK[0](v, args, getattr(lookup, 'ctx', None))
                if r is None:
                    raise ConstError('function ' + v)
                pos[0] = e + 1
                return r
            val = lookup(v)
            if val is None:
                val = pkg_value(v)
            if val is None:
                raise ConstError('unknown ' + v)
            return val
        raise ConstError('bad token ' + v)

    def cast(val, width):
        """N'(expr) width cast after a literal."""
        if pos[0] + 1 < n and toks[pos[0]][1] == "'" and toks[pos[0] + 1][1] == '(':
            pos[0] += 1
            x = unary()
            if width is not None and 0 < width <= 4096:
                return x & ((1 << width) - 1)
            return x
        return val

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

class SignedDims(list):
    """Packed dimension list of a type declared `signed` (or a signed integer atom)."""


_SIGNED_ATOMS = {'int', 'integer', 'shortint', 'longint', 'byte'}


def parse_data_type(toks, j=0):
    """Parse the data type of a declaration starting at toks[j].

    Returns (spec, j_name, is_var, had_type).  spec is None (plain 1-bit, no packed dims) or
    ('t', base, dims): dims = packed range token lists, outermost first; base is None (logic/bit/reg/wire),
    ('atom', width) (int, byte, ...), ('user', pkg or None, name), ('struct', [(member spec, count)], is_union)
    or ('enum', base spec or None, member tokens).  Widths are computed at elaboration (they may use parameters)."""
    n = len(toks)
    base, dims, is_var, had = None, [], False, False
    sgn = None
    while j < n:
        k, v, _ = toks[j]
        if k == 'id' and v in ('signed', 'unsigned') and base is None or (k == 'id' and v in ('signed', 'unsigned')
                                                                         and base[0] == 'atom'):
            sgn = v == 'signed'
            had = True
            j += 1
        elif k == 'id' and (v in NET_KW or v in TYPE_MODS):
            had = True
            j += 1
        elif k == 'id' and v in VAR_KW:
            had = True
            if v in VAR_WIDTH:
                base = ('atom', VAR_WIDTH[v])
                if v in _SIGNED_ATOMS and sgn is None:
                    sgn = True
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
    if sgn and (base is None or base[0] == 'atom'):
        dims = SignedDims(dims)
    spec = ('t', base, dims) if (base is not None or dims) else None
    return spec, j, is_var, had


def _parse_members(toks):
    """Members of a struct/union body: [(spec, [member names])], first member = most significant."""
    out = []
    for part in split_top(toks, ';'):
        if not part:
            continue
        spec, j, _, _ = parse_data_type(part)
        names = [q[0][1] for q in split_top(part[j:], ',') if q and q[0][0] in ID_KINDS]
        if names:
            out.append((spec, names))
    return out


def parse_typedef(st):
    """`typedef <type> name;` statement tokens (starting at 'typedef') -> (name, spec) or None (forward decl)."""
    spec, j, _, had = parse_data_type(st, 1)
    if j < len(st) and st[j][0] in ID_KINDS and (spec is not None or had):
        if j + 1 < len(st) and st[j + 1][1] == '[':
            # unpacked typedef (array type): ('arr', [unpacked dims], element spec)
            return st[j][1], ('arr', unpacked_dims(st, j + 1)[0], spec or ('t', None, []))
        return st[j][1], spec or ('t', None, [])
    return None


def param_name(lhs):
    """Name in a parameter declaration left-hand side (`int unsigned W`, `logic [3:0] A [N]`, `pkg::t X`)."""
    _, j, _, _ = parse_data_type(lhs)
    if j < len(lhs) and lhs[j][0] in ID_KINDS and lhs[j][1] not in KEYWORDS:
        return lhs[j][1]
    names = [t[1] for t in lhs if t[0] in ID_KINDS and t[1] not in KEYWORDS]
    return names[-1] if names else None


def unpacked_dims(toks, j):
    """Unpacked dimensions starting at toks[j] ('[' groups) -> ([range token lists], index after them).
    `[N]` (SV size form) is returned as `0 : N-1`."""
    dims = []
    n = len(toks)
    while j < n and toks[j][1] == '[':
        e = match_close(toks, j)
        inner = toks[j + 1:e]
        if inner and find_top(inner, (':', '+:', '-:')) < 0 and not (len(inner) == 1 and inner[0][1] in ('$', '*')):
            p0 = inner[0][2]
            inner = [('num', '0', p0), ('op', ':', p0), ('op', '(', p0)] + inner + \
                    [('op', ')', p0), ('op', '-', p0), ('num', '1', p0)]
        dims.append(inner)
        j = e + 1
    return dims, j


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

_INT_TYPES = {'int', 'integer', 'shortint', 'longint', 'byte', 'real', 'realtime', 'shortreal', 'time',
              'natural', 'positive'}


def sv_param_kind(decl, default):
    """Declared kind of an SV parameter (for checking -G values): from its type, else from its default."""
    words = [t[1] for t in decl if t[0] in ID_KINDS]
    if 'string' in words:
        return 'string'
    if any(w in _INT_TYPES for w in words):
        return 'int'
    if any(t[1] == '[' for t in decl) or any(w in ('logic', 'bit', 'reg') for w in words):
        return 'vector'
    if len(words) > 1:                       # user type (enum / typedef): leave open
        return None
    if default and all(t[0] == 'str' for t in default[:1]) and len(default) == 1:
        return 'string'
    return 'int' if default else None


def vhdl_param_kind(type_mark):
    """Declared kind of a VHDL generic from its type mark (lower case)."""
    t = (type_mark or '').lower().rsplit('.', 1)[-1]
    if t in ('integer', 'natural', 'positive', 'real', 'time'):
        return 'int'
    if t == 'boolean':
        return 'bool'
    if t in ('std_logic', 'std_ulogic', 'bit'):
        return 'bit'
    if t in ('std_logic_vector', 'std_ulogic_vector', 'bit_vector', 'unsigned', 'signed'):
        return 'vector'
    if t == 'string':
        return 'string'
    return 'enum' if t else None


class Module:
    def __init__(self, name, file, line, celldefine=False):
        self.name = name
        self.file = file
        self.line = line
        self.celldefine = celldefine
        self.port_order = []
        self.port_dir = {}
        self.header_params = []     # names, in order (for positional overrides)
        self.param_kinds = {}       # parameter/generic -> declared kind: int bool bit vector string enum (or absent)
        self.items = []
        self.functions = set()
        self.imports = []           # packages named in `import pkg::...;` (header or body)
        self.n_insts = 0
        self.has_logic = False
        self.is_iface = False       # SystemVerilog interface
        self.modports = {}          # interface: modport name -> {signal: direction}
        self.iface_ports = {}       # port name -> (interface type or None, modport or None, [unpacked dims])
        self.lang = 'verilog'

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
            elif k == 'id' and v == 'interface' and self.peek(1) != 'class':
                try:
                    self.parse_module('endinterface')
                except ParseError as e:
                    self.warn(str(e))
                    self.skip_to_kw('endinterface')
            elif k == 'id' and v in ('interface', 'program', 'class', 'config'):
                if v != 'interface':
                    self.warn('%s:%d: %s ... end%s skipped (not synthesizable structure)' % (
                        self.fname, self.line_of(pos), v, v))
                self.skip_to_kw('end' + v)
            elif k == 'id' and v in ('typedef', 'parameter', 'localparam'):
                # compilation-unit ($unit) items, e.g. from an `include`d header outside any module
                self._pkg_item(self.until(';'), '$unit', PACKAGES.setdefault('$unit', {}))
            elif k == 'id' and v in ('function', 'task'):
                fd = self._function(v)
                if fd:
                    FUNCDEFS.setdefault('$unit', {})[fd[0]] = fd[1:]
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
            if v in ('function', 'task'):
                fd = self._function(v)
                if fd:
                    FUNCDEFS.setdefault(pkg, {})[fd[0]] = fd[1:]
                continue
            if v in ('class', 'covergroup', 'property', 'sequence'):
                self.skip_to_kw('end' + v)
                continue
            self._pkg_item(self.until(';'), pkg, tab)
        self.i += 1
        if self.peek() == ':':
            self.i += 2

    def _pkg_item(self, st, pkg, tab):
        """One package / compilation-unit item: parameter, localparam, typedef (enum members)."""
        if not st:
            return
        head = st[0][1]
        if head in ('parameter', 'localparam'):
            body = [x for x in st[1:] if x[1] != 'type']
            for part in split_top(body, ','):
                eq = find_top(part, ('=',))
                if eq <= 0:
                    continue
                nm = param_name(part[:eq])
                if nm:
                    tab[nm] = part[eq + 1:]
        if head == 'typedef':
            td = parse_typedef(st)
            if td:
                TYPEDEFS.setdefault(pkg, {})[td[0]] = td[1]
        if head == 'typedef' and any(x[1] == 'enum' for x in st):
            k = next((q for q, x in enumerate(st) if x[1] == '{'), -1)
            if k < 0:
                return
            inner = st[k + 1:match_close(st, k)]
            val = 0
            for part in split_top(inner, ','):
                if not part:
                    continue
                eq = find_top(part, ('=',))
                if eq > 0:
                    try:
                        val = const_eval(part[eq + 1:], PkgLookup(pkg))
                    except (ConstError, ZeroDivisionError, ValueError):
                        pass
                tab[part[0][1]] = val
                val += 1

    def parse_module(self, endkw='endmodule'):
        start = self.next()
        line = self.line_of(start[2])
        while self.peek() in ('static', 'automatic'):
            self.i += 1
        name = self.next()[1]
        mod = Module(name, self.fname, line, self.celldefine)
        mod.is_iface = endkw == 'endinterface'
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
        mod.items = mod.items + self.parse_items(mod, {endkw})
        if self.peek() == endkw:
            self.i += 1
            self.skip_label()
        self.modules.append(mod)

    @staticmethod
    def _import(toks, mod):
        for q, t in enumerate(toks):
            if t[1] == '::' and q > 0 and toks[q - 1][0] in ID_KINDS and toks[q - 1][1] not in mod.imports:
                mod.imports.append(toks[q - 1][1])

    def _param_decl(self, toks, mod, header=False, local=False, items=None):
        is_type = any(t[1] == 'type' for t in toks[:find_top(toks, ('=',))] if t[0] == 'id') \
            if find_top(toks, ('=',)) >= 0 else any(t[1] == 'type' and t[0] == 'id' for t in toks)
        toks = [t for t in toks if t[1] not in ('parameter', 'localparam', 'type')]
        if not toks:
            return
        if is_type:                 # parameter type T = logic [7:0]
            eq = find_top(toks, ('=',))
            lhs = toks[:eq] if eq >= 0 else toks
            names = [t[1] for t in lhs if t[0] in ID_KINDS and t[1] not in KEYWORDS]
            if not names:
                return
            it = ('ptype', names[-1], toks[eq + 1:] if eq >= 0 else [], local)
            if header:
                mod.header_params.append(names[-1])
                mod.items.append(it)
            elif items is not None:
                items.append(it)
            return
        eq = find_top(toks, ('=',))
        if eq < 0:          # SV header parameter without a default (`parameter int unsigned N`): value must come
            eq = len(toks)  # from the instantiation, positional or named - keep the name so the override applies
        pname = param_name(toks[:eq])
        if not pname:
            return
        it = ('param', pname, toks[eq + 1:], local)
        mod.param_kinds[pname] = sv_param_kind(toks[:eq], toks[eq + 1:])
        if header:
            mod.header_params.append(pname)
            mod.items.append(it)
        elif items is not None:
            items.append(it)

    def _port_list(self, toks, mod):
        parts = split_top(toks)
        ansi = any(t[1] in DIRECTIONS for p in parts for t in p[:3]) or \
            any(p and (p[0][1] == 'interface' or (len(p) > 3 and p[1][1] == '.' and p[0][0] in ID_KINDS and
                                                  p[2][0] in ID_KINDS and p[3][0] in ID_KINDS)) for p in parts)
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
            # interface port: [ifname|interface] ['.' modport] name [unpacked dims]
            if j < len(p) and (p[j][1] == 'interface' or (
                    j + 2 < len(p) and p[j + 1][1] == '.' and p[j][1] not in KEYWORDS)):
                itype = None if p[j][1] == 'interface' else p[j][1]
                q = j + 1
                mp = None
                if q + 1 < len(p) and p[q][1] == '.':
                    mp = p[q + 1][1]
                    q += 2
                if q < len(p) and p[q][0] in ID_KINDS:
                    name = p[q][1]
                    ud, _ = unpacked_dims(p, q + 1)
                    mod.port_order.append(name)
                    mod.iface_ports[name] = (itype, mp, ud)
                continue
            rng, j, _, had = parse_data_type(p, j)
            had_type = had_type or had
            if j >= len(p):
                continue
            name = p[j][1]
            if had_type:
                cur_rng = rng
            unpacked = unpacked_dims(p, j + 1)[0] if j + 1 < len(p) and p[j + 1][1] == '[' else False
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
            fd = self._function(v)
            if fd:
                mod.functions.add(fd[0])
                FUNCDEFS.setdefault(mod.name, {})[fd[0]] = fd[1:]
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
            self._gen_case(mod, items, line)
        elif v == 'modport':
            self.i += 1
            self._modport(mod, self.until(';'))
        elif k == 'id' and v in ('struct', 'union', 'enum'):
            self._decl(mod, items, self.until(';'), None, line)       # anonymous struct/enum variable
        elif v == 'typedef':
            td = parse_typedef(self.until(';'))
            if td:
                items.append(('typedef', td[0], td[1], line))
        elif v == 'import':
            self._import(self.until(';'), mod)
        elif v in ('export', 'timeunit', 'timeprecision', 'defparam', 'bind',
                   'default', 'let', 'alias', 'nettype', 'clocking'):
            if v == 'defparam':
                self.warn('%s:%d: defparam ignored' % (self.fname, line))
            self.until(';')
        elif v in ('assert', 'assume', 'cover', 'restrict', 'property', 'sequence', 'covergroup', 'checker'):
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
        """Skip a concurrent assertion: `assert|assume|cover [property|final|#0] (...) [action] [else action]`.
        The action blocks may be `begin ... end` without a semicolon, so `until(';')` would eat the next item."""
        t, n = self.toks, self.n
        i = self.i + 1
        while i < n and t[i][1] in ('property', 'final', 'sequence', 'strong', 'weak', '#', '0'):
            i += 1
        if i < n and t[i][1] == '(':
            i = match_close(t, i) + 1
            if i < n and t[i][1] == ';':
                self.i = i + 1
                return
            if i < n and t[i][1] != 'else':
                i = stmt_end(t, i)
            if i < n and t[i][1] == 'else':
                i = stmt_end(t, i + 1)
            self.i = min(i, n)
            return
        self.until(';')

    def _decl(self, mod, items, toks, direction, line):
        rng, j, is_var, _ = parse_data_type(toks)
        for part in split_top(toks[j:]):
            if not part or part[0][0] not in ID_KINDS:
                continue
            name = part[0][1]
            unpacked = unpacked_dims(part, 1)[0] if len(part) > 1 and part[1][1] == '[' else False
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
        body = self._hoist_locals(mod, items, body, line, kind)
        items.append(('always', kind, sens, body, line))
        mod.has_logic = True

    _DECL_START = NET_KW | VAR_KW | {'automatic', 'static', 'const'}

    def _hoist_locals(self, mod, items, body, line, kind):
        """Variables declared inside the begin...end blocks of an always block get their declared width: they
        become nets of the module (renamed `<block>_<name>` when the name is already used), the declaration is
        removed (an initialiser becomes an assignment).  Returns a ProcBody whose .vars are the blocking
        temporaries (block locals, and in a clocked block every target of `=`), .visible those of them that are
        module signals (read elsewhere: still registers)."""
        n = len(body)
        if n < 3:
            return body
        used = mod.__dict__.setdefault('_local_used', set())
        declared = {it[1] for it in items if it[0] in ('net', 'excl')} | set(mod.port_dir)
        out = []
        stack = []                      # [(label, {old: new})] per open begin
        locals_ = []
        i = 0
        start = True
        while i < n:
            k, v, ln = body[i]
            if k == 'id' and v in ('begin', 'fork'):
                label = None
                j = i + 1
                if j + 1 < n and body[j][1] == ':' and body[j + 1][0] in ID_KINDS:
                    label = body[j + 1][1]
                    out += body[i:j + 2]
                    i = j + 2
                else:
                    out.append(body[i])
                    i += 1
                stack.append((label, {}))
                start = True
                continue
            if k == 'id' and v in ('end', 'join', 'join_any', 'join_none'):
                if stack:
                    stack.pop()
                out.append(body[i])
                i += 1
                start = True
                continue
            if start and stack and k in ID_KINDS and (
                    v in self._DECL_START or (k == 'id' and v not in KEYWORDS and i + 1 < n and
                                              (body[i + 1][0] in ID_KINDS or body[i + 1][1] == '::') and
                                              body[i + 1][1] not in KEYWORDS)):
                e = i
                while e < n and body[e][1] != ';':
                    e += 1
                decl = body[i:e]
                spec, j, is_var, had = parse_data_type(decl)
                parts = [p for p in split_top(decl[j:]) if p and p[0][0] in ID_KINDS]
                if had and parts:
                    ren = stack[-1][1]
                    for part in parts:
                        nm = part[0][1]
                        new = nm
                        if nm in declared or nm in used:
                            new = '%s_%s' % (stack[-1][0] or 'blk%d' % ln, nm)
                            q = 1
                            while new in declared or new in used:
                                q += 1
                                new = '%s_%s%d' % (stack[-1][0] or 'blk%d' % ln, nm, q)
                        used.add(new)
                        ren[nm] = new
                        locals_.append(new)
                        unpacked = unpacked_dims(part, 1)[0] if len(part) > 1 and part[1][1] == '[' else False
                        items.append(('net', new, spec, unpacked, ln))
                        eq = find_top(part, ('=',))
                        if eq > 0:
                            out += [('id', new, ln), ('op', '=', ln)] + self._ren(part[eq + 1:], stack) + \
                                [('op', ';', ln)]
                    i = e + 1
                    start = True
                    continue
            if k in ID_KINDS and not (out and out[-1][1] in ('.', '::')):
                for _, ren in reversed(stack):
                    if v in ren:
                        out.append((k, ren[v], ln))
                        break
                else:
                    out.append(body[i])
            else:
                out.append(body[i])
            start = v in (';',) or (k == 'id' and v in ('else', 'do'))
            i += 1
        blocking = []
        if kind == 'ff':
            for q, t in enumerate(out):
                if t[1] == '=' and t[0] == 'op' and q > 0:
                    b = q - 1                                   # target: id [ ... ] before '='
                    while b > 0 and out[b][1] == ']':
                        depth = 0
                        while b > 0:
                            if out[b][1] == ']':
                                depth += 1
                            elif out[b][1] == '[':
                                depth -= 1
                                if depth == 0:
                                    break
                            b -= 1
                        b -= 1
                    if b >= 0 and out[b][0] in ID_KINDS and (b == 0 or out[b - 1][1] in (';', 'begin', 'end', ')',
                                                                                        'else', ':')) \
                            and out[b][1] not in locals_ and out[b][1] not in blocking:
                        hdr = b > 0 and out[b - 1][1] == '(' or (b > 1 and out[b - 2][1] == 'for')
                        if not hdr:
                            blocking.append(out[b][1])
        if not locals_ and not blocking:
            return body
        res = ProcBody(out)
        res.vars = tuple(locals_ + blocking)
        res.visible = tuple(blocking)
        return res

    @staticmethod
    def _ren(toks, stack):
        out = []
        for t in toks:
            for _, ren in reversed(stack):
                if t[0] in ID_KINDS and t[1] in ren:
                    t = (t[0], ren[t[1]], t[2])
                    break
            out.append(t)
        return out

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
        if self.i + 2 < self.n and self.toks[self.i + 1][1] == ':' and \
                self.toks[self.i + 2][1] in ('assert', 'assume', 'cover', 'restrict'):
            self.i += 2                     # statement label of a concurrent assertion
            return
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
                items.append(('net', part[0][1], spec,
                              unpacked_dims(part, 1)[0] if len(part) > 1 and part[1][1] == '[' else False, line))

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

    def _function(self, kw):
        """function/task at self.i -> (name, [arg names], body tokens) and skip it; None if no name."""
        self.i += 1
        hdr = []
        while self.i < self.n and self.peek() not in (';', '('):
            hdr.append(self.next())
        ids = [t[1] for t in hdr if t[0] in ID_KINDS and t[1] not in KEYWORDS]
        args = []
        if self.peek() == '(':
            for part in split_top(self.group(), ','):
                nm = [t[1] for t in part[:find_top(part, ('=',)) if find_top(part, ('=',)) >= 0 else len(part)]
                      if t[0] in ID_KINDS and t[1] not in KEYWORDS]
                if nm:
                    args.append(nm[-1])
        if self.peek() == ';':
            self.i += 1
        start = self.i
        self.skip_to_kw('end' + kw)
        end = self.i - 1
        while end > start and self.toks[end][1] != 'end' + kw:
            end -= 1
        body = self.toks[start:end]
        if not ids:
            return None
        if not args:                    # old style: input a; input [3:0] b;
            k = 0
            while k < len(body) and body[k][1] in DIRECTIONS:
                st_end = k
                while st_end < len(body) and body[st_end][1] != ';':
                    st_end += 1
                nm = [t[1] for t in body[k:st_end] if t[0] in ID_KINDS and t[1] not in KEYWORDS]
                spec, j, _, _ = parse_data_type(body[k + 1:st_end])
                args += [q[0][1] for q in split_top(body[k + 1 + j:st_end], ',') if q and q[0][0] in ID_KINDS] \
                    if j < st_end - k - 1 else nm[-1:]
                k = st_end + 1
            body = body[k:]
        return ids[-1].split('.')[-1], args, body

    def _gen_case(self, mod, items, line):
        """generate case (expr) labels: block ... default: block endcase -> ('gencase', expr, arms, line);
        arms = [(label token lists or None for default, block label, items)]."""
        self.i += 1
        expr = self.group() if self.peek() == '(' else []
        arms = []
        while self.i < self.n and self.peek() != 'endcase':
            if self.peek() == 'default':
                self.i += 1
                if self.peek() == ':':
                    self.i += 1
                labels = None
            else:
                lab = self.until(':')
                labels = [x for x in split_top(lab, ',') if x]
            blabel, sub = self.parse_block(mod)
            arms.append((labels, blabel, sub))
        if self.peek() == 'endcase':
            self.i += 1
        items.append(('gencase', expr, arms, line))

    def _modport(self, mod, toks):
        """modport a (input x, output y), b (...);  -> mod.modports"""
        i = 0
        n = len(toks)
        while i < n:
            if toks[i][0] in ID_KINDS and i + 1 < n and toks[i + 1][1] == '(':
                name = toks[i][1]
                e = match_close(toks, i + 1)
                dirs = {}
                cur = 'inout'
                for t in toks[i + 2:e]:
                    if t[1] in DIRECTIONS or t[1] == 'ref':
                        cur = t[1]
                    elif t[1] in ('import', 'export', 'clocking'):
                        cur = None
                    elif t[0] in ID_KINDS and cur and t[1] not in KEYWORDS:
                        dirs[t[1]] = cur
                mod.modports[name] = dirs
                i = e + 1
            else:
                i += 1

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
    FUNCDEFS.clear()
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


FILELIST_MAX_DEPTH = 32
FILELIST_MAX_ENTRIES = 100000


def read_filelist(path, seen=None, expand_env=False, _depth=0):
    """Parse a simulator-style .f file. Returns (files, incdirs, defines).

    Environment variables ($VAR / ${VAR}) are expanded only with expand_env=True (`--expand-env`); a hostile
    file list could otherwise copy any variable of the calling process into the output.  `vhdl:` / `verilog:`
    / `sv:` prefixes are kept in front of the resolved path.  Nesting is limited to FILELIST_MAX_DEPTH."""
    files, incs, defs = [], [], {}
    seen = seen if seen is not None else set()
    ap = os.path.abspath(path)
    if ap in seen:
        return files, incs, defs
    if _depth >= FILELIST_MAX_DEPTH:
        raise ValueError('file lists nested deeper than %d at %s' % (FILELIST_MAX_DEPTH, os.path.basename(path)))
    seen.add(ap)
    base = os.path.dirname(ap)
    text = strip_comments(read_text(path))
    toks = text.split()
    if len(toks) > FILELIST_MAX_ENTRIES:
        raise ValueError('file list %s has more than %d entries' % (os.path.basename(path), FILELIST_MAX_ENTRIES))
    def ex(x):
        if not expand_env:
            return x
        y = os.path.expandvars(x)
        if y != x:
            SHOWN[y] = x
        return y

    def where(t):
        pre = ''
        for lang in ('vhdl:', 'verilog:', 'sv:'):
            if t.startswith(lang) and not os.path.exists(os.path.join(base, t)):
                pre, t = lang, t[len(lang):]
                break
        r = pre + (t if os.path.isabs(t) else os.path.join(base, t))
        if t in SHOWN:
            SHOWN[r] = pre + (SHOWN[t] if os.path.isabs(t) else os.path.join(shown(base), SHOWN[t]))
        return r

    i = 0
    while i < len(toks):
        t = ex(toks[i])
        if t.startswith('+incdir+'):
            for d in t[len('+incdir+'):].split('+'):
                if d:
                    incs.append(d if os.path.isabs(d) else os.path.join(base, d))
        elif t.startswith('+define+'):
            for d in t[len('+define+'):].split('+'):
                if d:
                    k, _, v = d.partition('=')
                    defs[k] = v
        elif t in ('-f', '-F', '-v', '-y'):
            if i + 1 >= len(toks):
                raise ValueError('%s at the end of file list %s has no argument' % (t, os.path.basename(path)))
            i += 1
            arg = ex(toks[i])
            if t in ('-f', '-F'):
                sub = arg if os.path.isabs(arg) else os.path.join(base, arg)
                if arg in SHOWN:
                    SHOWN[sub] = SHOWN[arg] if os.path.isabs(arg) else os.path.join(shown(base), SHOWN[arg])
                f2, i2, d2 = read_filelist(sub, seen, expand_env, _depth + 1)
                files += f2
                incs += i2
                defs.update(d2)
            elif t == '-v':
                files.append(where(arg))
        elif t.startswith('+libext+') or t.startswith('-') or t.startswith('+'):
            pass
        else:
            files.append(where(t))
        i += 1
    return files, incs, defs


_CASE_KW = ('case', 'casex', 'casez', 'randcase')


_LOOP_TYPES = {'int', 'integer', 'genvar', 'automatic', 'var', 'unsigned', 'signed', 'logic', 'bit', 'byte',
               'shortint', 'longint', 'reg'}
UNROLL_TOTAL = 1 << 18            # loop iterations unrolled per run (all blocks together)
UNROLL_TOTAL_TOKENS = 4000000      # tokens produced by unrolling per run
UNROLL_USED = [0]
UNROLL_TOKENS = [0]
UNROLL_MAX_ITER = 1024


def unroll_loops(toks, lookup, budget=200000, _depth=0):
    """Unroll `for (init; cond; step) body` loops with constant bounds inside a procedural block.

    -> (new tokens, [reasons for loops left as they are]).  The loop variable is replaced by its value in
    each copy of the body; nested loops are unrolled from the outside in.  A loop is left alone when its
    bounds do not evaluate, it runs more than UNROLL_MAX_ITER times, its body writes the loop variable or
    uses break / continue / disable / return, or the copies would exceed `budget` tokens."""
    out, why = [], []
    n = len(toks)
    i = 0
    while i < n:
        k, v, ln = toks[i]
        if not (k == 'id' and v == 'for' and i + 1 < n and toks[i + 1][1] == '('):
            out.append(toks[i])
            i += 1
            continue
        e = match_close(toks, i + 1)
        end = stmt_end(toks, e + 1)
        body = toks[e + 1:end]
        res = None
        if _depth < 16:
            res = _unroll_one(toks[i + 2:e], body, lookup, max(0, budget - len(out)), _depth, why)
        if res is None:
            out.extend(toks[i:end])
        else:
            out.extend(res)
        i = end
    return out, why


class _VarLookup:
    """const_eval lookup: the loop variable, else the enclosing lookup (keeps its .ctx for $high etc.)."""
    __slots__ = ('var', 'env', 'outer', 'ctx')

    def __init__(self, var, env, outer):
        self.var, self.env, self.outer = var, env, outer
        self.ctx = getattr(outer, 'ctx', None)

    def __call__(self, name):
        if name == self.var:
            return self.env['v']
        return self.outer(name)


def _unroll_one(header, body, lookup, budget, depth, why):
    parts = split_top(header, ';')
    if len(parts) != 3:
        why.append('loop header not understood')
        return None
    init, cond, step = parts
    while init and init[0][1] in _LOOP_TYPES:
        init = init[1:]
    if len(init) < 3 or init[0][0] not in ID_KINDS or init[1][1] != '=':
        why.append('loop initialisation not understood')
        return None
    var = init[0][1]
    if any(t[0] in ID_KINDS and t[1] in ('break', 'continue', 'disable', 'return') for t in body):
        why.append('loop body uses break/continue/disable/return')
        return None
    for j in range(len(body) - 1):
        if body[j][1] == var and body[j][0] in ID_KINDS and body[j + 1][1] in _ASSIGN_OPS | {'++', '--'} and \
                (j == 0 or body[j - 1][1] in (';', 'begin', 'end', ')')):
            why.append('loop body writes the loop variable %s' % var)
            return None
    env = {}
    lk = _VarLookup(var, env, lookup)

    try:
        env['v'] = const_eval(init[2:], lk)
    except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError, RecursionError,
            TypeError):
        why.append('loop start of %s is not constant' % var)
        return None
    if step and step[0][1] in ('++', '--') and len(step) == 2:
        step = step[1:] + step[:1]
    vals = []
    try:
        while True:
            if not len(vals) & 255:
                check_deadline('unrolling loops')
            if not isinstance(env['v'], int) or not const_eval(cond, lk):
                break
            vals.append(env['v'])
            if len(vals) > UNROLL_MAX_ITER:
                why.append('loop over %s runs more than %d iterations' % (var, UNROLL_MAX_ITER))
                return None
            if len(step) == 2 and step[0][1] == var and step[1][1] in ('++', '--'):
                env['v'] += 1 if step[1][1] == '++' else -1
            elif len(step) >= 3 and step[0][1] == var and step[1][1] in ('=', '+=', '-='):
                d = const_eval(step[2:], lk)
                env['v'] = d if step[1][1] == '=' else env['v'] + d if step[1][1] == '+=' else env['v'] - d
            else:
                why.append('loop step of %s not understood' % var)
                return None
    except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError, RecursionError,
            TypeError):
        why.append('loop bound of %s is not constant' % var)
        return None
    if len(vals) * (len(body) + 2) > budget:
        why.append('unrolled loop over %s would be too large' % var)
        return None
    res = [('id', 'begin', body[0][2] if body else 0)]
    for val in vals:
        copy = []
        for j, t in enumerate(body):
            if t[0] in ID_KINDS and t[1] == var and not (j and body[j - 1][1] in ('.', '::')):
                if val < 0:
                    copy += [('op', '(', t[2]), ('op', '-', t[2]), ('num', str(-val), t[2]), ('op', ')', t[2])]
                else:
                    copy.append(('num', str(val), t[2]))
            else:
                copy.append(t)
        check_deadline('unrolling loops')
        UNROLL_USED[0] += 1
        if UNROLL_USED[0] > UNROLL_TOTAL:
            why.append('the loop unrolling budget of the design (%d iterations) is used up' % UNROLL_TOTAL)
            return None
        sub, w2 = unroll_loops(copy, lookup, budget - len(res), depth + 1)
        if w2:          # an inner loop stays a loop: keep the whole nest as one loop (one conservative
            why.extend(w2)      # connection, through a hub), not one conservative copy per outer iteration
            return None
        res += sub
        if len(res) > budget:
            why.append('unrolled loop over %s would be too large' % var)
            return None
    res.append(('id', 'end', body[-1][2] if body else 0))
    UNROLL_TOKENS[0] += len(res)
    if UNROLL_TOKENS[0] > UNROLL_TOTAL_TOKENS:
        why.append('the loop unrolling budget of the design (%d tokens) is used up' % UNROLL_TOTAL_TOKENS)
        return None
    return res


def walk_procedural(toks):
    """Structured walk of a procedural statement.

    Returns [(lhs_toks, rhs_toks, op, conds, loop)] in statement order; conds = the condition / case-selector
    token lists that control the assignment (enclosing if / case / while); loop = token index of the
    outermost enclosing loop statement or None."""
    out = []
    n = len(toks)

    def skip_label(i):
        if i + 1 < n and toks[i][1] == ':' and toks[i + 1][0] in ID_KINDS:
            return i + 2
        return i

    def stmt(i, conds, depth, loop=None):
        if depth > 200:
            raise ParseError('procedural nesting too deep')
        while i < n and toks[i][1] in ('unique', 'priority', 'unique0', 'forever'):
            i += 1
        if i >= n:
            return n
        k, v, _ = toks[i]
        if k == 'id' and v in ('begin', 'fork'):
            i = skip_label(i + 1)
            while i < n and toks[i][1] not in ('end', 'join', 'join_any', 'join_none'):
                j = stmt(i, conds, depth + 1, loop)
                i = j if j > i else i + 1
            return skip_label(i + 1)
        if k == 'id' and v == 'if':
            c = []
            j = i + 1
            if j < n and toks[j][1] == '(':
                e = match_close(toks, j)
                c = toks[j + 1:e]
                j = e + 1
            cc = conds + [c]
            j = stmt(j, cc, depth + 1, loop)
            if j < n and toks[j][1] == 'else':
                j = stmt(j + 1, cc, depth + 1, loop)
            return j
        if k == 'id' and v in _CASE_KW:
            j = i + 1
            sel = []
            if j < n and toks[j][1] == '(':
                e = match_close(toks, j)
                sel = toks[j + 1:e]
                j = e + 1
            if j < n and toks[j][1] in ('inside', 'matches'):
                j += 1
            cc = conds + [sel]
            while j < n and toks[j][1] != 'endcase':
                if toks[j][1] == 'default':
                    j += 1
                    if j < n and toks[j][1] == ':':
                        j += 1
                else:
                    d = 0
                    while j < n:
                        kk, w, _ = toks[j]
                        if kk == 'op' and w in _OPEN:
                            d += 1
                        elif kk == 'op' and w in (')', ']', '}'):
                            d -= 1
                        elif kk == 'op' and w == ':' and d <= 0:
                            break
                        elif kk == 'id' and w == 'endcase':
                            break
                        j += 1
                    if j < n and toks[j][1] == ':':
                        j += 1
                    else:
                        break
                j2 = stmt(j, cc, depth + 1, loop)
                j = j2 if j2 > j else j + 1
            return j + 1
        if k == 'id' and v in ('for', 'while', 'repeat', 'foreach', 'wait'):
            j = i + 1
            c = []
            if j < n and toks[j][1] == '(':
                e = match_close(toks, j)
                c = toks[j + 1:e]
                j = e + 1
            return stmt(j, conds + ([c] if v in ('while', 'wait') else []), depth + 1,
                        loop if loop is not None else i)
        if k == 'op' and v in ('@', '#'):
            j = i + 1
            if j < n and toks[j][1] == '(':
                j = match_close(toks, j) + 1
            else:
                j += 1
            return stmt(j, conds, depth + 1, loop)
        if v == ';':
            return i + 1
        if k == 'id' and v in ('else', 'end', 'endcase', 'join'):
            return i + 1
        j = stmt_end(toks, i)
        st = toks[i:j - 1] if j - 1 < n and j > i and toks[j - 1][1] == ';' else toks[i:j]
        a = find_top(st, _ASSIGN_OPS)
        if a > 0:
            lhs, rhs, op = st[:a], st[a + 1:], st[a][1]
            if op != '=' and op != '<=':
                rhs = rhs + lhs
            if rhs and rhs[0][1] == '#':                 # intra-assignment delay
                rhs = rhs[2:] if len(rhs) > 1 and rhs[1][1] != '(' else rhs[match_close(rhs, 1) + 1:]
            out.append((lhs, rhs, op, conds, loop))
        return j

    i = 0
    while i < n:
        j = stmt(i, [], 0)
        i = j if j > i else i + 1
    return out

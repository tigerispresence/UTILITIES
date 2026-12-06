"""Bus-level schematic export (`export --format schematic`) for drawing tools (e.g. the visio MCP).

While the design is elaborated, every RTL construct is also translated into bus-level typed cells:
assign / port expressions become operator cells (ADD, SUB, MUL, CMP, EQ, AND, OR, XOR, NOT, BUF,
REDUCE, CONCAT, MUX, LOGIC), always / process blocks become registers (DFF, DFFR, DFFE, DFFRE, LATCH)
fed by MUX trees built from their if / case structure, and instances become INST cells (hierarchical
view) or are dissolved (--flatten).  Pins reference whole nets or a bit range of a net; constants are
pin attributes.  The JSON schema is documented in references/SCHEMATIC.md.
"""
import fnmatch
import re
from collections import defaultdict, deque

from . import vparse
from .vparse import ID_KINDS, KEYWORDS, match_close, find_top, split_top, stmt_end, parse_number

SCHEMA = 'rtlna-schematic/1'

_BIN = {'||': 1, '&&': 2, '|': 3, '^': 4, '~^': 4, '^~': 4, '&': 5, '==': 6, '!=': 6, '===': 6, '!==': 6,
        '==?': 6, '!=?': 6, '<': 7, '<=': 7, '>': 7, '>=': 7, 'inside': 7, '<<': 8, '>>': 8, '<<<': 8, '>>>': 8,
        '+': 9, '-': 9, '*': 10, '/': 10, '%': 10, '**': 11}
_OPTYPE = {'+': 'ADD', '-': 'SUB', '*': 'MUL', '/': 'LOGIC', '%': 'LOGIC', '**': 'LOGIC', '&': 'AND', '|': 'OR',
           '^': 'XOR', '~^': 'XNOR', '^~': 'XNOR', '&&': 'AND', '||': 'OR', '==': 'EQ', '!=': 'EQ', '===': 'EQ',
           '!==': 'EQ', '==?': 'EQ', '!=?': 'EQ', '<': 'CMP', '<=': 'CMP', '>': 'CMP', '>=': 'CMP', '<<': 'SHIFT',
           '>>': 'SHIFT', '<<<': 'SHIFT', '>>>': 'SHIFT', 'inside': 'LOGIC'}
_ONEBIT = {'&&', '||', '==', '!=', '===', '!==', '==?', '!=?', '<', '<=', '>', '>=', 'inside'}
GATE_TYPES = {'and': 'AND', 'nand': 'AND', 'or': 'OR', 'nor': 'OR', 'xor': 'XOR', 'xnor': 'XNOR', 'not': 'NOT',
              'buf': 'BUF', 'bufif0': 'BUF', 'bufif1': 'BUF', 'notif0': 'NOT', 'notif1': 'NOT'}


class Overflow(Exception):
    """The drawing hit --max-cells / the pin-bit budget: stop building the current block."""


def _guard(fn):
    def wrapped(self, *a, **k):
        if self.overflow:
            return None
        try:
            return fn(self, *a, **k)
        except Overflow:
            return None
    wrapped.__name__ = fn.__name__
    wrapped.__doc__ = fn.__doc__
    return wrapped


class SBits(list):
    """Bits (MSB first) of a signed value: widened by repeating the MSB."""


class Const:
    __slots__ = ('text', 'width')

    def __init__(self, text, width):
        self.text = text if text not in (None, '') else "'x"      # a constant always carries a value
        self.width = width


# ----------------------------------------------------------------------------- expression parser (SV tokens)

class _P:
    def __init__(self, toks):
        self.t = toks
        self.n = len(toks)
        self.i = 0
        self.depth = 0

    def peek(self):
        return self.t[self.i][1] if self.i < self.n else None

    def expr(self):
        self.depth += 1
        if self.depth > 150:
            raise ValueError('expression too deep')
        try:
            c = self.binary(1)
            if self.peek() == '?':
                self.i += 1
                a = self.expr()
                if self.peek() != ':':
                    raise ValueError('ternary')
                self.i += 1
                b = self.expr()
                return ('tern', c, a, b)
            return c
        finally:
            self.depth -= 1

    def binary(self, minp):
        left = self.unary()
        while True:
            op = self.peek()
            kind = self.t[self.i][0] if self.i < self.n else None
            p = _BIN.get(op) if kind in ('op', 'id') else None
            if p is None or p < minp or (kind == 'id' and op != 'inside'):
                return left
            self.i += 1
            if op == 'inside':
                if self.peek() == '{':
                    e = match_close(self.t, self.i)
                    right = ('set', self.t[self.i + 1:e])
                    self.i = e + 1
                else:
                    right = self.unary()
            else:
                right = self.binary(p if op == '**' else p + 1)
            left = ('bin', op, left, right)

    def unary(self):
        if self.i >= self.n:
            raise ValueError('eof')
        k, v, _ = self.t[self.i]
        if k == 'op' and v in ('+', '-', '!', '~', '&', '|', '^', '~&', '~|', '~^', '^~'):
            self.i += 1
            return ('un', v, self.unary())
        return self.primary()

    def primary(self):
        k, v, _ = self.t[self.i]
        start = self.i
        if k == 'op' and v == '(':
            e = match_close(self.t, self.i)
            inner = _P(self.t[self.i + 1:e])
            inner.depth = self.depth
            node = inner.expr()
            self.i = e + 1
            if self.peek() == "'" and self.i + 1 < self.n and self.t[self.i + 1][1] == '(':
                return self._cast(self.t[start:e + 1])
            return node
        if k == 'op' and v in ('{', "'{"):
            e = match_close(self.t, self.i)
            node = ('concat', self.t[self.i:e + 1])
            self.i = e + 1
            return node
        if k in ('num', 'str'):
            self.i += 1
            if self.peek() == "'" and self.i + 1 < self.n and self.t[self.i + 1][1] == '(':
                return self._cast(self.t[start:self.i])
            return ('num', v)
        if k in ID_KINDS:
            j = self.i + 1
            if j + 1 < self.n and self.t[j][1] == '::':
                j += 2
            if j < self.n and self.t[j][1] == "'" and j + 1 < self.n and self.t[j + 1][1] == '(':
                self.i = j
                return self._cast(self.t[start:j])
            if j < self.n and self.t[j][1] == '(' and (k == 'id'):
                e = match_close(self.t, j)
                args = [a for a in split_top(self.t[j + 1:e], ',') if a]
                self.i = e + 1
                return ('call', ''.join(t[1] for t in self.t[start:j]), args, self.t[start:e + 1])
            while j < self.n and (self.t[j][1] == '[' or (self.t[j][1] == '.' and j + 1 < self.n and
                                                          self.t[j + 1][0] in ID_KINDS)):
                j = match_close(self.t, j) + 1 if self.t[j][1] == '[' else j + 2
            self.i = j
            return ('ref', self.t[start:j])
        raise ValueError('unexpected %r' % v)

    def _cast(self, prefix):
        self.i += 1                         # the tick
        e = match_close(self.t, self.i)
        inner = _P(self.t[self.i + 1:e])
        node = inner.expr()
        self.i = e + 1
        return ('cast', prefix, node)


def parse_expr(toks):
    p = _P(list(toks))
    node = p.expr()
    if p.i != p.n:
        raise ValueError('trailing tokens')
    return node


# ----------------------------------------------------------------------------- procedural statement tree

def proc_tree(toks, i=0, n=None, depth=0):
    """Statement list -> [('asg', lhs, rhs, op) | ('if', cond, then, else) | ('case', sel, [(labels|None, stmts)])
    | ('loop', stmts)]"""
    n = len(toks) if n is None else n
    out = []
    while i < n:
        st, i = _stmt(toks, i, n, depth)
        if st is not None:
            out.append(st)
    return out


def _stmt(toks, i, n, depth):
    if depth > 120:
        raise ValueError('statements nested too deeply')
    while i < n and toks[i][1] in ('unique', 'priority', 'unique0', 'forever'):
        i += 1
    if i >= n:
        return None, n
    k, v, _ = toks[i]
    if k == 'id' and v in ('begin', 'fork'):
        j = stmt_end(toks, i)
        a = i + 1
        if a + 1 < n and toks[a][1] == ':':
            a += 2
        e = j - 1
        while e > a and toks[e][1] not in ('end', 'join', 'join_any', 'join_none'):
            e -= 1
        return ('block', proc_tree(toks, a, e, depth + 1)), j
    if k == 'id' and v == 'if':
        e = match_close(toks, i + 1)
        cond = toks[i + 2:e]
        then, j = _stmt(toks, e + 1, n, depth + 1)
        els = None
        if j < n and toks[j][1] == 'else':
            els, j = _stmt(toks, j + 1, n, depth + 1)
        return ('if', cond, _flat(then), _flat(els)), j
    if k == 'id' and v in ('case', 'casex', 'casez'):
        e = match_close(toks, i + 1)
        sel = toks[i + 2:e]
        j = e + 1
        if j < n and toks[j][1] in ('inside', 'matches'):
            j += 1
        arms = []
        while j < n and toks[j][1] != 'endcase':
            if toks[j][1] == 'default':
                j += 1
                if j < n and toks[j][1] == ':':
                    j += 1
                labels = None
            else:
                d, s0 = 0, j
                while j < n:
                    kk, w, _ = toks[j]
                    if kk == 'op' and w in ('(', '[', '{', "'{"):
                        d += 1
                    elif kk == 'op' and w in (')', ']', '}'):
                        d -= 1
                    elif kk == 'op' and w == ':' and d <= 0:
                        break
                    j += 1
                labels = [x for x in split_top(toks[s0:j], ',') if x]
                j += 1
            body, j2 = _stmt(toks, j, n, depth + 1)
            j = j2 if j2 > j else j + 1
            arms.append((labels, _flat(body)))
        return ('case', sel, arms), j + 1
    if k == 'id' and v in ('for', 'while', 'repeat', 'foreach'):
        j = i + 1
        head = []
        if j < n and toks[j][1] == '(':
            e = match_close(toks, j)
            head = toks[j + 1:e]
            j = e + 1
        body, j = _stmt(toks, j, n, depth + 1)
        return ('loop', _flat(body), head if v == 'for' else []), j
    if k == 'op' and v in ('@', '#'):
        j = i + 1
        j = match_close(toks, j) + 1 if j < n and toks[j][1] == '(' else j + 1
        return _stmt(toks, j, n, depth + 1)
    if v == ';' or (k == 'id' and v in ('else', 'end', 'endcase')):
        return None, i + 1
    j = stmt_end(toks, i)
    st = toks[i:j - 1] if toks[j - 1][1] == ';' else toks[i:j]
    a = find_top(st, vparse._ASSIGN_OPS)
    if a > 0:
        rhs = st[a + 1:]
        op = st[a][1]
        if op not in ('=', '<='):
            rhs = list(st[:a]) + [('op', op[:-1], 0)] + [('op', '(', 0)] + list(rhs) + [('op', ')', 0)]
            op = '='
        return ('asg', st[:a], rhs, op), j
    return None, j


def _flat(st):
    if st is None:
        return []
    if st[0] == 'block':
        return st[1]
    return [st]


# ----------------------------------------------------------------------------- builder

class Builder:
    """Collects bus-level cells during elaboration (Design calls the on_* hooks)."""

    _design = None

    def __init__(self, design):
        self.d = design
        Builder._design = design
        self.cells = []              # dicts: view, name, type, width, src, pins [(name, dir, bits|Const)], params
        self.temps = {}              # full temp net name -> (view, width, bits)
        self.scopes = []
        self.pin_bits = 0
        self.max_pin_bits = 1000000
        self.views = {}              # view path -> dict(module, file, line, lang)
        self.tmp_count = defaultdict(int)
        self.inst_ports = {}         # child view -> [(port, dir, bits)]
        self.max_cells = 200000
        self.overflow = False
        self._tfirst = {}            # first bit of a temp net -> its name
        self.renamed = {}            # temp bit -> target bit, after drive() retargeted the temp's driver

    # -- helpers
    @staticmethod
    def view_of(prefix):
        k = prefix.rfind('/')
        return prefix[:k] if k >= 0 else ''

    def add_cell(self, scope, typ, name, width, line, pins, params=None):
        if self.overflow:
            raise Overflow()
        if len(self.cells) >= self.max_cells:
            self.overflow = True
            raise Overflow()
        if not len(self.cells) & 1023:
            vparse.check_deadline('building the schematic')
        nb = 0
        for pn in pins:
            v = pn[2]
            nb += 1 if isinstance(v, Const) else len(v)
        self.pin_bits += nb
        if self.pin_bits > self.max_pin_bits:       # bit-level size of the drawing (wide buses x many cells)
            self.overflow = True
            raise Overflow()
        if not name.startswith(scope.prefix):
            name = scope.prefix + name
        self.cells.append(dict(view=self.view_of(scope.prefix), name=name, type=typ, width=width,
                               src='%s:%s' % (scope.module.file, line), pins=pins, params=params or {}))

    def temp(self, scope, width, hint='n'):
        if self.overflow:
            raise Overflow()
        view = self.view_of(scope.prefix)
        self.tmp_count[view] += 1
        name = '%s$%s%d' % (scope.prefix, hint, self.tmp_count[view])
        width = max(1, min(int(width), 4096))
        bits = [name] if width == 1 else ['%s[%d]' % (name, i) for i in range(width - 1, -1, -1)]
        self.temps[name] = (view, width, bits)
        self._tfirst[bits[0]] = name
        return bits

    def on_scope(self, scope):
        if self.overflow:
            return
        if len(self.scopes) >= self.max_cells:
            self.overflow = True
            return
        self.scopes.append((scope.prefix, scope.nets))     # light reference: the Scope itself may be freed

    def on_view(self, path, mod):
        self.views[path] = dict(module=mod.name, file=mod.file, line=mod.line, lang=getattr(mod, 'lang', 'verilog'))

    # -- expressions
    def emit(self, toks, scope, line, ctxw=None, subst=None):
        """Cells for expression tokens; returns result bits (MSB first) or a Const."""
        try:
            node = parse_expr(toks)
        except (ValueError, IndexError, vparse.ParseError, RecursionError):
            return self._opaque(toks, scope, line, ctxw, subst)
        try:
            return self._emit(node, scope, line, ctxw, subst)
        except RecursionError:
            return self._opaque(toks, scope, line, ctxw, subst)

    def _opaque(self, toks, scope, line, ctxw, subst):
        ins = self._sub(self.d.refs(toks, scope, []), subst)
        out = self.temp(scope, ctxw or 1)
        self.add_cell(scope, 'LOGIC', 'expr_L%s' % line, len(out), line,
                      [('I', 'in', ins), ('Y', 'out', out)], {'op': 'expression'})
        return out

    @staticmethod
    def _sub(bits, subst):
        if not subst:
            return bits
        out = []
        for b in bits:
            r = subst.get(b)
            if r is None:
                out.append(b)
            elif isinstance(r, Const):
                out.append('#0')
            else:
                out.append(r)
        return out

    def _width(self, x):
        return x.width if isinstance(x, Const) else len(x)

    def _emit(self, node, scope, line, ctxw, subst):
        r = self._emit0(node, scope, line, ctxw, subst)
        if node[0] == 'ref' and isinstance(r, list) and not isinstance(r, SBits) and \
                self.d.is_signed(node[1], scope):
            return SBits(r)
        return r

    @staticmethod
    def _genvars(scope):
        """Values of generate-loop indices (and generate-local constants) visible in scope."""
        out = {}
        s = scope
        while s is not None and s.parent is not None and s.parent.module is s.module:
            for k, v in s.env.items():
                if k not in out and isinstance(v, int) and not isinstance(v, bool):
                    out[k] = v
            s = s.parent
        return out

    def _ctext(self, toks, scope):
        """Constant text of tokens with generate indices replaced by their values (per-copy constants)."""
        gv = self._genvars(scope) if scope is not None else {}
        if not gv:
            return ''.join(t[1] for t in toks)
        out = []
        for j, t in enumerate(toks):
            if t[0] in ID_KINDS and t[1] in gv and not (j and toks[j - 1][1] in ('.', '::')):
                out.append(str(gv[t[1]]))
            else:
                out.append(t[1])
        return ''.join(out)

    def const_value(self, c, scope):
        """Evaluated value text of a Const (a literal as written, else the evaluated number), or None."""
        t = c.text
        try:
            parse_number(t)
            return t
        except (ValueError, TypeError, IndexError):
            pass
        if t in ("'x", "'z", "'0", "'1"):
            return t
        try:
            v = vparse.const_eval(vparse.tokenize(t), scope.lk)
        except Exception:                       # noqa: BLE001 - any failure: not evaluable
            return None
        if isinstance(v, bool):
            v = int(v)
        if isinstance(v, int):
            w = c.width if c.width and c.width < 4096 else max(1, v.bit_length())
            return "%d'd%d" % (w, v) if v >= 0 else '-%d' % -v
        return None

    def _emit0(self, node, scope, line, ctxw, subst):
        d = self.d
        k = node[0]
        if k == 'num':
            v = node[1]
            if v.startswith('"'):
                return Const(v, 8 * max(1, len(v) - 2))
            try:
                val, w = parse_number(v)
            except ValueError:
                val, w = 0, None
            return Const(v, w or 32)
        if k == 'ref':
            toks = node[1]
            w = d.wiring(toks, scope)
            if w is not None:
                if w and all(x.startswith('#') for x in w):
                    return Const(self._ctext(toks, scope), len(w))
                return self._sub(w, subst)
            idx = []
            bits = d.refs(toks, scope, [], idx)
            if not bits and not idx:
                try:
                    val = vparse.const_eval(toks, scope.lk)
                    return Const(self._ctext(toks, scope), max(1, int(val).bit_length()))
                except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError,
                        OverflowError, TypeError):
                    return Const(self._ctext(toks, scope), 1)
            if not idx:
                return self._sub(bits, subst)
            ew = self._elem_width(toks, scope, len(bits))
            out = self.temp(scope, ew, 'sel')
            self.add_cell(scope, 'MUX', 'sel_L%s' % line, ew, line,
                          [('A', 'in', self._sub(bits, subst)), ('S', 'in', self._sub(idx, subst)),
                           ('Y', 'out', out)], {'op': 'index', 'expr': ''.join(t[1] for t in toks)[:80]})
            return out
        if k == 'cast':
            inner = self._emit(node[2], scope, line, ctxw, subst)
            try:
                W = d._cast_width(node[1], scope)
            except Exception:           # noqa: BLE001 - any failure: keep the operand width
                W = None
            pre = node[1][0][1] if len(node[1]) == 1 else None
            if pre in ('signed', 'unsigned') and not isinstance(inner, Const):
                return SBits(inner) if pre == 'signed' else list(inner)
            if W is None or isinstance(inner, Const) or W <= 0 or W > 4096:
                return inner
            if len(inner) >= W:
                return inner[len(inner) - W:]
            if isinstance(inner, SBits) and inner:      # size cast keeps the signedness: sign extension
                return SBits([inner[0]] * (W - len(inner)) + list(inner))
            return ['#0'] * (W - len(inner)) + inner
        if k == 'concat':
            w = d.wiring(node[1], scope)
            if w is not None and not any(x.startswith('#') for x in w):
                return self._sub(w, subst)
            return self._concat(node[1], scope, line, subst)
        if k == 'un':
            op = node[1]
            a = self._emit(node[2], scope, line, ctxw, subst)
            if op == '+':
                return a
            if isinstance(a, Const):
                return Const(op + a.text, a.width)
            if op in ('&', '|', '^', '~&', '~|', '~^', '^~'):
                out = self.temp(scope, 1, 'red')
                self.add_cell(scope, 'REDUCE', 'reduce_L%s' % line, 1, line, [('A', 'in', a), ('Y', 'out', out)],
                              {'op': op})
                return out
            if op == '-':
                out = self.temp(scope, len(a))
                self.add_cell(scope, 'SUB', 'neg_L%s' % line, len(out), line,
                              [('A', 'in', Const('0', len(a))), ('B', 'in', a), ('Y', 'out', out)], {'op': 'neg'})
                return out
            out = self.temp(scope, 1 if op == '!' else len(a))
            self.add_cell(scope, 'NOT', 'not_L%s' % line, len(out), line, [('A', 'in', a), ('Y', 'out', out)],
                          {'op': op})
            return out
        if k == 'bin':
            op = node[1]
            # a function call of unknown result width takes the width of the other operand (or of the target)
            fa, fb = node[2][0] == 'call', node[3][0] == 'call'
            if fa and not fb and node[3][0] != 'set':
                b = self._emit(node[3], scope, line, None, subst)
                wb = None if isinstance(b, Const) else len(b)
                a = self._emit(node[2], scope, line, (ctxw if op not in _ONEBIT else None) or wb, subst)
            else:
                a = self._emit(node[2], scope, line, None, subst)
                if node[3][0] == 'set':
                    b = self.d.refs(node[3][1], scope, [])
                    b = self._sub(b, subst) if b else Const('{set}', 1)
                else:
                    wa = None if isinstance(a, Const) else len(a)
                    b = self._emit(node[3], scope, line,
                                   ((ctxw if op not in _ONEBIT else None) or wa) if fb else None, subst)
            if isinstance(a, Const) and isinstance(b, Const):
                c = Const('(%s%s%s)' % (a.text, op, b.text), 1 if op in _ONEBIT else max(a.width, b.width))
                v = self.const_value(c, scope)
                return Const(v, c.width) if v is not None else c
            if op in _ONEBIT:
                w = 1
            elif op in ('<<', '>>', '<<<', '>>>', '**'):
                w = self._width(a)
            else:
                ws = [len(x) for x in (a, b) if not isinstance(x, Const)]
                w = max(ws) if ws else 1
                if ctxw and op in ('+', '-', '*') and ctxw > w:
                    w = ctxw
            typ = _OPTYPE.get(op, 'LOGIC')
            out = self.temp(scope, w)
            params = {'op': op}
            self.add_cell(scope, typ, '%s_L%s' % (typ.lower(), line), len(out), line,
                          [('A', 'in', a), ('B', 'in', b), ('Y', 'out', out)], params)
            return out
        if k == 'tern':
            c = self._emit(node[1], scope, line, None, subst)
            if isinstance(c, Const):
                try:
                    cv = vparse.const_eval(vparse.tokenize(c.text), scope.lk)
                    return self._emit(node[2] if cv else node[3], scope, line, ctxw, subst)
                except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError,
                        OverflowError, TypeError):
                    pass
            a = self._emit(node[2], scope, line, ctxw, subst)
            b = self._emit(node[3], scope, line, ctxw, subst)
            ws = [len(x) for x in (a, b) if not isinstance(x, Const)]
            w = max(ws) if ws else (ctxw or max(self._width(a), self._width(b)))
            out = self.temp(scope, w, 'mux')
            self.add_cell(scope, 'MUX', 'mux_L%s' % line, len(out), line,
                          [('S', 'in', c), ('D0', 'in', b), ('D1', 'in', a), ('Y', 'out', out)], {'inputs': 2})
            return out
        if k == 'call':
            name, args = node[1], node[2]
            if name in vparse.SYS_TYPE_FUNCS or name in ('$clog2', '$unsigned', '$signed'):
                if name in ('$unsigned', '$signed') and args:
                    r = self._emit(parse_expr(args[0]), scope, line, ctxw, subst)
                    if isinstance(r, Const):
                        return r
                    return SBits(r) if name == '$signed' else list(r)
                try:
                    return Const(str(vparse.const_eval(node[3], scope.lk)), 32)
                except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError,
                        OverflowError, TypeError):
                    return Const(name, 32)
            ins = []
            for i, a in enumerate(args):
                r = self.emit(a, scope, line, None, subst)
                ins.append(('I%d' % i, 'in', r))
            try:
                val = vparse.const_eval(node[3], scope.lk)
                return Const(str(val), max(1, int(val).bit_length()))
            except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError,
                    OverflowError, TypeError, RecursionError):
                pass
            out = self.temp(scope, ctxw or 1, 'fn')
            prm = {'op': 'function', 'function': name}
            if not ctxw:
                prm['width_unknown'] = True         # result width not known from the context: drawn as 1 bit
            self.add_cell(scope, 'LOGIC', '%s_L%s' % (re.sub(r'\W', '_', name), line), len(out), line,
                          ins + [('Y', 'out', out)], prm)
            return out
        return self._opaque([], scope, line, ctxw, subst)

    def _concat(self, toks, scope, line, subst):
        inner = toks[1:-1]
        parts = split_top(inner)
        if len(parts) == 1 and parts[0] and parts[0][-1][1] == '}':
            p = parts[0]
            k = next((q for q, t in enumerate(p) if t[1] == '{'), -1)
            if k > 0:
                try:
                    rep = max(0, min(vparse.const_eval(p[:k], scope.lk), 4096))
                except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError):
                    rep = 1
                sub = self._concat(p[k:], scope, line, subst)
                sw = sub.width if isinstance(sub, Const) else len(sub)
                if sw * rep > (1 << 16):           # result wider than one vector may be: clipped
                    rep = max(1, (1 << 16) // max(1, sw))
                if isinstance(sub, Const):
                    return Const('{%d%s}' % (rep, sub.text if sub.text.startswith('{') else '{%s}' % sub.text),
                                 sub.width * rep)
                out = self.temp(scope, len(sub) * rep, 'cat')
                self.add_cell(scope, 'CONCAT', 'repl_L%s' % line, len(out), line,
                              [('I0', 'in', sub), ('Y', 'out', out)], {'repeat': rep})
                return out
        # assignment pattern '{field: value, default: value}: the keys are labels, not signals
        parts = [p[2:] if len(p) > 2 and p[1][1] == ':' and (p[0][0] in ID_KINDS or p[0][0] == 'num') else p
                 for p in parts]
        srcs = [self.emit(p, scope, line, None, subst) for p in parts if p]
        if all(isinstance(s, Const) for s in srcs):
            return Const('{' + ','.join(s.text for s in srcs) + '}', sum(s.width for s in srcs))
        w = sum(self._width(s) for s in srcs)
        out = self.temp(scope, w, 'cat')
        self.add_cell(scope, 'CONCAT', 'concat_L%s' % line, len(out), line,
                      [('I%d' % i, 'in', s) for i, s in enumerate(srcs)] + [('Y', 'out', out)])
        return out

    def _elem_width(self, toks, scope, total):
        name = toks[0][1]
        sc = scope.find(name)
        if sc is not None and sc.dims.get(name):
            a, b = sc.dims[name][0]
            size = abs(a - b) + 1
            if size and total % size == 0:
                return total // size
        return 1 if sc is None or name not in sc.dims else total

    # -- drive a target
    def drive(self, target_bits, src, scope, line, name='assign'):
        """Connect a value (bits / Const) to target bits: retarget the last temp output or add a BUF."""
        if not target_bits:
            return
        if not isinstance(src, Const) and src and self.cells:
            last = self.cells[-1]
            outs = [p for p in last['pins'] if p[1] == 'out']
            if outs and outs[0][2] == src and src[0] in self._tfirst:
                pins = [p if p is not outs[0] else (p[0], 'out', list(target_bits)) for p in last['pins']]
                last['pins'] = pins
                last['width'] = len(target_bits)
                last['name'] = '%s_L%s' % (last['type'].lower(), line)
                for x, y in zip(src, target_bits):          # other readers of the temp now read the target
                    self.renamed[x] = y
                self._drop_temp(src)
                return
        if isinstance(src, Const):
            v = self.const_value(src, scope)
            prm = {'value': v} if v is not None else {'value': "'x", 'value_unknown': True, 'expression': src.text}
            self.add_cell(scope, 'CONST', '%s_L%s' % (name, line), len(target_bits), line,
                          [('A', 'in', src), ('Y', 'out', list(target_bits))], prm)
            return
        self.add_cell(scope, 'BUF', '%s_L%s' % (name, line), len(target_bits), line,
                      [('A', 'in', src), ('Y', 'out', list(target_bits))])

    def _drop_temp(self, bits):
        name = self._tfirst.pop(bits[0], None)
        if name is not None:
            self.temps.pop(name, None)

    # -- hooks from the elaborator
    @_guard
    def on_assign(self, lhs, rhs, scope, line):
        if self.overflow:
            return
        tb = []
        self.d.refs(lhs, scope, tb)
        if not tb:
            return
        src = self.emit(rhs, scope, line, len(tb))
        self.drive(tb, src, scope, line)

    @_guard
    def on_gate(self, prim, name, pm, scope, line):
        typ = GATE_TYPES.get(prim, 'LOGIC')
        pins = [(p, 'out' if p in ('Y', 'O', 'Z') or (k == 0) else 'in', bits) for k, (p, bits) in
                enumerate(pm.items())]
        self.add_cell(scope, typ, scope.prefix + name, 1, line, pins, {'primitive': prim})

    @_guard
    def on_leaf(self, full, mtype, info, pm, scope, line):
        pins = [(p, 'out' if info.pin_dir.get(p) in ('output', 'inout') else 'in', bits) for p, bits in pm.items()]
        typ = {'flop': 'DFF', 'latch': 'LATCH', 'mux': 'MUX', 'inv': 'NOT', 'buf': 'BUF', 'icg': 'ICG'}.get(
            info.kind, 'CELL')
        self.add_cell(scope, typ, full, max([len(b) for _, _, b in pins] or [1]), line, pins,
                      {'cell': mtype, 'kind': info.kind, 'function': info.func or ''})

    @_guard
    def on_inst(self, full, mod, mtype, conns, scope, line):
        """Hierarchical instance: INST cell in the parent view; conns = [(port, dir, bits)]."""
        self.add_cell(scope, 'INST', full, 0, line, [(p, d, b) for p, d, b in conns],
                      {'module': mod.name, 'instance': full})

    @_guard
    def port_conn(self, port, direction, toks, scope, line, width):
        if not toks:
            return []
        if direction == 'input':
            return self.emit(toks, scope, line, width)
        bits = self.d.wiring(toks, scope)
        if bits is None:
            bits = self.d.refs(toks, scope, [])
        return bits

    # -- procedural blocks
    @_guard
    def on_always(self, it, scope, info):
        """info: dict(kind 'ff'|'comb'|'latch', clk bits, neg, resets bits, first_if, vars)"""
        _, kind, sens, body, line = it
        if self.overflow:
            return False
        try:
            tree = proc_tree(body)
        except (ValueError, IndexError, vparse.ParseError, RecursionError):
            return False
        pvars = set()
        for v in info.get('vars') or ():
            sc = scope.find(v)
            if sc is not None:
                pvars.add(v)
        env = {}                              # key -> value node
        keys = {}                             # key -> (target bits, lhs text)
        order = []
        reads_before = set()
        self._ctx = dict(keys=keys, blocking=set(), memo={}, assigned=defaultdict(set), scope=scope)
        try:
            env = self._run(tree, scope, env, keys, order, info, pvars, reads_before, line, 0)
        except (ValueError, IndexError, RecursionError):
            return False
        resets = info.get('resets') or []
        reset_cond = info.get('first_if') if resets else None
        for key in order:
            tb, text = keys[key]
            val = env.get(key)
            if val is None:
                continue
            if key in pvars and kind == 'ff' and key not in reads_before:
                continue                      # VHDL variable used as a temporary: no register
            self._make_storage(kind, key, tb, text, val, scope, line, info, reset_cond)
        return True

    def _run(self, stmts, scope, env, keys, order, info, pvars, reads_before, line, depth):
        if depth > 100:
            raise ValueError('too deep')
        for st in stmts:
            k = st[0]
            if k == 'asg':
                lhs, rhs, op = st[1], st[2], st[3]
                tb, idx = [], []
                self.d.refs(lhs, scope, tb, idx)
                if not tb:
                    continue
                key = lhs[0][1]                               # base variable name
                text = ''.join(t[1] for t in lhs)
                vnode = ('expr', rhs, dict(env) if self._ctx['blocking'] else None, idx, tb)
                if key in pvars:
                    used = self._reads(rhs, pvars)
                    for u in used:
                        if u not in env:
                            reads_before.add(u)
                sc = scope.find(key) if lhs[0][0] in ID_KINDS else None
                if sc is not None and key in sc.nets and key not in sc.mem:
                    full = [sc.prefix + x for x in sc.nets[key]]
                    if len(lhs) > 1 or idx or tb != full:      # part select / field / indexed write
                        vnode = ('part', tb, idx, vnode, env.get(key) or ('hold', key))
                else:                                         # not a plain variable: key on the target text
                    key, full = text, tb
                if key not in keys:
                    keys[key] = (full, key)
                    order.append(key)
                self._ctx['assigned'][key].update(tb)
                if op == '=':
                    self._ctx['blocking'].add(key)
                env = dict(env)
                env[key] = vnode
            elif k == 'if':
                cond = st[1]
                cv = self._const_cond(cond, scope)
                if cv is not None:                      # constant condition (generate index, `if (1)`)
                    env = self._run(st[2] if cv else st[3], scope, env, keys, order, info, pvars, reads_before,
                                    line, depth + 1)
                    continue
                for u in self._reads(cond, pvars):
                    if u not in env:
                        reads_before.add(u)
                a = self._run(st[2], scope, dict(env), keys, order, info, pvars, reads_before, line, depth + 1)
                b = self._run(st[3], scope, dict(env), keys, order, info, pvars, reads_before, line, depth + 1)
                new = dict(env)
                for key in set(a) | set(b):
                    va, vb = a.get(key), b.get(key)
                    if va is vb:
                        new[key] = va
                    else:
                        new[key] = ('mux', cond, va if va is not None else ('hold', key),
                                    vb if vb is not None else ('hold', key), dict(env))
                env = new
            elif k == 'case':
                sel = st[1]
                outs = []
                for labels, body in st[2]:
                    outs.append((labels, self._run(body, scope, dict(env), keys, order, info, pvars, reads_before,
                                                   line, depth + 1)))
                new = dict(env)
                allk = set()
                for _, e in outs:
                    allk |= set(e)
                has_default = any(lb is None for lb, _ in outs)
                for key in allk:
                    vals = [(lb, e.get(key, env.get(key)) or ('hold', key)) for lb, e in outs]
                    if not has_default:
                        vals.append((None, env.get(key) or ('hold', key)))
                    if all(v is vals[0][1] for _, v in vals):
                        new[key] = vals[0][1]
                    else:
                        new[key] = ('muxn', sel, vals, dict(env))
                env = new
            elif k == 'loop':
                if not self._ctx.get('loop_warned'):
                    self._ctx['loop_warned'] = True
                    self.d.warn('schematic: loop in the always/process block at %s:%s (instance %s) drawn as one '
                                'generic iteration; the loop variable is shown as a net' % (
                                    scope.module.file.split('/')[-1], line, scope.prefix.rstrip('/.') or '(top)'))
                self._loop_index(st[2] if len(st) > 2 else [], scope, line)
                env = self._run(st[1], scope, env, keys, order, info, pvars, reads_before, line, depth + 1)
            elif k == 'block':
                env = self._run(st[1], scope, env, keys, order, info, pvars, reads_before, line, depth + 1)
        return env

    def _loop_index(self, head, scope, line):
        """A loop drawn as one generic iteration: its index (not a declared signal) gets a driver cell, so the
        drawing has no undriven net."""
        if not head:
            return
        init = split_top(head, ';')[0]
        names = [t[1] for t in init if t[0] in ID_KINDS and t[1] not in KEYWORDS and t[1] not in
                 ('int', 'integer', 'genvar', 'automatic', 'unsigned', 'signed', 'logic', 'bit', 'byte', 'var')]
        if not names or scope.find(names[0]) is not None:
            return
        done = self.__dict__.setdefault('_loopvars', set())
        key = (scope.prefix, names[0])
        if key in done:
            return
        bits = self.d.refs([('id', names[0], 0)], scope, [])
        if bits:
            done.add(key)
            self.add_cell(scope, 'LOGIC', 'loop_index_%s_L%s' % (names[0], line), len(bits), line,
                          [('Y', 'out', bits)], {'op': 'loop_index', 'variable': names[0]})

    def _const_cond(self, toks, scope):
        if not toks or self.d.refs(toks, scope, []):
            return None
        try:
            return bool(vparse.const_eval(toks, scope.lk))
        except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError, OverflowError,
                TypeError, RecursionError):
            return None

    @staticmethod
    def _reads(toks, pvars):
        """Process variables whose value an expression reads ($bits(v) / $size(v) only look at the type)."""
        out = set()
        i, n = 0, len(toks)
        while i < n:
            t = toks[i]
            if t[1] in vparse.SYS_TYPE_FUNCS and i + 1 < n and toks[i + 1][1] == '(':
                i = match_close(toks, i + 1) + 1
                continue
            if t[0] in ID_KINDS and t[1] in pvars:
                out.add(t[1])
            i += 1
        return out

    def _value(self, node, scope, line, width, memo, tb):
        """Emit a value node -> bits/Const; a hold (keep the old value) is the target's own bits (feedback)."""
        key = id(node)
        if key in memo:
            return memo[key]
        k = node[0]
        if k == 'hold':
            r = list(tb)
        elif k == 'expr':
            _, rhs, envsnap, idx, _tb = node
            subst = self._subst_map(envsnap, scope, line, memo) if envsnap else None
            r = self.emit(rhs, scope, line, width, subst)
            if isinstance(r, list) and width and 0 < len(r) < width:     # widened: zero / sign extension
                r = self.to_bits(r, width, scope)
        elif k == 'part':
            _, tbp, idx, sub, prev = node
            pv = self.to_bits(self._value(prev, scope, line, len(tb), memo, tb), len(tb), scope)
            sv = self._value(sub, scope, line, len(tbp), memo, tbp)
            if idx:
                out = self.temp(scope, len(tb), 'wr')
                sel = self._sub(idx, self._subst_map(sub[2], scope, line, memo) if sub[2] else None)
                self.add_cell(scope, 'LOGIC', 'index_write_L%s' % line, len(out), line,
                              [('A', 'in', pv), ('D', 'in', sv), ('S', 'in', sel), ('Y', 'out', out)],
                              {'op': 'index_write'})
                r = out
            else:
                sv = self.to_bits(sv, len(tbp), scope)
                pos = {x: i for i, x in enumerate(tb)}
                r = list(pv)
                for x, v in zip(tbp, sv):
                    if x in pos:
                        r[pos[x]] = v
        elif k == 'mux':
            _, cond, a, b, envsnap = node
            subst = self._subst_map(envsnap, scope, line, memo) if envsnap else None
            c = self.emit(cond, scope, line, 1, subst)
            va = self._value(a, scope, line, width, memo, tb)
            vb = self._value(b, scope, line, width, memo, tb)
            r = self._mux(scope, line, width, c, [('1', va), ('0', vb)], 'D1/D0')
        else:
            _, sel, vals, envsnap = node
            subst = self._subst_map(envsnap, scope, line, memo) if envsnap else None
            s = self.emit(sel, scope, line, None, subst)
            arms = []
            for labels, v in vals:
                lab = 'default' if labels is None else ','.join(''.join(t[1] for t in lb) for lb in labels)
                arms.append((lab[:40], self._value(v, scope, line, width, memo, tb)))
            r = self._mux(scope, line, width, s, arms, 'case')
        memo[key] = r
        return r

    @staticmethod
    def to_bits(x, w, scope):
        """Value (bits / Const) -> exactly w bits, MSB first (LSB aligned; constants as '#0'/'#1'/'#x')."""
        if isinstance(x, Const):
            try:
                wb = Builder._design.wiring(vparse.tokenize(x.text), scope) if Builder._design else None
            except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError, OverflowError,
                    TypeError, RecursionError, AttributeError, KeyError):
                wb = None
            if wb and all(b.startswith('#') for b in wb):
                return Builder.to_bits(wb, w, scope)
            try:
                v = vparse.const_eval(vparse.tokenize(x.text), scope.lk)
                v &= (1 << w) - 1
                return ['#1' if (v >> i) & 1 else '#0' for i in range(w - 1, -1, -1)]
            except (vparse.ConstError, vparse.ParseError, ZeroDivisionError, ValueError, IndexError, OverflowError,
                    TypeError, RecursionError, AttributeError):
                return ['#x'] * w
        pad = x[0] if isinstance(x, SBits) and x else '#0'
        x = list(x)
        return x[len(x) - w:] if len(x) >= w else [pad] * (w - len(x)) + x

    def _mux(self, scope, line, width, sel, arms, mode):
        out = self.temp(scope, width or 1, 'mux')
        pins = [('S', 'in', sel)]
        labels = []
        for i, (lab, v) in enumerate(arms):
            pins.append(('D%d' % i if mode == 'case' else ('D1' if lab == '1' else 'D0'), 'in', v))
            labels.append(lab)
        pins.append(('Y', 'out', out))
        params = {'inputs': len(arms)}
        if mode == 'case':
            params['cases'] = labels
        self.add_cell(scope, 'MUX', 'mux_L%s' % line, len(out), line, pins, params)
        return out

    def _subst_map(self, envsnap, scope, line, memo):
        """Blocking-assigned values visible to a later read: target bit -> source bit."""
        out = {}
        ctx = self._ctx
        for key, v in envsnap.items():
            if v is None or key not in ctx['blocking'] or key not in ctx['keys']:
                continue
            tb = ctx['keys'][key][0]
            if not tb:
                continue
            bits = self._value(v, scope, line, len(tb), memo, tb)
            if isinstance(bits, Const):          # `v := '0'` then `v := v xor a`: the read sees the constant
                bits = self.to_bits(bits, len(tb), scope)
            src = bits[len(bits) - len(tb):] if len(bits) >= len(tb) else ['#0'] * (len(tb) - len(bits)) + bits
            for t, s in zip(tb, src):
                out[t] = s
        return out

    def _make_storage(self, kind, key, tb, text, val, scope, line, info, reset_cond):
        memo = self._ctx['memo']
        rv = None
        enable = None
        if kind == 'ff' and reset_cond is not None and val[0] == 'mux' and val[1] == reset_cond:
            rv = self._value(val[2], scope, line, len(tb), memo, tb)
            val = val[3]
        if val[0] == 'mux' and (val[3] == ('hold', key) or val[2] == ('hold', key)) and \
                not (val[3] == ('hold', key) and val[2] == ('hold', key)):
            c = self.emit(val[1], scope, line, 1, self._subst_map(val[4], scope, line, memo) if val[4] else None)
            if val[3] == ('hold', key):
                enable, val = c, val[2]
            else:
                inv = self.temp(scope, 1)
                self.add_cell(scope, 'NOT', 'not_L%s' % line, 1, line,
                              [('A', 'in', c), ('Y', 'out', inv)], {'op': '!'})
                enable, val = inv, val[3]
        d = self._value(val, scope, line, len(tb), memo, tb)
        base = re.sub(r'\[.*$', '', text) if '[' in text else text
        assigned = self._ctx['assigned'].get(key)
        if assigned and len(assigned) < len(tb):         # only some bits are written by this block
            keep = [i for i, x in enumerate(tb) if x in assigned]
            d = self.to_bits(d, len(tb), scope)
            d = [d[i] for i in keep]
            if rv is not None:
                rv = self.to_bits(rv, len(tb), scope)
                rv = [rv[i] for i in keep]
            tb = [tb[i] for i in keep]
        if isinstance(rv, list) and rv and all(x.startswith('#') for x in rv):
            rv = Const("%d'b%s" % (len(rv), ''.join(x[1:] for x in rv)), len(rv))
        if kind == 'comb':
            if enable is None and not self._has_hold(val):
                self.drive(tb, d, scope, line, 'always')
                return
            kind = 'latch'
        if kind == 'latch':
            pins = [('D', 'in', d), ('G', 'in', enable if enable is not None else Const("1'b1", 1)),
                    ('Q', 'out', list(tb))]
            self.add_cell(scope, 'LATCH', base + '_latch', len(tb), line, pins)
            return
        typ = 'DFF'
        pins = [('D', 'in', d), ('CK', 'in', info.get('clk') or [])]
        params = {}
        if info.get('neg'):
            params['edge'] = 'neg'
        if rv is not None:
            typ = 'DFFR'
            pins.append(('R', 'in', info.get('resets') or []))
            params['reset_value'] = rv.text if isinstance(rv, Const) else 'signal'
            if not isinstance(rv, Const):
                pins.append(('RV', 'in', rv))
        elif info.get('resets'):
            pins.append(('R', 'in', info.get('resets')))
            typ = 'DFFR'
        if enable is not None:
            typ += 'E'
            pins.append(('E', 'in', enable))
        pins.append(('Q', 'out', list(tb)))
        self.add_cell(scope, typ, self.d.reg_name(base) if '[' not in base else base + '_reg', len(tb), line,
                      pins, params)

    _FOLD = {'BUF': ('A',), 'NOT': ('A',), 'AND': ('A', 'B'), 'OR': ('A', 'B'), 'XOR': ('A', 'B'),
             'XNOR': ('A', 'B'), 'MUX': ('D0', 'D1')}

    def fold_bitwise(self):
        """Constant-index loops (`for k: r[k] = a[W-1-k]`, generate-for assigns, per-bit muxes) give one small
        cell per iteration.  Cells of the same bitwise type from the same source line, view and select are one
        bus-level cell: their pins are concatenated (MSB first) and per-bit temp outputs become one bus."""
        groups = defaultdict(list)
        for k, c in enumerate(self.cells):
            ins = self._FOLD.get(c['type'])
            if ins is None or 'primitive' in c['params'] or 'cell' in c['params']:
                continue
            pins = {pn: v for pn, _, v in c['pins']}
            if any(isinstance(v, Const) for v in pins.values()) or 'Y' not in pins:
                continue
            if set(pins) != set(ins) | {'Y'} | ({'S'} if c['type'] == 'MUX' else set()):
                continue
            w = len(pins['Y'])
            if any(len(pins[p]) != w for p in ins):
                continue
            sel = tuple(pins['S']) if c['type'] == 'MUX' else ()
            key = (c['view'], c['src'], c['type'], sel, repr(sorted(c['params'].items())))
            groups[key].append(k)
        if not any(len(g) > 1 for g in groups.values()):
            return
        pos = {}
        for prefix, scnets in self.scopes:
            for name, bits in scnets.items():
                for i, b in enumerate(bits):
                    pos.setdefault(prefix + b, (prefix + name, i))
        for tname, (_, _, bits) in self.temps.items():
            for i, b in enumerate(bits):
                pos.setdefault(b, (tname, i))
        drop = set()
        for key, ks in groups.items():
            if len(ks) < 2:
                continue
            cells = [self.cells[k] for k in ks]
            ins = self._FOLD[key[2]]
            rank = {id(c): k for c, k in zip(cells, ks)}
            yset = {y for c in cells for pn, _, v in c['pins'] if pn == 'Y' for y in v}
            if any(x in yset for c in cells for pn, _, v in c['pins'] if pn != 'Y' for x in v):
                continue                                  # a chain (one member feeds another): not bitwise

            def order(c, ins=ins):
                pv = {pn: v for pn, _, v in c['pins']}
                y = pv['Y'][0]
                if y in pos and pos[y][0] not in self.temps:
                    return (0,) + pos[y]
                for pn in reversed(ins):                  # per-bit temp output: order by the data input bit
                    x = pv[pn][0]
                    if x in pos and pos[x][0] not in self.temps:
                        return (1,) + pos[x]
                return (2, '', -rank[id(c)])
            cells.sort(key=order)
            merged = {pn: [] for pn in ins + ('Y',)}
            for c in cells:
                for pn, _, v in c['pins']:
                    if pn in merged:
                        merged[pn].extend(v)
            ys = merged['Y']
            if all(pos.get(y, ('',))[0] in self.temps for y in ys):
                view = key[0]
                prefix = view + '/' if view else ''
                self.tmp_count[view] += 1
                name = '%s$%s%d' % (prefix, key[2].lower(), self.tmp_count[view])
                nb = [name] if len(ys) == 1 else ['%s[%d]' % (name, i) for i in range(len(ys) - 1, -1, -1)]
                for t in {pos[y][0] for y in ys}:
                    tb = self.temps.pop(t, None)
                    if tb:
                        self._tfirst.pop(tb[2][0], None)
                self.temps[name] = (view, len(nb), nb)
                self._tfirst[nb[0]] = name
                for old, new in zip(ys, nb):
                    self.renamed[old] = new
                merged['Y'] = nb
            first = cells[0]
            pins = []
            if key[2] == 'MUX':
                pins.append(('S', 'in', list(key[3])))
            pins += [(pn, 'in', merged[pn]) for pn in ins] + [('Y', 'out', merged['Y'])]
            nm = re.sub(r'\[\d+\]\.', '.', first['name'])           # g_rev[3].assign_L35 -> g_rev.assign_L35
            first.update(name=nm, width=len(merged['Y']), pins=pins)
            first.setdefault('params', {})
            first['params'] = dict(first['params'], folded=len(cells))
            drop.update(id(c) for c in cells[1:])
        self.cells = [c for c in self.cells if id(c) not in drop]

    def apply_renames(self):
        """Point every reader of a retargeted temp at the net that now carries the value."""
        ren = self.renamed
        if not ren:
            return

        def R(x):
            n = 0
            while x in ren and n < 64:
                x = ren[x]
                n += 1
            return x
        for c in self.cells:
            pins = c['pins']
            if any(not isinstance(v, Const) and any(x in ren for x in v) for _, _, v in pins):
                c['pins'] = [(pn, pd, v if isinstance(v, Const) else
                              (SBits([R(x) for x in v]) if isinstance(v, SBits) else [R(x) for x in v]))
                             for pn, pd, v in pins]
        self.renamed = {}

    @staticmethod
    def _has_hold(val, depth=0, memo=None):
        """Does a value DAG keep the old value on some path?  Shared sub-nodes are visited once."""
        if depth > 50 or val is None:
            return False
        if memo is None:
            memo = {}
        key = id(val)
        if key in memo:
            return memo[key]
        memo[key] = False
        r = False
        if val[0] == 'hold':
            r = True
        elif val[0] == 'mux':
            r = Builder._has_hold(val[2], depth + 1, memo) or Builder._has_hold(val[3], depth + 1, memo)
        elif val[0] == 'muxn':
            r = any(Builder._has_hold(v, depth + 1, memo) for _, v in val[2])
        elif val[0] == 'part':      # a direct hold under a part-select only covers bits this write leaves alone
            r = Builder._has_hold(val[3], depth + 1, memo) or (val[4][0] != 'hold' and
                                                               Builder._has_hold(val[4], depth + 1, memo))
        memo[key] = r
        return r


# ----------------------------------------------------------------------------- JSON assembly

_BITRE = re.compile(r'^(.*?)(?:\[(-?\d+)\])?$')


def build_json(design, nl, cm, opts):
    """opts: flatten, instance, cone, depth, max_cells -> schematic dict (see references/SCHEMATIC.md)."""
    b = design.schem
    b.fold_bitwise()
    b.apply_renames()
    flatten = bool(opts.get('flatten'))
    root = (opts.get('instance') or '').strip('/')
    cone = opts.get('cone')
    depth = None if cone else opts.get('depth')
    max_cells = opts.get('max_cells') or 20000
    if root and root not in b.views:
        raise SystemExit('--instance %s: no such instance (see `hier`)' % root)
    clock_ids, reset_ids = set(), set()
    for cd in cm.clocks.values():
        clock_ids |= set(cd.tree)
    for r in nl.regs:
        for _, n in r.async_:
            reset_ids.add(n)
        for _, n in r.clk:
            clock_ids.add(n)

    def in_root(view):
        return not root or view == root or view.startswith(root + '/')

    def rel_depth(view):
        if view == root:
            return 0
        return view.count('/') + 1 if not root else view[len(root) + 1:].count('/') + 1

    def vpre(view):
        return view + '/' if view else ''

    # which views are drawn / dissolved
    def drawn(view):
        return in_root(view) and (depth is None or rel_depth(view) <= depth)

    # --flatten: child port bits are aliases of the parent's connection bits
    alias = {}
    const_drive = []                       # (child view, port bits, Const) for constant inputs of dissolved instances

    def A(x):
        seen = 0
        while x in alias and seen < 10000:
            x = alias[x]
            seen += 1
        return x

    insts = [c for c in b.cells if c['type'] == 'INST']
    if flatten:
        for c in sorted(insts, key=lambda c: c['params']['instance'].count('/')):
            child = c['params']['instance']
            if not (drawn(c['view']) and drawn(child) and child != root):
                continue
            cports = {p: bits for p, _, bits in b.inst_ports.get(child, [])}
            for pname, pdir, pbits in c['pins']:
                cb = cports.get(pname)
                if not cb or pdir == 'iface':
                    continue
                if isinstance(pbits, Const):
                    const_drive.append((child, cb, pbits, c['src']))
                    continue
                for x, y in zip(reversed(cb), reversed(pbits)):
                    if not y.startswith('#') and x != y:
                        alias[x] = A(y)

    def V(view):
        return '' if flatten else view

    netdefs, order, owner = {}, [], {}

    def add_net(view, local, bits, kind):
        key = (view, local)
        if key in netdefs:
            return
        if flatten:
            bits = [A(x) for x in bits]
            if all((view, x) in owner for x in bits):
                return
        netdefs[key] = (bits, kind)
        order.append(key)
        n = len(bits)
        for i, x in enumerate(bits):
            owner.setdefault((view, x), (local, n - 1 - i))

    def local_name(view, full):
        p = vpre(view)
        return full if flatten or not full.startswith(p) else full[len(p):]

    for prefix, scnets in b.scopes:
        view = b.view_of(prefix)
        if not drawn(view):
            continue
        for name, bits in scnets.items():
            add_net(V(view), local_name(view, prefix + name), [prefix + x for x in bits], 'wire')
    for tname, (view, w, bits) in b.temps.items():
        if drawn(view):
            add_net(V(view), local_name(view, tname), bits, 'temp')

    sel = [c for c in b.cells if drawn(c['view']) and not (flatten and c['type'] == 'INST' and
                                                          drawn(c['params']['instance']))]
    truncated = len(sel) > max_cells or b.overflow
    sel = sel[:max_cells]
    # bits used by a view but declared elsewhere (interface signals): one external net per base name
    ext = defaultdict(dict)
    for c in sel:
        view = V(c['view'])
        for _, _, bits in c['pins']:
            if isinstance(bits, Const):
                continue
            for x in bits:
                x = A(x) if flatten else x
                if not x.startswith('#') and (view, x) not in owner:
                    m = _BITRE.match(x)
                    ext[(view, m.group(1))][int(m.group(2)) if m.group(2) is not None else None] = x
    for v0, plist in b.inst_ports.items():
        if not drawn(v0) or (flatten and v0 != root):
            continue
        for _, pdir, bits in plist:
            if pdir == 'interface':
                for x in bits:
                    if (V(v0), x) not in owner:
                        m = _BITRE.match(x)
                        ext[(V(v0), m.group(1))][int(m.group(2)) if m.group(2) is not None else None] = x
    shapes = []
    for (view, base), idx in ext.items():
        if None in idx:
            shapes.append((view, base, [idx[None]]))
        ints = [k for k in idx if k is not None]
        if ints:
            hi, lo = max(max(ints), 0), min(min(ints), 0)
            shapes.append((view, base, ['%s[%d]' % (base, i) for i in range(hi, lo - 1, -1)]))
    for view, base, bits in shapes:
        nm = local_name(view, base) if not flatten else base
        k = 0
        while (view, nm) in netdefs:                # name taken by a declared net of another shape
            k += 1
            nm = '%s$ext%d' % (local_name(view, base) if not flatten else base, k)
        add_net(view, nm, bits, 'external')

    cells_out = defaultdict(list)
    extra = defaultdict(int)

    def ref(view, bits):
        """bits -> list of pin pieces: {net, width, bits?} or {const, width}."""
        if isinstance(bits, Const):
            return [dict(const=bits.text, width=bits.width)]
        pieces = []
        for x in bits:
            if x.startswith('#'):
                if pieces and pieces[-1]['key'] == '#':
                    pieces[-1]['w'] += 1
                    pieces[-1]['val'] += x[1:]
                else:
                    pieces.append(dict(key='#', w=1, val=x[1:]))
                continue
            o = owner.get((view, A(x) if flatten else x))
            if o is None:
                pieces.append(dict(key=('?', x), w=1))
                continue
            if pieces and pieces[-1]['key'] == o[0] and pieces[-1]['lo'] - 1 == o[1]:
                pieces[-1]['lo'] = o[1]
                pieces[-1]['w'] += 1
                continue
            pieces.append(dict(key=o[0], hi=o[1], lo=o[1], w=1))
        out = []
        for p in pieces:
            if p['key'] == '#':
                v = p['val']
                out.append(dict(const="%d'b%s" % (p['w'], v) if set(v) <= set('01xz') else v, width=p['w']))
            elif isinstance(p['key'], tuple):
                out.append(dict(net=p['key'][1], width=1, unresolved=True))
            else:
                d = dict(net=p['key'], width=p['w'])
                if p['w'] != len(netdefs[(view, p['key'])][0]):
                    d['bits'] = [p['hi'], p['lo']]
                out.append(d)
        return out

    def pin(view, pname, pdir, bits, src):
        pieces = ref(view, bits)
        if pdir in ('iface', 'interface'):           # interface port: a bundle of nets, no helper cells
            names = []
            for p in pieces:
                if 'net' in p and p['net'] not in names:
                    names.append(p['net'])
            return dict(name=pname, dir='inout', interface=True, width=len(bits), nets=names)
        if len(pieces) == 1:
            return dict(name=pname, dir=pdir, **pieces[0])
        if not pieces:
            return dict(name=pname, dir=pdir, width=0, unconnected=True)
        extra[view] += 1                     # several pieces: CONCAT (input) / SPLIT (output) helper cell
        tn = '$pin%d' % extra[view]
        w = sum(p['width'] for p in pieces)
        netdefs[(view, tn)] = ([None] * w, 'temp')
        order.append((view, tn))
        inp = pdir == 'in'
        cells_out[view].append(dict(
            name=('concat_' if inp else 'split_') + tn[1:], type='CONCAT' if inp else 'SPLIT', width=w, src=src,
            pins=[dict(name=('I%d' if inp else 'O%d') % i, dir='in' if inp else 'out', **p)
                  for i, p in enumerate(pieces)] +
            [dict(name='Y' if inp else 'A', dir='out' if inp else 'in', net=tn, width=w)]))
        return dict(name=pname, dir=pdir, net=tn, width=w)

    for c in sel:
        view = V(c['view'])
        local = local_name(c['view'], c['name'])
        if flatten and c['view'] and not c['name'].startswith(vpre(c['view'])):
            local = vpre(c['view']) + c['name']
        pins = [pin(view, pn, pd, bits, c['src']) for pn, pd, bits in c['pins']]
        cell = dict(name=local, type=c['type'], width=c['width'], src=c['src'], pins=pins)
        params = {k: v for k, v in c['params'].items() if k != 'instance'}
        if params:
            cell['params'] = params
        if c['type'] == 'INST':
            ip = c['params']['instance']
            cell['instance_path'] = ip
            cell['drawn'] = drawn(ip)
        cells_out[view].append(cell)
    for child, cb, k, csrc in const_drive:
        view = V(child)
        cells_out[view].append(dict(name=vpre(child) + 'tie', type='CONST', width=len(cb), src=csrc,
                                    pins=[dict(name='Y', dir='out', **ref(view, cb)[0])], params={'value': k.text}))

    def net_flags(bits):
        clk = rst = False
        for x in bits:
            g = nl.alias.get(x) if x is not None else None
            if g is not None:
                clk = clk or g in clock_ids
                rst = rst or g in reset_ids
        return clk, rst

    views = []
    vlist = [root] if flatten else sorted(v for v in b.views if drawn(v))
    for v in vlist:
        vv = V(v)
        vinfo = b.views.get(v, {})
        ports = []
        for pname, pdir, bits in b.inst_ports.get(v, []):
            if pdir == 'interface':
                ports.append(pin(vv, pname, pdir, bits, None))
                continue
            p = dict(name=pname, dir={'input': 'in', 'output': 'out'}.get(pdir, 'inout'), width=len(bits))
            r = ref(vv, bits)
            if len(r) == 1 and 'net' in r[0]:
                p['net'] = r[0]['net']
                if 'bits' in r[0]:
                    p['bits'] = r[0]['bits']
            ports.append(p)
        used = {p['net'] for c in cells_out[vv] for p in c['pins'] if 'net' in p} | \
            {p['net'] for p in ports if 'net' in p} | \
            {n for c in cells_out[vv] for p in c['pins'] for n in p.get('nets', ())} | \
            {n for p in ports for n in p.get('nets', ())}
        nets = []
        for key in order:
            if key[0] != vv or key[1] not in used:
                continue
            bits, kind = netdefs[key]
            nd = dict(name=key[1], width=len(bits))
            if kind != 'wire':
                nd[kind] = True
            clk, rst = net_flags(bits)
            if clk:
                nd['clock'] = True
            if rst:
                nd['reset'] = True
            nets.append(nd)
        for i, c in enumerate(cells_out[vv]):
            c['id'] = 'c%d' % (i + 1)
        cells = [dict([('id', c['id'])] + [(k, x) for k, x in c.items() if k != 'id']) for c in cells_out[vv]]
        views.append(dict(path=v, module=vinfo.get('module'), lang=vinfo.get('lang'),
                          src='%s:%s' % (vinfo.get('file'), vinfo.get('line')) if vinfo else None,
                          ports=ports, nets=nets, cells=cells))
    out = dict(schema=SCHEMA, top=design.top, root=root, flatten=flatten, depth=depth, truncated=truncated,
               views=views)
    if cone:
        out = cone_filter(out, cone, opts.get('depth') or 4)
    out['stats'] = dict(views=len(out['views']), cells=sum(len(v['cells']) for v in out['views']),
                        nets=sum(len(v['nets']) for v in out['views']))
    return out


def cone_filter(sch, pattern, depth):
    """Keep only cells within `depth` cell levels of the nets matching pattern (fan-in and fan-out),
    per view.  A register driving / loaded by a seed net is crossed (so `--cone q` shows the logic in front
    of q's register); registers further out are included but not traversed."""
    seq = {'DFF', 'DFFR', 'DFFE', 'DFFRE', 'LATCH', 'INST', 'CELL'}
    total_hit = 0
    for v in sch['views']:
        drivers, loads = defaultdict(list), defaultdict(list)
        for c in v['cells']:
            for p in c['pins']:
                if 'net' in p:
                    (drivers if p['dir'] == 'out' else loads)[p['net']].append(c['id'])
        byid = {c['id']: c for c in v['cells']}
        seeds = [n['name'] for n in v['nets'] if fnmatch.fnmatchcase(n['name'], pattern) or n['name'] == pattern]
        keep = set()
        for direction in ('in', 'out'):
            dq = deque((n, 0) for n in seeds)
            seen = set(seeds)
            while dq:
                net, lvl = dq.popleft()
                if lvl >= depth:
                    continue
                for cid in (drivers if direction == 'in' else loads).get(net, ()):
                    keep.add(cid)
                    c = byid[cid]
                    if c['type'] in seq and lvl > 0:     # registers next to the seed net are crossed once
                        continue
                    for p in c['pins']:
                        if 'net' in p and p['dir'] == ('in' if direction == 'in' else 'out') and p['net'] not in seen:
                            seen.add(p['net'])
                            dq.append((p['net'], lvl + 1))
        total_hit += len(seeds)
        v['cells'] = [c for c in v['cells'] if c['id'] in keep]
        used = {p['net'] for c in v['cells'] for p in c['pins'] if 'net' in p} | set(seeds)
        v['nets'] = [n for n in v['nets'] if n['name'] in used]
        v['ports'] = [p for p in v['ports'] if p.get('net') in used]
    sch['views'] = [v for v in sch['views'] if v['cells'] or v['nets']]
    sch['cone'] = dict(pattern=pattern, depth=depth, seed_nets=total_hit)
    if not total_hit:
        raise SystemExit('--cone %s: no net matches (names are per view; use a glob such as "*cnt*")' % pattern)
    return sch


# ----------------------------------------------------------------------------- self-check of the export

CELL_TYPES = {'DFF', 'DFFR', 'DFFE', 'DFFRE', 'LATCH', 'MUX', 'ADD', 'SUB', 'MUL', 'CMP', 'EQ', 'AND', 'OR', 'XOR',
              'XNOR', 'NOT', 'BUF', 'REDUCE', 'CONCAT', 'SPLIT', 'SHIFT', 'CONST', 'LOGIC', 'INST', 'CELL', 'ICG',
              'SLICE'}


def validate(sch):
    """Rules of SCHEMATIC.md -> (errors, notes).  Errors break the schema (several drivers on a net bit, a pin
    naming an undeclared net, a bad width or slice, a CONST without a value); notes name internal nets that are
    read but never driven."""
    errs, notes = [], []
    if sch.get('schema') != SCHEMA:
        errs.append('schema field is %r' % sch.get('schema'))
    for v in sch.get('views', []):
        where = 'view %r' % v['path'] if v['path'] else 'top view'
        nets = {}
        for n in v['nets']:
            if n['name'] in nets:
                errs.append('%s: duplicate net %s' % (where, n['name']))
            nets[n['name']] = n['width']
        drv, used = {}, set()
        port_nets = set()

        def chk(owner, p, driving):
            if p.get('interface'):
                for nn in p.get('nets', ()):
                    if nn not in nets:
                        errs.append('%s: %s pin %s names undeclared net %s' % (where, owner, p['name'], nn))
                    port_nets.add(nn)
                return
            if p.get('unconnected'):
                return
            if 'const' in p:
                if p['const'] in (None, ''):
                    errs.append('%s: %s pin %s has an empty constant' % (where, owner, p['name']))
                return
            if 'net' not in p:
                errs.append('%s: %s pin %s has no net/const' % (where, owner, p['name']))
                return
            if p['net'] not in nets:
                errs.append('%s: %s pin %s names undeclared net %s' % (where, owner, p['name'], p['net']))
                return
            w = nets[p['net']]
            if 'bits' in p:
                hi, lo = p['bits']
                if not (0 <= lo <= hi < w) or hi - lo + 1 != p['width']:
                    errs.append('%s: %s pin %s bad slice %s of %s[%d]' % (where, owner, p['name'], p['bits'],
                                                                         p['net'], w))
                rng = range(max(lo, 0), min(hi, w - 1) + 1)
            else:
                if p['width'] != w:
                    errs.append('%s: %s pin %s width %d != net %s width %d' % (where, owner, p['name'],
                                                                                p['width'], p['net'], w))
                rng = range(w)
            for b in rng:
                k = (p['net'], b)
                if driving:
                    if k in drv:
                        errs.append('%s: net %s[%d] has several drivers (%s and %s)' % (where, p['net'], b,
                                                                                      drv[k], owner))
                    else:
                        drv[k] = owner
                else:
                    used.add(k)
        for p in v['ports']:
            if 'net' in p:
                port_nets.add(p['net'])
            chk('port ' + p['name'], p, p['dir'] in ('in', 'inout'))
        for c in v['cells']:
            if c.get('type') not in CELL_TYPES:
                errs.append('%s: cell %s has unknown type %s' % (where, c.get('name'), c.get('type')))
            if c.get('type') == 'CONST' and not (c.get('params') or {}).get('value') and \
                    not any('const' in p for p in c['pins']):
                errs.append('%s: CONST cell %s has no value' % (where, c.get('name')))
            for p in c['pins']:
                chk('%s(%s)' % (c['name'], c.get('id')), p, p['dir'] in ('out', 'inout'))
        undriven = sorted({n for n, b in used if (n, b) not in drv and n not in port_nets})
        for n in undriven:
            notes.append('%s: net %s is read but has no driver' % (where, n))
    return errs, notes


def repair_drivers(sch):
    """A net bit with several drivers (the elaborated design merged them, usually because a width could not be
    evaluated) breaks the one-driver rule: every later driver gets its own net `<net>$drvN`.  -> messages."""
    msgs = []
    for v in sch.get('views', []):
        widths = {n['name']: n['width'] for n in v['nets']}
        taken = set()
        k = 0
        for p in v['ports']:
            if p['dir'] in ('in', 'inout') and 'net' in p and p['net'] in widths:
                lo, hi = (p['bits'][1], p['bits'][0]) if 'bits' in p else (0, widths[p['net']] - 1)
                taken.update((p['net'], b) for b in range(lo, hi + 1))
        for c in v['cells']:
            for p in c['pins']:
                if p['dir'] not in ('out', 'inout') or 'net' not in p or p['net'] not in widths:
                    continue
                lo, hi = (p['bits'][1], p['bits'][0]) if 'bits' in p else (0, widths[p['net']] - 1)
                bits = [(p['net'], b) for b in range(lo, hi + 1)]
                if not any(b in taken for b in bits):
                    taken.update(bits)
                    continue
                k += 1
                new = '%s$drv%d' % (p['net'], k)
                while new in widths:
                    k += 1
                    new = '%s$drv%d' % (p['net'], k)
                msgs.append('%s: net %s already has a driver; %s (%s) drawn driving %s instead' % (
                    'view %r' % v['path'] if v['path'] else 'top view', p['net'], c['name'], p['name'], new))
                widths[new] = p['width']
                v['nets'].append(dict(name=new, width=p['width'], temp=True))
                p['net'] = new
                p.pop('bits', None)
    if msgs:
        sch['stats']['nets'] = sum(len(v['nets']) for v in sch['views'])
    return msgs

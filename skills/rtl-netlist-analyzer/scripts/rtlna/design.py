"""Elaboration (hierarchy flattening, generate unrolling, RTL->pseudo-cell mapping)
and construction of the flat bit-level netlist graph used by all analyses."""
import re
from collections import defaultdict

from .vparse import (ConstError, ID_KINDS, KEYWORDS, ParseError, TYPEDEFS, const_eval, find_top,
                     match_close, parse_number, pkg_value, scan_procedural, split_top)
from .cells import (INFO_ASSIGN, INFO_COMB, INFO_RTLMUX, INFO_FF, INFO_FFN, INFO_LATCH, INFO_MEM, prim_info, prim_pins)

CONST_PREFIX = '#'


def is_const(x):
    return x.startswith(CONST_PREFIX)


class UnionFind:
    def __init__(self):
        self.p = {}

    def find(self, x):
        p = self.p
        if x not in p:
            p[x] = x
            return x
        r = x
        while p[r] != r:
            r = p[r]
        while p[x] != r:
            p[x], x = r, p[x]
        return r

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if (ra.count('/'), len(ra), ra) <= (rb.count('/'), len(rb), rb):
            self.p[rb] = ra
        else:
            self.p[ra] = rb


class Scope:
    __slots__ = ('prefix', 'module', 'parent', 'env', 'nets', 'mem', 'excl', 'types', 'dims')

    def __init__(self, prefix, module, parent=None):
        self.prefix = prefix
        self.module = module
        self.parent = parent
        self.env = {}
        self.nets = {}
        self.mem = set()
        self.excl = set()
        self.types = {}         # typedef name -> spec (declared in this scope)
        self.dims = {}          # net -> [(msb, lsb), ...] for multi-dimensional packed nets

    def param(self, name):
        s = self
        while s is not None:
            v = s.env.get(name)
            if v is not None:
                return v
            s = s.parent
        return None

    def find(self, name):
        s = self
        while s is not None:
            if name in s.nets:
                return s
            s = s.parent
        return None

    def is_excl(self, name):
        s = self
        while s is not None:
            if name in s.excl or name in s.env:
                return True
            s = s.parent
        return name in self.module.functions


class TypeError_(Exception):
    """A data type whose width cannot be determined (message names the type)."""


MAX_BITS = 1 << 20


class Cell:
    __slots__ = ('name', 'ctype', 'info', 'pins', 'src')

    def __init__(self, name, ctype, info, pins, src=None):
        self.name = name
        self.ctype = ctype
        self.info = info
        self.pins = pins
        self.src = src


class Reg:
    __slots__ = ('idx', 'name', 'cell', 'kind', 'clk', 'neg', 'data', 'async_', 'outs')

    def __init__(self, idx, name, cell, kind, clk, neg, data, async_, outs):
        self.idx = idx
        self.name = name
        self.cell = cell
        self.kind = kind
        self.clk = clk          # [(pin, net)]
        self.neg = neg
        self.data = data        # [(pin, net)]
        self.async_ = async_    # [(pin, net)]
        self.outs = outs        # [(pin, net)]


class Design:
    def __init__(self, modules, lib, warn=None, max_warn_per_kind=20):
        self.modules = modules
        self.lib = lib
        self._warn = warn or (lambda m: None)
        self.warnings = []
        self._wcount = defaultdict(int)
        self.max_warn = max_warn_per_kind
        self.cells = []
        self.uf = UnionFind()
        self.consts = {}
        self.hier = []             # (inst path, module name)
        self.ports = []            # (name, dir, [bit names])
        self.names = set()
        self.top = None
        self.leaf_types = defaultdict(int)
        self._type_cache = {}      # (declaring scope or package, typedef name) -> (dims, error)

    def warn(self, msg, kind=None):
        kind = kind or msg.split(':')[0]
        self._wcount[kind] += 1
        if self._wcount[kind] <= self.max_warn:
            self.warnings.append(msg)
            self._warn(msg)

    # ------------------------------------------------------------------ top selection
    def pick_top(self, top=None):
        if top:
            if top not in self.modules:
                raise SystemExit('top module %r not found' % top)
            return top
        used = set()
        for m in self.modules.values():
            self._collect_types(m.items, used)
        cands = [m for m in self.modules.values() if m.name not in used and not m.celldefine
                 and (m.n_insts or m.has_logic)]
        if not cands:
            cands = [m for m in self.modules.values() if m.name not in used]
        if not cands:
            raise SystemExit('cannot determine top module; use --top')

        def size(m, seen=()):
            return m.n_insts + (10 if m.has_logic else 0)
        cands.sort(key=lambda m: (-self._hier_size(m, set()), m.name))
        if len(cands) > 1:
            self.warn('top: several top candidates %s; picked %s (use --top)' % (
                [c.name for c in cands[:6]], cands[0].name))
        return cands[0].name

    def _collect_types(self, items, used):
        for it in items:
            if it[0] == 'inst':
                used.add(it[1])
            elif it[0] == 'genfor':
                self._collect_types(it[6], used)
            elif it[0] == 'genif':
                self._collect_types(it[3], used)
                self._collect_types(it[5], used)
            elif it[0] == 'genblk':
                self._collect_types(it[2], used)

    def _hier_size(self, m, seen):
        if m.name in seen:
            return 0
        seen.add(m.name)
        used = set()
        self._collect_types(m.items, used)
        return 1 + sum(self._hier_size(self.modules[u], seen) for u in used if u in self.modules)

    # ------------------------------------------------------------------ elaboration
    def elaborate(self, top=None):
        self.top = self.pick_top(top)
        mod = self.modules[self.top]
        root = Scope('', mod)
        self._elab_items(mod.items, root, {})
        for p in mod.port_order:
            bits = root.nets.get(p, [p])
            for b in bits:
                self.uf.find(b)
            self.ports.append((p, mod.port_dir.get(p, 'input'), list(bits)))
        self.root = root
        return self

    def _uniq(self, name):
        if name not in self.names:
            self.names.add(name)
            return name
        k = 1
        while '%s_%d' % (name, k) in self.names:
            k += 1
        name = '%s_%d' % (name, k)
        self.names.add(name)
        return name

    def _declare(self, scope, name, spec, unpacked, line):
        if unpacked:
            scope.mem.add(name)
            scope.nets[name] = [name]
            return
        if spec is None:
            if name not in scope.nets:
                scope.nets[name] = [name]
            return
        if spec[0] != 't':                  # legacy: bare range tokens
            spec = ('t', None, [spec])
        try:
            dims = self._type_dims(spec, scope, 0)
        except TypeError_ as e:
            if str(e) == 'mem':
                scope.mem.add(name)
                scope.nets[name] = [name]
                return
            if name in scope.nets:          # re-declaration (e.g. non-ANSI port): keep the known width
                return
            self.warn('type: cannot resolve %s of %s%s (line %s); treated as 1 node' % (e, scope.prefix, name, line))
            scope.nets.setdefault(name, [name])
            return
        except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError):
            self.warn('range: cannot evaluate range of %s%s (line %s); treated as 1 node' % (scope.prefix, name, line))
            scope.nets.setdefault(name, [name])
            return
        total = 1
        for a, b in dims:
            total *= abs(a - b) + 1
        if total > MAX_BITS:
            self.warn('range: %s%s has %d bits (line %s); treated as 1 node' % (scope.prefix, name, total, line))
            scope.nets[name] = [name]
            return
        if not dims:
            scope.nets[name] = [name]
            return
        names = [name]
        for a, b in dims:
            step = -1 if a >= b else 1
            names = ['%s[%d]' % (x, i) for x in names for i in range(a, b + step, step)]
        scope.dims.pop(name, None)
        if len(dims) > 1:
            scope.dims[name] = dims
        scope.nets[name] = names

    # -- data types
    @staticmethod
    def _range(rng, lookup):
        c = find_top(rng, (':',))
        if c < 0:
            return const_eval(rng, lookup) - 1, 0
        return const_eval(rng[:c], lookup), const_eval(rng[c + 1:], lookup)

    def _lookup_fn(self, ctx):
        if isinstance(ctx, Scope):
            return ctx.param
        return lambda nm: pkg_value(nm, ctx)

    def _find_type(self, pkg, name, ctx):
        """(spec, ctx of its declaration) for a type name, or raise TypeError_.

        Search order: explicit pkg::, the declaring scope chain (module typedefs), packages imported by the
        module, the compilation unit, then any package - only if exactly one package defines the name."""
        if pkg is not None:
            spec = TYPEDEFS.get(pkg, {}).get(name)
            if spec is None:
                raise TypeError_('type %s::%s' % (pkg, name))
            return spec, pkg
        if isinstance(ctx, Scope):
            s = ctx
            while s is not None:
                if name in s.types:
                    return s.types[name], s
                s = s.parent
            order = list(ctx.module.imports)
        else:
            order = [ctx]
        for p in order:
            if name in TYPEDEFS.get(p, {}):
                return TYPEDEFS[p][name], p
        if name in TYPEDEFS.get('$unit', {}):
            return TYPEDEFS['$unit'][name], '$unit'
        owners = [p for p, tab in TYPEDEFS.items() if name in tab and p != '$unit']
        if len(owners) == 1:
            return TYPEDEFS[owners[0]][name], owners[0]
        if len(owners) > 1:
            raise TypeError_('type %s (defined in several packages %s, none imported)' % (name, sorted(owners)[:4]))
        raise TypeError_('type %s' % name)

    def _type_dims(self, spec, ctx, depth):
        """Packed dimensions [(msb, lsb)], outermost first, of a type spec; [] = 1 bit."""
        if depth > 64:
            raise TypeError_('type (typedef nesting too deep)')
        if spec[0] == 'mem':
            raise TypeError_('mem')
        _, base, dims = spec
        lookup = self._lookup_fn(ctx)
        own = [self._range(r, lookup) for r in dims]
        if base is None:
            inner = []
        elif base[0] == 'atom':
            inner = [(base[1] - 1, 0)] if base[1] > 1 else []
        elif base[0] == 'user':
            spec2, ctx2 = self._find_type(base[1], base[2], ctx)
            key = (ctx2, base[2])
            hit = self._type_cache.get(key)
            if hit is None:
                try:
                    hit = self._type_cache[key] = (self._type_dims(spec2, ctx2, depth + 1), None)
                except TypeError_ as e:
                    hit = self._type_cache[key] = (None, str(e))
            if hit[1] is not None:
                raise TypeError_(hit[1])
            inner = hit[0]
        elif base[0] == 'struct':
            w = 0
            for mspec, cnt in base[1]:
                mw = 1
                for a, b in (self._type_dims(mspec, ctx, depth + 1) if mspec is not None else []):
                    mw *= abs(a - b) + 1
                w = max(w, mw) if base[2] else w + mw * cnt
            inner = [(w - 1, 0)] if w > 1 else []
        elif base[0] == 'enum':
            if base[1] is not None:
                inner = self._type_dims(base[1], ctx, depth + 1)
            else:
                w = self._enum_width(base[2], lookup)
                inner = [(w - 1, 0)] if w > 1 else []
        else:
            raise TypeError_('type %r' % (base,))
        return own + inner

    @staticmethod
    def _enum_width(members, lookup):
        """Width of an enum without a base type: bits of its largest value (what synthesis keeps; the LRM
        base type int is 32 bits, the constant upper bits are removed).  32 if a value cannot be evaluated."""
        val, top = 0, 0
        for part in split_top(members, ','):
            if not part:
                continue
            eq = find_top(part, ('=',))
            if eq > 0:
                try:
                    val = const_eval(part[eq + 1:], lookup)
                except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError):
                    return 32
            if find_top(part, ('[',)) >= 0:
                return 32
            top = max(top, val)
            val += 1
        return max(1, int(top).bit_length())

    def _elab_items(self, items, scope, overrides):
        for it in items:
            t = it[0]
            if t == 'param':
                _, name, toks, local = it
                if not local and overrides and name in overrides:
                    scope.env[name] = overrides[name]
                    continue
                if not toks:        # no default and no override
                    scope.excl.add(name)
                    continue
                try:
                    scope.env[name] = const_eval(toks, scope.param)
                except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError):
                    scope.excl.add(name)
            elif t == 'typedef':
                scope.types[it[1]] = it[2]
            elif t == 'net':
                self._declare(scope, it[1], it[2], it[3], it[4])
            elif t == 'excl':
                scope.excl.add(it[1])
        for it in items:
            t = it[0]
            try:
                if t == 'assign':
                    self._assign(it[1], it[2], scope, it[3])
                elif t == 'always':
                    self._always(it, scope)
                elif t == 'inst':
                    self._inst(it, scope)
                elif t == 'gate':
                    self._gate(it, scope)
                elif t == 'genfor':
                    self._genfor(it, scope)
                elif t == 'genif':
                    self._genif(it, scope)
                elif t == 'genblk':
                    sub = Scope(scope.prefix + (it[1] + '.' if it[1] else ''), scope.module, scope)
                    self._elab_items(it[2], sub, None)
            except (ConstError, ParseError, IndexError) as e:
                self.warn('elab: %s%s line %s: %s' % (scope.prefix, t, it[-1] if t != 'inst' else it[5], e))

    # -- expression helpers
    def eval_sel(self, sel, scope):
        c = find_top(sel, (':', '+:', '-:'))
        try:
            if c < 0:
                return [const_eval(sel, scope.param)]
            a = const_eval(sel[:c], scope.param)
            b = const_eval(sel[c + 1:], scope.param)
            op = sel[c][1]
            if op == ':':
                step = -1 if a >= b else 1
                return list(range(a, b + step, step))
            if op == '+:':
                return list(range(a + b - 1, a - 1, -1))
            return list(range(a, a - b, -1))
        except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError):
            return None

    def select(self, scope, name, sels, idx_out):
        sc = scope.find(name)
        if sc is None:
            if scope.is_excl(name):
                for s in sels:
                    self.refs(s, scope, idx_out)
                return []
            base, bits = scope.prefix, None      # implicit net
        else:
            base, bits = sc.prefix, sc.nets[name]
            if name in sc.mem:
                for s in sels:
                    self.refs(s, scope, idx_out)
                return [base + name]
        if not sels:
            return [base + b for b in bits] if bits else [base + name]
        dims = sc.dims.get(name) if sc is not None else None
        if dims and len(sels) <= len(dims):
            return self._select_md(base, name, dims, sels, scope, idx_out)
        rng = self.eval_sel(sels[0], scope) if len(sels) == 1 else None
        if rng is None:
            for s in sels:
                self.refs(s, scope, idx_out)
            return [base + b for b in bits] if bits else [base + name]
        if bits is not None and len(bits) == 1 and bits[0] == name:
            return [base + name]
        return [base + '%s[%d]' % (name, i) for i in rng]

    def _select_md(self, base, name, dims, sels, scope, idx_out):
        """Bits of name[s0][s1]... for a multi-dimensional packed net; a non-constant index selects the
        whole dimension (its index bits go to idx_out)."""
        names = [base + name]
        for lvl, (a, b) in enumerate(dims):
            idx = None
            if lvl < len(sels):
                idx = self.eval_sel(sels[lvl], scope)
                if idx is None:
                    self.refs(sels[lvl], scope, idx_out)
            if idx is None:
                step = -1 if a >= b else 1
                idx = range(a, b + step, step)
            names = ['%s[%d]' % (x, i) for x in names for i in idx]
        return names

    def refs(self, toks, scope, out, idx_out=None):
        i = 0
        n = len(toks)
        while i < n:
            k, v, _ = toks[i]
            if k == 'esc' or (k == 'id' and v not in KEYWORDS and not v.startswith('$')):
                j = i + 1
                if k == 'id' and j < n and toks[j][1] == '(':
                    i += 1
                    continue
                if j < n and toks[j][1] == '::':
                    i = j + 2
                    continue
                if i > 0 and toks[i - 1][1] == '.':
                    i += 1
                    continue
                sels = []
                while j < n and toks[j][1] == '[':
                    e = match_close(toks, j)
                    sels.append(toks[j + 1:e])
                    j = e + 1
                while j + 1 < n and toks[j][1] == '.' and toks[j + 1][0] in ID_KINDS:
                    j += 2
                    while j < n and toks[j][1] == '[':
                        j = match_close(toks, j) + 1
                out.extend(self.select(scope, v, sels, idx_out if idx_out is not None else out))
                i = j
                continue
            i += 1
        return out

    def wiring(self, toks, scope):
        """Bits (MSB first) if toks is pure wiring (ids, const selects, concat, constants), else None."""
        n = len(toks)
        if n == 0:
            return []
        v0 = toks[0][1]
        if v0 in ('{', "'{") and match_close(toks, 0) == n - 1:
            inner = toks[1:-1]
            parts = split_top(inner)
            if len(parts) == 1 and parts[0] and parts[0][-1][1] == '}':
                p = parts[0]
                k = next((q for q, t in enumerate(p) if t[1] == '{'), -1)
                if k > 0:
                    try:
                        rep = const_eval(p[:k], scope.param)
                    except (ConstError, ParseError):
                        return None
                    sub = self.wiring(p[k:], scope)
                    return None if sub is None else sub * max(0, min(rep, 4096))
            res = []
            for p in parts:
                w = self.wiring(p, scope)
                if w is None:
                    return None
                res += w
            return res
        if n == 1 and toks[0][0] == 'num':
            try:
                val, width = parse_number(v0)
            except ValueError:
                return None
            width = width or 32
            return [CONST_PREFIX + str((val >> b) & 1) for b in range(width - 1, -1, -1)]
        if toks[0][0] in ID_KINDS and (toks[0][0] == 'esc' or v0 not in KEYWORDS) and not v0.startswith('$'):
            j = 1
            sels = []
            while j < n and toks[j][1] == '[':
                e = match_close(toks, j)
                sels.append(toks[j + 1:e])
                j = e + 1
            if j != n:
                return None
            sc = scope.find(v0)
            if len(sels) > 1 and not (sc is not None and len(sels) <= len(sc.dims.get(v0, ()))):
                return None
            if sc is None and scope.is_excl(v0):
                return None
            if any(self.eval_sel(x, scope) is None for x in sels):
                return None
            if sc is not None and v0 in sc.mem:
                return None
            return self.select(scope, v0, sels, [])
        return None

    _BITWISE = {'&', '|', '^', '~^', '^~'}
    _ARITH = {'+', '-', '*'}

    def bitmap(self, toks, scope, W, depth=0):
        """Per-bit fan-in of an expression for a W-bit result, LSB-aligned.

        Returns a list of W sets (index 0 = MSB) or None when the expression is not a
        recognised bitwise / arithmetic / mux form.  Bitwise ops and ?: map bit k to bit k;
        + - * map bit k to operand bits <= k (carry chain)."""
        if depth > 16 or not toks or W <= 0 or W > 4096:
            return None
        q = find_top(toks, ('?',))
        if q >= 0:
            d = 0
            colon = -1
            for k in range(q + 1, len(toks)):
                kk, v, _ = toks[k]
                if kk != 'op':
                    continue
                if v in ('(', '[', '{', "'{"):
                    d += 1
                elif v in (')', ']', '}'):
                    d -= 1
                elif d == 0 and v == '?':
                    d -= 0
                    colon -= 1
                elif d == 0 and v == ':':
                    colon += 1
                    if colon == 0:
                        colon = k
                        break
            if colon <= q:
                return None
            c = set(self.refs(toks[:q], scope, []))
            a = self.bitmap(toks[q + 1:colon], scope, W, depth + 1)
            b = self.bitmap(toks[colon + 1:], scope, W, depth + 1)
            if a is None or b is None:
                return None
            return [a[i] | b[i] | c for i in range(W)]
        parts, ops, cur, d = [], set(), [], 0
        for t in toks:
            kk, v, _ = t
            if kk == 'op' and v in ('(', '[', '{', "'{"):
                d += 1
            elif kk == 'op' and v in (')', ']', '}'):
                d -= 1
            elif d == 0 and kk == 'op' and (v in self._BITWISE or v in self._ARITH):
                if not cur:
                    if v in ('-', '+'):
                        continue                    # unary sign
                    return None                     # reduction operator
                parts.append(cur)
                cur = []
                ops.add(v)
                continue
            cur.append(t)
        if cur:
            parts.append(cur)
        arith = bool(ops & self._ARITH)
        res = [set() for _ in range(W)]
        for p in parts:
            while p and p[0][0] == 'op' and p[0][1] in ('~', '!'):
                p = p[1:]
            if not p:
                return None
            if p[0][1] == '(' and match_close(p, 0) == len(p) - 1:
                sub = self.bitmap(p[1:-1], scope, W, depth + 1)
                if sub is None:
                    return None
                bits = [frozenset(s) for s in sub]
                lsb_sets = bits[::-1]
            else:
                w = self.wiring(p, scope)
                if w is None:
                    return None
                lsb_sets = [frozenset() if is_const(x) else frozenset((x,)) for x in w[::-1]]
            acc = set()
            for k in range(W):                      # k counts from LSB
                cur_set = lsb_sets[k] if k < len(lsb_sets) else frozenset()
                if arith:
                    acc |= cur_set
                    res[W - 1 - k] |= acc
                else:
                    res[W - 1 - k] |= cur_set
        return res

    def _connect(self, a, b):
        la, lb = len(a), len(b)
        for k in range(1, min(la, lb) + 1):
            x, y = a[-k], b[-k]
            cx, cy = is_const(x), is_const(y)
            if cx and cy:
                continue
            if cx:
                self.consts[y] = x[1:]
            elif cy:
                self.consts[x] = y[1:]
            else:
                self.uf.union(x, y)

    def _add_cell(self, name, ctype, info, pins, src=None):
        for nets in pins.values():
            for x in nets:
                self.uf.find(x)
        self.cells.append(Cell(name, ctype, info, pins, src))
        self.leaf_types[ctype] += 1

    def _add_comb(self, name, info, ins, outs, src=None):
        outs = [o for o in dict.fromkeys(outs) if not is_const(o)]
        if not outs:
            return
        ins = [i for i in dict.fromkeys(ins) if not is_const(i)]
        self._add_cell(self._uniq(name), info.name, info, {'I': ins, 'O': outs}, src)

    @staticmethod
    def reg_name(bit):
        m = re.match(r'^(.*?)((?:\[\d+\])+)$', bit)
        if m:
            return m.group(1) + '_reg' + m.group(2)
        return bit + '_reg'

    # -- constructs
    def _assign(self, lhs, rhs, scope, line):
        lw = self.wiring(lhs, scope)
        rw = self.wiring(rhs, scope) if lw is not None else None
        if lw is not None and rw is not None and not any(is_const(x) for x in lw):
            self._connect(lw, rw)
            return
        src = '%s:%d' % (scope.module.file, line)
        if lw is not None and len(lw) == 1 and not is_const(lw[0]) and self._ternary(lhs, rhs, lw, scope, line, src):
            return
        if lw is not None and not any(is_const(x) for x in lw):
            bm = self.bitmap(rhs, scope, len(lw))
            if bm is not None:
                groups = {}
                for b, f in zip(lw, bm):
                    groups.setdefault(frozenset(f), []).append(b)
                for f, outs in groups.items():
                    self._add_comb(scope.prefix + 'assign_L%d' % line, INFO_ASSIGN, sorted(f), outs, src)
                return
        idx, outs, ins = [], [], []
        self.refs(lhs, scope, outs, idx)
        self.refs(rhs, scope, ins)
        self._add_comb(scope.prefix + 'assign_L%d' % line, INFO_ASSIGN, ins + idx, outs, src)

    def _ternary(self, lhs, rhs, lw, scope, line, src):
        """1-bit `assign y = s ? a : b` -> RTL_MUX cell (S, D1, D0). False if rhs is not a plain top-level ternary."""
        rhs = list(rhs)
        while len(rhs) > 2 and rhs[0][1] == '(' and match_close(rhs, 0) == len(rhs) - 1:
            rhs = rhs[1:-1]
        q = find_top(rhs, ('?',))
        if q <= 0:
            return False
        c = find_top(rhs[q + 1:], (':',))
        if c < 0:
            return False
        c += q + 1
        ns = self._norm_select(rhs[:q], scope)
        if ns is None:              # condition is not a (possibly negated / compared) single bit: generic logic
            return False
        sel_toks, inverted = ns
        sel, d1, d0 = [], [], []
        self.refs(sel_toks, scope, sel)
        self.refs(rhs[q + 1:c], scope, d1)
        self.refs(rhs[c + 1:], scope, d0)
        sel = [x for x in dict.fromkeys(sel) if not is_const(x)]
        if len(sel) != 1:
            return False
        if inverted:                # `!s ? a : b` == `s ? b : a`
            d1, d0 = d0, d1
        self._add_cell(self._uniq(scope.prefix + 'assign_L%d' % line), INFO_RTLMUX.name, INFO_RTLMUX,
                       {'S': sel, 'D1': [x for x in dict.fromkeys(d1) if not is_const(x)],
                        'D0': [x for x in dict.fromkeys(d0) if not is_const(x)], 'O': list(lw)}, src)
        return True

    _EQ_OPS = ('==', '!=', '===', '!==')

    def _norm_select(self, toks, scope):
        """Normalise a ternary condition to (bare 1-bit reference tokens, inverted).

        Handles redundant parentheses, `!s` / `~s`, and comparisons of a reference with the constant 0 or 1
        (`s == 1'b0`, `0 != s`, ...).  Returns None for any other form, so the caller builds generic logic
        instead of a select whose polarity would be a guess."""
        inv = False
        for _ in range(64):
            while len(toks) > 2 and toks[0][1] == '(' and match_close(toks, 0) == len(toks) - 1:
                toks = toks[1:-1]
            if not toks:
                return None
            e = find_top(toks, self._EQ_OPS)
            if e >= 0:
                if e == 0 or find_top(toks[e + 1:], self._EQ_OPS) >= 0:
                    return None
                lhs, rhs = toks[:e], toks[e + 1:]
                cv = self._const_side(rhs, scope)
                other = lhs
                if cv is None:
                    cv, other = self._const_side(lhs, scope), rhs
                if cv not in (0, 1):
                    return None
                if (cv == 0) != (toks[e][1] in ('!=', '!==')):
                    inv = not inv
                toks = other
                continue
            if toks[0][0] == 'op' and toks[0][1] in ('!', '~'):
                inv = not inv
                toks = toks[1:]
                continue
            break
        k, v, _ = toks[0]
        if k not in ID_KINDS or (k == 'id' and (v in KEYWORDS or v.startswith('$'))):
            return None
        j, n = 1, len(toks)
        while j < n:
            if toks[j][1] == '[':
                j = match_close(toks, j) + 1
            elif toks[j][1] == '.' and j + 1 < n and toks[j + 1][0] in ID_KINDS:
                j += 2
            else:
                return None
        return toks, inv

    def _const_side(self, toks, scope):
        """Integer value if toks is a constant expression (literal / parameter), else None."""
        if not toks or self.refs(toks, scope, []) or \
                any(t[0] == 'num' and re.search(r"^'[xXzZ]$|'[sS]?[bBoOdDhH].*[xXzZ?]", t[1]) for t in toks):
            return None
        try:
            return const_eval(toks, scope.param)
        except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError):
            return None

    def _always(self, it, scope):
        _, kind, sens, body, line = it
        src = '%s:%d' % (scope.module.file, line)
        assigns, conds, first_if = scan_procedural(body)
        cond_bits = []
        for c in conds:
            self.refs(c, scope, cond_bits)
        fan = {}
        for lhs, rhs, op in assigns:
            lb, idx = [], []
            self.refs(lhs, scope, lb, idx)
            bm = None
            if not idx and op in ('=', '<='):
                bm = self.bitmap(rhs, scope, len(lb))
            if bm is None:
                rb = self.refs(rhs, scope, [])
                bm = [rb] * len(lb)
            for b, rbits in zip(lb, bm):
                s = fan.get(b)
                if s is None:
                    s = fan[b] = set()
                s.update(rbits)
                s.update(idx)
        if not fan:
            return
        cset = set(cond_bits)
        if kind == 'ff':
            sigs = []
            for e, t in (sens if isinstance(sens, list) else []):
                if e:
                    b = self.refs(t, scope, [])
                    if b:
                        sigs.append((e, b))
            if not sigs:
                self.warn('always: %s%s: sequential block without edge sensitivity; treated as comb' % (
                    scope.prefix, src))
                kind = 'comb'
            else:
                clk = sigs[0]
                if len(sigs) > 1:
                    fi = set(self.refs(first_if, scope, [])) if first_if else set()
                    cands = [s for s in sigs if not (set(s[1]) & fi)]
                    named = [s for s in (cands or sigs) if re.search(r'cl?k|clock', s[1][0].split('/')[-1], re.I)]
                    clk = (named or cands or sigs)[0]
                resets = [b for s in sigs if s is not clk for b in s[1]]
                clk_bits = clk[1][:1]
                neg = clk[0] == 'negedge'
                excl = set(clk_bits) | set(resets)
                for b, f in fan.items():
                    d = sorted(x for x in (f | cset) if x not in excl)
                    info = INFO_FFN if neg else INFO_FF
                    if any(b == s.prefix + m for s in self._scopes_up(scope) for m in s.mem):
                        info = INFO_MEM
                    self._add_cell(self._uniq(self.reg_name(b)), info.name, info,
                                   {'D': d, 'CK': list(clk_bits), 'R': list(resets), 'Q': [b]}, src)
                return
        if kind == 'latch':
            en = self.refs(first_if, scope, []) if first_if else []
            for b, f in fan.items():
                d = [x for x in (f | cset) if x not in en]
                self._add_cell(self._uniq(re.sub(r'_reg((?:\[\d+\])*)$', r'_latch\1', self.reg_name(b))), INFO_LATCH.name,
                               INFO_LATCH, {'D': d, 'G': en[:1], 'R': [], 'Q': [b]}, src)
            return
        groups = {}
        for b, f in fan.items():
            key = frozenset((f | cset) - {b})
            groups.setdefault(key, []).append(b)
        for key, outs in groups.items():
            self._add_comb(scope.prefix + 'always_L%d' % line, INFO_COMB, sorted(key), outs, src)

    @staticmethod
    def _scopes_up(scope):
        s = scope
        while s is not None:
            yield s
            s = s.parent

    def _gate(self, it, scope):
        _, prim, name, conns, line = it
        pins = prim_pins(prim, len(conns))
        info = prim_info(prim, len(conns))
        pm = {}
        for p, c in zip(pins, conns):
            w = self.wiring(c, scope)
            if w is None:
                w = self.refs(c, scope, [])
            pm[p] = [x for x in w if not is_const(x)]
        self._add_cell(self._uniq(scope.prefix + name), prim, info, pm, '%s:%d' % (scope.module.file, line))

    def _inst(self, it, scope):
        _, mtype, iname, params, conns, line, arr = it
        full = scope.prefix + iname
        src = '%s:%d' % (scope.module.file, line)
        if arr:
            self.warn('array: instance array %s approximated as one instance' % full)
        mod = self.modules.get(mtype)
        leaf = (mtype in self.lib.lib) or mod is None or mod.celldefine or \
            (not mod.has_logic and mod.n_insts == 0)
        if isinstance(conns, dict):
            pairs = []
            for pin, toks in conns.items():
                if pin == '.*':
                    if mod is not None:
                        for p in mod.port_order:
                            if p not in conns:
                                pairs.append((p, [('id', p, 0)]))
                    continue
                pairs.append((pin, [('id', pin, 0)] if toks == 'implicit' else toks))
        elif not conns:
            pairs = []         # no connections at all (filler / decap / tap cells)
        else:
            if mod is not None:
                order = mod.port_order
            elif mtype in self.lib.lib:
                order = list(self.lib.lib[mtype].pins)
                self.warn('positional: positional connection to liberty cell %s (%s); pin order assumed' % (mtype, full))
            else:
                order = ['P%d' % k for k in range(len(conns))]
                self.warn('positional: positional connection to unknown cell %s (%s)' % (mtype, full))
            pairs = list(zip(order, conns))
        if leaf:
            pm = {}
            for pin, toks in pairs:
                w = self.wiring(toks, scope)
                if w is None:
                    w = self.refs(toks, scope, [])
                pm[pin] = [x for x in w if not is_const(x)]
            info = self.lib.classify(mtype, list(pm), mod)
            self._add_cell(self._uniq(full), mtype, info, pm, src)
            return
        child = Scope(full + '/', mod)
        ov = {}
        if params:
            if isinstance(params, dict):
                items = params.items()
            else:
                names = mod.header_params or [x[1] for x in mod.items if x[0] == 'param' and not x[3]]
                items = zip(names, params)
            for k, toks in items:
                if toks in (None, 'implicit') or not toks:
                    continue
                try:
                    ov[k] = const_eval(toks, scope.param)
                except (ConstError, ParseError, ZeroDivisionError):
                    self.warn('param: cannot evaluate override %s of %s' % (k, full))
        self.hier.append((full, mtype))
        self._elab_items(mod.items, child, ov)
        for port, toks in pairs:
            if not toks:
                continue
            if port not in mod.port_dir and port not in child.nets:
                self.warn('port: %s has no port %s (%s)' % (mtype, port, full))
            cb = [child.prefix + b for b in child.nets.get(port, [port])]
            pw = self.wiring(toks, scope)
            if pw is not None:
                self._connect(cb, pw)
            else:
                ins = self.refs(toks, scope, [])
                if mod.port_dir.get(port, 'input') == 'input':
                    self._add_comb(full + '/_portexpr_' + port, INFO_ASSIGN, ins, cb, src)
                else:
                    self._add_comb(full + '/_portexpr_' + port, INFO_ASSIGN, cb, ins, src)

    def _genfor(self, it, scope):
        _, var, init, cond, step, label, sub, line = it
        label = label or 'genblk'
        v = const_eval(init, scope.param)
        count = 0
        while count < 65536:
            ls = Scope('%s%s[%d].' % (scope.prefix, label, v), scope.module, scope)
            ls.env[var] = v
            ls.excl.add(var)
            if not const_eval(cond, ls.param):
                break
            self._elab_items(sub, ls, None)
            v = self._gen_step(step, var, ls, v)
            count += 1

    def _gen_step(self, step, var, ls, v):
        vals = [t[1] for t in step]
        if '++' in vals:
            return v + 1
        if '--' in vals:
            return v - 1
        for op in ('+=', '-=', '*=', '='):
            if op in vals:
                k = vals.index(op)
                r = const_eval(step[k + 1:], ls.param)
                return {'+=': v + r, '-=': v - r, '*=': v * r, '=': r}[op]
        raise ConstError('bad generate step')

    def _genif(self, it, scope):
        _, cond, label, then_items, else_label, else_items, line = it
        try:
            c = const_eval(cond, scope.param)
        except ConstError:
            self.warn('genif: cannot evaluate generate-if at %s line %d; using then-branch' % (scope.prefix, line))
            c = 1
        items, lab = (then_items, label) if c else (else_items, else_label)
        sub = Scope(scope.prefix + (lab + '.' if lab else ''), scope.module, scope)
        self._elab_items(items, sub, None)



# ============================================================================ flat netlist graph

class Netlist:
    """Bit-level flat graph.  Nets are ints; arcs carry the cell index."""

    def __init__(self, design, disabled_nets=()):
        d = design
        self.design = d
        uf = d.uf
        canon = {}
        self.net_names = []
        self.alias = {}
        for name in list(uf.p):
            r = uf.find(name)
            i = canon.get(r)
            if i is None:
                i = canon[r] = len(self.net_names)
                self.net_names.append(r)
            self.alias[name] = i
        N = self.N = len(self.net_names)
        self.cells = d.cells
        for c in self.cells:
            c.pins = {p: list(dict.fromkeys(self.alias[x] for x in nets)) for p, nets in c.pins.items()}
        self.const = {}
        for name, v in d.consts.items():
            if name in self.alias:
                self.const[self.alias[name]] = v
        self.ports = []
        self.pi, self.po = [], []
        self.port_of_net = {}
        for name, direc, bits in d.ports:
            ids = [self.alias[b] for b in bits]
            self.ports.append((name, direc, bits, ids))
            for b, i in zip(bits, ids):
                self.port_of_net.setdefault(i, b)
                if direc in ('input', 'inout'):
                    self.pi.append(i)
                if direc in ('output', 'inout'):
                    self.po.append(i)
        self.cell_index = {c.name: k for k, c in enumerate(self.cells)}
        self.fwd = [[] for _ in range(N)]
        self.bwd = [[] for _ in range(N)]
        self.cfwd = defaultdict(list)       # clock-only arcs (ICG CK -> GCLK)
        self.cbwd = defaultdict(list)
        self.arc_sense = {}                 # (cell, in_net, out_net) -> 'pos'|'neg'|'non' (Liberty per-pin sense)
        self.drivers = defaultdict(list)    # net -> [(cell, pin)]
        self.loads = defaultdict(list)
        self.regs = []
        self.reg_of_cell = {}
        self.clkpin_loads = defaultdict(list)    # net -> [(reg, pin)]
        self.start_of = defaultdict(list)        # net -> [('R', reg) | ('P', name)]
        self.end_of = defaultdict(list)          # net -> [(reg, pin) | (None, port bit)]
        self.cell_delay = [1.0] * len(self.cells)
        disabled = set(disabled_nets)
        lib = d.lib
        for ci, c in enumerate(self.cells):
            info = c.info
            self.cell_delay[ci] = lib.delay_of(c.ctype, info.delay if info.source == 'liberty' else None)
            for p, nets in c.pins.items():
                dirn = info.pin_dir.get(p, 'input')
                for n in nets:
                    if dirn in ('output', 'inout'):
                        self.drivers[n].append((ci, p))
                    if dirn in ('input', 'inout'):
                        self.loads[n].append((ci, p))
            k = info.kind
            if k == 'macro' and not any(c.pins.get(p) for p in info.clock_pins):
                k = 'blackbox'
            if k == 'const':
                for p, nets in c.pins.items():
                    if info.pin_dir.get(p) == 'output':
                        for n in nets:
                            self.const.setdefault(n, '0' if re.search(r'LO|L$|0|ZERO', p + c.ctype, re.I) else '1')
                continue
            if k in ('flop', 'latch', 'macro', 'icg'):
                clk = [(p, n) for p in sorted(info.clock_pins) for n in c.pins.get(p, [])]
                asy = [(p, n) for p in sorted(info.async_pins) for n in c.pins.get(p, [])]
                outs = [(p, n) for p, nets in c.pins.items() if info.pin_dir.get(p) == 'output' for n in nets]
                data = [(p, n) for p, nets in c.pins.items()
                        if info.pin_dir.get(p, 'input') in ('input', 'inout') and p not in info.clock_pins
                        and p not in info.async_pins for n in nets]
                r = Reg(len(self.regs), c.name, ci, k, clk, info.neg_edge, data, asy, outs)
                self.regs.append(r)
                self.reg_of_cell[ci] = r.idx
                for p, n in clk:
                    self.clkpin_loads[n].append((r.idx, p))
                for p, n in data + asy:
                    if n not in self.const:
                        self.end_of[n].append((r.idx, p))
                if k == 'icg':
                    for _, cn in clk:
                        for _, on in outs:
                            self.cfwd[cn].append((on, ci))
                            self.cbwd[on].append((cn, ci))
                else:
                    for p, n in outs:
                        self.start_of[n].append(('R', r.idx))
                continue
            # combinational
            outs = [p for p in c.pins if info.pin_dir.get(p) in ('output', 'inout')]
            ins = [p for p in c.pins if info.pin_dir.get(p, 'input') in ('input', 'inout')]
            for o in outs:
                sm = info.sense.get(o) if info.sense else None
                rel = info.arcs.get(o) if info.arcs else None
                srcs = [p for p in ins if p != o and (rel is None or p in rel)]
                if rel is not None and not srcs:
                    srcs = [p for p in ins if p != o]
                for on in c.pins[o]:
                    for p in srcs:
                        for inn in c.pins[p]:
                            if inn != on and inn not in self.const and inn not in disabled:
                                self.fwd[inn].append((on, ci))
                                self.bwd[on].append((inn, ci))
                                if sm and sm.get(p):
                                    self.arc_sense[(ci, inn, on)] = sm[p]
        for i in self.pi:
            if i not in self.const:
                self.start_of[i].append(('P', self.port_of_net[i]))
        for i in self.po:
            self.end_of[i].append((None, self.port_of_net[i]))
        self._topo = None

    # ---------------------------------------------------------------- utilities
    def net_id(self, name):
        return self.alias.get(name)

    def name(self, n):
        return self.net_names[n]

    def topo(self):
        """Topological order of the combinational arc graph; also returns loop nets."""
        if self._topo is not None:
            return self._topo
        N = self.N
        indeg = [len(set(s for s, _ in self.bwd[n])) for n in range(N)]
        order = [n for n in range(N) if indeg[n] == 0]
        k = 0
        while k < len(order):
            n = order[k]
            k += 1
            for s in set(s for s, _ in self.fwd[n]):
                indeg[s] -= 1
                if indeg[s] == 0:
                    order.append(s)
        loops = [n for n in range(N) if indeg[n] > 0]
        pos = [0] * N
        for i, n in enumerate(order):
            pos[n] = i
        for j, n in enumerate(loops):
            pos[n] = len(order) + j
        self._topo = (order + loops, pos, loops)
        return self._topo

    def describe_start(self, s):
        return self.regs[s[1]].name if s[0] == 'R' else s[1]

    def describe_end(self, e):
        reg, pin = e
        return '%s/%s' % (self.regs[reg].name, pin) if reg is not None else pin

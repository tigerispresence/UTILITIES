"""Elaboration (hierarchy flattening, generate unrolling, RTL->pseudo-cell mapping)
and construction of the flat bit-level netlist graph used by all analyses."""
import re
import time
from collections import defaultdict

from . import vparse
from .vparse import (ConstError, ID_KINDS, KEYWORDS, PACKAGES, ParseError, TYPEDEFS, FUNCDEFS, const_eval, find_top,
                     match_close, parse_data_type, parse_number, pkg_value, scan_procedural, split_top, stmt_end,
                     tokenize)
from .cells import (P_MACRO_CLK, CellInfo, INFO_ASSIGN, INFO_COMB, INFO_RTLMUX, INFO_FF, INFO_FFN, INFO_LATCH, INFO_MEM, prim_info, prim_pins)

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


class Lookup:
    """Parameter lookup callable for const_eval that also carries its context (for $bits / functions)."""
    __slots__ = ('ctx',)

    def __init__(self, scope):
        self.ctx = scope

    def __call__(self, name):
        return self.ctx.param(name)


class IfaceArray:
    """Array of interface instances: index -> Scope."""
    def __init__(self, scopes):
        self.scopes = scopes


class Scope:
    __slots__ = ('prefix', 'module', 'parent', 'env', 'nets', 'mem', 'excl', 'types', 'dims', 'ifaces', 'vtype',
                 'lk', 'signed')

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
        self.ifaces = {}        # interface instance / port name -> Scope or IfaceArray
        self.vtype = {}         # net -> (type spec, ctx) for typed views (struct fields, $bits)
        self.lk = Lookup(self)
        self.signed = set()     # nets declared signed (sign-extended when widened)

    def find_iface(self, name):
        s = self
        while s is not None:
            if name in s.ifaces:
                return s.ifaces[name]
            s = s.parent
        return None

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
            if name in s.excl or name in s.env or name in s.types:
                return True
            s = s.parent
        return name in self.module.functions or name in PKG_NAMES


class TypeError_(Exception):
    """A data type whose width cannot be determined (message names the type)."""


class ElabBudget(Exception):
    """Elaboration exceeded its work or time budget."""


class _Return(Exception):
    def __init__(self, value):
        Exception.__init__(self)
        self.value = value


class _EnvLookup:
    __slots__ = ('env', 'outer', 'ctx')

    def __init__(self, env, outer, ctx):
        self.env = env
        self.outer = outer
        self.ctx = ctx

    def __call__(self, name):
        if name in self.env:
            return self.env[name]
        return self.outer(name)


MAX_BITS = 1 << 15          # one declared vector: wider ones become one node (warning; memory gate)
FUNC_WORK = [1000000]          # statements executed by constant functions per run (all calls together)
HUB_LIMIT = 1 << 16         # fan-in sets bigger than this (ins x outs) go through one hub net: O(W), not O(W^2)
ARRAY_BITS = [16384]     # unpacked arrays up to this many bits become registers; larger ones one memory node
PKG_NAMES = set()        # constant / enum-member names defined in packages (never implicit nets)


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
        self._ci_modules = {}
        if any(getattr(m, 'lang', '') == 'vhdl' for m in modules.values()):
            for m in sorted(modules):
                self._ci_modules.setdefault(m.lower(), m)
        self._has_iface = any(getattr(m, 'is_iface', False) for m in modules.values())
        self._fdepth = 0
        self.schem = None          # schematic.Builder when `export --format schematic` is requested
        self.reset_pol = {}        # async reset bit -> set of 'high' / 'low' / '?' (RTL always blocks)
        self.sync_resets = {}      # register cell name -> (reset bit, 'high' / 'low' / '?')
        self._work = 0
        self.work_limit = 5000000
        self.max_cells = 150000     # per-design budgets (cli scales them with the input size)
        self.max_pins = 2000000      # (memory: ~150 B per pin connection)
        self.max_insts = 30000
        self._pins = 0
        self._hubs = {}
        self.max_netbits = 1500000
        self._netbits = 0
        self.time_limit = 300
        self._deadline = time.time() + self.time_limit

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
                alt = self._ci_modules.get(top.lower())
                if alt is None:
                    raise SystemExit('top module %r not found' % top)
                return alt
            return top
        used = set()
        for m in self.modules.values():
            self._collect_types(m.items, used)
        used |= {u.lower() for u in used} if self._ci_modules else set()
        lname = (lambda m: m.name.lower()) if self._ci_modules else (lambda m: m.name)
        alts = {k for k in self.modules if k.endswith(')')}      # other VHDL architectures: `ent(arch)`
        mods = [m for k, m in self.modules.items() if k not in alts]
        cands = [m for m in mods if lname(m) not in used and not m.celldefine
                 and (m.n_insts or m.has_logic) and not m.is_iface]
        if not cands:
            cands = [m for m in mods if lname(m) not in used and not m.is_iface]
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
        return 1 + sum(self._hier_size(self.modules[u], seen) for u in used if u in self.modules) + \
            (sum(self._hier_size(self.modules[self._ci_modules[u.lower()]], seen) for u in used
                 if u not in self.modules and u.lower() in self._ci_modules) if self._ci_modules else 0)

    # ------------------------------------------------------------------ elaboration
    def elaborate(self, top=None, overrides=None):
        self.top = self.pick_top(top)
        self._inst_stack = [self.top]
        mod = self.modules[self.top]
        PKG_NAMES.clear()
        for tab in PACKAGES.values():
            PKG_NAMES.update(k for k in tab if '::' not in k)
        self._deadline = getattr(self, 'start_time', time.time()) + self.time_limit
        vparse.BITS_HOOK[0] = self._sys_func
        vparse.FUNC_HOOK[0] = self._const_func
        root = Scope('', mod)
        ov = {}
        ptypes = {x[1] for x in mod.items if x[0] == 'ptype'}
        for k, v in (overrides or {}).items():
            k2 = self._match_param(mod, k)
            if k2 is None:
                unit = PACKAGES.get('$unit', {})
                if k in unit:                        # compilation-unit parameter (`include`d header)
                    val, why = self._generic_value(str(v).strip(), None)
                    if why is None:
                        unit[k] = val
                    else:
                        self.warn('param: cannot use -G %s=%s: %s; the default is kept' % (k, v, why))
                    continue
                self.warn('param: top %s has no parameter/generic %s (ignored)' % (mod.name, k))
                continue
            toks = tokenize(str(v))
            if k2 in ptypes:
                ov[k2] = self._type_override(toks, root)
                continue
            v = str(v).strip()
            val, why = self._generic_value(v, mod.param_kinds.get(k2))
            if why is None:
                ov[k2] = val
            else:
                self.warn('param: cannot use -G %s=%s: %s; the default is kept' % (k, v, why))
        if self.schem is not None:
            self.schem.on_view('', mod)
        self._elab_items(mod.items, root, ov)
        for p in mod.port_order:
            ifs = root.ifaces.get(p)
            if ifs is not None:             # interface port of the top: one port per interface signal
                info = mod.iface_ports.get(p) or (None, None, [])
                for isc in (ifs.scopes.values() if isinstance(ifs, IfaceArray) else [ifs]):
                    dirs = isc.module.modports.get(info[1] or '', {})
                    for sig, bits in isc.nets.items():
                        full = [isc.prefix + b for b in bits]
                        for b in full:
                            self.uf.find(b)
                        self.ports.append((isc.prefix + sig, dirs.get(sig, 'inout'), full))
                continue
            bits = root.nets.get(p, [p])
            for b in bits:
                self.uf.find(b)
            self.ports.append((p, mod.port_dir.get(p, 'input'), list(bits)))
        if self.schem is not None:
            self.schem.inst_ports[''] = [(n, d, b) for n, d, b in self.ports]
        self.root = root
        self._resolve_blackboxes()
        self._prune_temps()
        return self

    def _is_rtl(self):
        """An RTL design (some VHDL entity or SV always block), not a gate netlist: an instance of an unknown
        module there is a missing source file, not a library cell."""
        r = getattr(self, '_rtl', None)
        if r is None:
            def has_always(items, depth=0):
                for it in items:
                    if it[0] == 'always':
                        return True
                    if depth < 4 and it[0] in ('genblk', 'genfor', 'genif') and \
                            any(isinstance(x, list) and x and isinstance(x[0], tuple) and has_always(x, depth + 1)
                                for x in it[1:]):
                        return True
                return False
            r = self._rtl = any(getattr(m, 'lang', 'verilog') == 'vhdl' or has_always(m.items)
                                for m in self.modules.values())
        return r

    def _prune_temps(self):
        """Registers of SV blocking temporaries in clocked blocks (`t = d; q <= t;`) that nothing outside the
        block reads: synthesis removes them, and every reader inside the block already sees the new value."""
        cand = getattr(self, '_prunable', None)
        if not cand:
            return
        find = self.uf.find
        read = set()
        for c in self.cells:
            for p, nets in c.pins.items():
                if c.info.pin_dir.get(p, 'input') in ('input', 'inout'):
                    read.update(find(x) for x in nets)
        for name, direc, bits in self.ports:
            read.update(find(b) for b in bits)
        drop = set()
        for c in cand:
            q = c.pins.get('Q', ())
            if q and not any(find(x) in read for x in q):
                drop.add(id(c))
        if drop:
            gone = {x for c in cand if id(c) in drop for x in c.pins.get('Q', ())}
            self.cells[:] = [c for c in self.cells if id(c) not in drop]
            if self.schem is not None:      # the drawing drops the same registers
                self.schem.cells[:] = [
                    c for c in self.schem.cells
                    if not (c['type'].startswith('DFF') and
                            all(not isinstance(v, list) or all(b in gone for b in v)
                                for pn, dr, v in c['pins'] if dr == 'out') and
                            any(isinstance(v, list) and v for pn, dr, v in c['pins'] if dr == 'out'))]

    def _resolve_blackboxes(self):
        """Pin directions of instances of undefined modules/entities, from the connections: a pin on a net that
        nothing else drives (and that is read elsewhere or is an output port) is an output; a pin on a driven net
        is an input; otherwise 'unknown' (connected as an input)."""
        bbs = getattr(self, '_bboxes', None)
        if not bbs:
            return
        find = self.uf.find
        bbset = {id(c) for c, _, _ in bbs}
        driven, read = set(), set()
        for c in self.cells:
            if id(c) in bbset:
                continue
            for p, nets in c.pins.items():
                dirn = c.info.pin_dir.get(p, 'input')
                tgt = driven if dirn in ('output', 'inout') else read
                for x in nets:
                    tgt.add(find(x))
                if dirn == 'inout':
                    read.update(find(x) for x in nets)
        for name, direc, bits in self.ports:
            for b in bits:
                (driven if direc in ('input', 'inout') else read).add(find(b))
        by_type = defaultdict(list)
        for c, full, sch in bbs:
            declared = bool(c.info.select_pins)
            guess = {}
            for p, nets in c.pins.items():
                roots = [find(x) for x in nets]
                if p in c.info.select_pins:                      # declared by a VHDL component
                    guess[p] = c.info.pin_dir.get(p, 'input')
                elif not roots:
                    guess[p] = 'unknown'
                elif any(r in driven for r in roots):
                    guess[p] = 'input'
                elif any(r in read for r in roots):
                    guess[p] = 'output'
                else:
                    guess[p] = 'unknown'
            c.info.pin_dir = {p: ('output' if g == 'output' else 'input') for p, g in guess.items()}
            c.info.select_pins = set()
            if sch is not None:
                sch['pins'] = [(pn, {'output': 'out', 'input': 'in'}.get(guess.get(pn), 'unknown'), v)
                               for pn, _, v in sch['pins']]
            by_type[c.ctype].append((full, guess, declared))
        for t, lst in by_type.items():
            full, guess, _ = lst[0]
            self.warn('blackbox: module/entity %s not found (%d instance(s), e.g. %s); pin directions %s (%s); '
                      'every input reaches every output; give its source file for exact results' % (
                          t, len(lst), full, 'from its component declaration' if lst[0][2] else
                          'guessed from the connections', ', '.join('%s=%s' % (p, {'input': 'in', 'output': 'out'}.get(g, '?'))
                                                       for p, g in list(guess.items())[:12])))

    @staticmethod
    def _generic_value(v, kind):
        """-G value text -> (value, None) or (None, reason).  kind: the declared kind of the parameter/generic
        (int bool bit vector string enum, or None when unknown); a value that does not fit the kind is refused."""
        def ev(text, lk=lambda nm: None):
            try:
                return const_eval(tokenize(text), lk), True
            except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError,
                    RecursionError):
                return None, False
        low = v.lower()
        bit = re.match(r"^'([01])'$", v)
        bstr = re.match(r'^([bxo]?)"([0-9a-fA-F_]+)"$', v)
        word = re.match(r'^[A-Za-z_][\w ]*$', v) and not v.isdigit()
        if kind == 'string':
            if v.startswith('"') and v.endswith('"') and len(v) >= 2:
                return ev(v)[0], None
            return ev('"%s"' % v.replace('"', ''))[0], None
        if bit:
            if kind in ('int',):
                return None, "'%s' is a bit literal and the generic is an integer" % bit.group(1)
            return int(bit.group(1)), None
        if low in ('true', 'false'):
            if kind in ('int', 'vector'):
                return None, '%s is a boolean and the generic is %s' % (v, 'an integer' if kind == 'int' else
                                                                          'a vector')
            return (1 if low == 'true' else 0), None
        if bstr and bstr.group(1):
            if kind in ('int', 'bool', 'bit'):
                return None, 'a bit string does not fit a generic of type %s' % kind
            r, ok = ev("'%s%s" % ({'b': 'b', 'x': 'h', 'o': 'o'}[bstr.group(1)], bstr.group(2)))
            return (r, None) if ok else (None, 'not a valid bit string')
        if word:
            if kind in ('enum', None):                       # an enum literal or a package constant
                r, ok = ev(v, vparse.pkg_value)
                if ok and r is not None:
                    return r, None
            return None, 'not a number (bare words are accepted only for string generics%s)' % (
                '' if kind != 'enum' else ' and known enum literals')
        r, ok = ev(v)
        if ok:
            if kind == 'bool' and r not in (0, 1):
                return None, 'the generic is boolean'
            if kind == 'int' and re.match(r'^[+-]?\d*\.\d*([eE][+-]?\d+)?$|^[+-]?\d+[eE][+-]?\d+$', v.strip()):
                try:
                    fv = float(v)
                except ValueError:
                    fv = None
                if fv is None or fv != int(fv):
                    return None, '%s is not an integer (the parameter is an integer)' % v
            return r, None
        return None, "use an integer, '0'/'1', true/false, a bit string x\"FF\" or a quoted string"

    @staticmethod
    def _match_param(mod, name):
        names = [x[1] for x in mod.items if x[0] in ('param', 'ptype')]
        if name in names:
            return name
        low = [x for x in names if x.lower() == name.lower()]
        return low[0] if low else None

    def _uniq(self, name):
        if name not in self.names:
            self.names.add(name)
            return name
        nxt = self.__dict__.setdefault('_uniq_next', {})
        k = nxt.get(name, 1)             # names are never removed: the first free suffix is >= the last one
        while '%s_%d' % (name, k) in self.names:
            k += 1
        nxt[name] = k + 1
        uname = '%s_%d' % (name, k)
        self.names.add(uname)
        return uname

    def _declare(self, scope, name, spec, unpacked, line):
        if spec is not None and spec[0] == 't' and isinstance(spec[2], vparse.SignedDims) and not unpacked:
            scope.signed.add(name)
        if spec is not None and spec[0] != 't' and spec[0] != 'arr':     # legacy: bare range tokens
            spec = ('t', None, [spec])
        if unpacked:
            if any(not r or (len(r) == 1 and r[0][1] in ('$', '*')) for r in unpacked):
                scope.mem.add(name)                     # queue / dynamic / associative array
                scope.nets[name] = [name]
                return
            spec = ('arr', unpacked, spec or ('t', None, []))
        if spec is None:
            if name not in scope.nets:
                scope.nets[name] = [name]
            return
        try:
            is_arr = self._is_array(spec, scope)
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
        except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError, RecursionError):
            if unpacked:
                scope.mem.add(name)
                scope.nets[name] = [name]
                self.warn('array: cannot evaluate the dimensions of %s%s (line %s); one memory node' % (
                    scope.prefix, name, line))
                return
            self.warn('range: cannot evaluate range of %s%s (line %s); treated as 1 node' % (scope.prefix, name, line))
            scope.nets.setdefault(name, [name])
            return
        total = 1
        for a, b in dims:
            total *= abs(a - b) + 1
        if is_arr and total > ARRAY_BITS[0]:
            self.warn('array: %s%s has %d bits (> %d, --max-array-bits); kept as one memory node (line %s)' % (
                scope.prefix, name, total, ARRAY_BITS[0], line))
            scope.mem.add(name)
            scope.nets[name] = [name]
            return
        if total > MAX_BITS or (self._netbits + total > self.max_netbits):
            size = str(total) if total < 10 ** 12 else '~2^%d' % (total.bit_length() - 1)
            why = '> %d bits per vector' % MAX_BITS if total > MAX_BITS else \
                'design net-bit budget %d reached' % self.max_netbits
            self.warn('range: %s%s has %s bits (%s, line %s); treated as 1 node' % (scope.prefix, name, size, why,
                                                                                   line))
            scope.nets[name] = [name]
            return
        self._netbits += total
        scope.vtype[name] = (spec, scope)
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

    def _is_array(self, spec, ctx, depth=0):
        """True if the outermost dimension of spec is unpacked (an array type / unpacked declaration)."""
        if depth > 64 or spec is None:
            return False
        if spec[0] == 'arr':
            return True
        if spec[0] == 't' and not spec[2] and spec[1] is not None and spec[1][0] == 'user':
            spec2, ctx2 = self._find_type(spec[1][1], spec[1][2], ctx)
            return self._is_array(spec2, ctx2, depth + 1)
        return False

    # -- data types
    @staticmethod
    def _range(rng, lookup):
        c = find_top(rng, (':',))
        if c < 0:
            return const_eval(rng, lookup) - 1, 0
        return const_eval(rng[:c], lookup), const_eval(rng[c + 1:], lookup)

    def _lookup_fn(self, ctx):
        if isinstance(ctx, Scope):
            return ctx.lk
        return vparse.PkgLookup(ctx)

    def _find_type(self, pkg, name, ctx):
        """(spec, ctx of its declaration) for a type name, or raise TypeError_.

        Search order: explicit pkg::, the declaring scope chain (module typedefs, type parameters), packages
        imported by the module, the compilation unit, then any package - only if exactly one package defines it."""
        if pkg is not None:
            spec = TYPEDEFS.get(pkg, {}).get(name)
            if spec is None:
                raise TypeError_('type %s::%s' % (pkg, name))
            return spec, pkg
        if isinstance(ctx, Scope):
            s = ctx
            while s is not None:
                if name in s.types:
                    t = s.types[name]
                    if t[0] == 'bound':             # type parameter override: (spec, ctx of the instantiation)
                        return t[1], t[2]
                    return t, s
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
        """Packed dimensions [(msb, lsb)], outermost first, of a type spec; [] = 1 bit.
        An 'arr' (unpacked / VHDL array) spec contributes its element dimensions after the array ones."""
        if depth > 64:
            raise TypeError_('type (typedef nesting too deep)')
        if spec[0] == 'mem':
            raise TypeError_('mem')
        lookup = self._lookup_fn(ctx)
        if spec[0] == 'arr':
            own = [self._range(r, lookup) for r in spec[1]]
            return own + self._type_dims(spec[2], ctx, depth + 1)
        _, base, dims = spec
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
            for mspec, names in base[1]:
                cnt = names if isinstance(names, int) else len(names)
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

    def _type_width(self, spec, ctx):
        w = 1
        for a, b in self._type_dims(spec, ctx, 0):
            w *= abs(a - b) + 1
        return w

    def _shape(self, spec, ctx, depth=0):
        """(dims, leaf) of a type for field/element selection: dims down to a struct leaf
        (leaf = ('struct', members, is_union, ctx)) or to single bits (leaf None)."""
        if depth > 64 or spec is None:
            return [], None
        if spec[0] == 'mem':
            raise TypeError_('mem')
        lookup = self._lookup_fn(ctx)
        if spec[0] == 'arr':
            d, leaf = self._shape(spec[2], ctx, depth + 1)
            return [self._range(r, lookup) for r in spec[1]] + d, leaf
        _, base, dims = spec
        own = [self._range(r, lookup) for r in dims]
        if base is None:
            return own, None
        if base[0] == 'user':
            spec2, ctx2 = self._find_type(base[1], base[2], ctx)
            d, leaf = self._shape(spec2, ctx2, depth + 1)
            return own + d, leaf
        if base[0] == 'struct':
            return own, ('struct', base[1], base[2], ctx)
        return own + self._type_dims(('t', base, []), ctx, depth + 1), None

    def _type_from_toks(self, toks, scope):
        """Type spec written as tokens (type parameter value, $bits argument) or None."""
        if not toks:
            return None
        if len(toks) == 1 and toks[0][0] in ID_KINDS:
            try:
                self._find_type(None, toks[0][1], scope)
                return ('t', ('user', None, toks[0][1]), [])
            except TypeError_:
                return None
        if len(toks) == 3 and toks[1][1] == '::':
            if toks[2][1] in TYPEDEFS.get(toks[0][1], {}):
                return ('t', ('user', toks[0][1], toks[2][1]), [])
            return None
        spec, j, _, had = parse_data_type(toks)
        if j == len(toks) and (had or spec is not None):
            return spec or ('t', None, [])
        return None

    def _type_override(self, toks, scope):
        spec = self._type_from_toks(toks, scope)
        if spec is None:
            self.warn('param: cannot use %r as a type parameter value' % ' '.join(t[1] for t in toks))
            return None
        return ('bound', spec, scope)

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
        self._tick()
        if self.schem is not None:
            self.schem.on_scope(scope)
        for it in items:
            self._tick()
            t = it[0]
            if t == 'param':
                _, name, toks, local = it
                if not local and overrides and name in overrides:
                    scope.env[name] = overrides[name]
                    continue
                if not toks:        # no default and no override
                    scope.excl.add(name)
                    if not local and overrides is not None:
                        self.warn('param: %s%s parameter/generic %s has no default and no override; widths using '
                                  'it are not evaluated (give -G %s=VALUE for the top)' % (
                                      scope.prefix or '', scope.module.name, name, name))
                    continue
                try:
                    scope.env[name] = const_eval(toks, scope.lk)
                except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError,
                        RecursionError):
                    scope.excl.add(name)
            elif t == 'ptype':
                _, name, toks, local = it
                scope.excl.add(name)
                if not local and overrides and overrides.get(name) is not None:
                    scope.types[name] = overrides[name]
                    continue
                spec = self._type_from_toks(toks, scope)
                if spec is None:
                    self.warn('type: type parameter %s%s has no usable default (%s)' % (
                        scope.prefix, name, ' '.join(x[1] for x in toks) or 'none'))
                    continue
                scope.types[name] = spec
            elif t == 'typedef':
                scope.types[it[1]] = it[2]
                self._enum_consts(it[2], scope)
            elif t == 'net':
                spec = it[2]
                if self._iface_type(spec) is not None:      # `bus_if m` interface port / declaration
                    if it[1] not in scope.ifaces:
                        self._local_iface(scope, it[1], self._iface_type(spec), None, it[3] or [], it[4])
                    continue
                self._declare(scope, it[1], spec, it[3], it[4])
                self._enum_consts(spec, scope)
            elif t == 'excl':
                scope.excl.add(it[1])
        for it in items:                    # interface instances before the logic that uses them
            if it[0] == 'inst' and self._is_iface_mod(it[1]):
                try:
                    self._iface_inst(it, scope)
                except (ConstError, ParseError, IndexError) as e:
                    self.warn('elab: %sinterface %s line %s: %s' % (scope.prefix, it[2], it[5], e))
        for it in items:
            t = it[0]
            try:
                if t == 'inst' and self._is_iface_mod(it[1]):
                    continue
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
                elif t == 'gencase':
                    self._gencase(it, scope)
                elif t == 'genblk':
                    sub = Scope(scope.prefix + (it[1] + '.' if it[1] else ''), scope.module, scope)
                    self._elab_items(it[2], sub, None)
            except (ConstError, ParseError, IndexError, TypeError_, RecursionError) as e:
                self.warn('elab: %s%s line %s: %s' % (scope.prefix, t, it[-1] if t != 'inst' else it[5], e))

    # ------------------------------------------------------------------ budgets
    def _tick(self, n=1):
        """Work / wall-clock budget for elaboration (hostile generate loops, huge designs)."""
        self._work += n
        if self._work > self.work_limit:
            raise ElabBudget('elaboration work limit exceeded (%d generate scopes / statements); the design '
                             'is too large or a generate loop runs away - use --top on a sub-module' % self.work_limit)
        if self._work & 1023 == 0 and time.time() > self._deadline:
            raise ElabBudget('elaboration time limit exceeded (%d s, --time-limit)' % self.time_limit)

    # ------------------------------------------------------------------ enums, $bits, constant functions
    def _enum_consts(self, spec, scope):
        """Enum members declared in a module become constants (never implicit nets)."""
        if not spec or spec[0] != 't' or spec[1] is None or spec[1][0] != 'enum':
            return
        val = 0
        for part in split_top(spec[1][2], ','):
            if not part or part[0][0] not in ID_KINDS:
                continue
            eq = find_top(part, ('=',))
            if eq > 0:
                try:
                    val = const_eval(part[eq + 1:], scope.lk)
                except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError):
                    pass
            scope.env.setdefault(part[0][1], val)
            val += 1

    def _sys_func(self, fn, inner, ctx):
        """$bits/$size/$high/$low/$left/$right/$dimensions of a type or a signal; None if unknown."""
        try:
            tctx = ctx if ctx is not None else '$unit'
            spec = self._type_from_toks(inner, ctx if isinstance(ctx, Scope) else None) \
                if isinstance(ctx, Scope) else None
            if spec is None and not isinstance(ctx, Scope) and inner and len(inner) in (1, 3):
                pk, nm = (inner[0][1], inner[2][1]) if len(inner) == 3 else (None, inner[0][1])
                try:
                    spec2, tctx = self._find_type(pk, nm, ctx)
                    spec = spec2
                except TypeError_:
                    spec = None
            if spec is not None:
                dims = self._type_dims(spec, tctx, 0)
            elif isinstance(ctx, Scope):
                dims = None
                if len(inner) == 1 and inner[0][0] in ID_KINDS:
                    sc = ctx.find(inner[0][1])
                    if sc is not None and inner[0][1] in sc.vtype:
                        vt = sc.vtype[inner[0][1]]
                        dims = self._type_dims(vt[0], vt[1], 0)
                    elif sc is not None:
                        w = len(sc.nets[inner[0][1]])
                        dims = [(w - 1, 0)] if w > 1 else []
                if dims is None:
                    bits = self.refs(inner, ctx, [])
                    if not bits:
                        return None
                    dims = [(len(bits) - 1, 0)] if len(bits) > 1 else []
            else:
                return None
        except (TypeError_, ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError):
            return None
        if fn == '$bits':
            w = 1
            for a, b in dims:
                w *= abs(a - b) + 1
            return w
        if fn == '$dimensions':
            return max(1, len(dims))
        a, b = dims[0] if dims else (0, 0)
        return {'$size': abs(a - b) + 1, '$left': a, '$right': b, '$high': max(a, b),
                '$low': min(a, b)}.get(fn)

    def _const_func(self, name, args, ctx):
        """Evaluate a constant user function call (Verilog/SV/VHDL-translated body); None if not possible."""
        pkg = None
        if '::' in name:
            pkg, name = name.split('::', 1)
        if pkg is not None:
            order = [pkg]
        elif isinstance(ctx, Scope):
            order = [ctx.module.name] + list(ctx.module.imports) + ['$unit']
        elif ctx:
            order = [ctx]
        else:
            order = []
        fd = None
        for o in order:
            fd = FUNCDEFS.get(o, {}).get(name)
            if fd is not None:
                break
        if fd is None:
            owners = [o for o, t in FUNCDEFS.items() if name in t]
            if len(owners) != 1:
                return None
            fd = FUNCDEFS[owners[0]][name]
        if self._fdepth > 16:
            return None
        anames, body = fd
        env = dict(zip(anames, args))
        env[name] = 0
        outer = self._lookup_fn(ctx) if ctx is not None else (lambda nm: None)
        lk = _EnvLookup(env, outer, ctx)
        self._fdepth += 1
        try:
            self._exec(body, env, lk, [20000])
        except _Return as r:
            return r.value
        except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError, RecursionError):
            return None
        finally:
            self._fdepth -= 1
        return env[name]

    _DECL_KW = {'int', 'integer', 'logic', 'bit', 'reg', 'byte', 'shortint', 'longint', 'automatic', 'static',
                'unsigned', 'signed', 'var', 'const', 'genvar'}

    def _exec(self, toks, env, lk, budget):
        """Tiny interpreter for constant function bodies: begin/end, if/else, for, while, repeat, return,
        local declarations and assignments to plain variables."""
        i, n = 0, len(toks)
        while i < n:
            budget[0] -= 1
            FUNC_WORK[0] -= 1
            if budget[0] < 0:
                raise ConstError('constant function too long')
            if FUNC_WORK[0] < 0:
                raise ConstError('constant functions: total work budget of the run used up')
            if not FUNC_WORK[0] & 0xFFF:
                vparse.check_deadline('evaluating constant functions')
            v = toks[i][1]
            if v in (';', 'end'):
                i += 1
                continue
            if v == 'begin':
                j = stmt_end(toks, i)
                k = i + 1
                if k + 1 < n and toks[k][1] == ':':
                    k += 2
                e = j - 1
                while e > k and toks[e][1] != 'end':
                    e -= 1
                self._exec(toks[k:e], env, lk, budget)
                i = j
                continue
            if v == 'if':
                c_end = match_close(toks, i + 1)
                c = const_eval(toks[i + 2:c_end], lk)
                j = stmt_end(toks, c_end + 1)
                if c:
                    self._exec(toks[c_end + 1:j], env, lk, budget)
                if j < n and toks[j][1] == 'else':
                    k = stmt_end(toks, j + 1)
                    if not c:
                        self._exec(toks[j + 1:k], env, lk, budget)
                    j = k
                i = j
                continue
            if v in ('for', 'while', 'repeat'):
                h_end = match_close(toks, i + 1)
                hdr = toks[i + 2:h_end]
                j = stmt_end(toks, h_end + 1)
                body = toks[h_end + 1:j]
                if v == 'for':
                    segs = split_top(hdr, ';')
                    if len(segs) != 3:
                        raise ConstError('for')
                    self._exec(segs[0] + [('op', ';', 0)], env, lk, budget)
                    while const_eval(segs[1], lk):
                        self._exec(body, env, lk, budget)
                        self._exec(segs[2] + [('op', ';', 0)], env, lk, budget)
                elif v == 'while':
                    while const_eval(hdr, lk):
                        self._exec(body, env, lk, budget)
                else:
                    for _ in range(max(0, min(const_eval(hdr, lk), 100000))):
                        self._exec(body, env, lk, budget)
                i = j
                continue
            j = stmt_end(toks, i)
            st = [t for t in toks[i:j] if t[1] != ';']
            i = j
            if not st:
                continue
            if st[0][1] == 'return':
                raise _Return(const_eval(st[1:], lk) if len(st) > 1 else 0)
            if st[0][1] in ('case', 'casez', 'casex', 'unique', 'priority', 'foreach'):
                raise ConstError('unsupported statement in constant function')
            if st[0][1] in self._DECL_KW:
                spec, k, _, _ = parse_data_type(st)
                for part in split_top(st[k:], ','):
                    if part and part[0][0] in ID_KINDS:
                        eq = find_top(part, ('=',))
                        env[part[0][1]] = const_eval(part[eq + 1:], lk) if eq > 0 else 0
                continue
            if len(st) == 2 and st[1][1] in ('++', '--') and st[0][1] in env:
                env[st[0][1]] += 1 if st[1][1] == '++' else -1
                continue
            if len(st) == 2 and st[0][1] in ('++', '--') and st[1][1] in env:
                env[st[1][1]] += 1 if st[0][1] == '++' else -1
                continue
            k = find_top(st, ('=', '+=', '-=', '*=', '/=', '<<=', '>>=', '|=', '&=', '<='))
            if k != 1 or st[0][0] not in ID_KINDS:
                raise ConstError('unsupported statement in constant function')
            val = const_eval(st[2:], lk)
            op = st[1][1]
            if op not in ('=', '<='):
                val = vparse._apply(op[:-1], env.get(st[0][1], 0), val)
            env[st[0][1]] = val

    # ------------------------------------------------------------------ typed selections (struct fields, ifaces)
    def _chain(self, toks, j):
        """Selections after a name: [('s', sel tokens) | ('f', field)], index after them."""
        chain = []
        n = len(toks)
        while j < n:
            if toks[j][1] == '[':
                e = match_close(toks, j)
                chain.append(('s', toks[j + 1:e]))
                j = e + 1
            elif toks[j][1] == '.' and j + 1 < n and toks[j + 1][0] in ID_KINDS:
                chain.append(('f', toks[j + 1][1]))
                j += 2
            else:
                break
        return chain, j

    def _typed_path(self, scope, name, chain, idx_out):
        """Bits of name<chain> through interface instances, struct fields and array elements; None if the
        path cannot be resolved (caller falls back to the whole signal)."""
        sc = scope.find(name)
        if sc is None:
            ifs = scope.find_iface(name)
            if ifs is None:
                return None
            k = 0
            while k < len(chain) and chain[k][0] == 's':
                idx = self.eval_sel(chain[k][1], scope)
                if not isinstance(ifs, IfaceArray) or not idx or len(idx) != 1 or idx[0] not in ifs.scopes:
                    return None
                ifs = ifs.scopes[idx[0]]
                k += 1
            if isinstance(ifs, IfaceArray) or k >= len(chain) or chain[k][0] != 'f':
                return None
            sig = chain[k][1]
            if sig in ifs.ifaces:                   # nested interface
                return self._typed_path(ifs, sig, chain[k + 1:], idx_out)
            if sig not in ifs.nets:
                if sig in ifs.env:
                    return []                       # interface parameter
                return None
            return self._view(ifs, sig, chain[k + 1:], scope, idx_out)
        return self._view(sc, name, chain, scope, idx_out)

    def _view(self, sc, name, chain, escope, idx_out):
        bits = sc.nets[name]
        if name in sc.mem:
            for kind, x in chain:
                if kind == 's':
                    self.refs(x, escope, idx_out)
            return [sc.prefix + name]
        vt = sc.vtype.get(name)
        try:
            if vt is None:
                dims, leaf = ([(len(bits) - 1, 0)] if len(bits) > 1 else []), None
            else:
                dims, leaf = self._shape(vt[0], vt[1])
        except (TypeError_, ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError):
            return None
        lists = [list(bits)]
        for kind, x in chain:
            if kind == 's':
                if not dims:
                    if leaf is None:
                        return None
                    w = self._struct_width(leaf)
                    dims, leaf = [(w - 1, 0)], None
                a, b = dims[0]
                size = abs(a - b) + 1
                rng = find_top(x, (':', '+:', '-:')) >= 0
                idx = self.eval_sel(x, escope)
                dyn = idx is None
                if dyn:
                    self.refs(x, escope, idx_out)
                    step = -1 if a >= b else 1
                    idx = list(range(a, b + step, step))
                new = []
                for L in lists:
                    if len(L) % size:
                        return None
                    esz = len(L) // size
                    chunks = []
                    for i in idx:
                        pos = (a - i) if a >= b else (i - a)
                        if pos < 0 or pos >= size:
                            return None
                        chunks.append(L[pos * esz:(pos + 1) * esz])
                    if dyn:
                        new += chunks
                    elif rng:
                        new.append([y for c in chunks for y in c])
                    else:
                        new += chunks
                lists = new
                if rng and not dyn:
                    dims = [(idx[0], idx[-1])] + dims[1:]
                else:
                    dims = dims[1:]
            else:
                if dims or leaf is None:
                    return None
                _, members, union, ctx = leaf
                widths = []
                found = None
                for mspec, names in members:
                    mw = self._type_width(mspec, ctx) if mspec is not None else 1
                    for nm in (names if not isinstance(names, int) else []):
                        widths.append((nm, mw, mspec))
                total = max(w for _, w, _ in widths) if union else sum(w for _, w, _ in widths)
                off = 0
                for nm, mw, mspec in widths:
                    if nm == x:
                        found = (total - mw if union else off, mw, mspec)
                        break
                    off += mw
                if found is None:
                    return None
                o, mw, mspec = found
                new = []
                for L in lists:
                    if len(L) != total:
                        return None
                    new.append(L[o:o + mw])
                lists = new
                dims, leaf = self._shape(mspec, ctx) if mspec is not None else ([], None)
        return [sc.prefix + y for L in lists for y in L]

    def _struct_width(self, leaf):
        return self._type_width(('t', ('struct', leaf[1], leaf[2]), []), leaf[3])

    def _cast_width(self, prefix, scope):
        """Width of a cast prefix token list (N'(x), type_t'(x)); None = keep (signed'/unsigned')."""
        if len(prefix) == 1 and prefix[0][0] == 'num':
            return int(parse_number(prefix[0][1])[0])
        if len(prefix) == 1 and prefix[0][1] in ('signed', 'unsigned', 'const'):
            return None
        if prefix and prefix[0][1] == '(' and match_close(prefix, 0) == len(prefix) - 1:
            return const_eval(prefix[1:-1], scope.lk)
        spec = self._type_from_toks(prefix, scope)
        if spec is None:
            return const_eval(prefix, scope.lk)
        return self._type_width(spec, scope)

    def _dyn_sets(self, p, scope):
        """LSB-first fan-in sets of `name[dynamic index]` reads: element bit k depends on bit k of every
        element plus the index bits.  None if p is not such a read."""
        if not p or p[0][0] not in ID_KINDS or len(p) < 4 or p[1][1] != '[' or match_close(p, 1) != len(p) - 1:
            return None
        name = p[0][1]
        sc = scope.find(name)
        if sc is None or name in sc.mem:
            return None
        sel = p[2:-1]
        if find_top(sel, (':', '+:', '-:')) >= 0 or self.eval_sel(sel, scope) is not None:
            return None
        bits = [sc.prefix + b for b in sc.nets[name]]
        dims = sc.dims.get(name)
        size = (abs(dims[0][0] - dims[0][1]) + 1) if dims else len(bits)
        if not size or len(bits) % size:
            return None
        esz = len(bits) // size
        idx = frozenset(x for x in self.refs(sel, scope, []) if not is_const(x))
        out = []
        for k in range(esz):
            out.append(frozenset(bits[e * esz + esz - 1 - k] for e in range(size)) | idx)
        return out

    # -- expression helpers
    def eval_sel(self, sel, scope):
        c = find_top(sel, (':', '+:', '-:'))
        try:
            if c < 0:
                return [const_eval(sel, scope.lk)]
            a = const_eval(sel[:c], scope.lk)
            b = const_eval(sel[c + 1:], scope.lk)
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
            if k == 'id' and v in vparse.SYS_TYPE_FUNCS and i + 1 < n and toks[i + 1][1] == '(':
                i = match_close(toks, i + 1) + 1        # $bits(x) / $size(x): no data dependency on x
                continue
            if k == 'esc' or (k == 'id' and v not in KEYWORDS and not v.startswith('$')):
                j = i + 1
                if k == 'id' and j < n and toks[j][1] == '(':
                    i += 1
                    continue
                if j + 1 < n and toks[j][1] == "'" and toks[j + 1][1] == '(':      # type_t'(x) cast
                    i += 1
                    continue
                if j < n and toks[j][1] == '::':
                    i = j + 2
                    continue
                if i > 0 and toks[i - 1][1] == '.':
                    i += 1
                    continue
                if j < n and toks[j][1] == ':' and i > 0 and toks[i - 1][1] in ("'{", ','):
                    i += 1                  # assignment-pattern key '{field: value}: a label, not a signal
                    continue
                sels = []
                while j < n and toks[j][1] == '[':
                    e = match_close(toks, j)
                    sels.append(toks[j + 1:e])
                    j = e + 1
                if (j + 1 < n and toks[j][1] == '.' and toks[j + 1][0] in ID_KINDS) or \
                        (scope.ifaces or self._has_iface) and scope.find(v) is None and scope.find_iface(v) is not None:
                    chain, j2 = self._chain(toks, i + 1)
                    bits = self._typed_path(scope, v, chain, idx_out if idx_out is not None else out)
                    if bits is not None:
                        out.extend(bits)
                        i = j2
                        continue
                    if scope.find(v) is None and scope.find_iface(v) is not None:
                        self.warn('iface: cannot resolve %s%s in %s' % (
                            v, ''.join('.' + x if k2 == 'f' else '[..]' for k2, x in chain), scope.prefix or 'top'))
                        i = j2
                        continue
                    if scope.find(v) is not None:
                        self.warn('struct: cannot resolve field/element selection %s%s (%s); whole signal used' % (
                            v, ''.join('.' + x if k2 == 'f' else '[..]' for k2, x in chain), scope.prefix or 'top'))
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
                        rep = const_eval(p[:k], scope.lk)
                    except (ConstError, ParseError):
                        return None
                    sub = self.wiring(p[k:], scope)
                    rep = max(0, min(rep, 4096))
                    if sub is None or len(sub) * rep > MAX_BITS:
                        return None
                    return sub * rep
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
        if n >= 4 and v0 in ('$signed', '$unsigned') and toks[1][1] == '(' and match_close(toks, 1) == n - 1:
            return self.wiring(toks[2:-1], scope)
        if n >= 4 and toks[1][1] == "'" and toks[2][1] == '(' and match_close(toks, 2) == n - 1:
            return self._cast_wiring(toks[:1], toks[3:-1], scope)
        if n >= 4 and v0 == '(' and match_close(toks, 0) + 2 < n and toks[match_close(toks, 0) + 1][1] == "'" and \
                toks[match_close(toks, 0) + 2][1] == '(' and match_close(toks, match_close(toks, 0) + 2) == n - 1:
            c = match_close(toks, 0)
            return self._cast_wiring(toks[:c + 1], toks[c + 3:-1], scope)
        if toks[0][0] in ID_KINDS and (toks[0][0] == 'esc' or v0 not in KEYWORDS) and not v0.startswith('$'):
            j = 1
            sels = []
            while j < n and toks[j][1] == '[':
                e = match_close(toks, j)
                sels.append(toks[j + 1:e])
                j = e + 1
            if j != n or ((scope.ifaces or self._has_iface) and scope.find(v0) is None and
                          scope.find_iface(v0) is not None):
                if j < n and toks[j][1] != '.':
                    return None
                chain, j2 = self._chain(toks, 1)
                if j2 != n or any(kd == 's' and self.eval_sel(x, scope) is None for kd, x in chain):
                    return None
                idx = []
                bits = self._typed_path(scope, v0, chain, idx)
                return bits if bits is not None and not idx else None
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

    def _cast_wiring(self, prefix, inner, scope):
        w = self.wiring(inner, scope)
        if w is None:
            return None
        try:
            W = self._cast_width(prefix, scope)
        except (ConstError, ParseError, TypeError_, ZeroDivisionError, OverflowError, ValueError, IndexError):
            return None
        if W is None or W <= 0 or W > 4096:
            return w
        if len(w) >= W:
            return w[len(w) - W:]
        if w and self.is_signed(inner, scope):      # size cast of a signed operand: sign extension
            return [w[0]] * (W - len(w)) + w
        return [CONST_PREFIX + '0'] * (W - len(w)) + w

    def is_signed(self, toks, scope, depth=0):
        """True when an operand is a signed value: signed'(x), $signed(x), N'(signed x), a whole net declared
        signed.  Selects, concatenations and anything else are unsigned (IEEE 1800 11.8.1)."""
        n = len(toks)
        if not n or depth > 32:
            return False
        while n >= 2 and toks[0][1] == '(' and match_close(toks, 0) == n - 1:
            toks = toks[1:-1]
            n -= 2
        if not n:
            return False
        v0 = toks[0][1]
        if n >= 4 and v0 in ('$signed', '$unsigned') and toks[1][1] == '(' and match_close(toks, 1) == n - 1:
            return v0 == '$signed'
        if n >= 4 and toks[1][1] == "'" and toks[2][1] == '(' and match_close(toks, 2) == n - 1:
            if v0 in ('signed', 'unsigned'):
                return v0 == 'signed'
            if toks[0][0] == 'num':
                return self.is_signed(toks[3:-1], scope, depth + 1)
            return False
        if v0 == '(' :
            c = match_close(toks, 0)
            if c + 2 < n and toks[c + 1][1] == "'" and toks[c + 2][1] == '(' and match_close(toks, c + 2) == n - 1:
                return self.is_signed(toks[c + 3:-1], scope, depth + 1)
            return False
        if n == 1 and toks[0][0] in ID_KINDS:
            sc = scope.find(v0)
            return sc is not None and v0 in sc.signed
        return False

    def sign_extend(self, toks, scope, bits, W):
        """bits (MSB first) of `toks` widened to W bits: sign-extended when the operand is signed."""
        if bits and len(bits) < W and self.is_signed(toks, scope):
            return [bits[0]] * (W - len(bits)) + list(bits)
        return bits

    _BITWISE = {'&', '|', '^', '~^', '^~'}
    _ARITH = {'+', '-', '*'}

    def bitmap(self, toks, scope, W, depth=0):
        """Per-bit fan-in of an expression for a W-bit result, LSB-aligned.

        Returns a list of W sets (index 0 = MSB) or None when the expression is not a
        recognised bitwise / arithmetic / mux form.  Bitwise ops and ?: map bit k to bit k;
        + - * map bit k to operand bits <= k (carry chain)."""
        if depth > 16 or not toks or W <= 0 or W > MAX_BITS:
            return None
        self._bm_calls = getattr(self, '_bm_calls', 0) + 1
        if not self._bm_calls & 1023 and time.time() > self._deadline:
            raise ElabBudget('elaboration time limit exceeded (%d s, --time-limit)' % self.time_limit)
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
        if arith and W * W > 2 * HUB_LIMIT:
            return None                 # wide carry chain: connected through a hub by the caller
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
                    lsb_sets = self._dyn_sets(p, scope)
                    if lsb_sets is None:
                        return None
                else:
                    if len(parts) == 1 or all(self.is_signed(q, scope) for q in parts):
                        w = self.sign_extend(p, scope, w, W)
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
        self._work += 1
        np_ = 0
        for nets in pins.values():
            np_ += len(nets)
            for x in nets:
                self.uf.find(x)
        self._pins += np_
        if len(self.cells) >= self.max_cells or self._pins > self.max_pins:
            raise ElabBudget('design too large: more than %d cells or %d pin connections (budget scales with the '
                             'input size); use --top on a sub-module' % (self.max_cells, self.max_pins))
        self.cells.append(Cell(name, ctype, info, pins, src))
        self.leaf_types[ctype] += 1

    def _add_comb(self, name, info, ins, outs, src=None):
        outs = [o for o in dict.fromkeys(outs) if not is_const(o)]
        if not outs:
            return
        ins = [i for i in dict.fromkeys(ins) if not is_const(i)]
        if len(ins) * len(outs) > HUB_LIMIT and len(outs) > 1:
            ins = self.hub(ins, name.rsplit('/', 1)[0] + '/' if '/' in name else '', src)
        self._add_cell(self._uniq(name), info.name, info, {'I': ins, 'O': outs}, src)

    def hub(self, bits, prefix, src=None):
        """Wide fan-in (every output bit depends on all of `bits`): one comb cell bits -> hub net, and the
        outputs depend on the hub.  Keeps the graph O(W) instead of O(W^2); adds one level on such paths."""
        bits = [b for b in dict.fromkeys(bits) if not is_const(b)]
        if len(bits) <= 1:
            return bits
        key = (prefix, len(bits), bits[0], bits[-1], hash(tuple(bits)))
        h = self._hubs.get(key)
        if h is None:
            h = self._hubs[key] = prefix + '$hub%d' % len(self._hubs)
            self._add_cell(self._uniq(prefix + 'hub%d' % len(self._hubs)), INFO_COMB.name, INFO_COMB,
                           {'I': bits, 'O': [h]}, src)
        return [h]

    @staticmethod
    def reg_name(bit):
        """`q[3]` -> `q_reg[3]`, `a[1][0]` -> `a_reg[1][0]` (linear: trailing [digits] groups are split off)."""
        k = len(bit)
        while k > 0 and bit[k - 1] == ']':
            o = bit.rfind('[', 0, k - 1)
            if o < 0 or not bit[o + 1:k - 1].isdigit():
                break
            k = o
        if k < len(bit):
            return bit[:k] + '_reg' + bit[k:]
        return bit + '_reg'

    MAX_NEST = 200

    @staticmethod
    def nest_depth(toks):
        """Deepest bracket nesting ( [ { of a token list (linear scan)."""
        d = m = 0
        for k, v, _ in toks:
            if k == 'op':
                if v in ('(', '[', '{', "'{"):
                    d += 1
                    if d > m:
                        m = d
                elif v in (')', ']', '}'):
                    d -= 1
        return m

    def flat_refs(self, toks, scope):
        """Conservative fan-in without recursion: every bit of every net named in toks."""
        out = []
        for k, v, _ in toks:
            if k in ID_KINDS:
                sc = scope.find(v)
                if sc is not None:
                    out.extend(sc.prefix + b for b in sc.nets[v])
        return list(dict.fromkeys(out))

    # -- constructs
    def _assign(self, lhs, rhs, scope, line):
        if self.nest_depth(rhs) > self.MAX_NEST or self.nest_depth(lhs) > self.MAX_NEST:
            self.warn('expr: %s%s:%d: expression nested more than %d levels; connected conservatively' % (
                scope.prefix, scope.module.file, line, self.MAX_NEST))
            outs = self.flat_refs(lhs, scope)
            self._add_comb(scope.prefix + 'assign_L%d' % line, INFO_ASSIGN, self.flat_refs(rhs, scope), outs,
                           '%s:%d' % (scope.module.file, line))
            return
        if self.schem is not None:
            try:
                self.schem.on_assign(lhs, rhs, scope, line)
            except (ConstError, ParseError, IndexError, ValueError, TypeError_, RecursionError):
                pass
        lw = self.wiring(lhs, scope)
        rw = self.wiring(rhs, scope) if lw is not None else None
        if rw is not None and len(rhs) == 1 and rhs[0][0] == 'num' and re.match(r"^'[01xXzZ]$", rhs[0][1]):
            rw = rw * len(lw)                       # '0 / '1 fill literal
        elif rw is not None:
            rw = self.sign_extend(rhs, scope, rw, len(lw))
            if len(rw) < len(lw):               # a narrower (or unsized) value is zero-extended to the target
                rw = ['#0'] * (len(lw) - len(rw)) + list(rw)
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
            return const_eval(toks, scope.lk)
        except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError):
            return None

    def _always(self, it, scope):
        _, kind, sens, body, line = it
        src = '%s:%d' % (scope.module.file, line)
        brk = False
        if any(t[1] == 'for' and t[0] == 'id' for t in body):
            nb, why = vparse.unroll_loops(body, scope.lk)
            brk = any('break' in w for w in why)
            if why:
                self.warn('loop: %s%s: %s; that loop is not unrolled and its assignments are connected '
                          'conservatively (every element it writes depends on every element it reads)' % (
                              scope.prefix, src, '; '.join(dict.fromkeys(why))))
            if len(nb) != len(body) or nb != list(body):
                nb2 = type(body)(nb) if type(body) is not list else nb
                if hasattr(body, '__dict__'):
                    nb2.__dict__.update(body.__dict__)
                body = nb2
                it = (it[0], kind, sens, body, line)
        wc = self.__dict__.setdefault('_walk_cache', {})
        bkey = tuple(body) if len(body) < 20000 else ('id', id(body))
        hit = wc.get(bkey)
        if hit is not None and (bkey[0] != 'id' or hit[0] is body):     # same block text: parse once
            _, assigns, conds, first_if, walked = hit
            walked = list(walked) if walked is not None else None
        else:
            assigns, conds, first_if = scan_procedural(body)
            try:
                walked = vparse.walk_procedural(body)        # per-assignment controlling conditions
            except (ParseError, IndexError, RecursionError):
                walked = None
            if len(wc) < 4096:
                wc[bkey] = (body, assigns, conds, first_if, list(walked) if walked is not None else None)
        cond_bits = []
        if walked is None:
            for c in conds:
                self.refs(c, scope, cond_bits)
            walked = [(lhs, rhs, op, (), None) for lhs, rhs, op in assigns]
        cref = {}
        fan = {}
        pvars = getattr(body, 'vars', ())
        svars = tuple(v for v in pvars if v not in getattr(body, 'visible', ()))     # the schematic's variables
        if pvars:
            vbits = set()
            for v in pvars:
                sc = scope.find(v)
                if sc is not None:
                    vbits.update(sc.prefix + b for b in sc.nets[v])
            cur = {}            # variable bit -> current fan-in (sources after substitution)
            state = set()       # variable bits read before written: registers
        deep = self.nest_depth(body) > self.MAX_NEST
        if deep:
            self.warn('expr: %s%s: expression nested more than %d levels; block connected conservatively' % (
                scope.prefix, src, self.MAX_NEST))
        for k, (lhs, rhs, op, cl, loop) in enumerate(walked):
            lb, idx = [], []
            if deep:
                lb = self.flat_refs(lhs, scope)
                rb = self.flat_refs(rhs, scope) + [b for c in cl for b in self.flat_refs(c, scope)]
                if len(rb) * len(lb) > HUB_LIMIT:
                    rb = self.hub(rb, scope.prefix, src)
                walked[k] = (lb, [], [rb] * len(lb), set(), loop, op)
                if not pvars:
                    for b in lb:
                        fan.setdefault(b, set()).update(rb)
                continue
            self.refs(lhs, scope, lb, idx)
            bm = None
            if not idx and op in ('=', '<=') and loop is None:
                bm = self.bitmap(rhs, scope, len(lb))
            elif idx and op in ('=', '<=') and lb:
                w = self.wiring(rhs, scope)         # mem[addr] <= din: element bit k from din bit k
                if w and len(lb) % len(w) == 0 and len(lb) > len(w):
                    bm = [set() if is_const(x) else {x} for x in w] * (len(lb) // len(w))
            if bm is None:
                rb = self.refs(rhs, scope, [])
                if loop is not None and isinstance(loop, int) and loop + 1 < len(body) and \
                        body[loop + 1][1] == '(':           # a loop left as a loop: its bounds control the writes
                    hk = ('loop', loop)
                    hb = cref.get(hk)
                    if hb is None:
                        head = body[loop + 2:match_close(body, loop + 1)]
                        lv = set()                  # variables of every `for` left in the block: not signals
                        for q2, t in enumerate(body):
                            if t[1] == 'for' and t[0] == 'id' and q2 + 1 < len(body) and body[q2 + 1][1] == '(':
                                h2 = body[q2 + 2:match_close(body, q2 + 1)]
                                init = split_top(h2, ';')[0] if h2 else []
                                lv |= {x[1] for x in init if x[0] in ID_KINDS and x[1] not in KEYWORDS and
                                       scope.find(x[1]) is None}
                        lvb = {scope.prefix + v for v in lv} | lv
                        hb = cref[hk] = ([b for b in self.refs(head, scope, []) if b not in lvb], lvb)
                    rb = [b for b in dict.fromkeys(rb + hb[0]) if b not in hb[1]]
                    idx = [b for b in idx if b not in hb[1]]
                if len(rb) * len(lb) > HUB_LIMIT:
                    rb = self.hub(rb, scope.prefix, src)
                bm = [rb] * len(lb)
            cb = set()
            for c in cl:
                r = cref.get(id(c))
                if r is None:
                    r = cref[id(c)] = self.refs(c, scope, [])
                cb.update(r)
            if len(cb) * len(lb) > HUB_LIMIT:
                ck = tuple(id(c) for c in cl)
                h = cref.get(ck)
                if h is None:
                    h = cref[ck] = set(self.hub(sorted(cb), scope.prefix, src))
                cb = h
            if len(idx) * len(lb) > HUB_LIMIT:
                idx = self.hub(idx, scope.prefix, src)
            if pvars:
                walked[k] = (lb, idx, bm, cb, loop, op)
                continue
            for b, rbits in zip(lb, bm):
                s = fan.get(b)
                if s is None:
                    s = fan[b] = set()
                s.update(rbits)
                s.update(idx)
                s.update(cb)
        prune = set()
        if pvars:
            fan = self._var_flow(walked, vbits)
            vis = getattr(body, 'visible', ())
            if vis and kind == 'ff':        # SV blocking target that is a module signal: it still holds a value
                vb = set()
                for v in vis:
                    sc = scope.find(v)
                    if sc is not None:
                        vb.update(sc.prefix + b for b in sc.nets[v])
                cur, state = self._vf_last
                for b in vb:
                    if b in cur and b not in fan:
                        fan[b] = set(cur[b])
                        prune.add(b)            # dropped later if nothing outside the block reads it
        if not fan:
            return
        cset = set(cond_bits)
        if brk:         # a loop left with break/continue: every condition may end it early
            for c in conds:
                self.refs(c, scope, cond_bits)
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
                self._schem_always(it, scope, dict(kind='ff', clk=list(clk_bits), neg=neg, resets=resets,
                                                   first_if=first_if, vars=svars))
                excl = set(clk_bits) | set(resets)
                srst = None
                if resets:
                    self._note_async_resets(sigs, clk, sens, first_if, scope)
                    c2 = self._else_if(body)            # if (arst) ... else if (srst) ...: a sync reset too
                    if c2:
                        srst = self._sync_reset(c2, scope)
                elif first_if:
                    srst = self._sync_reset(first_if, scope)
                for b, f in fan.items():
                    d = sorted(x for x in (f | cset) if x not in excl)
                    info = INFO_FFN if neg else INFO_FF
                    if any(b == s.prefix + m for s in self._scopes_up(scope) for m in s.mem):
                        info = INFO_MEM
                    name = self._uniq(self.reg_name(b))
                    if srst is not None:
                        self.sync_resets[name] = srst
                    self._add_cell(name, info.name, info,
                                   {'D': d, 'CK': list(clk_bits), 'R': list(resets), 'Q': [b]}, src)
                    if b in prune:
                        self.__dict__.setdefault('_prunable', []).append(self.cells[-1])
                return
        if kind != 'ff':
            self._schem_always(it, scope, dict(kind=kind, vars=svars))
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

    _RST_NAME = re.compile(r'(^|_)(a?s?rst|reset|res|clr|clear|init)(_?n|_?b|_?ni|_?i|_?l|_?x)?$|rst', re.I)

    def _cond_level(self, cond, names, scope, target):
        """Active level of reset `target` in condition tokens `cond`: 'high', 'low' or '?' (other reset names
        in `names` are tried at both values; anything that does not evaluate gives '?')."""
        others = [n for n in names if n != target][:3]
        base = scope.lk
        # 1-bit reset conditions: bitwise ~ (VHDL `not`) acts as logical not
        cond = [(k, '!', ln) if k == 'op' and v == '~' else (k, v, ln) for k, v, ln in cond]
        seen = set()
        for mask in range(1 << len(others)):
            vals = {n: (mask >> i) & 1 for i, n in enumerate(others)}
            res = []
            for v in (1, 0):
                vals[target] = v
                try:
                    res.append(bool(const_eval(cond, lambda n, vals=vals: vals[n] if n in vals else base(n))))
                except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError,
                        TypeError, RecursionError):
                    res.append(None)
            if res == [True, False]:
                seen.add('high')
            elif res == [False, True]:
                seen.add('low')
        return seen.pop() if len(seen) == 1 else '?'

    @staticmethod
    def _sig_name(toks):
        ids = [t[1] for t in toks if t[0] in ('id', 'esc') and t[1] not in ('posedge', 'negedge', 'or')]
        return ids[0] if len(ids) == 1 else None

    def _note_async_resets(self, sigs, clk, sens, first_if, scope):
        names = []
        nset = set()
        tok_of = {}
        for e, t in sens if isinstance(sens, list) else []:
            n = self._sig_name(t)
            if n:
                if n not in nset:
                    names.append(n)
                    nset.add(n)
                tok_of[n] = e
            else:                  # an expression (OR of several resets): every signal name in it
                for k, v, _ in t:
                    if k in ('id', 'esc') and v not in nset and scope.find(v) is not None:
                        names.append(v)
                        nset.add(v)
        level = {}                 # polarity per reset name: evaluated once, for at most 64 names per block
        for s in sigs:
            if s is clk:
                continue
            for b in s[1]:
                n = b[len(scope.prefix):].split('[')[0] if b.startswith(scope.prefix) else b
                pol = level.get(n)
                if pol is None:
                    pol = self._cond_level(first_if, names, scope, n) if first_if and n in nset and \
                        len(level) < 64 else '?'
                    level[n] = pol
                if pol == '?' and n in tok_of:
                    pol = 'low' if tok_of[n] == 'negedge' else 'high'
                    pol += '?'               # from the edge keyword only
                self.reset_pol.setdefault(b, set()).add(pol)

    @staticmethod
    def _else_if(body):
        """Condition of the first `if` in the else branch of the block's first `if` (the clocked branch of an
        async-reset block), or None."""
        n = len(body)
        i = next((q for q, t in enumerate(body) if t[0] == 'id' and t[1] == 'if'), None)
        if i is None or i + 1 >= n or body[i + 1][1] != '(':
            return None
        try:
            e = match_close(body, i + 1)
            j = vparse.stmt_end(body, e + 1)
        except (IndexError, ParseError):
            return None
        if j >= n or body[j][1] != 'else':
            return None
        j += 1
        for _ in range(8):
            while j < n and body[j][1] == 'begin':
                j += 1
                if j + 1 < n and body[j][1] == ':':
                    j += 2
            if j + 3 < n and body[j][1] == 'if' and body[j + 1][1] == '(' and body[j + 2][1] == '1' and \
                    body[j + 3][1] == ')':          # VHDL `elsif rising_edge(clk) then` (the edge is the clock)
                j += 4
                continue
            break
        if j + 1 < n and body[j][1] == 'if' and body[j + 1][1] == '(':
            try:
                return body[j + 2:match_close(body, j + 1)]
            except IndexError:
                return None
        return None

    def _sync_reset(self, cond, scope):
        """First `if` of a clocked block on one reset-named 1-bit signal -> (bit, level); else None."""
        try:
            bits = self.refs(cond, scope, [])
        except (ConstError, ParseError, IndexError, ValueError, RecursionError):
            return None
        bits = list(dict.fromkeys(bits))
        if len(bits) != 1:
            return None
        n = self._sig_name(cond)
        if not n or not self._RST_NAME.search(n):
            return None
        return bits[0], self._cond_level(cond, [n], scope, n)

    def _schem_always(self, it, scope, info):
        if self.schem is None:
            return
        if self.nest_depth(it[3]) > self.MAX_NEST:
            self.warn('schematic: %s%s line %s not drawn (nested too deeply)' % (scope.prefix, it[1], it[-1]))
            return
        try:
            self.schem.on_always(it, scope, info)
        except (ConstError, ParseError, IndexError, ValueError, TypeError_, RecursionError) as e:
            self.warn('schematic: %s%s line %s not drawn (%s)' % (scope.prefix, it[1], it[-1], e))

    def _var_flow(self, steps, vbits):
        """VHDL process variables: a read sees the value assigned earlier in the process (its fan-in is
        substituted); a variable read before it is written holds state and becomes a register.  Loop bodies
        are iterated until the fan-in sets stop growing."""
        cur, state, fan = {}, set(), {}

        def subst(bits):
            out = set()
            for x in bits:
                if x in vbits:
                    c = cur.get(x)
                    if c is None:
                        state.add(x)
                        out.add(x)
                    else:
                        out |= c
                else:
                    out.add(x)
            return out

        def run(step):
            lb, idx, bm, cb, loop, op = step
            extra = subst(set(idx) | cb)
            changed = False
            for b, rbits in zip(lb, bm):
                new = subst(rbits) | extra
                if b in vbits:
                    old = cur.get(b)
                    if cb or idx or loop is not None:       # conditional / indexed: may keep the old value
                        if old is None:
                            state.add(b)
                            old = {b}
                        new = new | old
                    if old != new:
                        changed = True
                    cur[b] = new
                else:
                    s = fan.setdefault(b, set())
                    n0 = len(s)
                    s |= new
                    changed = changed or len(s) != n0
            return changed

        i, n = 0, len(steps)
        while i < n:
            loop = steps[i][4]
            if loop is None:
                run(steps[i])
                i += 1
                continue
            j = i
            while j < n and steps[j][4] == loop:
                j += 1
            for _ in range(64):
                self._tick()
                ch = False
                for st in steps[i:j]:
                    ch = run(st) or ch
                if not ch:
                    break
            i = j
        for b in state:                 # stateful variables: register with the final value as D
            if b in cur:
                fan.setdefault(b, set()).update(cur[b])
        self._vf_last = (cur, state)
        return fan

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
        if self.schem is not None:
            self.schem.on_gate(prim, name, pm, scope, line)

    def _find_module(self, mtype):
        mod = self.modules.get(mtype)
        if mod is None and self._ci_modules:            # VHDL names are case-insensitive (mixed designs)
            alt = self._ci_modules.get(mtype.lower())
            if alt is not None:
                mod = self.modules[alt]
        return mod

    def _conn_pairs(self, mod, mtype, conns, full):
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
        if self._ci_modules and mod is not None and pairs:      # mixed language: case-insensitive port names
            low = {p.lower(): p for p in mod.port_order}
            pairs = [(pin if pin in mod.port_dir or pin in mod.iface_ports else low.get(pin.lower(), pin), t)
                     for pin, t in pairs]
        return pairs

    def _param_overrides(self, mod, params, scope, full):
        ov = {}
        if not params:
            return ov
        ptypes = {x[1] for x in mod.items if x[0] == 'ptype'}
        if isinstance(params, dict):
            items = params.items()
        else:
            names = mod.header_params or [x[1] for x in mod.items if x[0] in ('param', 'ptype') and not x[3]]
            items = zip(names, params)
        for k, toks in items:
            if toks in (None, 'implicit') or not toks:
                continue
            if k not in ptypes and k not in mod.header_params and self._ci_modules:
                k2 = self._match_param(mod, k)
                k = k2 or k
            if k in ptypes:
                ov[k] = self._type_override(toks, scope)
                continue
            try:
                ov[k] = const_eval(toks, scope.lk)
            except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError, RecursionError):
                self.warn('param: cannot evaluate override %s of %s' % (k, full))
        return ov

    def _iface_ports(self, mod):
        """{port: unpacked dims} of interface ports (`bus_if.mp m`, `interface m`, `bus_if m`)."""
        out = {p: v[2] for p, v in mod.iface_ports.items()}
        for x in mod.items:
            if x[0] == 'net' and x[1] in mod.port_order and self._iface_type(x[2]) is not None:
                out[x[1]] = x[3] or []
        return out

    def _resolve_iface(self, toks, scope):
        """Interface instance / port / array element named by connection tokens, or None."""
        if not toks or toks[0][0] not in ID_KINDS:
            return None
        ifs = scope.find_iface(toks[0][1])
        j = 1
        while ifs is not None and j < len(toks) and toks[j][1] == '[':
            e = match_close(toks, j)
            idx = self.eval_sel(toks[j + 1:e], scope)
            if not isinstance(ifs, IfaceArray) or not idx or len(idx) != 1 or idx[0] not in ifs.scopes:
                return None
            ifs = ifs.scopes[idx[0]]
            j = e + 1
        return ifs if j == len(toks) else None

    def _iface_type(self, spec):
        if spec and spec[0] == 't' and not spec[2] and spec[1] is not None and spec[1][0] == 'user' \
                and spec[1][1] is None and self._is_iface_mod(spec[1][2]):
            return spec[1][2]
        return None

    def _is_iface_mod(self, name):
        m = self.modules.get(name)
        return m is not None and m.is_iface

    def _make_iface(self, scope, iname, mod, ov, arr, line):
        """Elaborate interface instance(s): nets named <prefix><iname>[i].<signal>."""
        full = scope.prefix + iname
        if arr:
            idx = self.eval_sel(arr, scope)
            if idx is None:
                raise ConstError('cannot evaluate interface array range of %s' % full)
            if len(idx) == 1 and find_top(arr, (':',)) < 0:
                idx = list(range(idx[0]))
            if len(idx) > 4096:
                raise ConstError('interface array %s too large' % full)
            res = IfaceArray({})
            for k in idx:
                sc = Scope('%s[%d].' % (full, k), mod, None)
                self._elab_items(mod.items, sc, ov)
                res.scopes[k] = sc
            scope.ifaces[iname] = res
            return [res.scopes[k] for k in idx]
        sc = Scope(full + '.', mod, None)
        self._elab_items(mod.items, sc, ov)
        scope.ifaces[iname] = sc
        return [sc]

    def _local_iface(self, scope, name, itype, modport, udims, line):
        mod = self.modules.get(itype) if itype else None
        if mod is None:
            self.warn('iface: interface port %s%s is not connected and its interface type is unknown' % (
                scope.prefix, name))
            return
        arr = udims[0] if udims else None
        self._make_iface(scope, name, mod, {}, arr, line)

    def _iface_inst(self, it, scope):
        _, mtype, iname, params, conns, line, arr = it
        mod = self.modules[mtype]
        full = scope.prefix + iname
        ov = self._param_overrides(mod, params, scope, full)
        scs = self._make_iface(scope, iname, mod, ov, arr, line)
        src = '%s:%d' % (scope.module.file, line)
        for port, toks in self._conn_pairs(mod, mtype, conns, full):
            if not toks:
                continue
            for sc in scs:
                cb = [sc.prefix + b for b in sc.nets.get(port, [port])]
                pw = self.wiring(toks, scope)
                if pw is not None:
                    self._connect(cb, pw)
                else:
                    ins = self.refs(toks, scope, [])
                    self._add_comb(sc.prefix + '_portexpr_' + port, INFO_ASSIGN, ins, cb, src)

    def _inst(self, it, scope):
        _, mtype, iname, params, conns, line, arr = it
        full = scope.prefix + iname
        src = '%s:%d' % (scope.module.file, line)
        if arr:
            self.warn('array: instance array %s approximated as one instance' % full)
        mod = self._find_module(mtype)
        leaf = (mtype in self.lib.lib) or mod is None or mod.celldefine or \
            (not mod.has_logic and mod.n_insts == 0)
        pairs = self._conn_pairs(mod, mtype, conns, full)
        if leaf:
            pm = {}
            for pin, toks in pairs:
                w = self.wiring(toks, scope)
                if w is None:
                    w = self.refs(toks, scope, [])
                pm[pin] = [x for x in w if not is_const(x)]
            if mod is None and mtype not in self.lib.lib and not self.lib._user(mtype) and self._is_rtl():
                known = (getattr(scope.module, 'comp_dirs', None) or {}).get(mtype) or {}
                info = CellInfo(mtype, 'blackbox', {p: known.get(p, 'input') for p in pm}, source='blackbox')
                info.select_pins = {p for p in pm if p in known}       # pins whose direction is declared
                self._add_cell(self._uniq(full), mtype, info, pm, src)
                sch = None
                if self.schem is not None:
                    n0 = len(self.schem.cells)
                    self.schem.on_leaf(full, mtype, info, pm, scope, line)
                    if len(self.schem.cells) > n0:
                        sch = self.schem.cells[-1]
                        sch['type'] = 'CELL'
                        sch['params'] = {'cell': mtype, 'kind': 'blackbox', 'function': '', 'blackbox': True}
                self.__dict__.setdefault('_bboxes', []).append((self.cells[-1], full, sch))
                return
            info = self.lib.classify(mtype, list(pm), mod)
            self._add_cell(self._uniq(full), mtype, info, pm, src)
            if self.schem is not None:
                self.schem.on_leaf(full, mtype, info, pm, scope, line)
            return
        stack = self.__dict__.setdefault('_inst_stack', [])
        if stack.count(mod.name) >= 32 or len(stack) >= 128:   # parameterised recursion is legal; runaway is not
            self.warn('elab: hierarchy deeper than %d (%s instantiated %d times on one path: recursion?); '
                      '...%s not elaborated' % (len(stack), mod.name, stack.count(mod.name), full[-80:]))
            return
        child = Scope(full + '/', mod)
        ov = self._param_overrides(mod, params, scope, full)
        if len(self.hier) >= self.max_insts:
            raise ElabBudget('design too large: more than %d instances (exponential hierarchy?); use --top on a '
                             'sub-module' % self.max_insts)
        self._tick()
        self.hier.append((full, mod.name if (mod.lang == 'vhdl' or mtype not in self.modules) else mtype))
        ifp = self._iface_ports(mod) if (mod.iface_ports or self._has_iface) else {}
        for port, toks in pairs:
            if port in ifp:
                ifs = self._resolve_iface(toks, scope)
                if ifs is None:
                    self.warn('iface: cannot bind interface port %s of %s to %s' % (
                        port, full, ' '.join(t[1] for t in toks) or '(open)'))
                else:
                    child.ifaces[port] = ifs
        if self.schem is not None:
            self.schem.on_view(full, mod)
        stack.append(mod.name)
        try:
            self._elab_items(mod.items, child, ov)
        finally:
            stack.pop()
        if self.schem is not None:
            conns = []
            ifbits = {}
            for port in ifp:
                ifs = child.ifaces.get(port)
                scs = list(ifs.scopes.values()) if isinstance(ifs, IfaceArray) else ([ifs] if ifs else [])
                ifbits[port] = [sc.prefix + b for sc in scs for n in sc.nets for b in sc.nets[n]]
            for port, toks in pairs:
                if port in ifp:
                    if ifbits.get(port):
                        conns.append((port, 'iface', ifbits[port]))
                    continue
                pd = mod.port_dir.get(port, 'input')
                try:
                    bits = self.schem.port_conn(port, pd, toks, scope, line, len(child.nets.get(port, [port])))
                except (ConstError, ParseError, IndexError, ValueError, TypeError_, RecursionError):
                    bits = []
                conns.append((port, {'input': 'in', 'output': 'out'}.get(pd, 'inout'), bits))
            self.schem.on_inst(full, mod, mtype, conns, scope, line)
            self.schem.inst_ports[full] = [(p, mod.port_dir.get(p, 'input'),
                                            [child.prefix + b for b in child.nets.get(p, [p])])
                                           for p in mod.port_order if p not in ifp] + \
                [(p, 'interface', b) for p, b in ifbits.items() if b]
        for port, toks in pairs:
            if not toks or port in ifp:
                continue
            if port not in mod.port_dir and port not in child.nets:
                self.warn('port: %s has no port %s (%s)' % (mtype, port, full))
            cb = [child.prefix + b for b in child.nets.get(port, [port])]
            pw = self.wiring(toks, scope)
            if pw is not None:
                if len(toks) == 1 and toks[0][0] == 'num' and re.match(r"^'[01xXzZ]$", toks[0][1]):
                    pw = pw * len(cb)               # '0 / '1 fill literal
                self._connect(cb, pw)
            else:
                ins = self.refs(toks, scope, [])
                if mod.port_dir.get(port, 'input') == 'input':
                    self._add_comb(full + '/_portexpr_' + port, INFO_ASSIGN, ins, cb, src)
                else:
                    self._add_comb(full + '/_portexpr_' + port, INFO_ASSIGN, cb, ins, src)

    def _gencase(self, it, scope):
        _, expr, arms, line = it
        try:
            v = const_eval(expr, scope.lk)
        except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError):
            self.warn('gencase: cannot evaluate generate-case selector at %s line %d; no branch elaborated' % (
                scope.prefix, line))
            return
        chosen = None
        for labels, blabel, sub in arms:
            if labels is None:
                if chosen is None:
                    chosen = (blabel, sub, True)
                continue
            for lab in labels:
                try:
                    ok = const_eval(lab, scope.lk) == v
                except (ConstError, ParseError, ZeroDivisionError, OverflowError, ValueError, IndexError):
                    ok = False
                if ok:
                    chosen = (blabel, sub, False)
                    break
            if chosen is not None and not chosen[2]:
                break
        if chosen is None:
            return
        sub = Scope(scope.prefix + (chosen[0] + '.' if chosen[0] else ''), scope.module, scope)
        self._elab_items(chosen[1], sub, None)

    def _genfor(self, it, scope):
        _, var, init, cond, step, label, sub, line = it
        label = label or 'genblk'
        v = const_eval(init, scope.lk)
        count = 0
        fast = self._gen_fast(var, cond, step, scope)      # `i < N` / `i++`: evaluate the bound and step once
        while count < 65536:
            self._tick()
            ls = Scope('%s%s[%d].' % (scope.prefix, label, v), scope.module, scope)
            ls.env[var] = v
            ls.excl.add(var)
            if fast is not None:
                if not fast[0](v):
                    break
            elif not const_eval(cond, ls.lk):
                break
            self._elab_items(sub, ls, None)
            v = fast[1](v) if fast is not None and fast[1] is not None else self._gen_step(step, var, ls, v)
            count += 1
        else:
            self.warn('generate: loop %s%s (line %s) stopped after 65536 iterations; the rest is not elaborated'
                      % (scope.prefix, label, line))

    @staticmethod
    def _strip_par(t):
        while len(t) >= 2 and t[0][1] == '(' and match_close(t, 0) == len(t) - 1:
            t = t[1:-1]
        return t

    def _gen_fast(self, var, cond, step, scope):
        """(test, step) closures for a generate loop `var OP bound` whose bound does not use var, or None."""
        c = self._strip_par(list(cond))
        k = find_top(c, ('<', '<=', '>', '>=', '!='))
        if k <= 0:
            return None
        lhs, rhs = self._strip_par(c[:k]), c[k + 1:]
        if len(lhs) != 1 or lhs[0][1] != var or any(t[1] == var for t in rhs) or \
                find_top(rhs, ('<', '<=', '>', '>=', '!=', '==', '&&', '||', '?')) >= 0:
            return None
        try:
            b = const_eval(rhs, scope.lk)
        except (ConstError, ParseError, ZeroDivisionError, ValueError, OverflowError, IndexError, TypeError):
            return None
        if not isinstance(b, int):
            return None
        op = c[k][1]
        test = {'<': lambda v: v < b, '<=': lambda v: v <= b, '>': lambda v: v > b, '>=': lambda v: v >= b,
                '!=': lambda v: v != b}[op]
        vals = [t[1] for t in step]
        stp = None
        if '++' in vals:
            stp = lambda v: v + 1               # noqa: E731
        elif '--' in vals:
            stp = lambda v: v - 1               # noqa: E731
        else:
            st = list(step)
            rest, sign = None, 1
            if len(st) >= 3 and st[0][1] == var and st[1][1] in ('+=', '-='):
                rest, sign = st[2:], (1 if st[1][1] == '+=' else -1)
            elif len(st) >= 5 and st[0][1] == var and st[1][1] == '=' and st[2][1] == var and st[3][1] in '+-' and \
                    find_top(st[4:], ('+', '-', '*', '/', '<<', '>>', '?')) < 0:
                rest, sign = st[4:], (1 if st[3][1] == '+' else -1)
            if rest and not any(t[1] == var for t in rest):
                try:
                    d = const_eval(rest, scope.lk)
                    if isinstance(d, int) and d:
                        stp = lambda v, d=sign * d: v + d     # noqa: E731
                except (ConstError, ParseError, ZeroDivisionError, ValueError, OverflowError, IndexError,
                        TypeError):
                    pass
        return test, stp

    def _gen_step(self, step, var, ls, v):
        vals = [t[1] for t in step]
        if '++' in vals:
            return v + 1
        if '--' in vals:
            return v - 1
        for op in ('+=', '-=', '*=', '='):
            if op in vals:
                k = vals.index(op)
                r = const_eval(step[k + 1:], ls.lk)
                return {'+=': v + r, '-=': v - r, '*=': v * r, '=': r}[op]
        raise ConstError('bad generate step')

    def _genif(self, it, scope):
        _, cond, label, then_items, else_label, else_items, line = it
        try:
            c = const_eval(cond, scope.lk)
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
        canon = None
        uf.p = {}                       # merged into alias (memory); nothing uses the union-find after this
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
        self.out_port_of = {}               # net -> output port bit (a feed-through net also has an input name)
        for name, direc, bits in d.ports:
            ids = [self.alias[b] for b in bits]
            self.ports.append((name, direc, bits, ids))
            for b, i in zip(bits, ids):
                self.port_of_net.setdefault(i, b)
                if direc in ('output', 'inout'):
                    self.out_port_of.setdefault(i, b)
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
        # black boxes (undefined modules/entities): a pin named like a clock, or on a net that clocks a register,
        # is the clock pin of a clocked box (outputs launched by it, inputs captured by it), never a data arc
        clk_nets = set()
        for c in self.cells:
            if c.info.kind in ('flop', 'latch', 'icg', 'macro') and c.info.source != 'blackbox':
                for p in c.info.clock_pins:
                    clk_nets.update(c.pins.get(p, ()))
        self.bb_clock = {}                  # cell index -> clock pins of a clocked black box
        for ci, c in enumerate(self.cells):
            if c.info.source == 'blackbox' and c.info.kind == 'blackbox':
                cps = {p for p, nets in c.pins.items() if nets and c.info.pin_dir.get(p, 'input') == 'input' and
                       (P_MACRO_CLK.search(p) or any(n in clk_nets for n in nets))}
                if cps:
                    self.bb_clock[ci] = cps
        self.hub_of = {}                    # hub net -> cell index (wide cells without per-pin arcs)
        for ci, c in enumerate(self.cells):
            info = c.info
            self.cell_delay[ci] = lib.delay_of(c.ctype, info.delay if info.source == 'liberty' else None)
            for p, nets in c.pins.items():
                dirn = info.pin_dir.get(p, 'input')
                cp = (ci, p)                    # one shared tuple per cell pin (a bus pin has many bits)
                if dirn in ('output', 'inout'):
                    drv = self.drivers
                    for n in nets:
                        drv[n].append(cp)
                if dirn in ('input', 'inout'):
                    lds = self.loads
                    for n in nets:
                        lds[n].append(cp)
            k = info.kind
            cps, aps = info.clock_pins, info.async_pins
            if ci in self.bb_clock:
                k, cps, aps = 'macro', self.bb_clock[ci], ()
            if k == 'macro' and not any(c.pins.get(p) for p in cps):
                k = 'blackbox'
            if k == 'const':
                for p, nets in c.pins.items():
                    if info.pin_dir.get(p) == 'output':
                        for n in nets:
                            self.const.setdefault(n, '0' if re.search(r'LO|L$|0|ZERO', p + c.ctype, re.I) else '1')
                continue
            if k in ('flop', 'latch', 'macro', 'icg'):
                clk = [(p, n) for p in sorted(cps) for n in c.pins.get(p, [])]
                asy = [(p, n) for p in sorted(aps) for n in c.pins.get(p, [])]
                outs = [(p, n) for p, nets in c.pins.items() if info.pin_dir.get(p) == 'output' for n in nets]
                data = [(p, n) for p, nets in c.pins.items()
                        if info.pin_dir.get(p, 'input') in ('input', 'inout') and p not in cps
                        and p not in aps for n in nets]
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
            if sum(len(c.pins[p]) for p in ins) * sum(len(c.pins[o]) for o in outs) > 1024:
                # a wide cell (bus pins on a black box / leaf cell): every input bit -> every output bit
                ib = [n for p in ins for n in c.pins[p] if n not in self.const and n not in disabled]
                ob = [n for o in outs for n in c.pins[o]]
                if len(ib) * len(ob) > 1024:            # through one hub net: O(bits), not O(bits^2)
                    h = self.N
                    self.N += 1
                    self.net_names.append(c.name + '/$hub')
                    self.fwd.append([])
                    self.bwd.append([])
                    self.hub_of[h] = ci
                    for inn in dict.fromkeys(ib):
                        self.fwd[inn].append((h, ci))
                        self.bwd[h].append((inn, ci))
                    for on in dict.fromkeys(ob):
                        if on != h:
                            self.fwd[h].append((on, ci))
                            self.bwd[on].append((h, ci))
                    continue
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
            self.end_of[i].append((None, self.out_port_of.get(i, self.port_of_net[i])))
        self._topo = None

    def undriven(self):
        """Internal nets that some cell reads but nothing drives (not a top input, not a constant): the
        elaboration lost a connection, or the source never assigns the signal.  -> sorted net names."""
        pi = set(self.pi)
        out = []
        for n, lds in self.loads.items():
            if not lds or self.drivers.get(n) or n in pi or n in self.const:
                continue
            nm = self.net_names[n]
            if nm.startswith('#'):
                continue
            out.append(nm)
        return sorted(out)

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

"""VHDL front end (VHDL-93/2008 synthesizable subset), pure Python.

Each entity/architecture pair becomes a vparse.Module whose items use the same tuples and
SystemVerilog-style token streams the Verilog parser produces, so the elaborator (design.py)
and every analysis work unchanged:

  generics     -> ('param', name, default tokens, False) + header_params
  ports        -> ('net', name, type spec, False, line) + port_dir / port_order
  signals      -> ('net', ...);  constants -> ('param', name, tokens, True)
  types        -> ('typedef', name, spec, line)  (enum / record / array / subtype)
  concurrent   -> ('assign', lhs, rhs, line)     (when/else and with/select become ?: chains)
  process      -> ('always', 'ff'|'comb', sens, body tokens, line); body is SV-like if/case/begin/end
  instances    -> ('inst', unit, label, generic map, port map, line, None)
  generate     -> ('genfor' | 'genif' | 'gencase' | 'genblk', ...)

Identifiers are case-insensitive and lower-cased (GHDL convention).  Packages fill
vparse.PACKAGES / TYPEDEFS / FUNCDEFS like SystemVerilog packages.  Every construct that
is not translated produces a named `vhdl:` warning.
"""
import re

from . import vparse
from .vparse import Module, KEYWORDS

# ----------------------------------------------------------------------------- lexer

_VTOK = re.compile(r'''
 (?P<ws>\s+)
|(?P<comment>--[^\n]*|/\*.*?\*/)
|(?P<ext>\\[^\\\n]+\\)
|(?P<bitstr>\d*[uUsS]?[bBoOxXdD]"[0-9a-fA-F_xXzZuUwWlLhH-]*")
|(?P<based>\d+\#[0-9a-fA-F_]+(?:\.[0-9a-fA-F_]+)?\#(?:[eE][+-]?\d+)?)
|(?P<num>\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)
|(?P<str>"(?:""|[^"\n])*")
|(?P<id>[A-Za-z][\w]*)
|(?P<op>\?\?|\?=|\?/=|\?<=|\?>=|\?<|\?>|<=|>=|:=|=>|/=|\*\*|<>|[-+*/&|=<>():;,.'\[\]])
''', re.X | re.S)

RESERVED = set('''
abs access after alias all and architecture array assert assume attribute begin block body buffer bus case
component configuration constant context cover default disconnect downto else elsif end entity exit fairness
file for force function generate generic group guarded if impure in inertial inout is label library linkage
literal loop map mod nand new next nor not null of on open or others out package parameter port postponed
procedure process property protected pure range record register reject release rem report restrict return
rol ror select sequence severity shared signal sla sll sra srl strong subtype then to transport type
unaffected units until use variable vmode vprop vunit wait when while with xnor xor
'''.split())

IEEE_LIBS = {'ieee', 'std', 'synopsys', 'unisim', 'vital', 'altera_mf', 'lpm'}

# conversions that keep the bits (structure only)
IDENT_FUNCS = {'std_logic_vector', 'std_ulogic_vector', 'unsigned', 'signed', 'to_integer', 'to_unsigned',
               'to_signed', 'resize', 'conv_integer', 'conv_std_logic_vector', 'conv_unsigned', 'conv_signed',
               'to_stdlogicvector', 'to_stdulogicvector', 'to_bitvector', 'to_01', 'to_x01', 'to_x01z', 'to_ux01',
               'std_logic', 'std_ulogic', 'to_stdulogic', 'to_bit', 'integer', 'natural', 'positive', 'bit_vector',
               'to_slv', 'to_sulv', 'ext', 'sxt', 'std_match', 'real', 'boolean', 'to_std_logic_vector',
               'to_std_ulogic_vector', 'u_unsigned', 'u_signed', 'unsigned_num_bits'}
REDUCE_FUNCS = {'or_reduce': '|', 'and_reduce': '&', 'xor_reduce': '^', 'nor_reduce': '~|', 'nand_reduce': '~&',
                'xnor_reduce': '~^'}
SHIFT_FUNCS = {'shift_left': '<<', 'shift_right': '>>', 'rotate_left': '<<', 'rotate_right': '>>'}
SIGNED_TYPES = {'signed', 'u_signed', 'sfixed'}
VECTOR_TYPES = {'std_logic_vector', 'std_ulogic_vector', 'unsigned', 'signed', 'bit_vector', 'u_unsigned',
                'u_signed', 'string', 'boolean_vector', 'integer_vector', 'sfixed', 'ufixed'}
BIT_TYPES = {'std_logic', 'std_ulogic', 'bit', 'boolean'}
INT_TYPES = {'integer': 32, 'natural': 32, 'positive': 32, 'time': 64, 'real': 32, 'delay_length': 64}
EDGE_FUNCS = {'rising_edge': 'posedge', 'falling_edge': 'negedge'}


class VToken:
    __slots__ = ('k', 'v', 'pos', 'line')

    def __init__(self, k, v, pos, line):
        self.k, self.v, self.pos, self.line = k, v, pos, line

    def __repr__(self):
        return '%s:%s' % (self.k, self.v)


def vtokenize(text):
    toks = []
    pos, n, line = 0, len(text), 1
    match = _VTOK.match
    prev = None
    while pos < n:
        # character literal: 'x' unless the tick follows a name / ')' (attribute or qualified expression)
        if text[pos] == "'" and pos + 2 < n and text[pos + 2] == "'" and not (
                prev is not None and ((prev.k == 'id' and prev.v not in RESERVED) or prev.k == 'ext' or
                                       prev.v in (')', ']', 'all'))):
            t = VToken('char', text[pos + 1].lower(), pos, line)
            toks.append(t)
            prev = t
            pos += 3
            continue
        m = match(text, pos)
        if m is None:
            pos += 1
            continue
        kind = m.lastgroup
        v = m.group(kind)
        if kind not in ('ws', 'comment'):
            if kind == 'id':
                v = v.lower()
            elif kind == 'ext':
                v = v[1:-1]
            t = VToken(kind, v, pos, line)
            toks.append(t)
            prev = t
        line += v.count('\n') if kind in ('ws', 'comment') else 0
        pos = m.end()
    return toks


class VParseError(Exception):
    pass


# ----------------------------------------------------------------------------- parser (VHDL -> small AST)

class VParser:
    """Recursive-descent parser for the synthesizable subset.  Produces dict/tuple ASTs."""

    def __init__(self, toks, fname, warn):
        self.t = toks
        self.n = len(toks)
        self.i = 0
        self.fname = fname
        self.warn = warn
        self.units = []
        self.pending_use = []
        self.pending_lib = []
        self.depth = 0

    # -- token helpers
    def peek(self, k=0):
        j = self.i + k
        return self.t[j].v if j < self.n else None

    def kind(self, k=0):
        j = self.i + k
        return self.t[j].k if j < self.n else None

    def line(self):
        return self.t[min(self.i, self.n - 1)].line if self.n else 0

    def next(self):
        if self.i >= self.n:
            raise VParseError('%s: unexpected end of file' % self.fname)
        t = self.t[self.i]
        self.i += 1
        return t

    def accept(self, v):
        if self.peek() == v and self.kind() in ('id', 'op'):
            self.i += 1
            return True
        return False

    def expect(self, v):
        if not self.accept(v):
            raise VParseError('%s:%d: expected %r, got %r' % (self.fname, self.line(), v, self.peek()))

    def ident(self):
        t = self.next()
        if t.k not in ('id', 'ext'):
            raise VParseError('%s:%d: expected identifier, got %r' % (self.fname, t.line, t.v))
        return t.v

    def skip_to(self, *vals):
        d = 0
        while self.i < self.n:
            v = self.t[self.i].v
            if self.t[self.i].k == 'op':
                if v == '(':
                    d += 1
                elif v == ')':
                    d -= 1
            if d <= 0 and v in vals and self.t[self.i].k in ('id', 'op'):
                return
            self.i += 1

    def skip_semicolon(self):
        self.skip_to(';')
        self.i += 1

    def skip_end(self, *kw):
        """after 'end': optional keyword(s) and label, then ';'"""
        while self.peek() in kw or (self.peek() not in (';', None) and self.kind() in ('id', 'ext')):
            self.i += 1
        self.expect(';')

    # -- design file
    def parse(self):
        while self.i < self.n:
            v = self.peek()
            try:
                if v == 'library':
                    self.i += 1
                    while True:
                        self.pending_lib.append(self.ident())
                        if not self.accept(','):
                            break
                    self.expect(';')
                elif v == 'use':
                    self.i += 1
                    self.pending_use += self._use_clause()
                elif v == 'context':
                    self.skip_semicolon()
                elif v == 'entity':
                    self.units.append(self.p_entity())
                elif v == 'architecture':
                    self.units.append(self.p_architecture())
                elif v == 'package' and self.peek(1) == 'body':
                    self.units.append(self.p_package_body())
                elif v == 'package':
                    self.units.append(self.p_package())
                elif v == 'configuration':
                    self.warn('vhdl: %s:%d: configuration ignored (use --arch to choose an architecture)' % (
                        self.fname, self.line()))
                    self.i += 1
                    self._skip_unit('configuration')
                else:
                    self.i += 1
            except (VParseError, IndexError, RecursionError) as e:
                self.warn('vhdl: %s' % e)
                self._recover()
        return self.units

    def _recover(self):
        # skip to the next design unit keyword at statement start
        while self.i < self.n:
            if self.peek() in ('entity', 'architecture', 'package', 'configuration') and \
                    (self.i == 0 or self.t[self.i - 1].v == ';') and self.peek(-1) != 'end':
                return
            self.i += 1

    def _skip_unit(self, kw):
        while self.i < self.n:
            if self.peek() == 'end' and self.peek(1) in (kw, None, ';') or \
                    (self.peek() == 'end' and self.kind(1) in ('id', 'ext') and self.peek(2) == ';'):
                self.i += 1
                self.skip_end(kw)
                return
            self.i += 1

    def _use_clause(self):
        out = []
        while True:
            parts = [self.ident()]
            while self.accept('.'):
                if self.peek() == 'all':
                    self.i += 1
                    parts.append('all')
                else:
                    parts.append(self.next().v)
            out.append(parts)
            if not self.accept(','):
                break
        self.expect(';')
        return out

    def _ctx(self):
        u, l = self.pending_use, self.pending_lib
        self.pending_use, self.pending_lib = [], []
        return u, l

    # -- entity
    def p_entity(self):
        line = self.line()
        self.expect('entity')
        name = self.ident()
        self.expect('is')
        ent = dict(kind='entity', name=name, generics=[], ports=[], file=self.fname, line=line)
        ent['use'], ent['libs'] = self._ctx()
        while self.i < self.n and self.peek() not in ('end', 'begin'):
            if self.peek() == 'generic':
                self.i += 1
                ent['generics'] = self.p_interface_list()
                self.expect(';')
            elif self.peek() == 'port':
                self.i += 1
                ent['ports'] = self.p_interface_list()
                self.expect(';')
            else:
                self.p_declaration([])       # entity declarative items: skipped
        if self.accept('begin'):
            while self.i < self.n and self.peek() != 'end':
                self.skip_semicolon()
        self.expect('end')
        self.skip_end('entity')
        return ent

    def p_interface_list(self):
        """( a, b : [mode] subtype [:= default] ; ... ) -> [dict(names, mode, type, default, cls)]"""
        self.expect('(')
        out = []
        while self.i < self.n and self.peek() != ')':
            line = self.line()
            cls = None
            if self.peek() in ('signal', 'constant', 'variable', 'file'):
                cls = self.next().v
            if self.peek() in ('type', 'package', 'function', 'procedure', 'impure', 'pure'):
                self.warn('vhdl: %s:%d: generic %s not supported (ignored)' % (self.fname, line, self.peek()))
                self.skip_to(';', ')')
                self.accept(';')
                continue
            names = [self.ident()]
            while self.accept(','):
                names.append(self.ident())
            self.expect(':')
            mode = 'in'
            if self.peek() in ('in', 'out', 'inout', 'buffer', 'linkage'):
                mode = self.next().v
            typ = self.p_subtype()
            if self.accept('bus'):
                pass
            default = None
            if self.accept(':='):
                default = self.p_expr()
            out.append(dict(names=names, mode=mode, type=typ, default=default, line=line, cls=cls))
            if not self.accept(';'):
                break
        self.expect(')')
        return out

    # -- subtype indication: ('st', type_mark, constraint) ; constraint = None | ('range', expr-range)
    #    | ('idx', [ranges]) ; ranges are ('rng', lo_expr, dir, hi_expr) | ('attrrng', name_expr, reverse)
    def p_subtype(self):
        resolution = None
        if self.kind() in ('id', 'ext') and self.kind(1) in ('id', 'ext') and self.peek(1) not in (
                'range', 'is', 'open', 'downto', 'to', 'bus', 'register'):
            resolution = self.next().v                 # resolution function (e.g. resolved std_ulogic)
        if self.peek() == '(' and resolution is None:  # element resolution ((resolved) std_ulogic_vector)
            self.i = self._match(self.i) + 1
        mark = self.p_name_simple()
        cons = None
        if self.peek() == 'range':
            self.i += 1
            cons = ('range', self.p_range())
        elif self.peek() == '(':
            self.i += 1
            rngs = []
            while True:
                if self.peek() == 'open':
                    self.i += 1
                    rngs.append(None)
                else:
                    rngs.append(self.p_discrete_range())
                if not self.accept(','):
                    break
            self.expect(')')
            if self.peek() == '(':              # array of arrays element constraint (2008)
                self.i = self._match(self.i) + 1
            cons = ('idx', rngs)
        return ('st', mark, cons)

    def p_name_simple(self):
        """type mark: [lib.pkg.]name"""
        parts = [self.ident()]
        while self.peek() == '.' and self.kind(1) in ('id', 'ext'):
            self.i += 1
            parts.append(self.ident())
        return parts[-1]

    def _match(self, j):
        d = 0
        for k in range(j, self.n):
            if self.t[k].k == 'op':
                if self.t[k].v == '(':
                    d += 1
                elif self.t[k].v == ')':
                    d -= 1
                    if d == 0:
                        return k
        raise VParseError('%s: unbalanced (' % self.fname)

    def p_range(self):
        """lo to|downto hi, or name'range"""
        e = self.p_expr()
        if self.peek() in ('to', 'downto'):
            d = self.next().v
            h = self.p_expr()
            return ('rng', e, d, h)
        if e[0] == 'attr' and e[2] in ('range', 'reverse_range'):
            return ('attrrng', e[1], e[2] == 'reverse_range')
        return ('rng1', e)          # a subtype name used as range (e.g. natural) / single expr

    def p_discrete_range(self):
        # subtype indication form: integer range 0 to 7
        if self.kind() in ('id', 'ext') and self.peek(1) == 'range':
            mark = self.ident()
            self.i += 1
            r = self.p_range()
            return r if mark else r
        return self.p_range()

    # -- declarations (architecture / process / package / generate / block / subprogram)
    def p_declaration(self, out):
        v = self.peek()
        line = self.line()
        if v in ('signal', 'constant', 'variable', 'shared'):
            if v == 'shared':
                self.i += 1
            cls = self.next().v
            names = [self.ident()]
            while self.accept(','):
                names.append(self.ident())
            self.expect(':')
            typ = self.p_subtype()
            if self.peek() in ('register', 'bus'):
                self.i += 1
            default = None
            if self.accept(':='):
                default = self.p_expr()
            self.expect(';')
            out.append(dict(d=cls, names=names, type=typ, default=default, line=line))
        elif v == 'type':
            self.i += 1
            name = self.ident()
            if self.accept(';'):
                return                       # incomplete type
            self.expect('is')
            out.append(self.p_type_def(name, line))
        elif v == 'subtype':
            self.i += 1
            name = self.ident()
            self.expect('is')
            typ = self.p_subtype()
            self.expect(';')
            out.append(dict(d='subtype', name=name, type=typ, line=line))
        elif v == 'alias':
            self.i += 1
            name = self.ident()
            typ = None
            if self.accept(':'):
                typ = self.p_subtype()
            self.expect('is')
            target = self.p_expr()
            if self.peek() == '[':
                self.i = self._skip_brackets(self.i)
            self.expect(';')
            out.append(dict(d='alias', name=name, type=typ, target=target, line=line))
        elif v == 'component':
            self.i += 1
            name = self.ident()
            self.accept('is')
            comp = dict(d='component', name=name, generics=[], ports=[], line=line)
            while self.i < self.n and self.peek() != 'end':
                if self.peek() == 'generic':
                    self.i += 1
                    comp['generics'] = self.p_interface_list()
                    self.expect(';')
                elif self.peek() == 'port':
                    self.i += 1
                    comp['ports'] = self.p_interface_list()
                    self.expect(';')
                else:
                    self.i += 1
            self.expect('end')
            self.skip_end('component')
            out.append(comp)
        elif v in ('function', 'procedure', 'pure', 'impure'):
            f = self.p_subprogram()
            if f is not None:
                out.append(f)
        elif v in ('attribute', 'file', 'disconnect', 'group', 'use'):
            if v == 'use':
                self.i += 1
                out.append(dict(d='use', clauses=self._use_clause(), line=line))
                return
            self.skip_semicolon()
        elif v == 'for':                 # configuration specification
            self.skip_semicolon()
        elif v == 'package':             # package instantiation (2008)
            self.warn('vhdl: %s:%d: package instantiation not supported (ignored)' % (self.fname, line))
            self.skip_semicolon()
        else:
            self.warn('vhdl: %s:%d: declaration %r not understood (skipped)' % (self.fname, line, v))
            self.skip_semicolon()

    def _skip_brackets(self, j):
        d = 0
        for k in range(j, self.n):
            if self.t[k].v == '[':
                d += 1
            elif self.t[k].v == ']':
                d -= 1
                if d == 0:
                    return k + 1
        return self.n

    def p_type_def(self, name, line):
        v = self.peek()
        if v == '(':                                  # enumeration
            self.i += 1
            lits = []
            while self.i < self.n and self.peek() != ')':
                t = self.next()
                if t.k in ('id', 'ext', 'char'):
                    lits.append(t.v if t.k != 'char' else "'%s'" % t.v)
                self.accept(',')
            self.expect(')')
            self.expect(';')
            return dict(d='enum', name=name, lits=lits, line=line)
        if v == 'array':
            self.i += 1
            self.expect('(')
            rngs = []
            unconstrained = False
            while True:
                if self.kind() in ('id', 'ext') and self.peek(1) == 'range' and self.peek(2) == '<>':
                    self.i += 3
                    unconstrained = True
                    rngs.append(None)
                else:
                    rngs.append(self.p_discrete_range())
                if not self.accept(','):
                    break
            self.expect(')')
            self.expect('of')
            elem = self.p_subtype()
            self.expect(';')
            return dict(d='array', name=name, ranges=rngs, elem=elem, unconstrained=unconstrained, line=line)
        if v == 'record':
            self.i += 1
            fields = []
            while self.i < self.n and self.peek() != 'end':
                names = [self.ident()]
                while self.accept(','):
                    names.append(self.ident())
                self.expect(':')
                typ = self.p_subtype()
                self.expect(';')
                fields.append((names, typ))
            self.expect('end')
            self.expect('record')
            if self.kind() in ('id', 'ext'):
                self.i += 1
            self.expect(';')
            return dict(d='record', name=name, fields=fields, line=line)
        if v == 'range':
            self.i += 1
            r = self.p_range()
            if self.peek() == 'units':
                self._skip_unit('units')
            else:
                self.expect(';')
            return dict(d='intrange', name=name, range=r, line=line)
        if v in ('protected', 'access', 'file'):
            self.warn('vhdl: %s:%d: type %s (%s) not synthesizable (ignored)' % (self.fname, line, name, v))
            if v == 'protected':
                self._skip_unit('protected')
            else:
                self.skip_semicolon()
            return dict(d='skip', name=name, line=line)
        self.skip_semicolon()
        return dict(d='skip', name=name, line=line)

    def p_subprogram(self):
        line = self.line()
        if self.peek() in ('pure', 'impure'):
            self.i += 1
        kw = self.next().v
        name = self.next().v.lower()
        params = []
        if self.peek() == 'parameter':
            self.i += 1
        if self.peek() == '(':
            params = self.p_interface_list()
        rtype = None
        if self.accept('return'):
            rtype = self.p_subtype()
        if self.accept(';'):
            return dict(d='funcdecl', name=name, kind=kw, params=params, rtype=rtype, line=line)
        if self.peek() == 'is' and self.peek(1) == 'new':
            self.skip_semicolon()
            return None
        self.expect('is')
        decls = []
        while self.i < self.n and self.peek() != 'begin':
            self.p_declaration(decls)
        self.expect('begin')
        body = self.p_seq_stmts(('end',))
        self.expect('end')
        self.skip_end(kw)
        return dict(d='func', name=name, kind=kw, params=params, rtype=rtype, decls=decls, body=body, line=line)

    # -- architecture
    def p_architecture(self):
        line = self.line()
        self.expect('architecture')
        name = self.ident()
        self.expect('of')
        ent = self.p_name_simple()
        self.expect('is')
        arch = dict(kind='arch', name=name, entity=ent, file=self.fname, line=line)
        arch['use'], arch['libs'] = self._ctx()
        decls = []
        while self.i < self.n and self.peek() != 'begin':
            self.p_declaration(decls)
        self.expect('begin')
        arch['decls'] = decls
        arch['stmts'] = self.p_conc_stmts(('end',))
        self.expect('end')
        self.skip_end('architecture')
        return arch

    def p_package(self):
        line = self.line()
        self.expect('package')
        name = self.ident()
        self.expect('is')
        pk = dict(kind='package', name=name, file=self.fname, line=line)
        pk['use'], pk['libs'] = self._ctx()
        if self.peek() == 'new':
            self.warn('vhdl: %s:%d: package instantiation %s not supported' % (self.fname, line, name))
            self.skip_semicolon()
            pk['decls'] = []
            return pk
        decls = []
        while self.i < self.n and self.peek() != 'end':
            self.p_declaration(decls)
        self.expect('end')
        self.skip_end('package')
        pk['decls'] = decls
        return pk

    def p_package_body(self):
        line = self.line()
        self.expect('package')
        self.expect('body')
        name = self.ident()
        self.expect('is')
        pk = dict(kind='package_body', name=name, file=self.fname, line=line)
        pk['use'], pk['libs'] = self._ctx()
        decls = []
        while self.i < self.n and self.peek() != 'end':
            self.p_declaration(decls)
        self.expect('end')
        self.skip_end('package', 'body')
        pk['decls'] = decls
        return pk

    # -- concurrent statements
    def p_conc_stmts(self, terms):
        out = []
        while self.i < self.n and self.peek() not in terms:
            before = self.i
            try:
                st = self.p_conc_stmt()
                if st is not None:
                    out.append(st)
            except (VParseError, IndexError, RecursionError) as e:
                self.warn('vhdl: %s (statement skipped)' % e)
                self.i = before
                self.skip_semicolon()
            if self.i == before:
                self.i += 1
        return out

    def p_conc_stmt(self):
        line = self.line()
        label = None
        if self.kind() in ('id', 'ext') and self.peek(1) == ':' and self.kind(1) == 'op':
            label = self.next().v
            self.i += 1
        if self.peek() == 'postponed':
            self.i += 1
        v = self.peek()
        if v == 'process':
            return self.p_process(label, line)
        if v == 'block':
            self.i += 1
            if self.peek() == '(':
                self.i = self._match(self.i) + 1
            self.accept('is')
            decls = []
            while self.i < self.n and self.peek() != 'begin':
                if self.peek() in ('generic', 'port'):
                    self.skip_semicolon()
                    continue
                self.p_declaration(decls)
            self.expect('begin')
            stmts = self.p_conc_stmts(('end',))
            self.expect('end')
            self.skip_end('block')
            return dict(s='block', label=label, decls=decls, stmts=stmts, line=line)
        if v == 'for' and label is not None:
            self.i += 1
            var = self.ident()
            self.expect('in')
            rng = self.p_discrete_range()
            self.expect('generate')
            decls, stmts = self._gen_body()
            self.expect('end')
            self.skip_end('generate')
            return dict(s='forgen', label=label, var=var, range=rng, decls=decls, stmts=stmts, line=line)
        if v == 'if' and label is not None:
            self.i += 1
            arms = []
            alt = None
            if self.kind() in ('id', 'ext') and self.peek(1) == ':':
                alt = self.next().v
                self.i += 1
            cond = self.p_expr()
            self.expect('generate')
            decls, stmts = self._gen_body(('elsif', 'else'))
            arms.append((cond, alt or label, decls, stmts))
            while self.peek() in ('elsif', 'else'):
                kw = self.next().v
                alt = None
                if self.kind() in ('id', 'ext') and self.peek(1) == ':':
                    alt = self.next().v
                    self.i += 1
                cond = self.p_expr() if kw == 'elsif' else None
                self.expect('generate')
                decls, stmts = self._gen_body(('elsif', 'else'))
                arms.append((cond, alt or label, decls, stmts))
            self.expect('end')
            self.skip_end('generate')
            return dict(s='ifgen', label=label, arms=arms, line=line)
        if v == 'case' and label is not None:
            self.i += 1
            sel = self.p_expr()
            self.expect('generate')
            arms = []
            while self.peek() == 'when':
                self.i += 1
                alt = None
                if self.kind() in ('id', 'ext') and self.peek(1) == ':':
                    alt = self.next().v
                    self.i += 1
                ch = self.p_choices()
                self.expect('=>')
                decls, stmts = self._gen_body(('when',))
                arms.append((ch, alt or label, decls, stmts))
            self.expect('end')
            self.skip_end('generate')
            return dict(s='casegen', label=label, sel=sel, arms=arms, line=line)
        if v in ('component', 'entity', 'configuration') or (
                label is not None and self.kind() in ('id', 'ext') and self.peek(1) in ('port', 'generic', ';')
                and v not in ('with', 'assert')) or (
                label is not None and self.kind() in ('id', 'ext') and self.peek(1) == '.' and
                self._looks_like_inst()):
            return self.p_instance(label, line)
        if v == 'assert':
            self.skip_semicolon()
            return None
        if v == 'with':
            return self.p_selected(label, line)
        # concurrent signal assignment or procedure call
        start = self.i
        target = self.p_expr(no_rel=True)
        if self.peek() == '<=':
            self.i += 1
            self.accept('guarded')
            self._delay_mech()
            arms = self.p_cond_waveforms()
            self.expect(';')
            return dict(s='csa', label=label, target=target, arms=arms, line=line)
        self.i = start
        self.warn('vhdl: %s:%d: concurrent procedure call / statement %r skipped' % (self.fname, line, v))
        self.skip_semicolon()
        return None

    def _looks_like_inst(self):
        j = self.i
        while j < self.n and self.t[j].v not in (';', 'port', 'generic', '<='):
            j += 1
        return j < self.n and self.t[j].v in ('port', 'generic', ';')

    def _gen_body(self, extra=()):
        decls = []
        save = self.i
        # optional declarative part ... begin
        has_begin = False
        d = 0
        j = self.i
        while j < self.n:
            v = self.t[j].v
            if v in ('process', 'generate', 'block'):
                break
            if v == 'begin':
                has_begin = True
                break
            if v in ('end', '<=', 'port') or v in extra:
                break
            j += 1
        if has_begin and self.peek() in ('signal', 'constant', 'type', 'subtype', 'component', 'function',
                                         'procedure', 'alias', 'attribute', 'begin', 'shared', 'pure', 'impure'):
            while self.i < self.n and self.peek() != 'begin':
                self.p_declaration(decls)
            self.expect('begin')
        else:
            self.i = save
        stmts = self.p_conc_stmts(('end',) + tuple(extra))
        if self.peek() == 'end' and self.peek(1) == ';' and extra:      # 2008: end of an alternative
            self.i += 2
        elif self.peek() == 'end' and self.kind(1) in ('id', 'ext') and self.peek(1) != 'generate' and \
                self.peek(2) == ';' and extra:
            self.i += 3
        return decls, stmts

    def p_instance(self, label, line):
        kind = 'component'
        arch = None
        if self.peek() in ('component', 'entity', 'configuration'):
            kind = self.next().v
        unit = self.p_name_simple()
        if kind == 'entity' and self.peek() == '(':
            self.i += 1
            arch = self.ident()
            self.expect(')')
        gmap, pmap = None, None
        if self.peek() == 'generic':
            self.i += 1
            self.expect('map')
            gmap = self.p_assoc_list()
        if self.peek() == 'port':
            self.i += 1
            self.expect('map')
            pmap = self.p_assoc_list()
        self.expect(';')
        return dict(s='inst', label=label or 'u', kind=kind, unit=unit, arch=arch, gmap=gmap, pmap=pmap,
                    line=line)

    def p_assoc_list(self):
        self.expect('(')
        out = []
        while self.i < self.n and self.peek() != ')':
            start = self.i
            formal = None
            # formal => actual ?
            j, d = self.i, 0
            while j < self.n:
                v = self.t[j].v
                if v == '(':
                    d += 1
                elif v == ')':
                    if d == 0:
                        break
                    d -= 1
                elif d == 0 and v in (',', '=>'):
                    break
                j += 1
            if j < self.n and self.t[j].v == '=>':
                formal = self.p_expr()
                self.expect('=>')
            else:
                self.i = start
            if self.peek() == 'open':
                self.i += 1
                actual = None
            else:
                self.accept('inertial')
                actual = self.p_expr()
            out.append((formal, actual))
            if not self.accept(','):
                break
        self.expect(')')
        return out

    def p_selected(self, label, line):
        self.expect('with')
        sel = self.p_expr()
        self.expect('select')
        self.accept('?')
        target = self.p_expr(no_rel=True)
        self.expect('<=')
        self.accept('guarded')
        self._delay_mech()
        arms = []
        while True:
            e = self._waveform()
            self.expect('when')
            ch = self.p_choices()
            arms.append((e, ch))
            if not self.accept(','):
                break
        self.expect(';')
        return dict(s='sel', label=label, sel=sel, target=target, arms=arms, line=line)

    def _delay_mech(self):
        if self.peek() == 'transport':
            self.i += 1
        elif self.peek() == 'reject':
            self.i += 1
            self.p_expr()
            self.expect('inertial')
        elif self.peek() == 'inertial':
            self.i += 1

    def _waveform(self):
        if self.peek() == 'unaffected':
            self.i += 1
            return ('unaffected',)
        e = self.p_expr()
        if self.accept('after'):
            self.p_expr()
        while self.peek() == ',' and self.peek(1) not in (None,) and self._wave_continues():
            self.i += 1
            self.p_expr()
            if self.accept('after'):
                self.p_expr()
        return e

    def _wave_continues(self):
        # inside a selected assignment ',' separates alternatives; a waveform element has 'after'
        j, d = self.i + 1, 0
        while j < self.n:
            v = self.t[j].v
            if v == '(':
                d += 1
            elif v == ')':
                d -= 1
            elif d == 0 and v in ('when', ';', ','):
                return False
            elif d == 0 and v == 'after':
                return True
            j += 1
        return False

    def p_cond_waveforms(self):
        arms = []
        while True:
            e = self._waveform()
            if self.accept('when'):
                c = self.p_expr()
                arms.append((e, c))
                if self.accept('else'):
                    continue
                break
            arms.append((e, None))
            break
        return arms

    def p_choices(self):
        ch = []
        while True:
            if self.peek() == 'others':
                self.i += 1
                ch.append(('others',))
            else:
                e = self.p_expr()
                if self.peek() in ('to', 'downto'):
                    d = self.next().v
                    h = self.p_expr()
                    ch.append(('rng', e, d, h))
                else:
                    ch.append(e)
            if not self.accept('|'):
                break
        return ch

    def p_process(self, label, line):
        self.expect('process')
        sens = []
        if self.accept('('):
            while self.i < self.n and self.peek() != ')':
                if self.peek() == 'all':
                    self.i += 1
                    sens = 'all'
                else:
                    sens.append(self.p_expr())
                self.accept(',')
            self.expect(')')
        self.accept('is')
        decls = []
        while self.i < self.n and self.peek() != 'begin':
            self.p_declaration(decls)
        self.expect('begin')
        body = self.p_seq_stmts(('end',))
        self.expect('end')
        self.accept('postponed')
        self.skip_end('process')
        return dict(s='proc', label=label, sens=sens, decls=decls, body=body, line=line)

    # -- sequential statements
    def p_seq_stmts(self, terms):
        out = []
        while self.i < self.n and self.peek() not in terms:
            before = self.i
            try:
                st = self.p_seq_stmt()
                if st is not None:
                    out.append(st)
            except (VParseError, IndexError, RecursionError) as e:
                self.warn('vhdl: %s (statement skipped)' % e)
                self.i = before
                self.skip_semicolon()
            if self.i == before:
                self.i += 1
        return out

    def p_seq_stmt(self):
        self.depth += 1
        if self.depth > 150:
            self.depth -= 1
            raise VParseError('%s:%d: statements nested too deeply' % (self.fname, self.line()))
        try:
            return self._p_seq_stmt()
        finally:
            self.depth -= 1

    def _p_seq_stmt(self):
        line = self.line()
        if self.kind() in ('id', 'ext') and self.peek(1) == ':' and self.kind(1) == 'op':
            self.i += 2
        v = self.peek()
        if v == 'if':
            self.i += 1
            arms = []
            c = self.p_expr()
            self.expect('then')
            arms.append((c, self.p_seq_stmts(('elsif', 'else', 'end'))))
            els = None
            while True:
                if self.accept('elsif'):
                    c = self.p_expr()
                    self.expect('then')
                    arms.append((c, self.p_seq_stmts(('elsif', 'else', 'end'))))
                elif self.accept('else'):
                    els = self.p_seq_stmts(('end',))
                else:
                    break
            self.expect('end')
            self.skip_end('if')
            return ('if', arms, els, line)
        if v == 'case':
            self.i += 1
            self.accept('?')
            sel = self.p_expr()
            self.expect('is')
            arms = []
            while self.accept('when'):
                ch = self.p_choices()
                self.expect('=>')
                arms.append((ch, self.p_seq_stmts(('when', 'end'))))
            self.expect('end')
            self.skip_end('case', '?')
            return ('case', sel, arms, line)
        if v in ('for', 'while', 'loop'):
            kind = 'loop'
            var = rng = cond = None
            if v == 'for':
                self.i += 1
                var = self.ident()
                self.expect('in')
                rng = self.p_discrete_range()
                kind = 'for'
            elif v == 'while':
                self.i += 1
                cond = self.p_expr()
                kind = 'while'
            self.expect('loop')
            body = self.p_seq_stmts(('end',))
            self.expect('end')
            self.skip_end('loop')
            return (kind, var, rng, cond, body, line)
        if v == 'wait':
            self.i += 1
            cond = None
            if self.accept('on'):
                while self.peek() not in (';', 'until', 'for'):
                    self.i += 1
            if self.accept('until'):
                cond = self.p_expr()
            if self.accept('for'):
                self.p_expr()
            self.expect(';')
            return ('wait', cond, line)
        if v == 'null':
            self.skip_semicolon()
            return None
        if v in ('exit', 'next'):
            self.i += 1
            if self.kind() in ('id', 'ext') and self.peek() not in ('when',):
                self.i += 1                       # loop label
            cond = None
            if self.accept('when'):
                cond = self.p_expr()
            self.skip_semicolon()
            return ('exit', v, line, cond)
        if v == 'return':
            self.i += 1
            e = None if self.peek() == ';' else self.p_expr()
            self.expect(';')
            return ('return', e, line)
        if v in ('assert', 'report'):
            self.skip_semicolon()
            return None
        target = self.p_expr(no_rel=True)
        if self.peek() in ('<=', ':='):
            op = self.next().v
            if op == '<=':
                self.accept('force') or self.accept('release')
                self._delay_mech()
            arms = self.p_cond_waveforms()
            self.expect(';')
            return ('assign', target, op, arms, line)
        if self.peek() == ';':          # procedure call
            self.i += 1
            return ('pcall', target, line)
        raise VParseError('%s:%d: statement not understood near %r' % (self.fname, line, self.peek()))

    # -- expressions -> tuple AST
    _LOGIC = ('and', 'or', 'xor', 'nand', 'nor', 'xnor')
    _REL = ('=', '/=', '<', '<=', '>', '>=', '?=', '?/=', '?<', '?<=', '?>', '?>=')
    _SHIFT = ('sll', 'srl', 'sla', 'sra', 'rol', 'ror')

    def p_expr(self, no_rel=False):
        self.depth += 1
        if self.depth > 100:
            self.depth -= 1
            raise VParseError('%s:%d: expression nested too deeply' % (self.fname, self.line()))
        try:
            if self.peek() == '??':
                self.i += 1
            left = self.p_relation(no_rel)
            while self.peek() in self._LOGIC and self.kind() == 'id':
                op = self.next().v
                right = self.p_relation(no_rel)
                left = ('bin', op, left, right)
            return left
        finally:
            self.depth -= 1

    def p_relation(self, no_rel):
        left = self.p_shift()
        if not no_rel and self.peek() in self._REL and self.kind() == 'op':
            op = self.next().v
            right = self.p_shift()
            left = ('bin', op.lstrip('?'), left, right)
        return left

    def p_shift(self):
        left = self.p_simple()
        if self.peek() in self._SHIFT and self.kind() == 'id':
            op = self.next().v
            right = self.p_simple()
            left = ('bin', op, left, right)
        return left

    def p_simple(self):
        sign = None
        if self.peek() in ('+', '-') and self.kind() == 'op':
            sign = self.next().v
        left = self.p_term()
        if sign == '-':
            left = ('un', '-', left)
        while self.peek() in ('+', '-', '&') and self.kind() == 'op':
            op = self.next().v
            right = self.p_term()
            left = ('bin', op, left, right)
        return left

    def p_term(self):
        left = self.p_factor()
        while (self.peek() in ('*', '/') and self.kind() == 'op') or (self.peek() in ('mod', 'rem') and
                                                                        self.kind() == 'id'):
            op = self.next().v
            right = self.p_factor()
            left = ('bin', op, left, right)
        return left

    def p_factor(self):
        v = self.peek()
        if v in ('not', 'abs') and self.kind() == 'id':
            self.i += 1
            return ('un', v, self.p_primary())
        if v in self._LOGIC and self.kind() == 'id':      # 2008 unary reduction
            self.i += 1
            return ('red', v, self.p_primary())
        left = self.p_primary()
        if self.peek() == '**':
            self.i += 1
            right = self.p_primary()
            left = ('bin', '**', left, right)
        return left

    def p_primary(self):
        t = self.next()
        if t.k == 'num':
            return ('num', t.v)
        if t.k == 'based':
            return ('based', t.v)
        if t.k == 'char':
            return ('char', t.v)
        if t.k == 'bitstr':
            return ('bitstr', t.v)
        if t.k == 'str':
            return ('str', t.v)
        if t.k == 'op' and t.v == '(':
            items = self.p_aggregate_items()
            if len(items) == 1 and items[0][0] is None:
                return self._suffix(('paren', items[0][1]))
            return ('agg', items)
        if t.k in ('id', 'ext'):
            if t.v == 'null':
                return ('null',)
            if t.v == 'new':
                raise VParseError('%s:%d: allocator not synthesizable' % (self.fname, t.line))
            return self._suffix(('name', t.v))
        raise VParseError('%s:%d: unexpected %r in expression' % (self.fname, t.line, t.v))

    def p_aggregate_items(self):
        items = []
        while self.i < self.n and self.peek() != ')':
            # choices => expr  |  expr
            j, d = self.i, 0
            arrow = False
            while j < self.n:
                v = self.t[j].v
                if v == '(':
                    d += 1
                elif v == ')':
                    if d == 0:
                        break
                    d -= 1
                elif d == 0 and v == ',':
                    break
                elif d == 0 and v == '=>':
                    arrow = True
                    break
                j += 1
            if arrow:
                ch = self.p_choices()
                self.expect('=>')
                e = self.p_expr()
                items.append((ch, e))
            else:
                e = self.p_expr()
                if self.peek() in ('to', 'downto'):          # a range inside parentheses (slice)
                    d2 = self.next().v
                    h = self.p_expr()
                    e = ('rng', e, d2, h)
                items.append((None, e))
            if not self.accept(','):
                break
        self.expect(')')
        return items

    def _suffix(self, base):
        while True:
            v = self.peek()
            if v == '(' and self.kind() == 'op':
                self.i += 1
                args = self.p_aggregate_items()
                base = ('call', base, args)
            elif v == '.' and self.kind(1) in ('id', 'ext'):
                self.i += 1
                base = ('sel', base, self.next().v)
            elif v == '.' and self.peek(1) == 'all':
                self.i += 2
            elif v == "'" and self.kind() == 'op':
                if self.peek(1) == '(':                 # qualified expression t'(x)
                    self.i += 2
                    items = self.p_aggregate_items()
                    inner = items[0][1] if len(items) == 1 and items[0][0] is None else ('agg', items)
                    base = ('qual', base, inner)
                elif self.kind(1) in ('id', 'ext') or self.peek(1) in ('range',):
                    self.i += 1
                    name = self.next().v
                    args = []
                    if self.peek() == '(' and name not in ('event', 'stable'):
                        self.i += 1
                        args = [e for _, e in self.p_aggregate_items()]
                    base = ('attr', base, name, args)
                else:
                    break
            else:
                break
        return base


# ----------------------------------------------------------------------------- translation to SV tokens

def T(k, v, line=0):
    return (k, v, line)


def ID(v, line=0):
    return ('esc' if v in KEYWORDS and not v.startswith('$') else 'id', v, line)


def KW(v, line=0):
    return ('id', v, line)


def OP(v, line=0):
    return ('op', v, line)


def NUM(v, line=0):
    return ('num', str(v), line)


class TokList(list):
    """Process body tokens; .vars = names of VHDL process variables (blocking temporaries)."""
    vars = ()


class Sym:
    """Symbol table entry kinds: obj (signal/port/variable/constant/generic), type, func, enum, loop, alias, comp."""
    __slots__ = ('kind', 'info')

    def __init__(self, kind, info=None):
        self.kind = kind
        self.info = info


class VhdlDesign:
    """Holds all parsed units and translates them to vparse.Module objects."""

    def __init__(self, warn, arch_sel=None):
        self.warn = warn
        self.entities = {}
        self.archs = {}          # entity -> [arch dict] in file order
        self.packages = {}
        self.bodies = {}
        self.arch_sel = dict(arch_sel or {})
        self.global_syms = {}    # package name -> {name: Sym}
        self.components = {}     # component name -> port names (from packages / architectures)

    def add_file(self, path, text):
        toks = vtokenize(text)
        units = VParser(toks, path, self.warn).parse()
        for u in units:
            k = u['kind']
            if k == 'entity':
                if u['name'] in self.entities:
                    self.warn('vhdl: entity %s redefined in %s' % (u['name'], path))
                self.entities[u['name']] = u
            elif k == 'arch':
                self.archs.setdefault(u['entity'], []).append(u)
            elif k == 'package':
                self.packages[u['name']] = u
            elif k == 'package_body':
                self.bodies[u['name']] = u

    # -- packages
    def build_packages(self):
        done = set()
        busy = set()

        def build(name):
            if name in done or name in busy or name not in self.packages:
                return
            busy.add(name)
            pk = self.packages[name]
            for u in pk['use']:                      # dependencies first
                if len(u) >= 2:
                    build(u[1] if u[0] not in IEEE_LIBS else '')
            tr = Translator(self, None, name)
            tr.imports = self._imports(pk['use'])
            tr.load_imports()
            tab = vparse.PACKAGES.setdefault(name, {})
            types = vparse.TYPEDEFS.setdefault(name, {})
            funcs = vparse.FUNCDEFS.setdefault(name, {})
            decls = list(pk['decls']) + list(self.bodies.get(name, {}).get('decls', []))
            for d in decls:
                tr.package_decl(d, tab, types, funcs)
            self.global_syms[name] = tr.syms
            busy.discard(name)
            done.add(name)

        for name in sorted(self.packages):
            build(name)

    @staticmethod
    def _imports(use):
        out = []
        for u in use:
            if len(u) >= 2 and u[0] not in IEEE_LIBS:
                if u[1] not in out:
                    out.append(u[1])
        return out

    # -- entities
    def modules(self):
        self.build_packages()
        mods = {}
        for ename, ent in sorted(self.entities.items()):
            archs = self.archs.get(ename, [])
            if not archs:
                self.warn('vhdl: entity %s has no architecture; treated as a black box' % ename)
                mods[ename] = self._module(ent, None)
                continue
            sel = self.arch_sel.get(ename) or self.arch_sel.get('*')
            arch = None
            if sel:
                arch = next((a for a in archs if a['name'] == sel.lower()), None)
                if arch is None and ename in self.arch_sel:
                    self.warn('vhdl: --arch %s not found for entity %s; using %s' % (sel, ename, archs[-1]['name']))
            if arch is None:
                arch = archs[-1]
                if len(archs) > 1:
                    self.warn('vhdl: entity %s has architectures %s; using the last one (%s), choose with --arch' % (
                        ename, [a['name'] for a in archs], arch['name']))
            mods[ename] = self._module(ent, arch)
            for a in archs:                         # explicit `entity work.e(arch)` instantiations
                if a is not arch:
                    m = self._module(ent, a)
                    m.name = '%s(%s)' % (ename, a['name'])
                    mods[m.name] = m
        for aname, archs in self.archs.items():
            if aname not in self.entities:
                self.warn('vhdl: architecture %s of unknown entity %s ignored' % (archs[0]['name'], aname))
        return mods

    def _module(self, ent, arch):
        mod = Module(ent['name'], ent['file'], ent['line'])
        mod.lang = 'vhdl'
        tr = Translator(self, mod, None)
        tr.imports = self._imports(ent['use'] + (arch['use'] if arch else []))
        mod.imports = list(tr.imports)
        tr.load_imports()
        tr.entity(ent)
        if arch is not None:
            mod.arch = arch['name']
            tr.architecture(arch)
        return mod


class Translator:
    def __init__(self, design, mod, pkg):
        self.D = design
        self.mod = mod
        self.pkg = pkg
        self.warn = design.warn
        self.syms = {}           # local scope chain handled with push/pop
        self.stack = []
        self.imports = []
        self.comps = {}
        self.fname = mod.file if mod is not None else ''
        self.proc_vars = None
        self.var_rename = {}
        self.used_names = set()

    # -- symbols
    def load_imports(self):
        for p in self.imports:
            if p not in self.D.packages and p not in vparse.PACKAGES and p not in self.D.__dict__.setdefault(
                    '_missing_pkgs', set()):
                self.D._missing_pkgs.add(p)
                self.warn('package: %s not found (use ...%s.all; give its file): its constants, types and functions '
                          'are unknown, so widths and logic that use them are guesses' % (p, p))
            for k, s in self.D.global_syms.get(p, {}).items():
                self.syms.setdefault(k, s)

    def lookup(self, name):
        for scope in reversed(self.stack):
            if name in scope:
                return scope[name]
        s = self.syms.get(name)
        if s is not None:
            return s
        for p, tab in self.D.global_syms.items():   # not imported: still known (selected names)
            if name in tab:
                return tab[name]
        return None

    def define(self, name, sym):
        if self.stack:
            self.stack[-1][name] = sym
        else:
            self.syms[name] = sym

    # -- types
    def spec_of(self, st, line=0):
        """subtype indication -> elaborator type spec (or None for 1 bit)."""
        _, mark, cons = st
        if mark in BIT_TYPES:
            return None
        if mark in VECTOR_TYPES:
            if cons and cons[0] == 'idx' and cons[1] and cons[1][0] is not None:
                dims = [self.range_toks(cons[1][0], line)]
                if mark in SIGNED_TYPES:            # numeric_std signed: sign-extended when widened
                    dims = vparse.SignedDims(dims)
                return ('t', None, dims)
            if mark == 'string':
                return ('t', None, [[NUM(7), OP(':'), NUM(0)]])
            self.warn('vhdl: %s: unconstrained %s at line %s; treated as 1 bit (constrain it or give a range)'
                      % (self.fname, mark, line))
            return None
        if mark in INT_TYPES:
            if cons and cons[0] == 'range':
                return self.int_range_spec(cons[1], line)
            return ('t', ('atom', INT_TYPES[mark]), [])
        sym = self.lookup(mark)
        if sym is not None and sym.kind == 'type':
            info = sym.info
            if info.get('uarr') and cons and cons[0] == 'idx':
                rngs = [self.range_toks(r, line) for r in cons[1] if r is not None]
                elem = info['elem']
                if len(rngs) < len(info['ranges']):
                    self.warn('vhdl: %s: partially constrained array %s (line %s)' % (self.fname, mark, line))
                return ('arr', rngs, elem)
            if cons and cons[0] == 'range':
                return self.int_range_spec(cons[1], line)
            return ('t', ('user', info.get('pkg'), mark), [])
        self.warn('vhdl: %s: unknown type %s (line %s); treated as 1 bit' % (self.fname, mark, line))
        return None

    def int_range_spec(self, rng, line):
        if rng[0] == 'rng':
            lo, hi = self.expr(rng[1]), self.expr(rng[3])
            if rng[2] == 'downto':
                lo, hi = hi, lo
            w = [ID('$__rbits'), OP('(')] + lo + [OP(',')] + hi + [OP(')')]
            return ('t', None, [w + [OP('-'), NUM(1), OP(':'), NUM(0)]])
        return ('t', ('atom', 32), [])

    def range_toks(self, r, line=0):
        """VHDL range -> SV packed range tokens [left : right]."""
        if r is None:
            return [NUM(0), OP(':'), NUM(0)]
        if r[0] == 'rng':
            return [OP('(')] + self.expr(r[1]) + [OP(')'), OP(':'), OP('(')] + self.expr(r[3]) + [OP(')')]
        if r[0] == 'attrrng':
            base = self.expr(r[1])
            a, b = ('$left', '$right') if not r[2] else ('$right', '$left')
            return [ID(a), OP('(')] + base + [OP(')'), OP(':'), ID(b), OP('(')] + base + [OP(')')]
        if r[0] == 'rng1':
            e = r[1]
            if e[0] == 'name':
                s = self.lookup(e[1])
                if s is not None and s.kind == 'type' and s.info.get('range') is not None:
                    return self.range_toks(s.info['range'], line)
                if e[1] in ('natural', 'integer', 'positive'):
                    return [NUM(31), OP(':'), NUM(0)]
            # x'range already handled; a plain expression N means 0..N-1? (not VHDL) -> treat as single index
            t = self.expr(e)
            return t + [OP(':')] + t
        return [NUM(0), OP(':'), NUM(0)]

    def type_decl(self, d, add_typedef):
        k = d['d']
        name = d['name']
        info = {'pkg': self.pkg}
        if k == 'enum':
            members = []
            for i, lit in enumerate(d['lits']):
                if lit.startswith("'"):
                    continue
                if members:
                    members.append(OP(','))
                members.append(ID(lit))
                self.define(lit, Sym('enum', (name, i)))
            spec = ('t', ('enum', None, members), [])
            info['enum'] = d['lits']
        elif k == 'array':
            elem = self.spec_of(d['elem'], d['line'])
            if d['unconstrained']:
                info['uarr'] = True
                info['ranges'] = d['ranges']
                info['elem'] = elem or ('t', None, [])
                self.define(name, Sym('type', info))
                return
            rngs = [self.range_toks(r, d['line']) for r in d['ranges']]
            if d['elem'][1] in BIT_TYPES:
                spec = ('t', None, rngs)            # array of bits = a vector
            else:
                spec = ('arr', rngs, elem or ('t', None, []))
            info['elem'] = elem
        elif k == 'record':
            members = []
            for names, typ in d['fields']:
                members.append((self.spec_of(typ, d['line']), list(names)))
            spec = ('t', ('struct', members, False), [])
            info['fields'] = [n for names, _ in d['fields'] for n in names]
        elif k == 'subtype':
            st = d['type']
            spec = self.spec_of(st, d['line'])
            if spec is None:
                spec = ('t', None, [])
            if st[2] and st[2][0] == 'range':
                info['range'] = st[2][1]
            base = self.lookup(st[1])
            if base is not None and base.kind == 'type' and base.info.get('uarr') and not st[2]:
                info = dict(base.info)
                info['pkg'] = self.pkg
                self.define(name, Sym('type', info))
                return
        elif k == 'intrange':
            spec = self.int_range_spec(d['range'], d['line'])
            info['range'] = d['range']
        else:
            return
        self.define(name, Sym('type', info))
        add_typedef(name, spec)

    # -- expressions -> SV tokens
    def expr(self, e, width_hint=None):
        try:
            return self._expr(e, width_hint)
        except RecursionError:
            self.warn('vhdl: %s: expression too deep; replaced by 0' % self.fname)
            return [NUM(0)]

    def _bits_of(self, target):
        return [ID('$bits'), OP('(')] + target + [OP(')')]

    def _expr(self, e, wh):
        k = e[0]
        if k == 'num':
            v = e[1].replace('_', '')
            try:
                iv = int(v) if re.match(r'^\d+$', v) else int(float(v))
            except ValueError:
                iv = 0
            return [NUM(iv)]
        if k == 'based':
            m = re.match(r'(\d+)#([0-9a-fA-F_]+)(?:\.[0-9a-fA-F_]+)?#(?:[eE]([+-]?\d+))?', e[1])
            try:
                val = int(m.group(2).replace('_', ''), int(m.group(1)))
                if m.group(3):
                    val *= int(m.group(1)) ** int(m.group(3))
            except (ValueError, AttributeError):
                val = 0
            return [NUM(val)]
        if k == 'char':
            c = e[1]
            return [('num', "1'b%s" % ({'1': '1', '0': '0', 'h': '1', 'l': '0'}.get(c, 'x')), 0)]
        if k == 'bitstr':
            return [self.bitstring(e[1])]
        if k == 'str':
            s = e[1][1:-1]
            if s and all(c in '01xXzZuUwWlLhH-' for c in s):
                return [('num', "%d'b%s" % (len(s), ''.join({'h': '1', 'l': '0'}.get(c.lower(), c) if c.lower()
                                                             in 'hl' else ('x' if c in 'uUwW-' else c)
                                                             for c in s)), 0)]
            return [('str', e[1], 0)]
        if k == 'paren':
            inner = self._expr(e[1], wh)
            return [OP('(')] + inner + [OP(')')]
        if k == 'null':
            return [NUM(0)]
        if k == 'un':
            x = self._expr(e[2], wh)
            if e[1] == 'not':
                return [OP('~'), OP('(')] + x + [OP(')')]
            if e[1] == '-':
                return [OP('-'), OP('(')] + x + [OP(')')]
            return x                                    # abs
        if k == 'red':
            op = {'and': '&', 'or': '|', 'xor': '^', 'nand': '~&', 'nor': '~|', 'xnor': '~^'}[e[1]]
            return [OP('('), OP(op), OP('(')] + self._expr(e[2], None) + [OP(')'), OP(')')]
        if k == 'bin':
            return self._binary(e, wh)
        if k == 'agg':
            return self._aggregate(e[1], wh)
        if k == 'qual':
            return self._expr(e[2], wh)
        if k == 'rng':
            return self._expr(e[1], wh)
        if k in ('name', 'call', 'sel', 'attr'):
            return self._name(e, wh)
        self.warn('vhdl: %s: expression %r not translated' % (self.fname, k))
        return [NUM(0)]

    def bitstring(self, s):
        m = re.match(r'(\d*)([uUsS]?)([bBoOxXdD])"(.*)"', s)
        width, _, base, digits = m.groups()
        digits = digits.replace('_', '')
        base = base.lower()
        if base == 'd':
            val = int(digits or '0')
            w = int(width) if width else max(1, val.bit_length())
            return ('num', "%d'd%d" % (w, val), 0)
        per = {'b': 1, 'o': 3, 'x': 4}[base]
        bits = ''
        for c in digits:
            if c.lower() in 'xzuw-':
                bits += 'x' * per
            else:
                try:
                    bits += format(int(c, 16 if base == 'x' else 8 if base == 'o' else 2), '0%db' % per)
                except ValueError:
                    bits += '0' * per
        if width:
            w = int(width)
            bits = bits[-w:].rjust(w, '0') if w else '0'
        if not bits:
            bits = '0'
        return ('num', "%d'b%s" % (len(bits), bits), 0)

    _BINOP = {'and': '&', 'or': '|', 'xor': '^', 'xnor': '~^', '=': '==', '/=': '!=', '<': '<', '<=': '<=',
              '>': '>', '>=': '>=', '+': '+', '-': '-', '*': '*', '/': '/', 'mod': '%', 'rem': '%', '**': '**',
              'sll': '<<', 'srl': '>>', 'sla': '<<<', 'sra': '>>>', 'rol': '<<', 'ror': '>>'}

    def _binary(self, e, wh):
        op, a, b = e[1], e[2], e[3]
        if op == '&':                                   # concatenation
            parts = []
            self._flatten_concat(e, parts)
            out = [OP('{')]
            for i, p in enumerate(parts):
                if i:
                    out.append(OP(','))
                out += self._expr(p, None)
            return out + [OP('}')]
        if op == '**' and a[0] == 'num' and a[1] == '2':
            x = self._expr(b, None)
            return [OP('('), NUM(1), OP('<<'), OP('(')] + x + [OP(')'), OP(')')]
        sub_wh = wh if op in ('and', 'or', 'xor', 'xnor', 'nand', 'nor', '+', '-') else None
        xa = self._expr(a, sub_wh)
        xb = self._expr(b, sub_wh)
        if op in ('nand', 'nor'):
            o = '&' if op == 'nand' else '|'
            return [OP('~'), OP('(')] + [OP('(')] + xa + [OP(')'), OP(o), OP('(')] + xb + [OP(')'), OP(')')]
        sv = self._BINOP.get(op)
        if sv is None:
            self.warn('vhdl: %s: operator %s not translated' % (self.fname, op))
            sv = '|'
        return [OP('('), OP('(')] + xa + [OP(')'), OP(sv), OP('(')] + xb + [OP(')'), OP(')')]

    def _flatten_concat(self, e, out):
        if e[0] == 'bin' and e[1] == '&':
            self._flatten_concat(e[2], out)
            self._flatten_concat(e[3], out)
        else:
            out.append(e)

    def _aggregate(self, items, wh):
        if len(items) == 1 and items[0][0] is not None and len(items[0][0]) == 1 and items[0][0][0] == ('others',):
            v = items[0][1]
            inner = self._expr(v, None)
            if v[0] == 'agg':                           # (others => (others => '0'))
                return inner
            if wh is not None:
                return [OP('{')] + self._bits_of(wh) + [OP('{')] + inner + [OP('}'), OP('}')]
            if v[0] == 'char':
                return [('num', "'%s" % ('1' if v[1] in ('1', 'h') else '0' if v[1] in ('0', 'l') else 'x'), 0)]
            return [OP('{')] + inner + [OP('}')]
        # positional / named: concatenate the element expressions (named choices in written order)
        out = [OP('{')]
        first = True
        consts_only = True
        for ch, v in items:
            if ch is not None and any(c == ('others',) for c in ch):
                if v[0] == 'char':
                    continue
            if not first:
                out.append(OP(','))
            first = False
            x = self._expr(v, None)
            out += x
            if any(t[0] in ('id', 'esc') for t in x):
                consts_only = False
        if first:
            return [('num', "'0", 0)]
        out.append(OP('}'))
        if consts_only and any(ch is not None for ch, _ in items):
            return [('num', "'0", 0)]               # named constant aggregate: value irrelevant for structure
        return out

    def _arg_list(self, args):
        return [a[1] for a in args]

    def _name(self, e, wh):
        k = e[0]
        if k == 'name':
            return self._simple_name(e[1])
        if k == 'sel':
            # pkg.const / lib.pkg.name / record.field
            path = self._sel_path(e)
            if path is not None:
                return path
            return self._expr(e[1], None) + [OP('.'), ID(e[2])]
        if k == 'attr':
            return self._attribute(e)
        # call / index
        base, args = e[1], e[2]
        if base[0] == 'name':
            nm = base[1]
            sym = self.lookup(nm)
            if sym is not None and sym.kind == 'alias':
                return self._index(self._expr(sym.info, None), args)
            if sym is None or sym.kind in ('type', 'func'):
                return self._call(nm, args, sym, wh)
            if sym.kind == 'enum':
                return [ID(nm)]
            return self._index([ID(self._obj_name(nm))], args)
        if base[0] == 'sel':
            p = self._sel_path(base)
            if p is not None and len(p) == 1 and p[0][1] in self._func_names():
                return self._call(p[0][1], args, self.lookup(p[0][1]), wh)
        return self._index(self._expr(base, None), args)

    def _func_names(self):
        out = set()
        for tab in self.D.global_syms.values():
            out |= {k for k, s in tab.items() if s.kind == 'func'}
        return out

    def _sel_path(self, e):
        """lib.pkg.name / pkg.name -> [ID(name)] when the prefix names a package or library."""
        parts = []
        x = e
        while x[0] == 'sel':
            parts.append(x[2])
            x = x[1]
        if x[0] != 'name':
            return None
        parts.append(x[1])
        parts.reverse()
        if parts[0] in IEEE_LIBS or parts[0] == 'work' or parts[0] in self.D.packages:
            k = 1 if parts[0] in self.D.packages else 2 if len(parts) > 2 and parts[1] in self.D.packages else None
            if parts[0] in IEEE_LIBS and len(parts) >= 3:
                return [ID(parts[-1])]
            if k is not None and k < len(parts):
                rest = parts[k:]
                out = [ID(rest[0])]
                for f in rest[1:]:
                    out += [OP('.'), ID(f)]
                return out
        return None

    def _simple_name(self, nm):
        if nm in ('true', 'false'):
            return [NUM(1 if nm == 'true' else 0)]
        sym = self.lookup(nm)
        if sym is not None:
            if sym.kind == 'alias':
                return [OP('(')] + self._expr(sym.info, None) + [OP(')')]
            if sym.kind == 'enum':
                return [ID(nm)]
            if sym.kind == 'func':
                return [ID(nm), OP('('), OP(')')]
            return [ID(self._obj_name(nm))]
        return [ID(nm)]

    def _obj_name(self, nm):
        return self.var_rename.get(nm, nm)

    def _index(self, base, args):
        out = list(base)
        for ch, a in args:
            if ch is not None:
                self.warn('vhdl: %s: named association in an index ignored' % self.fname)
            if a[0] == 'rng':
                out += [OP('['), OP('(')] + self._expr(a[1], None) + [OP(')'), OP(':'), OP('(')] + \
                    self._expr(a[3], None) + [OP(')'), OP(']')]
            elif a[0] == 'attr' and a[2] in ('range', 'reverse_range'):
                out += [OP('[')] + self.range_toks(('attrrng', a[1], a[2] == 'reverse_range')) + [OP(']')]
            else:
                out += [OP('[')] + self._expr(a, None) + [OP(']')]
        return out

    def _call(self, nm, args, sym, wh):
        avals = [a for _, a in args]
        if nm in EDGE_FUNCS and avals:
            return self._expr(avals[0], None)
        if nm in IDENT_FUNCS or (sym is not None and sym.kind == 'type'):
            if not avals:
                return [NUM(0)]
            if nm in ('sxt', 'conv_signed') and len(avals) > 1:            # std_logic_arith: sign extension
                return [ID('$signed'), OP('(')] + self._expr(avals[0], None) + [OP(')')]
            if nm == 'ext' and len(avals) > 1:                                 # std_logic_arith: zero extension
                return [ID('$unsigned'), OP('(')] + self._expr(avals[0], None) + [OP(')')]
            if nm in ('to_unsigned', 'to_signed', 'conv_std_logic_vector', 'resize') and len(avals) > 1:
                return self._expr(avals[0], None)       # resize keeps the operand's signedness (sign or zero ext.)
            if nm in ('signed', 'u_signed', 'unsigned', 'u_unsigned') and len(avals) == 1:
                return [ID('$signed' if 'unsigned' not in nm else '$unsigned'), OP('(')] + \
                    self._expr(avals[0], wh) + [OP(')')]
            return self._expr(avals[0], wh)
        if nm in REDUCE_FUNCS and avals:
            return [OP('('), OP(REDUCE_FUNCS[nm]), OP('(')] + self._expr(avals[0], None) + [OP(')'), OP(')')]
        if nm in SHIFT_FUNCS and len(avals) == 2:
            return [OP('('), OP('(')] + self._expr(avals[0], None) + [OP(')'), OP(SHIFT_FUNCS[nm]), OP('(')] + \
                self._expr(avals[1], None) + [OP(')'), OP(')')]
        if nm in ('ceil', 'floor', 'round', 'trunc') and avals:
            inner = avals[0]
            if nm == 'ceil' and inner[0] == 'call' and inner[1] == ('name', 'log2'):
                return [ID('$clog2'), OP('(')] + self._expr(inner[2][0][1], None) + [OP(')')]
            if nm == 'floor' and inner[0] == 'call' and inner[1] == ('name', 'log2'):
                x = self._expr(inner[2][0][1], None)
                return [OP('('), ID('$clog2'), OP('(')] + x + [OP('+'), NUM(1), OP(')'), OP('-'), NUM(1), OP(')')]
            if nm == 'ceil' and inner[0] == 'bin' and inner[1] == '/':
                a, b = self._expr(inner[2], None), self._expr(inner[3], None)
                return [OP('('), OP('(')] + a + [OP('+'), OP('(')] + b + [OP(')'), OP('-'), NUM(1), OP(')'),
                                                    OP('/'), OP('(')] + b + [OP(')'), OP(')')]
            return self._expr(inner, None)
        if nm == 'log2' and avals:
            return [ID('$clog2'), OP('(')] + self._expr(avals[0], None) + [OP(')')]
        if nm in ('maximum', 'minimum', 'max', 'min', 'realmax', 'realmin') and len(avals) == 2:
            a, b = self._expr(avals[0], None), self._expr(avals[1], None)
            cmp = '>' if nm in ('maximum', 'max', 'realmax') else '<'
            return [OP('('), OP('(')] + a + [OP(')'), OP(cmp), OP('(')] + b + [OP(')'), OP('?'), OP('(')] + a + \
                [OP(')'), OP(':'), OP('(')] + b + [OP(')'), OP(')')]
        if nm == 'to_stdlogic' and avals:
            return self._expr(avals[0], None)
        # user function call (or unknown): f(args) - refs see the arguments; constant calls are evaluated
        out = [ID(nm) if nm not in KEYWORDS else ('esc', nm, 0), OP('(')]
        for i, a in enumerate(avals):
            if i:
                out.append(OP(','))
            out += self._expr(a, None)
        if sym is None and nm not in self._func_names():
            self.warn('vhdl: %s: %s(...) is neither a known signal nor a known function; treated as a function'
                      % (self.fname, nm))
        return out + [OP(')')]

    def _attribute(self, e):
        base, name, args = e[1], e[2], e[3]
        if name in ('event', 'stable', 'last_value', 'last_event', 'active', 'quiet', 'transaction', 'delayed'):
            return self._expr(base, None)
        if base[0] == 'name' and self.lookup(base[1]) is not None and self.lookup(base[1]).kind == 'type':
            info = self.lookup(base[1]).info
            if name in ('pos', 'val') and args:
                return self._expr(args[0], None)
            if name in ('high', 'low', 'left', 'right') and info.get('enum'):
                n = len([x for x in info['enum']])
                return [NUM({'high': n - 1, 'low': 0, 'left': 0, 'right': n - 1}[name])]
            if info.get('range') is not None and name in ('high', 'low', 'left', 'right', 'length'):
                r = info['range']
                if r[0] == 'rng':
                    lo, hi = self.expr(r[1]), self.expr(r[3])
                    if r[2] == 'downto':
                        lo, hi = hi, lo
                    if name in ('high', 'right' if r[2] == 'to' else 'left'):
                        return hi
                    if name in ('low', 'left' if r[2] == 'to' else 'right'):
                        return lo
                    return [OP('(')] + hi + [OP('-'), OP('(')] + lo + [OP(')'), OP('+'), NUM(1), OP(')')]
        b = self._expr(base, None)
        fn = {'length': '$size', 'high': '$high', 'low': '$low', 'left': '$left', 'right': '$right'}.get(name)
        if fn is not None:
            return [ID(fn), OP('(')] + b + [OP(')')]
        if name in ('image', 'value', 'pos', 'val', 'succ', 'pred'):
            return self._expr(args[0], None) if args else b
        self.warn('vhdl: %s: attribute \'%s not supported; replaced by its prefix' % (self.fname, name))
        return b

    # -- constants
    def const_toks(self, e, width_hint=None):
        return self.expr(e, width_hint)

    # -- package level
    def package_decl(self, d, tab, types, funcs):
        k = d['d']
        if k == 'constant':
            for nm in d['names']:
                self.define(nm, Sym('obj', 'const'))
                if d['default'] is not None:
                    tab[nm] = self.expr(d['default'])
        elif k in ('enum', 'array', 'record', 'subtype', 'intrange'):
            def add(name, spec):
                types[name] = spec
                if k == 'enum':
                    for i, lit in enumerate(x for x in d['lits'] if not x.startswith("'")):
                        tab[lit] = i
            self.type_decl(d, add)
        elif k == 'func':
            self.define(d['name'], Sym('func', d))
            fd = self.function(d)
            if fd is not None:
                funcs[d['name']] = fd
        elif k == 'funcdecl':
            self.define(d['name'], Sym('func', d))
        elif k == 'component':
            self.D.components[d['name']] = d
            self.define(d['name'], Sym('comp', d))
        elif k == 'alias':
            self.define(d['name'], Sym('alias', d['target']))
        elif k == 'signal':
            for nm in d['names']:
                self.define(nm, Sym('obj', 'sig'))
            self.warn('vhdl: package signal %s not supported (global signals); references are unconnected'
                      % ','.join(d['names']))

    def function(self, d):
        """VHDL function -> ([arg names], SV-like body tokens) for constant evaluation."""
        args = [n for p in d['params'] for n in p['names']]
        self.stack.append({a: Sym('obj', 'var') for a in args})
        try:
            body = []
            for x in d['decls']:
                if x['d'] in ('variable', 'constant'):
                    for nm in x['names']:
                        self.define(nm, Sym('obj', 'var'))
                        body += [KW('int'), ID(nm), OP('=')] + (self.expr(x['default']) if x['default'] is not None
                                                                else [NUM(0)]) + [OP(';')]
                elif x['d'] in ('enum', 'array', 'record', 'subtype', 'intrange'):
                    self.type_decl(x, lambda name, spec: None)
            body += self.fstmts(d['body'])
            return args, body
        except (RecursionError, KeyError, IndexError, TypeError):
            return None
        finally:
            self.stack.pop()

    def fstmts(self, stmts):
        out = []
        for s in stmts:
            k = s[0]
            if k == 'assign':
                tgt = self.expr(s[1])
                val = self.cond_value(s[3], tgt)
                out += tgt + [OP('=')] + val + [OP(';')]
            elif k == 'if':
                first = True
                for c, body in s[1]:
                    if not first:
                        out.append(KW('else'))
                    out += [KW('if'), OP('(')] + self.expr(c) + [OP(')'), KW('begin')] + self.fstmts(body) + [
                        KW('end')]
                    first = False
                if s[2] is not None:
                    out += [KW('else'), KW('begin')] + self.fstmts(s[2]) + [KW('end')]
            elif k == 'for':
                var, rng = s[1], s[2]
                self.stack.append({var: Sym('obj', 'loop')})
                try:
                    body = self.fstmts(s[4])
                finally:
                    self.stack.pop()
                init, cond, step, body = self.for_loop(var, rng, body)
                out += [KW('for'), OP('(')] + init + [OP(';')] + cond + [OP(';')] + step + [OP(')'), KW('begin')] + \
                    body + [KW('end')]
            elif k == 'while':
                out += [KW('while'), OP('(')] + self.expr(s[3]) + [OP(')'), KW('begin')] + self.fstmts(s[4]) + \
                    [KW('end')]
            elif k == 'return':
                out += [KW('return')] + (self.expr(s[1]) if s[1] is not None else []) + [OP(';')]
            elif k == 'case':
                out += [KW('case'), OP(';')]           # unsupported in constant evaluation -> fails cleanly
        return out

    def for_loop(self, var, rng, body):
        """Header and body of a VHDL for loop. The range is evaluated outside the loop, so a loop variable with the
        name of a generic/constant in its own range (`for r in 0 to R-1`, case-insensitive) is renamed."""
        hv = var + '$lv'
        init, cond, step = self.loop_header(hv, rng)
        if not any(t[0] == 'id' and t[1] == var for t in init + cond + step):
            return self.loop_header(var, rng) + (body,)
        return init, cond, step, [(t[0], hv) + tuple(t[2:]) if t[0] == 'id' and t[1] == var else t for t in body]

    def loop_header(self, var, rng):
        v = [ID(var)]
        if rng[0] == 'rng':
            lo, hi = self.expr(rng[1]), self.expr(rng[3])
            if rng[2] == 'to':
                return v + [OP('=')] + lo, v + [OP('<='), OP('(')] + hi + [OP(')')], \
                    v + [OP('='), ID(var), OP('+'), NUM(1)]
            return v + [OP('=')] + lo, v + [OP('>='), OP('(')] + hi + [OP(')')], v + [OP('='), ID(var), OP('-'),
                                                                                     NUM(1)]
        if rng[0] == 'attrrng':
            b = self.expr(rng[1])
            L, R = ('$left', '$right') if not rng[2] else ('$right', '$left')
            left = [ID(L), OP('(')] + b + [OP(')')]
            right = [ID(R), OP('(')] + b + [OP(')')]
            down = [OP('(')] + left + [OP('>=')] + right + [OP(')')]
            cond = [OP('(')] + down + [OP('?'), OP('(')] + v + [OP('>=')] + right + [OP(')'), OP(':'), OP('(')] + \
                v + [OP('<=')] + right + [OP(')'), OP(')')]
            step = v + [OP('='), ID(var), OP('+'), OP('(')] + down + [OP('?'), OP('-'), NUM(1), OP(':'), NUM(1),
                                                                     OP(')')]
            return v + [OP('=')] + left, cond, step
        if rng[0] == 'rng1' and rng[1][0] == 'name':
            s = self.lookup(rng[1][1])
            if s is not None and s.kind == 'type' and s.info.get('range') is not None:
                return self.loop_header(var, s.info['range'])
            if s is not None and s.kind == 'type' and s.info.get('enum'):
                n = len(s.info['enum'])
                return v + [OP('='), NUM(0)], v + [OP('<='), NUM(n - 1)], v + [OP('='), ID(var), OP('+'), NUM(1)]
        self.warn('vhdl: %s: loop range not understood; one iteration' % self.fname)
        return v + [OP('='), NUM(0)], v + [OP('<='), NUM(0)], v + [OP('='), ID(var), OP('+'), NUM(1)]

    def cond_value(self, arms, target):
        """[(value, cond)] (when/else) -> ternary tokens."""
        if len(arms) == 1 and arms[0][1] is None:
            return self._val(arms[0][0], target)
        out = []
        tail = None
        for val, cond in arms:
            if cond is None:
                tail = self._val(val, target)
                break
            out.append((self.expr(cond), self._val(val, target)))
        res = tail if tail is not None else list(target)
        for c, v in reversed(out):
            res = [OP('('), OP('(')] + c + [OP(')'), OP('?'), OP('(')] + v + [OP(')'), OP(':'), OP('(')] + res + \
                [OP(')'), OP(')')]
        return res

    def _val(self, v, target):
        if v[0] == 'unaffected':
            return list(target)
        return self.expr(v, target)

    # -- entity / architecture
    def entity(self, ent):
        mod = self.mod
        for g in ent['generics']:
            for nm in g['names']:
                self.define(nm, Sym('obj', 'generic'))
                default = self.expr(g['default']) if g['default'] is not None else []
                mod.header_params.append(nm)
                mod.items.append(('param', nm, default, False))
                mark = g['type'][1] if isinstance(g['type'], tuple) and len(g['type']) > 1 else None
                mod.param_kinds[nm] = vparse.vhdl_param_kind(mark if isinstance(mark, str) else None)
        for p in ent['ports']:
            spec = self.spec_of(p['type'], p['line'])
            for nm in p['names']:
                self.define(nm, Sym('obj', 'port'))
                mod.port_order.append(nm)
                mod.port_dir[nm] = {'in': 'input', 'out': 'output', 'inout': 'inout', 'buffer': 'output',
                                    'linkage': 'inout'}[p['mode']]
                mod.items.append(('net', nm, spec, False, p['line']))
                self.used_names.add(nm)

    def architecture(self, arch):
        items = self.mod.items
        self.declarations(arch['decls'], items)
        self.conc(arch['stmts'], items)

    def declarations(self, decls, items):
        mod = self.mod
        for d in decls:
            k = d['d']
            if k in ('signal', 'variable'):
                spec = self.spec_of(d['type'], d['line'])
                for nm in d['names']:
                    self.define(nm, Sym('obj', 'sig'))
                    items.append(('net', nm, spec, False, d['line']))
                    self.used_names.add(nm)
            elif k == 'constant':
                for nm in d['names']:
                    self.define(nm, Sym('obj', 'const'))
                    if d['default'] is not None:
                        items.append(('param', nm, self.expr(d['default']), True))
                    else:
                        items.append(('excl', nm))
            elif k in ('enum', 'array', 'record', 'subtype', 'intrange'):
                self.type_decl(d, lambda name, spec, l=d['line']: items.append(('typedef', name, spec, l)))
            elif k == 'component':
                self.comps[d['name']] = d
                self.define(d['name'], Sym('comp', d))
            elif k == 'alias':
                self.define(d['name'], Sym('alias', d['target']))
            elif k in ('func', 'funcdecl'):
                self.define(d['name'], Sym('func', d))
                mod.functions.add(d['name'])
                if k == 'func':
                    fd = self.function(d)
                    if fd is not None:
                        vparse.FUNCDEFS.setdefault(mod.name, {})[d['name']] = fd
            elif k == 'use':
                for u in d['clauses']:
                    if len(u) >= 2 and u[0] not in IEEE_LIBS and u[1] not in mod.imports:
                        mod.imports.append(u[1])
                        for kk, s in self.D.global_syms.get(u[1], {}).items():
                            self.syms.setdefault(kk, s)

    def conc(self, stmts, items):
        for s in stmts:
            try:
                self.conc_one(s, items)
            except (RecursionError, IndexError, KeyError, TypeError, ValueError) as e:
                self.warn('vhdl: %s:%s: statement not translated (%s: %s)' % (self.fname, s.get('line'),
                                                                                type(e).__name__, e))

    def conc_one(self, s, items):
        k = s['s']
        line = s['line']
        mod = self.mod
        if k == 'csa':
            tgt = self.expr(s['target'])
            if s['target'][0] == 'agg':
                self.warn('vhdl: %s:%d: aggregate target assignment approximated' % (self.fname, line))
            items.append(('assign', tgt, self.cond_value(s['arms'], tgt), line))
            mod.has_logic = True
        elif k == 'sel':
            tgt = self.expr(s['target'])
            sel = self.expr(s['sel'])
            items.append(('assign', tgt, self.select_value(sel, s['arms'], tgt), line))
            mod.has_logic = True
        elif k == 'proc':
            self.process(s, items)
            mod.has_logic = True
        elif k == 'inst':
            self.instance(s, items)
        elif k == 'forgen':
            sub = []
            self.stack.append({s['var']: Sym('obj', 'loop')})
            try:
                self.declarations(s['decls'], sub)
                self.conc(s['stmts'], sub)
            finally:
                self.stack.pop()
            init, cond, step = self.loop_header(s['var'], s['range'])
            items.append(('genfor', s['var'], init[2:], cond, self._gen_step(step, s['var']), s['label'], sub, line))
        elif k == 'ifgen':
            items.append(self._ifgen(s['arms'], line))
        elif k == 'casegen':
            sel = self.expr(s['sel'])
            arms = []
            for ch, alt, decls, stmts in s['arms']:
                sub = []
                self.stack.append({})
                try:
                    self.declarations(decls, sub)
                    self.conc(stmts, sub)
                finally:
                    self.stack.pop()
                labels = None
                if not any(c == ('others',) for c in ch):
                    labels = [self.expr(c) for c in ch if c[0] != 'rng']
                arms.append((labels, alt, sub))
            items.append(('gencase', sel, arms, line))
        elif k == 'block':
            sub = []
            self.stack.append({})
            try:
                self.declarations(s['decls'], sub)
                self.conc(s['stmts'], sub)
            finally:
                self.stack.pop()
            items.append(('genblk', s['label'], sub, line))

    @staticmethod
    def _gen_step(step, var):
        # elaborator _gen_step understands '++' / '--' / '= expr'
        return step

    def _ifgen(self, arms, line):
        cond, label, decls, stmts = arms[0]
        sub = []
        self.stack.append({})
        try:
            self.declarations(decls, sub)
            self.conc(stmts, sub)
        finally:
            self.stack.pop()
        rest = arms[1:]
        else_items, else_label = [], None
        if rest:
            if rest[0][0] is None:
                _, else_label, d2, s2 = rest[0]
                self.stack.append({})
                try:
                    self.declarations(d2, else_items)
                    self.conc(s2, else_items)
                finally:
                    self.stack.pop()
            else:
                else_items = [self._ifgen(rest, line)]
        c = self.expr(cond) if cond is not None else [NUM(1)]
        return ('genif', c, label, sub, else_label, else_items, line)

    def select_value(self, sel, arms, tgt):
        out = []
        tail = None
        for val, choices in arms:
            v = self._val(val, tgt)
            if any(c == ('others',) for c in choices):
                tail = v
                continue
            out.append((self.choice_cond(sel, choices), v))
        if tail is None and out:
            tail = out.pop()[1]
        res = tail if tail is not None else list(tgt)
        for c, v in reversed(out):
            res = [OP('('), OP('(')] + c + [OP(')'), OP('?'), OP('(')] + v + [OP(')'), OP(':'), OP('(')] + res + \
                [OP(')'), OP(')')]
        return res

    def choice_cond(self, sel, choices):
        parts = []
        for c in choices:
            if c[0] == 'rng':
                lo, hi = self.expr(c[1]), self.expr(c[3])
                if c[2] == 'downto':
                    lo, hi = hi, lo
                parts.append([OP('('), OP('(')] + sel + [OP('>='), OP('(')] + lo + [OP(')'), OP(')'), OP('&&'),
                                                         OP('(')] + sel + [OP('<='), OP('(')] + hi +
                             [OP(')'), OP(')'), OP(')')])
            else:
                parts.append([OP('(')] + sel + [OP('=='), OP('(')] + self.expr(c) + [OP(')'), OP(')')])
        out = []
        for i, p in enumerate(parts):
            if i:
                out.append(OP('||'))
            out += p
        return out or [NUM(0)]

    # -- processes
    def process(self, s, items):
        line = s['line']
        self.stack.append({})
        old_ren = dict(self.var_rename)
        pvars = []
        try:
            for d in s['decls']:
                if d['d'] == 'variable':
                    spec = self.spec_of(d['type'], d['line'])
                    for nm in d['names']:
                        new = nm
                        if nm in self.used_names:
                            new = '%s_%s' % (s['label'] or 'p%d' % line, nm)
                        self.used_names.add(new)
                        self.var_rename[nm] = new
                        self.define(nm, Sym('obj', 'var'))
                        items.append(('net', new, spec, False, d['line']))
                        pvars.append(new)
                elif d['d'] == 'constant':
                    for nm in d['names']:
                        self.define(nm, Sym('obj', 'const'))
                        if d['default'] is not None:
                            items.append(('param', nm, self.expr(d['default']), True))
                elif d['d'] in ('enum', 'array', 'record', 'subtype', 'intrange'):
                    self.type_decl(d, lambda name, spec, l=d['line']: items.append(('typedef', name, spec, l)))
                elif d['d'] == 'alias':
                    self.define(d['name'], Sym('alias', d['target']))
                elif d['d'] in ('func', 'funcdecl'):
                    self.define(d['name'], Sym('func', d))
                    self.mod.functions.add(d['name'])
            body = s['body']
            kind, sens, stmts = self.clocking(body, line)
            toks = TokList(self.stmts(stmts))
            toks.vars = tuple(pvars)
            for lv in self._loop_vars(stmts):
                items.append(('excl', lv))
            items.append(('always', kind, sens, toks, line))
        finally:
            self.stack.pop()
            self.var_rename = old_ren

    def _loop_vars(self, stmts):
        out = []
        for st in stmts:
            if st is None:
                continue
            if st[0] == 'for':
                out.append(st[1])
                out += self._loop_vars(st[4])
            elif st[0] in ('while', 'loop'):
                out += self._loop_vars(st[4])
            elif st[0] == 'if':
                for _, b in st[1]:
                    out += self._loop_vars(b)
                if st[2]:
                    out += self._loop_vars(st[2])
            elif st[0] == 'case':
                for _, b in st[2]:
                    out += self._loop_vars(b)
        return out

    def edge_of(self, c):
        """(edge, clock expr, rest condition or None) if condition c contains a clock edge, else None."""
        if c[0] == 'paren':
            return self.edge_of(c[1])
        if c[0] == 'call' and c[1][0] == 'name' and c[1][1] in EDGE_FUNCS and c[2]:
            return EDGE_FUNCS[c[1][1]], c[2][0][1], None
        if c[0] == 'bin' and c[1] == 'and':
            a, b = c[2], c[3]
            ea = self._event(a)
            eb = self._event(b)
            if ea is not None:                          # clk'event and clk = '1'
                lv = self._level(b, ea)
                if lv is not None:
                    return lv, ea, None
            if eb is not None:
                lv = self._level(a, eb)
                if lv is not None:
                    return lv, eb, None
            x = self.edge_of(a)
            if x is not None:
                return x[0], x[1], b if x[2] is None else ('bin', 'and', x[2], b)
            x = self.edge_of(b)
            if x is not None:
                return x[0], x[1], a if x[2] is None else ('bin', 'and', a, x[2])
        return None

    def _event(self, e):
        if e[0] == 'paren':
            return self._event(e[1])
        if e[0] == 'attr' and e[2] == 'event':
            return e[1]
        if e[0] == 'un' and e[1] == 'not' and e[2][0] == 'attr' and e[2][2] == 'stable':
            return e[2][1]
        return None

    def _level(self, e, clk):
        if e[0] == 'paren':
            return self._level(e[1], clk)
        if e[0] == 'bin' and e[1] == '=' and e[2] == clk and e[3][0] == 'char':
            return 'posedge' if e[3][1] in ('1', 'h') else 'negedge'
        return None

    def clocking(self, body, line):
        """-> (kind, sensitivity, statements to emit)."""
        stmts = [x for x in body if x is not None]
        # wait until rising_edge(clk);
        if stmts and stmts[0][0] == 'wait' and stmts[0][1] is not None:
            e = self.edge_of(stmts[0][1])
            if e is not None:
                rest = stmts[1:]
                if e[2] is not None:
                    rest = [('if', [(e[2], rest)], None, line)]
                return 'ff', [(e[0], self.expr(e[1]))], rest
        if any(x[0] == 'wait' for x in stmts):
            self.warn('vhdl: %s:%d: wait statement in process not understood; process treated as combinational'
                      % (self.fname, line))
            stmts = [x for x in stmts if x[0] != 'wait']
        # if rst then R elsif rising_edge(clk) then S end if;   /  if rising_edge(clk) then S end if;
        for idx, st in enumerate(stmts):
            if st[0] != 'if':
                continue
            arms = st[1]
            for k, (c, b) in enumerate(arms):
                e = self.edge_of(c)
                if e is None:
                    continue
                if len(stmts) > 1:
                    others = [x for j, x in enumerate(stmts) if j != idx]
                    self.warn('vhdl: %s:%d: statements outside the clock edge `if` (%d) are treated as part of '
                              'the clocked logic' % (self.fname, line, len(others)))
                edge, clk, extra = e
                sens = [(edge, self.expr(clk))]
                resets = arms[:k]
                for rc, _ in resets:
                    sens.append((self._reset_edge(rc), self._reset_sig(rc, line)))
                tail = b if extra is None else [('if', [(extra, b)], None, line)]
                if k + 1 < len(arms) or st[2]:
                    self.warn('vhdl: %s:%d: branches after the clock edge condition ignored' % (self.fname, line))
                if not resets:
                    return 'ff', sens, stmts[:idx] + tail + stmts[idx + 1:]
                new_if = ('if', resets + [(('name', 'true'), tail)], None, line)
                return 'ff', sens, stmts[:idx] + [new_if] + stmts[idx + 1:]
        # edge deeper inside: find first nested edge if
        e = self._find_nested_edge(stmts)
        if e is not None:
            self.warn('vhdl: %s:%d: clock edge inside nested logic; process treated as clocked by %s' % (
                self.fname, line, self._name_str(e[1])))
            return 'ff', [(e[0], self.expr(e[1]))], self._strip_edges(stmts)
        return 'comb', '*', stmts

    def _find_nested_edge(self, stmts):
        for st in stmts:
            if st[0] == 'if':
                for c, b in st[1]:
                    e = self.edge_of(c)
                    if e is not None:
                        return e
                    r = self._find_nested_edge(b)
                    if r is not None:
                        return r
                if st[2]:
                    r = self._find_nested_edge(st[2])
                    if r is not None:
                        return r
            elif st[0] == 'case':
                for _, b in st[2]:
                    r = self._find_nested_edge(b)
                    if r is not None:
                        return r
        return None

    def _strip_edges(self, stmts):
        out = []
        for st in stmts:
            if st[0] == 'if':
                arms = []
                for c, b in st[1]:
                    e = self.edge_of(c)
                    if e is not None:
                        c = e[2] if e[2] is not None else ('name', 'true')
                    arms.append((c, self._strip_edges(b)))
                out.append(('if', arms, self._strip_edges(st[2]) if st[2] else st[2], st[3]))
            else:
                out.append(st)
        return out

    def _name_str(self, e):
        return ''.join(t[1] for t in self.expr(e))

    def _is_const(self, e):
        """True when an expression has no signal operand (literals, generics, constants, enum literals,
        loop variables, and functions / conversions of those)."""
        k = e[0]
        if k in ('num', 'based', 'char', 'bitstr', 'str', 'null'):
            return True
        if k in ('paren', 'red'):
            return self._is_const(e[1] if k == 'paren' else e[2])
        if k == 'un':
            return self._is_const(e[2])
        if k == 'bin':
            return self._is_const(e[2]) and self._is_const(e[3])
        if k == 'qual':
            return self._is_const(e[2])
        if k == 'attr':
            return True
        if k == 'sel':
            return self._is_const(e[1])
        if k == 'name':
            if e[1] in ('true', 'false'):
                return True
            sym = self.lookup(e[1])
            if sym is None:
                return False
            return sym.kind == 'enum' or (sym.kind == 'obj' and sym.info in ('const', 'generic', 'loop'))
        if k == 'call':
            base = e[1]
            if base[0] == 'name':
                sym = self.lookup(base[1])
                if sym is not None and sym.kind == 'obj' and not self._is_const(base):
                    return False
            elif not self._is_const(base):
                return False
            return all(x[1] is not None and self._is_const(x[1]) for x in e[2])
        return False

    def _reset_split(self, c):
        """reset condition -> (signal expression, active level '1' / '0' / None when it depends on a generic,
        recognised).  Accepts `rst = '1'`, `'0' = rst_n`, `rst_n /= '1'`, `not rst_n`, `(not rst_n) = '1'`,
        `rst = RST_ACTIVE`, `to_stdulogic(G) = rst`, `rst` (boolean) - either operand order."""
        level = '1'
        for _ in range(64):
            while c[0] == 'paren':
                c = c[1]
            if c[0] == 'un' and c[1] == 'not':
                level = '0' if level == '1' else ('1' if level == '0' else None)
                c = c[2]
                continue
            if c[0] == 'bin' and c[1] in ('=', '/='):
                lc, rc = self._is_const(c[2]), self._is_const(c[3])
                if lc == rc:
                    return c, None, False
                sig, val = (c[3], c[2]) if lc else (c[2], c[3])
                while val[0] in ('paren', 'qual'):
                    val = val[1] if val[0] == 'paren' else val[2]
                v = val[1].lower() if val[0] == 'char' else ('1' if val == ('name', 'true') else
                                                              '0' if val == ('name', 'false') else None)
                v = {'h': '1', 'l': '0'}.get(v, v)
                if v not in ('1', '0'):
                    v = None
                if c[1] == '/=' and v is not None:
                    v = '0' if v == '1' else '1'
                if v is None or level is None:
                    level = None
                elif level == '0':
                    level = '0' if v == '1' else '1'
                else:
                    level = v
                c = sig
                continue
            break
        ok = c[0] in ('name', 'sel', 'call') and not self._is_const(c)
        return c, level, ok

    def _or_terms(self, c, out):
        while c[0] == 'paren':
            c = c[1]
        if c[0] == 'bin' and c[1] == 'or' and len(out) < 64:
            self._or_terms(c[2], out)
            self._or_terms(c[3], out)
        else:
            out.append(c)
        return out

    def _reset_sig(self, c, line=0):
        terms = self._or_terms(c, [])
        if len(terms) > 1 and all(self._reset_split(t)[2] for t in terms):
            return self.expr(c)          # several resets OR-ed: every one drives R
        sig, _, ok = self._reset_split(c)
        if not ok:
            self.warn('vhdl: %s:%d: asynchronous reset condition not recognised (%s); all its signals are '
                      'treated as resets - write `if rst = \'1\'` / `if rst_n = \'0\'`' % (
                          self.fname, line, self._name_str(c)[:60]))
        return self.expr(sig)

    def _reset_edge(self, c):
        _, level, _ = self._reset_split(c)
        return 'negedge' if level == '0' else 'posedge'

    def stmts(self, stmts):
        out = []
        for st in stmts:
            if st is None:
                continue
            k = st[0]
            if k == 'assign':
                tgt = self.expr(st[1])
                op = '=' if st[2] == ':=' else '<='
                val = self.cond_value(st[3], tgt)
                out += tgt + [OP(op)] + val + [OP(';')]
            elif k == 'exit':
                kw = KW('break' if st[1] == 'exit' else 'continue')
                if len(st) > 3 and st[3] is not None:
                    out += [KW('if'), OP('(')] + self.expr(st[3]) + [OP(')'), kw, OP(';')]
                else:
                    out += [kw, OP(';')]
            elif k == 'if':
                first = True
                for c, b in st[1]:
                    if not first:
                        out.append(KW('else'))
                    out += [KW('if'), OP('(')] + self.expr(c) + [OP(')'), KW('begin')] + self.stmts(b) + [KW('end')]
                    first = False
                if st[2]:
                    out += [KW('else'), KW('begin')] + self.stmts(st[2]) + [KW('end')]
            elif k == 'case':
                sel = self.expr(st[1])
                out += [KW('case'), OP('(')] + sel + [OP(')')]
                for choices, b in st[2]:
                    if any(c == ('others',) for c in choices):
                        out += [KW('default'), OP(':')]
                    else:
                        for i, c in enumerate(choices):
                            if i:
                                out.append(OP(','))
                            if c[0] == 'rng':
                                out += [OP('[')] + self.expr(c[1]) + [OP(':')] + self.expr(c[3]) + [OP(']')]
                            else:
                                out += self.expr(c)
                        out.append(OP(':'))
                    out += [KW('begin')] + self.stmts(b) + [KW('end')]
                out.append(KW('endcase'))
            elif k == 'for':
                var, rng = st[1], st[2]
                self.stack.append({var: Sym('obj', 'loop')})
                try:
                    body = self.stmts(st[4])
                finally:
                    self.stack.pop()
                init, cond, step, body = self.for_loop(var, rng, body)
                out += [KW('for'), OP('(')] + init + [OP(';')] + cond + [OP(';')] + step + [OP(')'), KW('begin')] + \
                    body + [KW('end')]
            elif k in ('while', 'loop'):
                c = self.expr(st[3]) if st[3] is not None else [NUM(1)]
                out += [KW('while'), OP('(')] + c + [OP(')'), KW('begin')] + self.stmts(st[4]) + [KW('end')]
            elif k == 'pcall':
                self.warn('vhdl: %s:%d: procedure call %s not expanded (no logic)' % (
                    self.fname, st[2], self._name_str(st[1]) if st[1][0] != 'call' else
                    self._name_str(st[1][1])))
            elif k == 'wait':
                pass
        return out

    # -- instances
    def instance(self, s, items):
        mod = self.mod
        unit = s['unit']
        line = s['line']
        if s['kind'] == 'entity' and s['arch']:
            archs = self.D.archs.get(unit, [])
            sel = self.D.arch_sel.get(unit) or (archs[-1]['name'] if archs else None)
            if s['arch'] != sel:
                unit = '%s(%s)' % (unit, s['arch'])
        if s['kind'] == 'configuration':
            self.warn('vhdl: %s:%d: configuration instantiation %s not supported' % (self.fname, line, unit))
            return
        ent = self.D.entities.get(unit.split('(')[0])
        comp = self.comps.get(unit) or self.D.components.get(unit)
        ports = [n for p in (comp or ent or {}).get('ports', []) for n in p['names']]
        gens = [n for p in (comp or ent or {}).get('generics', []) for n in p['names']]
        params = self.assoc(s['gmap'], gens, 'generic', unit, line) if s['gmap'] else None
        conns = self.assoc(s['pmap'], ports, 'port', unit, line) if s['pmap'] else {}
        items.append(('inst', unit, s['label'], params, conns, line, None))
        mod.n_insts += 1
        if comp and not ent:                    # component without an entity: keep its port directions
            cd = mod.__dict__.setdefault('comp_dirs', {}).setdefault(unit, {})
            for p in comp.get('ports', []):
                for n in p['names']:
                    cd[n] = {'in': 'input', 'out': 'output', 'buffer': 'output'}.get(p.get('mode'), 'inout')

    def assoc(self, lst, order, what, unit, line):
        named = {}
        partial = {}
        pos = 0
        for formal, actual in lst:
            if formal is None:
                if pos >= len(order):
                    self.warn('vhdl: %s:%d: too many positional %s associations for %s' % (self.fname, line, what,
                                                                                           unit))
                    continue
                name = order[pos]
                pos += 1
                named[name] = self.expr(actual) if actual is not None else []
                continue
            f = formal
            while f[0] == 'call' and f[1][0] == 'name' and f[1][1] in IDENT_FUNCS and f[2]:
                f = f[2][0][1]                          # conversion function on the formal
            if f[0] == 'name':
                named[f[1]] = self.expr(actual) if actual is not None else []
            elif f[0] == 'call' and f[1][0] == 'name' and len(f[2]) == 1:
                partial.setdefault(f[1][1], []).append((f[2][0][1], actual))
            else:
                self.warn('vhdl: %s:%d: formal %r in %s map of %s not understood' % (self.fname, line,
                                                                                     self._name_str(f), what, unit))
        for name, parts in partial.items():
            keyed = []
            for idx, actual in parts:
                hi = idx[1] if idx[0] == 'rng' and idx[2] == 'downto' else idx[3] if idx[0] == 'rng' else idx
                try:
                    v = int(hi[1]) if hi[0] == 'num' else None
                except ValueError:
                    v = None
                keyed.append((v, actual))
            if any(v is None for v, _ in keyed):
                self.warn('vhdl: %s:%d: partial association of %s.%s with non-literal indices approximated' % (
                    self.fname, line, unit, name))
            keyed.sort(key=lambda x: -(x[0] or 0))
            toks = [OP('{')]
            for i, (_, a) in enumerate(keyed):
                if i:
                    toks.append(OP(','))
                toks += self.expr(a) if a is not None else [NUM(0)]
            named[name] = toks + [OP('}')]
        return {k: v for k, v in named.items() if v}


# ----------------------------------------------------------------------------- entry

def parse_vhdl_files(paths, warn, arch_sel=None, read=None):
    """Parse VHDL files -> {module name: Module}.  Packages go to vparse.PACKAGES/TYPEDEFS/FUNCDEFS."""
    vd = VhdlDesign(warn, arch_sel)
    for p in paths:
        text = read(p) if read else open(p, errors='replace').read()
        vd.add_file(p, text)
    return vd.modules()

"""Leaf-cell classification.

Priority: user cell map (JSON) > Liberty > Verilog module port declarations > name heuristics.
Kinds: flop, latch, icg, macro, buf, inv, mux, comb, const, blackbox.
"""
import fnmatch
import json
import re

from . import logic, namefunc
from .liberty import lib_clock_pins


def _rx(s):
    return re.compile(s, re.I)


R_ICG = _rx(r'CKLN|CKLH|ICG|CLKGATE|CKGT|GCK|TLATNCA|TLATNTSCA|CGLP|CGLN|CGPP|CGNP|PREICG|LATCHGATE|'
            r'DLCLKP|SDLCLKP|CLKGT|CKGATE|INTEGRATED_?CLOCK|CLK_?GATE')
R_ADD = _rx(r'^(ADDF|ADDH|FADD|HADD|FA\d|HA\d|FA_|HA_|FAX|HAX|FA$|HA$|CMPR|ADD\d|FULLADD|HALFADD)')
R_LATCH = _rx(r'LATCH|^LH|^LN[QD]|^TLAT|^DL[HNXLQ]|^LD[\dNPQ]|^LAT|^DLRT|^DLRB|^DLXB|^DLXT')
R_FLOP = _rx(r'DFF|^S?E?DF|^FD\w|^SDF|FLOP|^MDF|^RDF|^LSDF|^SEDF|^QDF|^HDF|^FF')
R_CLKINV = _rx(r'^(CKN|CKINV|CLKINV|CKIN|CLKIN|CKND|INVCK|CLKNINV)')
R_CLKBUF = _rx(r'^(CKB|CLKBUF|CKBUF|CKBD|CLKB|BUFCK|CKBF|CKDLY|CLKDLY)')
R_INV = _rx(r'^(INV|IV|NOT|IN\d|INX|CLKINV|CKN)')
R_BUF = _rx(r'^(BUF|NBUF|BU\d|DLY|DEL|BF|CLKBUF|CKB|SBUF|IBUF|OBUF)')
R_MUX = _rx(r'MUX|^MX|^CKMUX')
R_MUXI = _rx(r'^MXI|MUXI|MUXN|MXN')
P_POWER = re.compile(r'^(VPWR|VGND|VPB|VNB|VDD\w*|VSS\w*|VBP|VBN|VNW|VPW|VPP|VBB|GND|PWR)$', re.I)
R_INVERTING = _rx(r'^(ND|NR|NAND|NOR|AOI|OAI|XNOR|XNR|XN\d|MXI|IAO|IOA|CKND\d|CKNR)')
R_TIE = _rx(r'^(TIE|CONB|LOGIC0|LOGIC1)')
R_PHYS = _rx(r'^(DCAP|DECAP|FILL|GFILL|FILLER|TAPCELL|TAP\d|WELLTAP|ENDCAP|BOUNDARY|ANTENNA|ANT\d|PHY_?FILL|'
              r'TAPVPWRVGND|DIODE|CORNER|SPACER)')
R_CLKGATE2 = _rx(r'^CK(ND\d+D\d|NR\d|AN\d|OR\d|XOR\d)')   # TSMC clock NAND/NOR/AND/OR/XOR (not CKND inverter)
R_MACRO = _rx(r'RAM|ROM|SRAM|^RF\d|REGFILE|MEM|PLL|FIFO|DPRAM|SPRAM|TPRAM|_HM_|DLL|OSC')

P_OUT = _rx(r'^(Z|ZN|ZB|Y|YN|YB|Q|QN|QB|Q_N|NQ|QBAR|X|O|ON|OUT|OUTB|GCLK|ENCLK|ECK|GCK|CKO|CLKOUT|'
            r'Q\d+|Z\d+|Y\d+|O\d+|DOUT\w*|DO\d*|RDATA\w*|QA|SO|CKOUT|CLK_OUT|CLKO|LOCK)$')
P_OUT_ADD = _rx(r'^(S|SUM|S\d|CO|COUT|CON|SN|CS)$')
P_FLOP_CLK = _rx(r'^(CK|CKN|CKB|CP|CPN|CPB|CLK|CLKN|CLK_N|C|CLOCK|CLKB?)$')
P_LATCH_CLK = _rx(r'^(G|GN|GB|E|EN|EB|ENB|GATE|GATE_N|GATEN|CK|CKN|CLK|CLKN|C|CP|CPN|LE)$')
P_ICG_CLK = _rx(r'^(CK|CP|CLK|C|CKB|CLKIN|CLK_IN|CLKI)$')
P_ASYNC = _rx(r'^(R|RN|RB|RESET|RESET_B|RESETN|RST|RSTN|RSTB|CD|CDN|CLR|CLRN|CLRB|CLEAR|S|SN|SB|SD|SDN|'
              r'SET|SETN|SETB|SET_B|PRE|PREN|PREB|PRESET|PRESETN|RD|RDN)$')
P_MACRO_CLK = _rx(r'(^|_)(CLK|CK|CLOCK|CP)(\w{0,3})$|^CLK|^CK[A-Z]?$')
P_SELECT = _rx(r'^(S|S\d|SEL\w*|SN|S0N|I?S\d?)$')


class CellInfo:
    __slots__ = ('name', 'kind', 'pin_dir', 'clock_pins', 'async_pins', 'neg_edge', 'inverting',
                 'delay', 'arcs', 'source', 'select_pins', 'func', 'sense')

    def __init__(self, name, kind='comb', pin_dir=None, clock_pins=(), async_pins=(), neg_edge=False,
                 inverting=False, delay=1.0, arcs=None, source='heuristic', select_pins=()):
        self.name = name
        self.kind = kind
        self.pin_dir = dict(pin_dir or {})
        self.clock_pins = set(clock_pins)
        self.async_pins = set(async_pins)
        self.neg_edge = neg_edge
        self.inverting = inverting
        self.delay = delay
        self.arcs = arcs            # out_pin -> set(in_pins) or None (all-to-all)
        self.source = source
        self.select_pins = set(select_pins)
        self.func = None            # gate class: NAND2, AOI21, OAI22, AO21, MUX2, MAJ3I, FA, HA, ...
        self.sense = None           # out_pin -> {in_pin: 'pos'|'neg'|'non'} (Liberty only)

    def is_seq(self):
        return self.kind in ('flop', 'latch', 'macro')

    def outputs(self):
        return [p for p, d in self.pin_dir.items() if d in ('output', 'inout')]


def base_name(ctype):
    """Library-neutral cell name: drop 'lib__' prefixes (sky130) and TSMC drive/library suffixes
    (ND2D1BWP30P140LVT -> ND2, CKND2BWP -> CKN, CKND2D4BWP -> CKND2)."""
    b = ctype.split('__')[-1]
    if re.search(r'BWP', b, re.I):
        b = re.sub(r'(D\d+(P\d+)?)?BWP\w*$', '', b, flags=re.I)
    return b


# name -> gate class for libraries without Liberty (TSMC, ARM/Artisan, sky130, generic)
_NAME_FUNC = [
    (_rx(r'^(?:CK)?(?:ND|NAND)(\d)'), 'NAND{}'), (_rx(r'^(?:CK)?(?:NR|NOR)(\d)'), 'NOR{}'),
    (_rx(r'^(?:CK)?(?:XNR|XNOR|XN)(\d)'), 'XNOR{}'), (_rx(r'^(?:CK)?XOR(\d)'), 'XOR{}'),
    (_rx(r'^(?:CK)?(?:AN|AND)(\d)'), 'AND{}'), (_rx(r'^(?:CK)?OR(\d)'), 'OR{}'),
    (_rx(r'^AOI(\d+)'), 'AOI{}'), (_rx(r'^OAI(\d+)'), 'OAI{}'), (_rx(r'^AO(\d+)'), 'AO{}'), (_rx(r'^OA(\d+)'), 'OA{}'),
    (_rx(r'^MAOI222'), 'MAJ3I'), (_rx(r'^MAJ3?$|^MAJ\d'), 'MAJ3'),
    (_rx(r'^(IND|NAND\dB)(\d)?'), 'NAND+INV'), (_rx(r'^(INR|NOR\dB)(\d)?'), 'NOR+INV'),
    (_rx(r'^(IAO|IOA|MOAI|AOI\d+B|OAI\d+B|A2BB|O2BB)\w*'), 'MIXED'),
    (_rx(r'^(FA\d|FA_|FAX|ADDF|FADD|FULLADD|FA$)'), 'FA'), (_rx(r'^(HA\d|HA_|HAX|ADDH|HADD|HALFADD|HA$)'), 'HA'),
    (_rx(r'^(CMPR|CMPE)\d*'), 'COMPRESSOR'),
    (_rx(r'^(?:CK)?MUX(\d)N|^MXI(\d)'), 'MUX{}I'), (_rx(r'^(?:CK)?MUX(\d)|^MX(\d)'), 'MUX{}'),
]


_NEG = re.compile(r'^(INV|NAND|NOR|AOI|OAI|MAJ3I)')
_POS = re.compile(r'^(BUF|AND|OR|AO|OA|MAJ3$)')


def heuristic_sense(func, info):
    """Per-pin sense implied by a gate class (name-only libraries). None when the class does not say."""
    if not func:
        return None
    outs = info.outputs()
    ins = [p for p, d in info.pin_dir.items() if d == 'input']
    if not outs or not ins:
        return None
    out = {}
    for o in outs:
        if func in ('FA', 'HA'):
            s = {p: ('non' if re.match(r'^(S|SUM|SN)$', o, re.I) else 'pos') for p in ins}
        elif func.endswith('+INV'):          # TSMC IND2/INR2: A1 is the inverted input
            inv_pin = next((p for p in ins if p.upper() in ('A1', 'AN', 'A_N', 'A1N')), None)
            if inv_pin is None:
                return None
            s = {p: ('pos' if p == inv_pin else 'neg') for p in ins}
        elif re.match(r'^MUX\d', func):
            dn = 'neg' if func.endswith('I') else 'pos'
            s = {p: ('non' if P_SELECT.match(p) else dn) for p in ins}
        elif re.match(r'^(XOR|XNOR)', func):
            s = {p: 'non' for p in ins}
        elif _NEG.match(func):
            s = {p: 'neg' for p in ins}
        elif _POS.match(func):
            s = {p: 'pos' for p in ins}
        else:
            return None
        out[o] = s
    return out


def name_func(ctype):
    b = base_name(ctype)
    for rx, fmt in _NAME_FUNC:
        m = rx.match(b)
        if m:
            g = next((x for x in m.groups() if x and x.isdigit()), '') if m.groups() else ''
            return fmt.format(g)
    return None


def heuristic_kind(ctype):
    b = base_name(ctype)
    if R_TIE.search(b) or R_PHYS.search(b):
        return 'const'
    raw = ctype.split('__')[-1]
    if R_CLKGATE2.search(raw) or (re.search(r'BWP', raw, re.I) and re.match(r'^CKND\d', b, re.I)):
        return 'comb'      # TSMC clock NAND/NOR/AND/OR (CKND2D1BWP), not the CKND<drive> inverter
    if R_ICG.search(b):
        return 'icg'
    if R_ADD.search(b):
        return 'comb'
    if R_LATCH.search(b):
        return 'latch'
    if R_FLOP.search(b):
        return 'flop'
    if R_CLKINV.search(b):
        return 'inv'
    if R_CLKBUF.search(b):
        return 'buf'
    if R_MUX.search(b):
        return 'mux'
    if R_INV.search(b):
        return 'inv'
    if R_BUF.search(b):
        return 'buf'
    if R_MACRO.search(b):
        return 'macro'
    return 'comb'


def heuristic_dir(ctype, pin, kind):
    if P_OUT.match(pin):
        return 'output'
    if kind == 'comb' and R_ADD.search(base_name(ctype)) and P_OUT_ADD.match(pin):
        return 'output'
    return 'input'


def _neg_from_name(ctype, clk_pins):
    for p in clk_pins:
        if p.upper() in ('CKN', 'CPN', 'CLKN', 'CLK_N', 'CKB', 'CPB'):
            return True
    return bool(re.search(r'DFFN|^DFN|NEG|^SDFN', base_name(ctype), re.I))


class CellLibrary:
    def __init__(self, liberty_cells=None, cellmap_path=None, warn=None):
        self.lib = liberty_cells or {}
        self.warn = warn or (lambda m: None)
        self.user = {}
        self.user_globs = []
        self.delays = {}
        self.delay_globs = []
        self.default_delay = 1.0
        if cellmap_path:
            try:
                with open(cellmap_path) as f:
                    cm = json.load(f)
                if not isinstance(cm, dict):
                    raise ValueError('top level is not an object')
            except (ValueError, UnicodeError) as e:
                raise SystemExit('--cellmap %s: not a cell map JSON file (%s)' % (cellmap_path, str(e)[:80]))
            for k, v in cm.get('cells', {}).items():
                if any(c in k for c in '*?['):
                    self.user_globs.append((k, v))
                else:
                    self.user[k] = v
            for k, v in cm.get('delays', {}).items():
                if k == 'default':
                    self.default_delay = float(v)
                elif any(c in k for c in '*?['):
                    self.delay_globs.append((k, float(v)))
                else:
                    self.delays[k] = float(v)
        self.cache = {}
        self.use_lib_delay = False

    def _user(self, ctype):
        if ctype in self.user:
            return self.user[ctype]
        for g, v in self.user_globs:
            if fnmatch.fnmatchcase(ctype, g):
                return v
        return None

    def delay_of(self, ctype, info_delay):
        if ctype in self.delays:
            return self.delays[ctype]
        for g, v in self.delay_globs:
            if fnmatch.fnmatchcase(ctype, g):
                return v
        if self.use_lib_delay and info_delay is not None:
            return info_delay
        return self.default_delay

    def classify(self, ctype, used_pins, moddef=None):
        key = (ctype, tuple(sorted(used_pins)))
        c = self.cache.get(key)
        if c is not None:
            return c
        c = self._classify(ctype, used_pins, moddef)
        self.cache[key] = c
        return c

    def _classify(self, ctype, used_pins, moddef):
        lc = self.lib.get(ctype)
        info = None
        if lc is not None:
            info = self._from_liberty(lc)
        elif moddef is not None:
            kind = heuristic_kind(ctype)
            if kind in ('comb',) and not moddef.has_logic and moddef.n_insts == 0 and not moddef.celldefine:
                # empty module (macro / black box)
                kind = 'macro' if any(P_MACRO_CLK.search(p) for p in moddef.port_dir) else 'blackbox'
            pin_dir = {p: moddef.port_dir.get(p, 'input') for p in moddef.port_order}
            info = CellInfo(ctype, kind, pin_dir, source='verilog')
            self._fill_roles(info, ctype)
        else:
            kind = heuristic_kind(ctype)
            pin_dir = {p: heuristic_dir(ctype, p, kind) for p in used_pins}
            info = CellInfo(ctype, kind, pin_dir, source='heuristic')
            self._fill_roles(info, ctype)
            if not info.outputs() and not R_PHYS.search(base_name(ctype)):
                self.warn('cell %s: no output pin recognised among %s (use --cellmap)' % (ctype, sorted(used_pins)))
        u = self._user(ctype)
        if u:
            info.source = 'cellmap'
            if 'kind' in u:
                info.kind = u['kind']
            for p in u.get('outputs', []):
                info.pin_dir[p] = 'output'
            for p in u.get('inputs', []):
                info.pin_dir[p] = 'input'
            if 'clock_pins' in u:
                info.clock_pins = set(u['clock_pins'])
            if 'async_pins' in u:
                info.async_pins = set(u['async_pins'])
            if 'select_pins' in u:
                info.select_pins = set(u['select_pins'])
            if 'neg_edge' in u:
                info.neg_edge = bool(u['neg_edge'])
            if 'inverting' in u:
                info.inverting = bool(u['inverting'])
                info.sense = None          # the user's polarity wins over class-derived per-pin sense
            if 'kind' in u and 'clock_pins' not in u:
                self._fill_roles(info, ctype, keep_dirs=True)
        for p in used_pins:
            info.pin_dir.setdefault(p, heuristic_dir(ctype, p, info.kind))
        info.delay = self.delay_of(ctype, info.delay if info.source == 'liberty' else None)
        return info

    def _fill_roles(self, info, ctype, keep_dirs=False):
        pins = list(info.pin_dir)
        k = info.kind
        if k == 'flop':
            info.clock_pins = {p for p in pins if P_FLOP_CLK.match(p) and info.pin_dir[p] == 'input'}
            info.async_pins = {p for p in pins if P_ASYNC.match(p) and info.pin_dir[p] == 'input'}
            info.neg_edge = _neg_from_name(ctype, info.clock_pins)
        elif k == 'latch':
            info.clock_pins = {p for p in pins if P_LATCH_CLK.match(p) and info.pin_dir[p] == 'input'}
            info.async_pins = {p for p in pins if P_ASYNC.match(p) and info.pin_dir[p] == 'input'}
            info.neg_edge = any(re.search(r'(N|B)$', p) for p in info.clock_pins) or \
                bool(re.search(r'^LN|^DLN|TLATN', base_name(ctype), re.I))
        elif k == 'icg':
            info.clock_pins = {p for p in pins if P_ICG_CLK.match(p) and info.pin_dir[p] == 'input'}
            if not info.clock_pins:
                info.clock_pins = {p for p in pins if re.search('CK|CLK|CP', p, re.I) and info.pin_dir[p] == 'input'}
            if not keep_dirs:
                for p in pins:
                    if re.match(r'^(GCLK|ENCLK|ECK|GCK|Q|Z|Y|CKO|CLKOUT|GCLKOUT|CLK_OUT|OUT|ZN|QN)$', p, re.I):
                        info.pin_dir[p] = 'output'
            info.neg_edge = bool(re.search(r'CKLH|LATCH_NEGEDGE|CGLN|CGN', base_name(ctype), re.I))
        elif k == 'macro':
            info.clock_pins = {p for p in pins if P_MACRO_CLK.search(p) and info.pin_dir[p] == 'input'}
        elif k == 'inv':
            info.inverting = True
        elif k == 'mux':
            info.select_pins = {p for p in pins if P_SELECT.match(p) and info.pin_dir[p] == 'input'}
            info.inverting = bool(R_MUXI.search(base_name(ctype)))
        elif k == 'comb':
            info.inverting = bool(R_INVERTING.search(base_name(ctype)) or re.match(r'^(MAOI|MOAI|IND|INR)', base_name(ctype), re.I))
        if k in ('comb', 'mux', 'inv', 'buf'):
            info.func = {'inv': 'INV', 'buf': 'BUF'}.get(k) or name_func(ctype)
            info.sense = heuristic_sense(info.func, info)
            outs = info.outputs()
            ins = [p for p, d in info.pin_dir.items() if d == 'input' and not P_POWER.match(p)]
            nf = namefunc.name_function(ctype, ins) if k == 'comb' and len(outs) == 1 and ins else None
            if nf:   # exact per-pin sense from the name-derived function (IND2, IAO21, AOAI211, a2bb2oi ...)
                cls, senses, _ = logic.classify_cell({outs[0]: nf[0]})
                if senses:
                    cls = cls or re.sub(r'(D\d+(P\d+)?)?BWP\w*$', '', base_name(ctype).upper())   # AOAI211 etc.
                    info.func = cls + ('?' if nf[1] == 'guess' else '')
                    info.sense = senses
                    ss = [v for d in senses.values() for v in d.values()]
                    info.inverting = bool(ss) and ss.count('neg') > len(ss) / 2

    def _from_liberty(self, lc):
        pin_dir = {p: (d.get('dir') or 'input') for p, d in lc.pins.items()}
        if lc.icg:
            kind = 'icg'
        elif lc.ff is not None:
            kind = 'flop'
        elif lc.latch is not None:
            kind = 'latch'
        elif lc.statetable or lc.is_macro:
            kind = 'macro'
        else:
            outs = [p for p, d in lc.pins.items() if d.get('dir') == 'output']
            funcs = [lc.pins[p].get('function', '') for p in outs]
            ins = [p for p, d in lc.pins.items() if d.get('dir') == 'input']
            if not outs:
                kind = 'const' if not ins else 'blackbox'
            elif len(funcs) == 1 and funcs[0] and re.fullmatch(r'\s*\(?\s*[A-Za-z_]\w*\s*\)?\s*', funcs[0]):
                kind = 'buf'
            elif len(funcs) == 1 and funcs[0] and re.fullmatch(
                    r"\s*\(?\s*(!\s*[A-Za-z_]\w*|[A-Za-z_]\w*\s*')\s*\)?\s*", funcs[0]):
                kind = 'inv'
            elif any(f.strip() in ('0', '1', '"0"', '"1"') for f in funcs) and not ins:
                kind = 'const'
            elif any(d.get('edge_rel') for d in lc.pins.values()):
                kind = 'macro'
            else:
                kind = heuristic_kind(lc.name)
                if kind not in ('mux',):
                    kind = 'comb'
        func, sense = None, None
        if kind in ('comb', 'mux', 'buf', 'inv'):
            outs = [p for p, d in lc.pins.items() if d.get('dir') == 'output' and d.get('function')]
            func, sense, _ = logic.classify_cell({p: lc.pins[p]['function'] for p in outs})
            for p in outs:     # Liberty timing_sense wins over the evaluated function
                if lc.pins[p].get('sense'):
                    sense.setdefault(p, {}).update(lc.pins[p]['sense'])
            if func and re.match(r'MUX\d', func) and kind == 'comb':
                kind = 'mux'
        info = CellInfo(lc.name, kind, pin_dir, source='liberty', delay=lc.delay)
        info.func, info.sense = func, sense or None
        if kind in ('flop', 'latch'):
            clk, neg, asy = lib_clock_pins(lc)
            info.clock_pins, info.neg_edge, info.async_pins = clk, neg, asy
        elif kind == 'icg':
            info.clock_pins = {p for p, d in lc.pins.items() if d.get('cg') == 'clock'} or \
                {p for p, d in lc.pins.items() if d.get('clock')}
            info.neg_edge = 'negedge' in (lc.icg or '')
        elif kind == 'macro':
            info.clock_pins = {p for p, d in lc.pins.items() if d.get('clock')} or \
                {r for d in lc.pins.values() for r in d.get('edge_rel', ())}
        elif kind == 'inv':
            info.inverting = True
        elif kind == 'mux':
            outs = [p for p in pin_dir if pin_dir[p] == 'output']
            ss = (sense or {}).get(outs[0], {}) if outs else {}
            info.select_pins = {p for p, v in ss.items() if v == 'non'} or \
                {p for p in pin_dir if P_SELECT.match(p) and pin_dir[p] == 'input'}
            info.inverting = (func or '').endswith('I') or \
                bool(outs and lc.pins[outs[0]].get('function', '').strip().startswith('!'))
        elif kind == 'comb':
            outs = [p for p in pin_dir if pin_dir[p] == 'output']
            ss = [v for v in (sense or {}).get(outs[0], {}).values()] if outs else []
            info.inverting = (bool(ss) and ss.count('neg') > len(ss) / 2) if ss else \
                bool(outs and re.match(r'\s*\(?\s*!', lc.pins[outs[0]].get('function', '')))
        arcs = {}
        for p, d in lc.pins.items():
            if d.get('dir') == 'output' and d.get('related'):
                arcs[p] = set(d['related'])
        info.arcs = arcs or None
        return info


# synthetic RTL cells -------------------------------------------------------------------------

INFO_ASSIGN = CellInfo('RTL_ASSIGN', 'comb', {'I': 'input', 'O': 'output'}, source='rtl')
# `assign y = sel ? a : b` (1-bit): kept as a mux so set_case_analysis on sel cuts the unselected input
INFO_RTLMUX = CellInfo('RTL_MUX', 'mux', {'S': 'input', 'D0': 'input', 'D1': 'input', 'O': 'output'},
                       select_pins={'S'}, source='rtl')
INFO_COMB = CellInfo('RTL_COMB', 'comb', {'I': 'input', 'O': 'output'}, source='rtl')
INFO_FF = CellInfo('RTL_FF', 'flop', {'D': 'input', 'CK': 'input', 'R': 'input', 'Q': 'output'},
                   clock_pins={'CK'}, async_pins={'R'}, source='rtl')
INFO_FFN = CellInfo('RTL_FF_NEG', 'flop', {'D': 'input', 'CK': 'input', 'R': 'input', 'Q': 'output'},
                    clock_pins={'CK'}, async_pins={'R'}, neg_edge=True, source='rtl')
INFO_LATCH = CellInfo('RTL_LATCH', 'latch', {'D': 'input', 'G': 'input', 'R': 'input', 'Q': 'output'},
                      clock_pins={'G'}, async_pins={'R'}, source='rtl')
INFO_MEM = CellInfo('RTL_MEM', 'flop', {'D': 'input', 'CK': 'input', 'R': 'input', 'Q': 'output'},
                    clock_pins={'CK'}, source='rtl')


def prim_info(prim, nconn):
    if prim in ('buf', 'not'):
        pd = {'Y%d' % k: 'output' for k in range(nconn - 1)}
        pd['A'] = 'input'
        return CellInfo(prim, 'buf' if prim == 'buf' else 'inv', pd, inverting=(prim == 'not'), source='primitive')
    if prim in ('bufif0', 'bufif1', 'notif0', 'notif1'):
        return CellInfo(prim, 'buf' if prim.startswith('buf') else 'inv', {'Y': 'output', 'A': 'input', 'EN': 'input'},
                        inverting=prim.startswith('not'), source='primitive', arcs={'Y': {'A', 'EN'}})
    pd = {'Y': 'output'}
    for k in range(nconn - 1):
        pd['A%d' % (k + 1)] = 'input'
    return CellInfo(prim, 'comb', pd, inverting=prim in ('nand', 'nor', 'xnor'), source='primitive')


def prim_pins(prim, nconn):
    if prim in ('buf', 'not'):
        return ['Y%d' % k for k in range(nconn - 1)] + ['A']
    if prim in ('bufif0', 'bufif1', 'notif0', 'notif1'):
        return ['Y', 'A', 'EN']
    return ['Y'] + ['A%d' % (k + 1) for k in range(nconn - 1)]

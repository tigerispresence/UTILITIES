"""Minimal streaming Liberty (.lib / .lib.gz) reader.

Extracts per cell: pin directions, clock pins, output functions, ff/latch
groups (clocked_on / enable / clear / preset), integrated clock gating role,
combinational related_pin arcs, and a rough average cell delay (mean of the
cell_rise/cell_fall table values) for relative clock-latency estimates.
"""
import hashlib
import json
import os
import re

_TOK = re.compile(r'"(?:\\.|[^"\\])*"|\\\r?\n|[{}();:,]|[^\s{}();:,"\\]+')
_NUM = re.compile(r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?')


class LibCell:
    __slots__ = ('name', 'pins', 'ff', 'latch', 'icg', 'area', 'delays', 'is_macro', 'statetable')

    def __init__(self, name):
        self.name = name
        self.pins = {}      # pin -> dict(dir, clock, function, related:set, cg)
        self.ff = None
        self.latch = None
        self.icg = None
        self.area = None
        self.delays = []
        self.is_macro = False
        self.statetable = False

    def to_json(self):
        d = {k: getattr(self, k) for k in self.__slots__}
        d['pins'] = {p: dict(v, related=sorted(v.get('related', ()))) for p, v in self.pins.items()}
        return d

    @classmethod
    def from_json(cls, d):
        c = cls(d['name'])
        for k in cls.__slots__:
            setattr(c, k, d.get(k))
        c.pins = {p: dict(v, related=set(v.get('related', ()))) for p, v in d['pins'].items()}
        return c

    @property
    def delay(self):
        return sum(self.delays) / len(self.delays) if self.delays else None


def _unq(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    return s.strip()


def _read(path):
    """Liberty text; a .gz is decompressed while streaming and refused past 12x its size (8 MB minimum) (gzip bombs)."""
    from .vparse import read_text
    return read_text(path, limit=2 << 30, gz_ratio=12, gz_floor=8 << 20)


def parse_liberty(path, use_cache=True):
    st = os.stat(path)
    key = hashlib.sha1(('%s|%d|%d|v3' % (os.path.abspath(path), st.st_size, int(st.st_mtime))).encode()).hexdigest()
    cdir = os.path.join(os.path.expanduser('~'), '.cache', 'rtlna')
    cfile = os.path.join(cdir, key + '.json')
    if use_cache and os.path.isfile(cfile):
        try:
            with open(cfile) as f:
                return {k: LibCell.from_json(v) for k, v in json.load(f).items()}
        except Exception:
            pass
    cells = _parse(_read(path))
    if use_cache:
        try:
            os.makedirs(cdir, exist_ok=True)
            with open(cfile, 'w') as f:
                json.dump({k: v.to_json() for k, v in cells.items()}, f)
        except Exception:
            pass
    return cells


class _Stream:
    """Tokens of the Liberty text read lazily through a sliding window: the parser only moves forward, so memory
    stays bounded whatever the file size; the deadline is checked as tokens are produced."""

    def __init__(self, text):
        self._it = (m.group(0) for m in _TOK.finditer(text))
        self.buf = []
        self.base = 0               # index of buf[0]
        self.done = False
        self.count = 0

    def _fill(self, k):
        from .vparse import check_deadline
        while not self.done and k >= self.base + len(self.buf):
            for t in self._it:
                if t.startswith('\\'):
                    continue
                self.buf.append(t)
                self.count += 1
                if not self.count & 0xFFFF:
                    check_deadline('reading Liberty')
                if k < self.base + len(self.buf):
                    return
            self.done = True

    def has(self, k):
        self._fill(k)
        return k < self.base + len(self.buf)

    def __getitem__(self, k):
        self._fill(k)
        k -= self.base
        if 0 <= k < len(self.buf):
            return self.buf[k]
        return ''

    def drop(self, k):
        """Forget tokens before index k (the parser never looks back)."""
        d = k - self.base
        if d > 4096:
            del self.buf[:d]
            self.base = k


def _parse(text):
    cells = {}
    toks = _Stream(text)
    stack = []                  # (group_name, args, index of the enclosing pin/bus/bundle group or -1)
    cell = None
    pins = []                   # current pin names
    timing = None               # dict for current timing group
    skip_depth = None           # inside test_cell etc.
    i = 0
    while toks.has(i):
        toks.drop(i)
        t = toks[i]
        if t == '}':
            if stack:
                g, _, up = stack.pop()
                if skip_depth is not None and len(stack) < skip_depth:
                    skip_depth = None
                if g == 'cell':
                    cell = None
                elif g in ('pin', 'bus', 'bundle') and skip_depth is None:
                    pins = stack[up][1] if 0 <= up < len(stack) else []     # pins of an enclosing bus
                elif g == 'timing' and timing is not None and cell is not None and skip_depth is None:
                    tt = timing.get('timing_type', 'combinational')
                    if tt in ('combinational', 'combinational_rise', 'combinational_fall',
                              'three_state_enable', 'three_state_disable', 'rising_edge', 'falling_edge'):
                        for p in pins:
                            pd = cell.pins.setdefault(p, {'dir': None})
                            pd.setdefault('related', set()).update(timing.get('related', []))
                            if timing.get('sense') and tt.startswith('combinational'):
                                ps = pd.setdefault('sense', {})
                                for r in timing.get('related', []):
                                    ps[r] = timing['sense']
                            if tt in ('rising_edge', 'falling_edge'):
                                pd.setdefault('edge_rel', set()).update(timing.get('related', []))
                    timing = None
            i += 1
            continue
        if t in ('{', '(', ')', ';', ':', ','):
            i += 1
            continue
        name = t
        nxt = toks[i + 1]
        if nxt == ':':
            j = i + 2
            vals = []
            while toks.has(j) and toks[j] not in (';', '}') and not (j > i + 2 and toks[j + 1] == ':'):
                vals.append(toks[j])
                j += 1
                if len(vals) > 100000:
                    break
            val = _unq(' '.join(vals))
            i = j + 1 if toks[j] == ';' else j
            if skip_depth is not None or cell is None:
                continue
            top = stack[-1][0] if stack else ''
            if top in ('pin', 'bus', 'bundle'):
                for p in pins:
                    pd = cell.pins.setdefault(p, {'dir': None})
                    if name == 'direction':
                        pd['dir'] = val
                    elif name == 'clock' and val.lower() == 'true':
                        pd['clock'] = True
                    elif name in ('function', 'state_function'):
                        pd['function'] = val
                    elif name in ('clock_gate_clock_pin', 'clock_gate_enable_pin', 'clock_gate_out_pin',
                                  'clock_gate_test_pin', 'clock_gate_obs_pin') and val.lower() == 'true':
                        pd['cg'] = name[len('clock_gate_'):-len('_pin')]
            elif top == 'timing' and timing is not None:
                if name == 'related_pin':
                    timing['related'] = val.split()
                elif name == 'timing_type':
                    timing['timing_type'] = val
                elif name == 'timing_sense':
                    timing['sense'] = {'positive_unate': 'pos', 'negative_unate': 'neg'}.get(val, 'non')
            elif top in ('ff', 'ff_bank') and cell.ff is not None:
                cell.ff[name] = val
            elif top in ('latch', 'latch_bank') and cell.latch is not None:
                cell.latch[name] = val
            elif top == 'cell':
                if name == 'clock_gating_integrated_cell':
                    cell.icg = val
                elif name == 'area':
                    try:
                        cell.area = float(val)
                    except ValueError:
                        pass
                elif name in ('is_macro_cell', 'is_memory_cell') and val.lower() == 'true':
                    cell.is_macro = True
            continue
        if nxt == '(':
            j = i + 2
            args = []
            while toks.has(j) and toks[j] != ')':
                if toks[j] != ',' and len(args) < 100000:
                    args.append(_unq(toks[j]))
                j += 1
            j += 1
            if toks[j] == '{':
                up = stack[-1][2] if stack else -1
                if stack and stack[-1][0] in ('pin', 'bus', 'bundle'):
                    up = len(stack) - 1
                stack.append((name, args, up))
                if skip_depth is None:
                    if name == 'cell' and args:
                        cell = LibCell(args[0])
                        cells[cell.name] = cell
                    elif name in ('test_cell', 'internal_power', 'leakage_power', 'pg_pin', 'dynamic_current',
                                  'output_current_rise', 'output_current_fall', 'receiver_capacitance',
                                  'ccsn_first_stage', 'ccsn_last_stage', 'lu_table_template',
                                  'power_lut_template', 'operating_conditions', 'wire_load'):
                        skip_depth = len(stack)
                    elif cell is not None and name in ('pin', 'bus', 'bundle'):
                        pins = args
                        for p in pins:
                            cell.pins.setdefault(p, {'dir': None})
                    elif cell is not None and name in ('ff', 'ff_bank'):
                        cell.ff = {}
                    elif cell is not None and name in ('latch', 'latch_bank'):
                        cell.latch = {}
                    elif cell is not None and name == 'statetable':
                        cell.statetable = True
                    elif cell is not None and name == 'timing':
                        timing = {}
                    elif cell is not None and name in ('cell_rise', 'cell_fall') and timing is not None:
                        timing['_delay'] = True
                i = j + 1
            else:
                if skip_depth is None and cell is not None and name == 'values' and stack and \
                        stack[-1][0] in ('cell_rise', 'cell_fall'):
                    nums = [float(x) for a in args for x in _NUM.findall(a)]
                    if nums:
                        cell.delays.append(nums[len(nums) // 2])
                i = j + 1 if toks[j] == ';' else j
            continue
        i += 1
    return cells


def lib_clock_pins(c):
    """Return (clock_pins, neg_edge, async_pins) for a sequential liberty cell."""
    clk, asy = set(), set()
    neg = False
    grp = c.ff or c.latch or {}
    expr = grp.get('clocked_on') or grp.get('enable') or ''
    for p in re.findall(r'[A-Za-z_][\w\[\]]*', expr):
        if p in c.pins:
            clk.add(p)
    if expr.strip().startswith('!') or expr.strip().endswith("'"):
        neg = True
    for key in ('clear', 'preset'):
        for p in re.findall(r'[A-Za-z_][\w\[\]]*', grp.get(key, '')):
            if p in c.pins:
                asy.add(p)
    for p, d in c.pins.items():
        if d.get('clock') and p not in clk:
            clk.add(p)
    return clk, neg, asy

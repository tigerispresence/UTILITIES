"""Structural timing analyses on the flat Netlist:

  ClockModel   - clock definition (SDC / manual / auto-detect), clock-tree propagation,
                 sinks, latency (stages and delay-model units), inversion, ICG/mux on path,
                 generated-clock chains, clock relationships.
  PathEngine   - start/end-point cones, longest logic depth, worst path extraction.
  Exceptions   - SDC path-exception resolution and pair matching.
  Analyzer     - skew (with CPPR common point), constraint path classification, CDC,
                 SDC consistency checks.
"""
import fnmatch
import re
from collections import defaultdict, deque

from .sdc import Resolver

NEG_INF = float('-inf')


# ============================================================================= clocks

class ClockDef:
    def __init__(self, name, roots, kind, period=None):
        self.name = name
        self.roots = list(roots)
        self.kind = kind                 # sdc | sdc-generated | manual | auto | auto-generated
        self.period = period
        self.waveform = None
        self.generated = False
        self.master = None
        self.master_src = []
        self.divide = None
        self.multiply = None
        self.invert = False
        self.line = None
        self.virtual = False
        self.tree = {}                   # net -> (lat, stages, prev, cell, inv)
        self.reconv = set()
        self.nonunate = set()            # clock-path cells whose arc is non-unate (XOR, mux select): edge unknown
        self.prefix = []                 # [(net, cell)] path from the ultimate master root (generated clocks)
        self.prefix_lat = 0.0
        self.prefix_stages = 0
        self.desc = ''


class ClockModel:
    def __init__(self, nl, sdc=None, manual=None, warn=None):
        self.nl = nl
        self.warn = warn or (lambda m: None)
        self.clocks = {}
        self.order = []
        self.notes = []
        self.dropped = []
        self.groups = sdc.groups if sdc else []
        self.resolver = Resolver(nl)
        if sdc is not None and sdc.clocks:
            self._from_sdc(sdc)
        for name, nets in (manual or {}).items():
            ids = [nl.net_id(n) for n in nets]
            if None in ids:          # VHDL names are case-insensitive (stored lower-case)
                ids = [i if i is not None else nl.net_id(n.lower()) for i, n in zip(ids, nets)]
            if None in ids:
                raise SystemExit('--define-clock %s=%s: net not found: %s' % (
                    name, ','.join(nets), ', '.join(n for n, i in zip(nets, ids) if i is None)))
            self._add(ClockDef(name, ids, 'manual'))
        if not self.clocks:
            self._auto_detect()
        self._propagate_all()
        self._collect_sinks()

    def _add(self, cd):
        if cd.name not in self.clocks:
            self.order.append(cd.name)
        self.clocks[cd.name] = cd

    # -- definition
    def _from_sdc(self, sdc):
        for name in sdc.clock_order:
            c = sdc.clocks[name]
            roots = []
            for o in c.sources:
                roots += self.resolver.obj_nets(o)
            cd = ClockDef(name, list(dict.fromkeys(roots)), 'sdc-generated' if c.generated else 'sdc', c.period)
            cd.generated = c.generated
            cd.waveform = c.waveform
            cd.line = c.line
            cd.virtual = c.virtual
            cd.divide, cd.multiply, cd.invert = c.divide, c.multiply, c.invert
            cd.master = c.master_clock
            for o in c.master_src:
                cd.master_src += self.resolver.obj_nets(o)
            cd.desc = ', '.join(self.resolver.describe(o) for o in c.sources[:3]) or '(virtual)'
            self._add(cd)

    def _transparent_preds(self, n):
        nl = self.nl
        out = []
        for p, ci in nl.bwd[n]:
            c = nl.cells[ci]
            if c.info.kind == 'mux' and c.info.select_pins:
                if any(p in c.pins.get(sp, ()) for sp in c.info.select_pins):
                    continue
            out.append(p)
        for p, ci in nl.cbwd.get(n, ()):
            out.append(p)
        return out

    def _auto_detect(self):
        nl = self.nl
        roots = set()
        for n in list(nl.clkpin_loads):
            seen = {n}
            st = [n]
            while st:
                x = st.pop()
                preds = self._transparent_preds(x)
                if not preds:
                    roots.add(x)
                for p in preds:
                    if p not in seen:
                        seen.add(p)
                        st.append(p)
        primary, gen = [], []
        for r in roots:
            if r in nl.const:
                continue
            st = nl.start_of.get(r, [])
            regs = [s[1] for s in st if s[0] == 'R']
            if regs and all(nl.regs[x].kind != 'macro' for x in regs):
                gen.append((r, regs[0]))
            else:
                primary.append(r)
        clkish = re.compile(r'cl?k|clock|ck', re.I)
        for r in sorted(primary, key=lambda x: nl.name(x)):
            self._add(ClockDef(self._clk_name(r), [r], 'auto'))
        # propagate primaries to see what they cover
        for cd in self.clocks.values():
            self._propagate(cd)
        sinks = {name: self._sink_nets(cd) for name, cd in self.clocks.items()}
        # drop non-clock-named primaries whose sinks are fully covered by clock-named ones
        named = {k for k in sinks if clkish.search(k.rsplit('/', 1)[-1])}
        covered_by_named = set().union(*[sinks[k] for k in named]) if named else set()
        for k in list(self.clocks):
            if k not in named and named and sinks[k] and sinks[k] <= covered_by_named:
                self.dropped.append((k, 'gating/select signal (sinks also reached by a clock-named source)'))
                del self.clocks[k]
                self.order.remove(k)
        covered = set()
        for k in self.clocks:
            covered |= sinks.get(k, set())
        # generated clocks for sinks not covered by primaries
        for r, reg in sorted(gen, key=lambda x: nl.name(x[0])):
            cd = ClockDef(self._clk_name(r), [r], 'auto-generated')
            self._propagate(cd)
            s = self._sink_nets(cd)
            if s - covered:
                cd.generated = True
                cd.master_src = [n for _, n in nl.regs[reg].clk]
                cd.desc = 'output of %s' % nl.regs[reg].name
                self._add(cd)
                covered |= s
            else:
                self.dropped.append((cd.name, 'register output only gating already-clocked sinks'))
        for name in self.order:
            if not self.clocks[name].desc:
                self.clocks[name].desc = nl.name(self.clocks[name].roots[0])

    def _clk_name(self, net):
        nl = self.nl
        return nl.port_of_net.get(net) or nl.name(net)

    def _sink_nets(self, cd):
        return {n for n in cd.tree if n in self.nl.clkpin_loads}

    # -- propagation
    def _propagate(self, cd):
        nl = self.nl
        tree = {}
        q = deque()
        for r in cd.roots:
            tree[r] = (0.0, 0, None, None, cd.invert)
            q.append(r)
        reconv = set()
        while q:
            n = q.popleft()
            lat, st, _, _, inv = tree[n]
            for o, ci in nl.fwd[n] + nl.cfwd.get(n, []):
                if o in tree:
                    if tree[o][2] != n and o not in cd.roots:
                        reconv.add(o)
                    continue
                sv = nl.arc_sense.get((ci, n, o))
                if sv == 'non':
                    cd.nonunate.add(nl.cells[ci].name)
                flip = (sv == 'neg') if sv in ('pos', 'neg') else nl.cells[ci].info.inverting
                tree[o] = (lat + nl.cell_delay[ci], st + 1, n, ci, inv ^ flip)
                q.append(o)
        cd.tree = tree
        cd.reconv = reconv

    def _propagate_all(self):
        nl = self.nl
        pending = [c for c in self.order]
        done = set()
        for name in pending:
            cd = self.clocks[name]
            if not cd.generated:
                self._propagate(cd)
                done.add(name)
        for _ in range(len(pending) + 1):
            progress = False
            for name in pending:
                if name in done:
                    continue
                cd = self.clocks[name]
                if cd.master is None or cd.master not in done:
                    m = self._find_master(cd, done)
                    if m is None and cd.master is None:
                        if any(x not in done and x != name and self.clocks[x].generated for x in pending):
                            continue
                    cd.master = cd.master or m
                if cd.master is not None and cd.master not in done:
                    continue
                self._propagate(cd)
                self._prefix(cd)
                done.add(name)
                progress = True
            if not progress:
                break
        for name in pending:
            if name not in done:
                self._propagate(self.clocks[name])
                done.add(name)

    def _find_master(self, cd, done):
        for name in self.order:
            if name == cd.name or name not in done:
                continue
            m = self.clocks[name]
            if any(s in m.tree for s in cd.master_src):
                return name
        return None

    def _prefix(self, cd):
        """Clock path from the master's root to this generated clock's root."""
        nl = self.nl
        if cd.master is None or cd.master not in self.clocks or not cd.roots:
            return
        m = self.clocks[cd.master]
        r = cd.roots[0]
        if r in m.tree:
            cd.prefix = self.path(m, r)       # keeps (r, cell driving r); path() drops the duplicated r
            cd.prefix_lat = m.prefix_lat + m.tree[r][0]
            cd.prefix_stages = m.prefix_stages + m.tree[r][1]
            return
        for s in nl.start_of.get(r, []):
            if s[0] == 'R':
                reg = nl.regs[s[1]]
                for _, cn in reg.clk:
                    if cn in m.tree:
                        cd.prefix = self.path(m, cn) + [(r, reg.cell)]
                        cd.prefix_lat = m.prefix_lat + m.tree[cn][0] + nl.cell_delay[reg.cell]
                        cd.prefix_stages = m.prefix_stages + m.tree[cn][1] + 1
                        return

    def path(self, cd, net):
        """Full clock path [(net, cell_driving_net)] from the ultimate master root to net."""
        out = []
        x = net
        while x is not None:
            t = cd.tree.get(x)
            if t is None:
                break
            out.append((x, t[3]))
            x = t[2]
        out.reverse()
        if cd.prefix and out and out[0][0] == cd.prefix[-1][0]:
            out = out[1:]        # generated-clock root: the prefix already ends at it, with its driving cell
        return list(cd.prefix) + out

    def latency(self, cd, net):
        t = cd.tree[net]
        return cd.prefix_lat + t[0], cd.prefix_stages + t[1], t[4]

    def _collect_sinks(self):
        nl = self.nl
        self.reg_clocks = defaultdict(list)   # reg -> [(clock, net, lat, stages, inv_eff)]
        self.clock_as_data = []
        for name in self.order:
            cd = self.clocks[name]
            reg_rooted = any(s[0] == 'R' for r in cd.roots for s in nl.start_of.get(r, ()))
            for n in cd.tree:
                for reg, pin in nl.clkpin_loads.get(n, ()):
                    lat, st, inv = self.latency(cd, n)
                    r = nl.regs[reg]
                    self.reg_clocks[reg].append((name, n, lat, st, inv ^ r.neg))
                for reg, pin in ([] if reg_rooted else nl.end_of.get(n, ())):
                    if reg is not None and nl.regs[reg].kind != 'icg':
                        self.clock_as_data.append((name, n, reg, pin))
        self.unclocked = [r.idx for r in nl.regs if r.clk and r.idx not in self.reg_clocks]
        self.no_clock_pin = [r.idx for r in nl.regs if not r.clk]

    def clocks_of(self, reg):
        return sorted({c for c, *_ in self.reg_clocks.get(reg, ())})

    def master_root(self, name):
        seen = set()
        while name in self.clocks and self.clocks[name].master and name not in seen:
            seen.add(name)
            name = self.clocks[name].master
        return name

    def relation(self, a, b):
        if a == b:
            return 'same'
        for kind, groups, _ in self.groups:
            ga = [i for i, g in enumerate(groups) if a in g]
            gb = [i for i, g in enumerate(groups) if b in g]
            if ga and gb and not set(ga) & set(gb):
                return {'asynchronous': 'async-declared'}.get(kind, 'exclusive-declared')
        if self.master_root(a) == self.master_root(b):
            return 'sync'
        return 'unrelated'

    def summary(self, name):
        nl = self.nl
        cd = self.clocks[name]
        sinks = []
        icgs, muxes, invs = set(), set(), 0
        for n in cd.tree:
            for reg, pin in nl.clkpin_loads.get(n, ()):
                r = nl.regs[reg]
                lat, st, inv = self.latency(cd, n)
                if r.kind == 'icg':
                    icgs.add(reg)
                    continue
                sinks.append((reg, lat, st, inv ^ r.neg))
        for n, t in cd.tree.items():
            if t[3] is not None:
                k = nl.cells[t[3]].info.kind
                if k == 'mux':
                    muxes.add(t[3])
        lats = [s[1] for s in sinks]
        sts = [s[2] for s in sinks]
        hist = defaultdict(int)
        for s in sts:
            hist[s] += 1
        leaf_drv = defaultdict(int)
        for reg, _, _, _ in sinks:
            for _, cn in nl.regs[reg].clk:
                if cn in cd.tree and cd.tree[cn][3] is not None:
                    leaf_drv[nl.cells[cd.tree[cn][3]].name] += 1
        return dict(
            name=name, kind=cd.kind, source=cd.desc, period=cd.period, master=cd.master,
            generated=cd.generated, divide=cd.divide, multiply=cd.multiply,
            sinks=len(sinks), icgs=len(icgs), muxes=len(muxes),
            inverted_sinks=sum(1 for s in sinks if s[3]),
            min_latency=min(lats) if lats else None, max_latency=max(lats) if lats else None,
            max_skew=(max(lats) - min(lats)) if lats else None,
            min_stages=min(sts) if sts else None, max_stages=max(sts) if sts else None,
            stage_histogram=dict(sorted(hist.items())), reconvergent_nets=len(cd.reconv),
            nonunate_cells=sorted(cd.nonunate),
            leaf_drivers=len(leaf_drv), max_leaf_fanout=max(leaf_drv.values()) if leaf_drv else 0,
            line=cd.line, virtual=cd.virtual,
        )


# ============================================================================= paths

class PathEngine:
    def __init__(self, nl):
        self.nl = nl
        self.order, self.pos, self.loops = nl.topo()
        self._arr = None
        self._cone_cache = {}

    def endpoints(self):
        """All endpoints: list of (key, nets, kind) where key=(reg, pin) or (None, portbit)."""
        nl = self.nl
        eps = defaultdict(list)
        for n, lst in nl.end_of.items():
            for reg, pin in lst:
                eps[(reg, pin)].append(n)
        out = []
        for k, nets in eps.items():
            reg, pin = k
            if reg is None:
                kind = 'output'
            else:
                r = nl.regs[reg]
                kind = 'async' if any(p == pin for p, _ in r.async_) else ('icg-enable' if r.kind == 'icg' else 'data')
            out.append((k, nets, kind))
        return out

    def arrival(self):
        if self._arr is not None:
            return self._arr
        nl = self.nl
        arr = [NEG_INF] * nl.N
        for n in nl.start_of:
            arr[n] = 0.0
        pos = self.pos
        d = nl.cell_delay
        for n in self.order:
            a = arr[n]
            if a == NEG_INF:
                continue
            pn = pos[n]
            for o, ci in nl.fwd[n]:
                if pos[o] > pn:
                    v = a + d[ci]
                    if v > arr[o]:
                        arr[o] = v
        self._arr = arr
        return arr

    def back_cone(self, seeds):
        nl = self.nl
        seen = set(seeds)
        st = list(seeds)
        while st:
            x = st.pop()
            for p, _ in nl.bwd[x]:
                if p not in seen:
                    seen.add(p)
                    st.append(p)
        return seen

    def fwd_cone(self, seeds):
        nl = self.nl
        seen = set(seeds)
        st = list(seeds)
        while st:
            x = st.pop()
            for o, _ in nl.fwd[x]:
                if o not in seen:
                    seen.add(o)
                    st.append(o)
        return seen

    def bias(self, key, nets):
        """Logic absorbed inside an RTL register (always block with several D fan-in nets) = 1 level."""
        reg = key[0]
        if reg is None:
            return 0.0, 0
        r = self.nl.regs[reg]
        if self.nl.cells[r.cell].ctype.startswith('RTL_') and len(set(nets)) > 1:
            return 1.0, 1
        return 0.0, 0

    def dist_to(self, seeds, cone=None, bias=(0.0, 0)):
        """Longest delay from each cone net to any seed: net -> (dist, next_net, cell, levels)."""
        nl = self.nl
        cone = cone if cone is not None else self.back_cone(seeds)
        pos = self.pos
        d = nl.cell_delay
        res = {}
        seedset = set(seeds)
        for x in sorted(cone, key=lambda n: -pos[n]):
            best = (bias[0], None, None, bias[1]) if x in seedset else None
            px = pos[x]
            for o, ci in nl.fwd[x]:
                if o in res and pos[o] > px:
                    r = res[o]
                    v = r[0] + d[ci]
                    if best is None or v > best[0]:
                        best = (v, o, ci, r[3] + 1)
            if best is not None:
                res[x] = best
        return res

    def starts_in(self, cone):
        nl = self.nl
        out = []
        for n in cone:
            for s in nl.start_of.get(n, ()):
                out.append((s, n))
        return out

    def trace(self, dist, start_net):
        out = []
        x = start_net
        while x is not None and x in dist:
            _, nxt, ci, _ = dist[x]
            out.append((x, ci))
            x = nxt
        return out


# ============================================================================= exceptions

class ResolvedException:
    def __init__(self, e):
        self.e = e
        self.from_regs, self.from_nets, self.from_clocks = set(), set(), set()
        self.to_regs, self.to_pins, self.to_nets, self.to_clocks = set(), set(), set(), set()
        self.thr = []
        self.invalid = []
        self.has_from = bool(e.frm)
        self.has_to = bool(e.to)
        self.matched = 0
        self.clock_pairs = set()


def resolve_exception(e, nl, cm, resolver):
    rx = ResolvedException(e)
    regs_by_prefix = None

    def regs_under(path):
        nonlocal regs_by_prefix
        p = path + '/'
        return [r.idx for r in nl.regs if r.name.startswith(p) and r.kind != 'icg']

    for o in e.frm:
        t = o[0]
        if t == 'clock':
            rx.from_clocks.add(o[1])
        elif t == 'port':
            n = nl.net_id(o[1])
            if n is not None:
                rx.from_nets.add(n)
        elif t == 'cell':
            ci = nl.cell_index[o[1]]
            if ci in nl.reg_of_cell:
                rx.from_regs.add(nl.reg_of_cell[ci])
            else:
                rx.invalid.append('-from %s is not a sequential cell (not a valid startpoint)' % o[1])
        elif t == 'hcell':
            rx.from_regs.update(regs_under(o[1]))
        elif t == 'pin':
            ci = nl.cell_index[o[1]]
            c = nl.cells[ci]
            if ci in nl.reg_of_cell and (o[2] in c.info.clock_pins or c.info.pin_dir.get(o[2]) == 'output'):
                rx.from_regs.add(nl.reg_of_cell[ci])
            else:
                rx.invalid.append('-from %s/%s is not a clock or output pin of a register' % (o[1], o[2]))
        elif t == 'net':
            if o[1] in nl.start_of:
                rx.from_nets.add(o[1])
            else:
                rx.invalid.append('-from net %s is not a startpoint' % nl.name(o[1]))
        elif t == 'clockregs':
            rx.from_regs.update(r for r in cm.reg_clocks if o[1] in cm.clocks_of(r) and nl.regs[r].kind in o[3])
    for o in e.to:
        t = o[0]
        if t == 'clock':
            rx.to_clocks.add(o[1])
        elif t == 'port':
            n = nl.net_id(o[1])
            if n is not None:
                rx.to_nets.add(n)
        elif t == 'cell':
            ci = nl.cell_index[o[1]]
            if ci in nl.reg_of_cell:
                rx.to_regs.add(nl.reg_of_cell[ci])
            else:
                rx.invalid.append('-to %s is not a sequential cell (not a valid endpoint)' % o[1])
        elif t == 'hcell':
            rx.to_regs.update(regs_under(o[1]))
        elif t == 'pin':
            ci = nl.cell_index[o[1]]
            c = nl.cells[ci]
            if ci in nl.reg_of_cell and c.info.pin_dir.get(o[2], 'input') == 'input' and \
                    o[2] not in c.info.clock_pins:
                rx.to_pins.add((nl.reg_of_cell[ci], o[2]))
            else:
                rx.invalid.append('-to %s/%s is not a data/async pin of a register' % (o[1], o[2]))
        elif t == 'net':
            if o[1] in nl.end_of:
                rx.to_nets.add(o[1])
            else:
                rx.invalid.append('-to net %s is not an endpoint' % nl.name(o[1]))
        elif t == 'clockregs':
            rx.to_regs.update(r for r in cm.reg_clocks if o[1] in cm.clocks_of(r) and nl.regs[r].kind in o[3])
    for grp in e.thr:
        nets = set()
        for o in grp:
            nets.update(resolver.obj_nets(o))
        rx.thr.append(nets)
    return rx


# ============================================================================= analyzer

class Analyzer:
    def __init__(self, nl, cm, sdc=None):
        self.nl = nl
        self.cm = cm
        self.sdc = sdc
        self.pe = PathEngine(nl)
        self.resolver = Resolver(nl)
        self.io_clock = defaultdict(set)      # port net -> clocks (input/output delay)
        self.io_seen = set()
        if sdc:
            for io in sdc.io:
                for o in io['objs']:
                    for n in self.resolver.obj_nets(o):
                        self.io_seen.add((io['kind'], n))
                        if io['clock']:
                            self.io_clock[(io['kind'], n)].add(io['clock'])
        self.rexc = []
        if sdc:
            for e in sdc.exceptions:
                if not e.dropped:
                    self.rexc.append(resolve_exception(e, nl, cm, self.resolver))
        self.dropped_exc = [e for e in sdc.exceptions if e.dropped] if sdc else []
        self._thr_cache = {}

    # ------------------------------------------------------------- helpers
    def start_clocks(self, s, net):
        if s[0] == 'R':
            return set(self.cm.clocks_of(s[1]))
        return set(self.io_clock.get(('input', net), ()))

    def end_clocks(self, key, nets):
        reg, pin = key
        if reg is not None:
            return set(self.cm.clocks_of(reg))
        out = set()
        for n in nets:
            out |= self.io_clock.get(('output', n), set())
        return out

    def start_name(self, s):
        return self.nl.describe_start(s)

    def end_name(self, key):
        return self.nl.describe_end(key)

    def _thr_starts(self, t):
        r = self._thr_cache.get(t)
        if r is None:
            cone = self.pe.back_cone([t])
            r = (cone, self.pe.fwd_cone([t]))
            self._thr_cache[t] = r
        return r

    def exceptions_for(self, s, s_net, lclk, key, e_nets, cclk, cone=None):
        """SDC exceptions matching a (start, end) pair."""
        out = []
        reg, pin = key
        for rx in self.rexc:
            if rx.has_from:
                ok = (s[0] == 'R' and s[1] in rx.from_regs) or (s[0] == 'P' and s_net in rx.from_nets) or \
                     bool(lclk & rx.from_clocks)
                if not ok:
                    continue
            if rx.has_to:
                ok = (reg is not None and (reg in rx.to_regs or (reg, pin) in rx.to_pins)) or \
                     bool(set(e_nets) & rx.to_nets) or bool(cclk & rx.to_clocks)
                if not ok:
                    continue
            good = True
            for grp in rx.thr:
                hit = False
                for t in grp:
                    bc, fc = self._thr_starts(t)
                    if s_net in bc and any(n in fc for n in e_nets):
                        hit = True
                        break
                if not hit:
                    good = False
                    break
            if good:
                out.append(rx)
        return out

    @staticmethod
    def exc_label(rxs):
        if not rxs:
            return ''
        order = {'false': 0, 'max': 1, 'min': 2, 'mcp': 3}
        parts = []
        for rx in sorted(rxs, key=lambda r: order[r.e.kind]):
            e = rx.e
            if e.kind == 'false':
                parts.append('false_path(L%d)' % e.line)
            elif e.kind == 'mcp':
                parts.append('mcp%s=%g(L%d)' % ('-hold' if e.hold and not e.setup else '', e.value or 0, e.line))
            else:
                parts.append('%s_delay=%g(L%d)' % (e.kind, e.value or 0, e.line))
        return ' '.join(parts)

    def relation_of(self, lclk, cclk):
        if not lclk or not cclk:
            return 'unclocked'
        rels = {self.cm.relation(a, b) for a in lclk for b in cclk}
        for r in ('unrelated', 'async-declared', 'exclusive-declared', 'sync', 'same'):
            if r in rels:
                return r
        return '?'

    # ------------------------------------------------------------- endpoint selection
    def select_endpoints(self, to_pat=None, kinds=('data', 'output', 'icg-enable', 'async')):
        eps = self.pe.endpoints()
        out = []
        rx = re.compile(fnmatch.translate(to_pat)) if to_pat else None
        for k, nets, kind in eps:
            if kind not in kinds:
                continue
            if rx and not rx.match(self.end_name(k)) and not (k[0] is not None and rx.match(self.nl.regs[k[0]].name)):
                continue
            out.append((k, nets, kind))
        return out

    def _match_start(self, s, pat_rx):
        if pat_rx is None:
            return True
        return bool(pat_rx.match(self.start_name(s)))

    # ------------------------------------------------------------- path report
    def worst_paths(self, top=20, from_pat=None, to_pat=None, through=None, kinds=None, include_async=False):
        nl = self.nl
        arr = self.pe.arrival()
        kinds = kinds or (('data', 'output', 'icg-enable') + (('async',) if include_async else ()))
        eps = self.select_endpoints(to_pat, kinds)
        frx = re.compile(fnmatch.translate(from_pat)) if from_pat else None
        thr_nets = None
        if through:
            thr_nets = set()
            for name in through:
                thr_nets |= {i for n, i in nl.alias.items() if fnmatch.fnmatchcase(n, name)}
                c = nl.cell_index.get(name.rsplit('/', 1)[0]) if '/' in name else None
                if c is not None:
                    thr_nets |= set(nl.cells[c].pins.get(name.rsplit('/', 1)[1], []))
        ranked = sorted(eps, key=lambda e: -(max((arr[n] for n in e[1]), default=NEG_INF) +
                                             self.pe.bias(e[0], e[1])[0]))
        res = []
        for key, nets, kind in ranked:
            if len(res) >= top:
                break
            cone = self.pe.back_cone(nets)
            if thr_nets is not None:
                thr_in = cone & thr_nets
                if not thr_in:
                    continue
            dist = self.pe.dist_to(nets, cone, self.pe.bias(key, nets))
            best = None
            for s, sn in self.pe.starts_in(cone):
                if not self._match_start(s, frx):
                    continue
                if thr_nets is not None:
                    if not (self.pe.fwd_cone([sn]) & thr_in):
                        continue
                dv = dist.get(sn)
                if dv is None:
                    continue
                if best is None or dv[0] > best[0][0]:
                    best = (dv, s, sn)
            if best is None:
                continue
            dv, s, sn = best
            res.append(self._path_record(s, sn, key, nets, kind, dist, dv))
        return res

    def _path_record(self, s, sn, key, nets, kind, dist, dv):
        nl = self.nl
        lclk = self.start_clocks(s, sn)
        cclk = self.end_clocks(key, nets)
        exc = self.exceptions_for(s, sn, lclk, key, nets, cclk)
        hops = self.pe.trace(dist, sn)
        cells = []
        for net, ci in hops:
            if ci is not None:
                c = nl.cells[ci]
                cells.append('%s(%s)' % (c.name, c.ctype))
        if self.pe.bias(key, nets)[1]:
            cells.append('<logic inside always block of %s>' % nl.regs[key[0]].name)
        return dict(
            startpoint=self.start_name(s), endpoint=self.end_name(key), endpoint_type=kind,
            launch_clocks=sorted(lclk), capture_clocks=sorted(cclk), relation=self.relation_of(lclk, cclk),
            levels=dv[3], delay=round(dv[0], 4), exceptions=self.exc_label(exc), path=cells,
            nets=[nl.name(n) for n, _ in hops],
        )

    def pairs(self, from_pat=None, to_pat=None, limit=200000, include_async=False):
        """All (start, end) structural pairs with depth.  Returns list of dicts."""
        frx = re.compile(fnmatch.translate(from_pat)) if from_pat else None
        kinds = ('data', 'output', 'icg-enable') + (('async',) if include_async else ())
        out = []
        truncated = False
        for key, nets, kind in self.select_endpoints(to_pat, kinds):
            cone = self.pe.back_cone(nets)
            dist = None
            for s, sn in self.pe.starts_in(cone):
                if not self._match_start(s, frx):
                    continue
                if dist is None:
                    dist = self.pe.dist_to(nets, cone, self.pe.bias(key, nets))
                dv = dist.get(sn)
                if dv is None:
                    continue
                out.append((s, sn, key, nets, kind, dv))
                if len(out) >= limit:
                    truncated = True
                    return out, truncated
        return out, truncated

    # ------------------------------------------------------------- skew
    def skew_pairs(self, from_pat=None, to_pat=None, clock=None, top=50, hold_levels=2, limit=200000,
                   only_same_clock=False):
        nl, cm = self.nl, self.cm
        prs, truncated = self.pairs(from_pat, to_pat, limit)
        res = []
        for s, sn, key, nets, kind, dv in prs:
            if s[0] != 'R' or key[0] is None:
                continue
            L, C = nl.regs[s[1]], nl.regs[key[0]]
            for lc, ln, llat, lst, linv in cm.reg_clocks.get(L.idx, ()):
                for cc, cn, clat, cst, cinv in cm.reg_clocks.get(C.idx, ()):
                    if clock and clock not in (lc, cc):
                        continue
                    rel = cm.relation(lc, cc)
                    if only_same_clock and rel not in ('same', 'sync'):
                        continue
                    rec = self._skew_record(L, C, lc, ln, llat, lst, linv, cc, cn, clat, cst, cinv, rel, dv,
                                            key, hold_levels, s, sn, nets)
                    res.append(rec)
        res.sort(key=lambda r: (-abs(r['skew']) if r['skew'] is not None else 0, r['launch']))
        return res[:top] if top else res, truncated, len(res)

    def _skew_record(self, L, C, lc, ln, llat, lst, linv, cc, cn, clat, cst, cinv, rel, dv, key,
                     hold_levels, s, sn, nets):
        nl, cm = self.nl, self.cm
        pl = cm.path(cm.clocks[lc], ln)
        pc = cm.path(cm.clocks[cc], cn)
        k = 0
        while k < len(pl) and k < len(pc) and pl[k][0] == pc[k][0]:
            k += 1
        common = pl[k - 1][0] if k else None
        comm_lat = None
        if common is not None:
            comm_lat = sum(nl.cell_delay[ci] for _, ci in pl[1:k] if ci is not None)

        def branch(p):
            cells = [nl.cells[ci] for _, ci in p[k:] if ci is not None]
            return cells

        bl, bc = branch(pl), branch(pc)
        skew = clat - llat if rel in ('same', 'sync') or common is not None else None
        half = linv != cinv
        flags = []
        if rel in ('unrelated', 'async-declared'):
            flags.append('CDC')
        if half:
            flags.append('HALF-CYCLE')
        if skew is not None and skew > 0 and dv[3] <= hold_levels:
            flags.append('HOLD-RISK')
        if skew is not None and skew < 0 and abs(skew) >= max(1.0, dv[0] * 0.25):
            flags.append('SETUP-SKEW')
        icg_l = [c.name for c in bl if c.info.kind == 'icg']
        icg_c = [c.name for c in bc if c.info.kind == 'icg']
        if (icg_l or icg_c) and set(icg_l) != set(icg_c):
            flags.append('ICG-DIFF')
        exc = self.exceptions_for(('R', L.idx), sn, {lc}, key, nets, {cc}) if self.rexc else []
        return dict(
            launch=L.name, capture=self.end_name(key), launch_clock=lc, capture_clock=cc, relation=rel,
            launch_latency=round(llat, 4), capture_latency=round(clat, 4),
            skew=round(skew, 4) if skew is not None else None,
            launch_stages=lst, capture_stages=cst,
            common_point=nl.name(common) if common is not None else None,
            cppr_common_latency=round(comm_lat, 4) if comm_lat is not None else None,
            clock_root_path=['%s(%s)' % (nl.cells[ci].name, nl.cells[ci].ctype) for _, ci in pl[1:k] if ci is not None],
            launch_branch=['%s(%s)' % (c.name, c.ctype) for c in bl],
            capture_branch=['%s(%s)' % (c.name, c.ctype) for c in bc],
            launch_edge='fall' if linv else 'rise', capture_edge='fall' if cinv else 'rise',
            data_levels=dv[3], data_delay=round(dv[0], 4), flags=flags, exceptions=self.exc_label(exc),
        )

    # ------------------------------------------------------------- clock-pair matrix
    def clock_pair_matrix(self, limit=200000):
        prs, truncated = self.pairs(limit=limit)
        m = {}
        for s, sn, key, nets, kind, dv in prs:
            lclk = self.start_clocks(s, sn) or {'<none>' if s[0] == 'R' else '<input>'}
            cclk = self.end_clocks(key, nets) or {'<none>' if key[0] is not None else '<output>'}
            exc = self.exceptions_for(s, sn, lclk, key, nets, cclk) if self.rexc else []
            lab = 'false' if any(r.e.kind == 'false' for r in exc) else \
                'max/min' if any(r.e.kind in ('max', 'min') for r in exc) else \
                'mcp' if any(r.e.kind == 'mcp' for r in exc) else ''
            for a in lclk:
                for b in cclk:
                    rel = self.cm.relation(a, b) if a in self.cm.clocks and b in self.cm.clocks else 'io/unclocked'
                    ent = m.setdefault((a, b), dict(launch=a, capture=b, relation=rel, pairs=0, false=0,
                                                    mcp=0, maxmin=0, unconstrained=0, max_levels=0))
                    ent['pairs'] += 1
                    ent['max_levels'] = max(ent['max_levels'], dv[3])
                    if lab == 'false':
                        ent['false'] += 1
                    elif lab == 'max/min':
                        ent['maxmin'] += 1
                    elif lab == 'mcp':
                        ent['mcp'] += 1
                    else:
                        ent['unconstrained'] += 1
        return sorted(m.values(), key=lambda e: (e['launch'], e['capture'])), truncated

    # ------------------------------------------------------------- CDC
    def cdc(self, limit=200000):
        nl, cm = self.nl, self.cm
        prs, truncated = self.pairs(limit=limit)
        by_cap = defaultdict(list)
        for s, sn, key, nets, kind, dv in prs:
            if key[0] is None:
                continue
            # a register, or an input port whose SDC input delay names another (e.g. virtual) clock
            lclk = self.start_clocks(s, sn)
            cclk = set(cm.clocks_of(key[0]))
            for a in lclk:
                for b in cclk:
                    rel = cm.relation(a, b) if a in cm.clocks else 'unrelated'
                    if rel in ('unrelated', 'async-declared'):
                        by_cap[(key[0], b)].append((s, a, rel, dv, key[1], sn, nets))
        res = []
        src_fanout = defaultdict(set)
        # outputs of crossing capture registers are possibly metastable: never "quiet" control signals
        self._noisy = {net for (creg, _) in by_cap for _, net in nl.regs[creg].outs}
        for (creg, cclk), lst in by_cap.items():
            C = nl.regs[creg]
            srcs = sorted({self.start_name(x[0]) for x in lst})
            sclks = sorted({x[1] for x in lst})
            max_lv = max(x[3][3] for x in lst)
            for x in lst:
                src_fanout[self.start_name(x[0])].add(creg)
            sync, chain = self._sync_chain(C, cclk)
            status = []
            bbc = getattr(nl, 'bb_clock', {})
            thru = self._through_blackbox(C, {x[5] for x in lst})
            if C.cell in bbc:
                status.append('INTO-BLACKBOX(%s: unknown)' % C.name)
            elif C.kind == 'icg':
                status.append('ASYNC->ICG-ENABLE')
            elif thru:
                status.append('THROUGH-BLACKBOX(%s: unknown)' % ', '.join(thru[:3]))
            elif C.kind == 'macro':
                status.append('ASYNC->MACRO')
            elif sync >= 2:
                status.append('SYNC-%dFF' % sync)
            else:
                status.append('NO-SYNC')
            cross = {x[5] for x in lst}
            pins = {x[4] for x in lst}
            fan = {n for p, n in C.data if p in pins}
            in_flop = max_lv <= 1 and len(cross) == 1 and cross <= fan and self._quiet(fan - cross, cclk)
            if max_lv > 0 and 'ASYNC->ICG-ENABLE' not in status and not in_flop:
                status.append('COMB-LOGIC-BEFORE-SYNC')
            frm = sorted({nl.regs[x[0][1]].name for x in lst if x[0][0] == 'R' and nl.regs[x[0][1]].cell in bbc})
            if frm:
                status.append('FROM-BLACKBOX(%s: unknown)' % ', '.join(frm[:3]))
            if len(srcs) > 1:
                status.append('CONVERGENCE(%d sources)' % len(srcs))
            async_pins = {q for q, _ in C.async_}
            if any(x[4] in async_pins for x in lst):
                status.append('ASYNC-RESET-CROSSING')
            exc = []
            for x in lst:
                e = self.exceptions_for(x[0], x[5], {x[1]}, (creg, x[4]), x[6], {cclk}) if self.rexc else []
                exc.append(self.exc_label(e) or ('clock_groups' if x[2] == 'async-declared' else ''))
            constrained = all(exc)
            res.append(dict(capture=C.name, capture_clock=cclk, source_clocks=sclks, sources=srcs[:8],
                            n_sources=len(srcs), relation=sorted({x[2] for x in lst}), max_levels=max_lv,
                            sync_chain=chain, status=status, constrained=constrained,
                            constraints=sorted(set(e for e in exc if e))))
        div = {r: sorted(nl.regs[c].name for c in caps) for r, caps in src_fanout.items() if len(caps) > 1}
        res.sort(key=lambda r: ('NO-SYNC' not in r['status'], r['capture']))
        return res, div, truncated

    def _through_blackbox(self, C, cross, budget=20000):
        """Names of black boxes (undefined modules/entities, drawn as combinational) on the fan-in of the
        capture register C: the crossing passes through logic that is not known."""
        nl = self.nl
        cells = nl.cells
        seen = set()
        todo = [n for _, n in C.data]
        found = []
        while todo and len(seen) < budget:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            for m, ci in nl.bwd[n]:
                if ci is not None and cells[ci].info.kind == 'blackbox' and cells[ci].name not in found:
                    found.append(cells[ci].name)
                todo.append(m)
        return sorted(found)

    def _quiet(self, nets, clk):
        """True if every net is a primary input, a constant or the output of a register clocked only by
        `clk`: such a signal next to the crossing bit in a synchronizer flop's D logic is its own
        synchronous reset / enable, which cannot glitch the crossing."""
        nl = self.nl
        if not nets:
            return True
        if getattr(self, '_qdrv', None) is None:
            self._qdrv = {net: r for r, R in enumerate(nl.regs) for _, net in R.outs}
            self._pis = set(nl.pi)
        todo, seen = list(nets), set()
        while todo:                       # through combinational logic (e.g. an inverted reset), bounded
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            if len(seen) > 64 or n in getattr(self, '_noisy', ()):
                return False
            if n in self._pis or n in nl.const:
                continue
            r = self._qdrv.get(n)
            if r is not None:
                if set(self.cm.clocks_of(r)) <= {clk}:
                    continue
                return False
            ins = nl.bwd[n]
            if not ins:
                return False
            todo.extend(i for i, _ in ins)
        return True

    def _sync_chain(self, C, clk):
        nl, cm = self.nl, self.cm
        chain = [C.name]
        cur = C
        n = 1
        while n < 4:
            outs = [net for _, net in cur.outs]
            if len(outs) != 1:
                break
            q = outs[0]
            if nl.fwd[q]:
                break
            loads = [(r, p) for r, p in nl.end_of.get(q, []) if r is not None]
            if len(loads) != 1 or q in nl.po:
                break
            r2, p2 = loads[0]
            R2 = nl.regs[r2]
            if R2.kind != 'flop' or clk not in cm.clocks_of(r2):
                break
            fan = {n for p, n in R2.data if p == p2}
            if q not in fan or not self._quiet(fan - {q}, clk):
                break
            chain.append(R2.name)
            cur = R2
            n += 1
        return n, chain

    # ------------------------------------------------------------- SDC checks
    def sdc_check(self, limit=200000):
        nl, cm, sdc = self.nl, self.cm, self.sdc
        F = []

        def add(sev, cat, msg, line=None):
            F.append(dict(severity=sev, category=cat, line=line, message=msg))

        if sdc is None:
            add('INFO', 'sdc', 'no SDC given (--sdc): clocks were auto-detected; clock, CDC and structure checks '
                               'below; I/O delays and path exceptions need an SDC')
        else:
            for sev, line, msg in sdc.findings:
                add(sev, 'sdc-parse', msg, line)
        # clocks
        for name in cm.order:
            cd = cm.clocks[name]
            s = cm.summary(name)
            if cd.virtual:
                add('INFO', 'clock', 'clock %s is virtual (no source) - used for I/O only' % name, cd.line)
                continue
            if not cd.roots:
                add('ERROR', 'clock', 'clock %s source resolves to no net' % name, cd.line)
            elif s['sinks'] == 0 and s['icgs'] == 0:
                gen_of = [c for c in cm.order if cm.clocks[c].master == name]
                if not gen_of:
                    add('WARN', 'clock', 'clock %s reaches no register clock pin' % name, cd.line)
            if cd.generated:
                if cd.master is None:
                    add('ERROR', 'clock', 'generated clock %s: master clock not found / -source not reached by any '
                                          'clock' % name, cd.line)
                elif not cd.prefix and cd.roots:
                    add('WARN', 'clock', 'generated clock %s: no structural path from master %s to its target '
                                         '(target is neither in the master tree nor a register clocked by it)'
                        % (name, cd.master), cd.line)
                if cd.master_src and cd.master in cm.clocks and \
                        not any(n in cm.clocks[cd.master].tree for n in cd.master_src):
                    add('WARN', 'clock', 'generated clock %s: -source pin not in master %s clock tree'
                        % (name, cd.master), cd.line)
            if s['inverted_sinks'] and s['inverted_sinks'] != s['sinks']:
                add('INFO', 'clock', 'clock %s: %d of %d sinks capture on the falling edge (half-cycle paths possible)'
                    % (name, s['inverted_sinks'], s['sinks']), cd.line)
            if s.get('nonunate_cells'):
                add('WARN', 'clock', 'clock %s: non-unate cells in the clock path (sink edge assumed, verify): %s'
                    % (name, ', '.join(s['nonunate_cells'][:8])), cd.line)
            if s['reconvergent_nets']:
                add('INFO', 'clock', 'clock %s: %d reconvergent nets in the clock network (mux/XOR in clock path)'
                    % (name, s['reconvergent_nets']), cd.line)
        for k, why in cm.dropped:
            add('INFO', 'clock', 'auto-detect: candidate %s ignored: %s' % (k, why))
        if cm.unclocked:
            names = [nl.regs[r].name for r in cm.unclocked]
            add('WARN', 'unclocked', '%d registers have no clock reaching their clock pin, e.g. %s'
                % (len(names), ', '.join(names[:8])))
        multi = [r for r, lst in cm.reg_clocks.items() if len({c for c, *_ in lst}) > 1]
        if multi:
            pairs = set()
            for r in multi:
                cl = sorted({c for c, *_ in cm.reg_clocks[r]})
                for i in range(len(cl)):
                    for j in range(i + 1, len(cl)):
                        if cm.relation(cl[i], cl[j]) not in ('exclusive-declared', 'async-declared'):
                            pairs.add((cl[i], cl[j]))
            if pairs:
                add('WARN', 'clock-mux', '%d registers are reached by several clocks %s without '
                                         'set_clock_groups -logically/physically_exclusive (or set_case_analysis)'
                    % (len(multi), sorted(pairs)[:6]))
        seen_cad = set()
        for c, n, reg, pin in cm.clock_as_data:
            if (c, reg) in seen_cad:
                continue
            seen_cad.add((c, reg))
            if len(seen_cad) <= 10:
                add('WARN', 'clock-as-data', 'clock %s reaches data pin %s/%s' % (c, nl.regs[reg].name, pin))
        if len(seen_cad) > 10:
            add('WARN', 'clock-as-data', '... %d clock-as-data endpoints in total' % len(seen_cad))
        if self.pe.loops:
            add('WARN', 'loop', '%d nets are on combinational loops, e.g. %s' % (
                len(self.pe.loops), ', '.join(nl.name(n) for n in self.pe.loops[:5])))
        # clock pairs / CDC coverage
        matrix, trunc = self.clock_pair_matrix(limit)
        for ent in matrix:
            if ent['relation'] == 'unrelated' and ent['unconstrained']:
                add('ERROR' if sdc else 'WARN', 'cdc-unconstrained',
                    '%d paths %s -> %s between unrelated clocks have no clock_groups/false_path/max_delay '
                    '(STA times them as synchronous)' % (ent['unconstrained'], ent['launch'], ent['capture']))
        if sdc is not None:
            # I/O delays
            clk_roots = {n for cd in cm.clocks.values() for n in cd.roots}
            for net in nl.pi:
                if net in clk_roots or net in nl.const or ('input', net) in self.io_seen:
                    continue
                if net in self._reg_reach():
                    add('WARN', 'io', 'input %s has no set_input_delay (paths from it are unconstrained)'
                        % nl.port_of_net[net])
            for net in nl.po:
                if ('output', net) not in self.io_seen and self.pe.back_cone([net]) & set(nl.start_of):
                    add('WARN', 'io', 'output %s has no set_output_delay' % nl.out_port_of.get(net,
                                                                                         nl.port_of_net[net]))
            for io in sdc.io:
                if io['clock'] and io['clock'] not in cm.clocks:
                    add('ERROR', 'io', '%s_delay references unknown clock %s' % (io['kind'], io['clock']), io['line'])
                if not io['clock']:
                    add('WARN', 'io', '%s_delay without -clock' % io['kind'], io['line'])
            # exceptions
            self._check_exceptions(add, limit)
            for val, objs, line in sdc.case:
                if not objs:
                    add('ERROR', 'case', 'set_case_analysis %s on objects not found' % val, line)
        else:
            # no SDC: list the ports that start / end register paths (they will need I/O delays), per port
            clk_roots = {n for cd in cm.clocks.values() for n in cd.roots}
            groups = {}
            for net in nl.pi:
                if net in clk_roots or net in nl.const:
                    continue
                if net in self._reg_reach():
                    nm = nl.port_of_net[net]
                    groups.setdefault(('input', re.sub(r'\[\d+\]$', '', nm)), []).append(nm)
            reg_starts = {n for n, lst in nl.start_of.items() if any(k == 'R' for k, _ in lst)}
            port_starts = {n for n, lst in nl.start_of.items() if any(k == 'P' for k, _ in lst)}
            feed = {}
            fan = self._out_fanin(reg_starts, port_starts)
            for net in nl.po:
                has_reg, ports = fan(net)
                nm = nl.out_port_of.get(net, nl.port_of_net[net])
                base = re.sub(r'\[\d+\]$', '', nm)
                if has_reg:
                    groups.setdefault(('output', base), []).append(nm)
                elif ports:                         # only input ports in the fan-in: a feed-through
                    ins = feed.setdefault(base, [[], set()])
                    ins[0].append(nm)
                    ins[1].update(ports)
            for (d, base), bits in sorted(groups.items()):
                add('INFO', 'io', '%s %s%s %s registers (needs set_%s_delay in the SDC)' % (
                    d, base, ' (%d bits)' % len(bits) if len(bits) > 1 else '',
                    'reaches' if d == 'input' else 'is driven from', d))
            for base, (bits, srcs) in sorted(feed.items()):
                src = sorted(srcs)
                add('INFO', 'io', 'output %s%s is a combinational feed-through of input %s%s (no register; needs '
                    'input and output delays or set_max_delay in the SDC)' % (
                        base, ' (%d bits)' % len(bits) if len(bits) > 1 else '', ', '.join(src[:4]),
                        ' ...' if len(src) > 4 else ''))
        order = {'ERROR': 0, 'WARN': 1, 'INFO': 2}
        F.sort(key=lambda f: (order[f['severity']], f['category'], f['line'] or 0))
        return F, matrix

    def _out_fanin(self, reg_starts, port_starts, keep=9):
        """net -> (a register starts in its fan-in, input-port base names in its fan-in (at most `keep`)).
        One dynamic-programming pass in topological order over the fan-in of all outputs (linear; outputs that
        share logic such as a hub are not walked again); with combinational loops: one walk per output."""
        nl = self.nl
        rel = self.pe.back_cone(list(nl.po))
        order, pos, loops = nl.topo()
        if any(n in rel for n in loops):
            def walk(net):
                cone = self.pe.back_cone([net])
                return bool(cone & reg_starts), {re.sub(r'\[\d+\]$', '', nl.port_of_net[x])
                                                  for x in cone & port_starts}
            return walk
        info = {}
        empty = (False, frozenset())
        for n in sorted(rel, key=pos.__getitem__):
            r = n in reg_starts
            ps = set()
            if n in port_starts:
                ps.add(re.sub(r'\[\d+\]$', '', nl.port_of_net[n]))
            for m, _ in nl.bwd[n]:
                a = info.get(m, empty)
                r = r or a[0]
                ps |= a[1]                  # the smallest `keep` names of a union = those of the parts' smallest
            info[n] = (r, frozenset(sorted(ps)[:keep]) if len(ps) > keep else frozenset(ps))
        return lambda net: (info[net][0], set(info[net][1]))

    def _reg_reach(self):
        """Nets from which some register input is reachable (one backward walk from all register endpoints)."""
        rr = getattr(self, '_rr', None)
        if rr is None:
            nl = self.nl
            seeds = [n for n, lst in nl.end_of.items() if any(r is not None for r, _ in lst)]
            rr = self._rr = self.pe.back_cone(seeds)
        return rr

    def _reaches_reg(self, net):
        """The first register reached forward from net (a lazy walk: stops at the first hit)."""
        nl = self.nl
        seen = {net}
        st = [net]
        while st:
            n = st.pop()
            for r, p in nl.end_of.get(n, ()):
                if r is not None:
                    yield r
                    return
            for o, _ in nl.fwd[n]:
                if o not in seen:
                    seen.add(o)
                    st.append(o)

    def _check_exceptions(self, add, limit):
        nl, cm = self.nl, self.cm
        eps = self.pe.endpoints()
        cone_cache = {}
        groups_pairs = {}
        for rx in self.rexc:
            e = rx.e
            for msg in rx.invalid:
                add('WARN', 'exception', '%s: %s' % (_short(e.text), msg), e.line)
            if (rx.has_from and not (rx.from_regs or rx.from_nets or rx.from_clocks)) or \
                    (rx.has_to and not (rx.to_regs or rx.to_pins or rx.to_nets or rx.to_clocks)):
                add('ERROR', 'exception', '%s: -from/-to resolves to no valid start/end point' % _short(e.text), e.line)
                continue
            cand = []
            if rx.has_to and not rx.to_clocks:
                cand = [x for x in eps if (x[0][0] is not None and (x[0][0] in rx.to_regs or x[0] in rx.to_pins))
                        or set(x[1]) & rx.to_nets]
            elif rx.has_from and not rx.from_clocks:
                seeds = set(rx.from_nets)
                for r in rx.from_regs:
                    seeds.update(n for _, n in nl.regs[r].outs)
                fc = self.pe.fwd_cone(list(seeds))
                cand = [x for x in eps if set(x[1]) & fc]
            elif rx.thr and not rx.has_from and not rx.has_to:
                fc = set()
                for t in rx.thr[0]:
                    fc |= self.pe.fwd_cone([t])
                cand = [x for x in eps if set(x[1]) & fc]
            else:
                cand = eps
            cnt = 0
            cps = set()
            for key, nets, kind in cand:
                ck = tuple(nets)
                if ck not in cone_cache:
                    if len(cone_cache) > 50000:
                        cone_cache.clear()
                    cone_cache[ck] = self.pe.starts_in(self.pe.back_cone(nets))
                cclk = self.end_clocks(key, nets)
                for s, sn in cone_cache[ck]:
                    lclk = self.start_clocks(s, sn)
                    if rx in self.exceptions_for(s, sn, lclk, key, nets, cclk):
                        cnt += 1
                        for a in lclk or {'-'}:
                            for b in cclk or {'-'}:
                                cps.add((a, b))
                        if cnt >= limit:
                            break
            rx.matched = cnt
            rx.clock_pairs = cps
            if cnt == 0:
                add('WARN', 'exception', '%s: matches no structural path (stale or ineffective)' % _short(e.text),
                    e.line)
            else:
                add('INFO', 'exception', '%s: covers %d start/end pairs; clock pairs %s' % (
                    _short(e.text), cnt, sorted(cps)[:4]), e.line)
                if e.kind == 'false' and cps and all(
                        cm.relation(a, b) in ('async-declared', 'exclusive-declared') for a, b in cps
                        if a in cm.clocks and b in cm.clocks) and all(a in cm.clocks and b in cm.clocks for a, b in cps):
                    add('INFO', 'exception', '%s: redundant - already covered by set_clock_groups' % _short(e.text),
                        e.line)
        # MCP setup without hold
        for rx in self.rexc:
            e = rx.e
            if e.kind == 'mcp' and e.setup and not e.hold and (e.value or 0) > 1:
                twin = [r for r in self.rexc if r.e.kind == 'mcp' and r.e.hold and
                        _same_ends(r.e, e)]
                if not twin:
                    add('WARN', 'exception', '%s: setup multicycle %g without matching -hold %g '
                                             '(hold check moves to %g cycles -> likely hold violation)'
                        % (_short(e.text), e.value, e.value - 1, e.value - 1), e.line)


def _same_ends(a, b):
    return list(a.frm) == list(b.frm) and list(a.to) == list(b.to) and \
        [list(x) for x in a.thr] == [list(x) for x in b.thr]


def _short(t, n=110):
    t = ' '.join(t.split())
    return t if len(t) <= n else t[:n - 3] + '...'

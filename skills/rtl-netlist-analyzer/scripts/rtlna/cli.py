"""Command line interface for the RTL / netlist structural timing analyzer."""
import argparse
import fnmatch
import json
import os
import sys
import time
from collections import Counter

from .vparse import parse_files, read_filelist
from .liberty import parse_liberty
from .cells import CellLibrary
from .design import Design, Netlist
from .sdc import SDCReader
from .analysis import ClockModel, Analyzer

VERSION = '1.0.0'


# ----------------------------------------------------------------------------- loading

class Ctx:
    pass


def load(args):
    t0 = time.time()
    ctx = Ctx()
    ctx.warnings = []

    def warn(m):
        ctx.warnings.append(m)
        if args.verbose:
            print('warning:', m, file=sys.stderr)

    files = list(args.files or [])
    incs = list(args.incdir or [])
    defs = {}
    for d in args.define or []:
        k, _, v = d.partition('=')
        defs[k] = v
    for f in args.filelist or []:
        fl, i2, d2 = read_filelist(f)
        files += fl
        incs += i2
        for k, v in d2.items():
            defs.setdefault(k, v)
    if not args.no_synthesis:
        # structure of the synthesized design: drops simulation-only code (`ifndef SYNTHESIS),
        # assertion/coverage macro bodies (e.g. lowRISC prim_assert) and behavioural models
        defs.setdefault('SYNTHESIS', '1')
    if not files:
        raise SystemExit('no Verilog input (give files or -f filelist)')
    for f in files:
        if not os.path.isfile(f):
            raise SystemExit('file not found: %s' % f)
    libcells = {}
    for lp in args.lib or []:
        libcells.update(parse_liberty(lp, use_cache=not args.no_cache))
    lib = CellLibrary(libcells, args.cellmap, warn)
    lib.use_lib_delay = args.delay_model == 'liberty'
    ctx.lib = lib
    ctx.modules = parse_files(files, defs, incs, warn)
    ctx.design = Design(ctx.modules, lib, warn).elaborate(args.top)
    ctx.nl = Netlist(ctx.design)
    ctx.sdc = None
    if args.sdc:
        rd = SDCReader(ctx.nl, warn)
        for p in args.sdc:
            rd.read(p)
        ctx.sdc = rd.sdc
        apply_case_analysis(ctx)
    manual = {}
    for c in args.define_clock or []:
        name, _, nets = c.partition('=')
        manual[name] = nets.split(',') if nets else [name]
    ctx.cm = ClockModel(ctx.nl, ctx.sdc, manual, warn)
    ctx.an = Analyzer(ctx.nl, ctx.cm, ctx.sdc)
    ctx.files = files
    ctx.load_time = time.time() - t0
    return ctx


def apply_case_analysis(ctx):
    nl, sdc = ctx.nl, ctx.sdc
    from .sdc import Resolver
    r = Resolver(nl)
    consts = {}
    for val, objs, _ in sdc.case:
        v = '1' if str(val).strip().lower() in ('1', 'one', 'true', 'rising') else '0'
        for o in objs:
            for n in r.obj_nets(o):
                consts[n] = v
    if not consts:
        return
    nl.const.update(consts)
    kill = set()        # (net, cell) arcs to remove
    for n in consts:
        for o, ci in nl.fwd[n]:
            kill.add((n, ci))
    # constant mux select: also cut the unselected data input
    for ci, c in enumerate(nl.cells):
        if c.info.kind != 'mux' or len(c.info.select_pins) != 1:
            continue
        sp = next(iter(c.info.select_pins))
        sn = c.pins.get(sp, [])
        if len(sn) != 1 or sn[0] not in consts:
            continue
        data = sorted(p for p in c.pins if c.info.pin_dir.get(p) == 'input' and p != sp)
        if len(data) == 2:
            drop = data[0] if consts[sn[0]] == '1' else data[1]
            for n in c.pins[drop]:
                kill.add((n, ci))
    for n, ci in kill:
        nl.fwd[n] = [(o, c) for o, c in nl.fwd[n] if c != ci]
    for o in range(nl.N):
        if nl.bwd[o]:
            nl.bwd[o] = [(p, c) for p, c in nl.bwd[o] if (p, c) not in kill]
    nl._topo = None


# ----------------------------------------------------------------------------- output helpers

def table(rows, cols, headers=None, maxw=60):
    if not rows:
        return '(none)\n'
    headers = headers or cols
    data = []
    for r in rows:
        line = []
        for c in cols:
            v = r.get(c, '')
            if isinstance(v, (list, tuple, set)):
                v = ','.join(str(x) for x in v)
            elif isinstance(v, float):
                v = ('%.3f' % v).rstrip('0').rstrip('.')
            elif v is None:
                v = '-'
            v = str(v)
            if len(v) > maxw:
                v = v[:maxw - 3] + '...'
            line.append(v)
        data.append(line)
    w = [max(len(str(h)), *(len(d[i]) for d in data)) for i, h in enumerate(headers)]
    out = ['  '.join(str(h).ljust(w[i]) for i, h in enumerate(headers)),
           '  '.join('-' * w[i] for i in range(len(headers)))]
    for d in data:
        out.append('  '.join(d[i].ljust(w[i]) for i in range(len(d))))
    return '\n'.join(out) + '\n'


def md_table(rows, cols, headers=None, maxw=80):
    if not rows:
        return '_none_\n'
    headers = headers or cols
    out = ['| ' + ' | '.join(headers) + ' |', '|' + '---|' * len(headers)]
    for r in rows:
        vals = []
        for c in cols:
            v = r.get(c, '')
            if isinstance(v, (list, tuple, set)):
                v = ', '.join(str(x) for x in v)
            elif isinstance(v, float):
                v = ('%.3f' % v).rstrip('0').rstrip('.')
            elif v is None:
                v = '-'
            v = str(v).replace('|', '\\|')
            if len(v) > maxw:
                v = v[:maxw - 3] + '...'
            vals.append(v)
        out.append('| ' + ' | '.join(vals) + ' |')
    return '\n'.join(out) + '\n'


def emit(args, obj, text):
    s = json.dumps(obj, indent=1, default=_jdefault) if args.json else text
    if args.out:
        with open(args.out, 'w') as f:
            f.write(s if s.endswith('\n') else s + '\n')
        print('written: %s' % args.out, file=sys.stderr)
    else:
        sys.stdout.write(s if s.endswith('\n') else s + '\n')


def _jdefault(o):
    if isinstance(o, set):
        return sorted(o)
    return str(o)


# ----------------------------------------------------------------------------- commands

def summary_data(ctx):
    d, nl, cm = ctx.design, ctx.nl, ctx.cm
    kinds = Counter(c.info.kind for c in nl.cells)
    src = Counter(c.info.source for c in nl.cells)
    heur = Counter(c.ctype for c in nl.cells if c.info.source == 'heuristic')
    regkinds = Counter(r.kind for r in nl.regs)
    funcs = Counter(c.info.func for c in nl.cells if c.info.func)
    return dict(
        gate_classes=dict(funcs.most_common()),
        top=d.top, files=len(ctx.files), modules_parsed=len(ctx.modules),
        hier_instances=len(d.hier), leaf_cells=len(nl.cells), nets=nl.N,
        inputs=len(nl.pi), outputs=len(nl.po), cell_kinds=dict(kinds), cell_info_source=dict(src),
        registers=dict(regkinds), clocks=list(cm.order), unclocked_registers=len(cm.unclocked),
        comb_loop_nets=len(ctx.an.pe.loops), liberty_cells=len(ctx.lib.lib),
        heuristic_cell_types=dict(heur.most_common(30)), sdc=bool(ctx.sdc),
        warnings=len(ctx.warnings), load_seconds=round(ctx.load_time, 2),
    )


def cmd_summary(args, ctx):
    s = summary_data(ctx)
    lines = ['Design summary', '==============']
    for k in ('top', 'files', 'modules_parsed', 'hier_instances', 'leaf_cells', 'nets', 'inputs', 'outputs',
              'liberty_cells', 'sdc', 'unclocked_registers', 'comb_loop_nets', 'warnings', 'load_seconds'):
        lines.append('%-22s %s' % (k, s[k]))
    lines.append('%-22s %s' % ('cell kinds', ', '.join('%s=%d' % kv for kv in sorted(s['cell_kinds'].items()))))
    lines.append('%-22s %s' % ('cell info from', ', '.join('%s=%d' % kv for kv in sorted(s['cell_info_source'].items()))))
    if s['gate_classes']:
        lines.append('%-22s %s' % ('gate classes', ', '.join('%s=%d' % kv for kv in s['gate_classes'].items())))
    lines.append('%-22s %s' % ('registers', ', '.join('%s=%d' % kv for kv in sorted(s['registers'].items()))))
    lines.append('%-22s %s' % ('clocks', ', '.join(s['clocks'])))
    if s['heuristic_cell_types']:
        lines.append('\nCell types classified by NAME HEURISTIC (verify, or give --lib / --cellmap):')
        for t, n in s['heuristic_cell_types'].items():
            ci = next(c.info for c in ctx.nl.cells if c.ctype == t)
            lines.append('  %-28s x%-6d kind=%-8s outs=%s clk=%s%s' % (t, n, ci.kind, ','.join(ci.outputs()),
                                                                     ','.join(sorted(ci.clock_pins)),
                                                                     ' class=%s' % ci.func if ci.func else ''))
    if ctx.warnings:
        lines.append('\nWarnings (first 15 of %d):' % len(ctx.warnings))
        lines += ['  ' + w for w in ctx.warnings[:15]]
    emit(args, dict(s, warning_list=ctx.warnings), '\n'.join(lines))


def cmd_hier(args, ctx):
    d = ctx.design
    rows = [dict(instance=h, module=m, depth=h.count('/')) for h, m in d.hier]
    if args.pattern:
        rows = [r for r in rows if fnmatch.fnmatchcase(r['instance'], args.pattern)]
    text = 'top: %s\n' % d.top + '\n'.join('  ' * r['depth'] + '%s (%s)' % (r['instance'].rsplit('/', 1)[-1],
                                                                               r['module']) for r in rows)
    emit(args, dict(top=d.top, instances=rows), text)


def cmd_clocks(args, ctx):
    cm, nl = ctx.cm, ctx.nl
    rows = [cm.summary(n) for n in cm.order if not args.clock or fnmatch.fnmatchcase(n, args.clock)]
    out = {'clocks': rows, 'unclocked': [nl.regs[r].name for r in cm.unclocked],
           'dropped_candidates': cm.dropped}
    text = 'Clocks (latency in delay-model units; stages = cells from clock root)\n'
    text += table(rows, ['name', 'kind', 'source', 'period', 'master', 'sinks', 'icgs', 'muxes', 'inverted_sinks',
                         'min_stages', 'max_stages', 'min_latency', 'max_latency', 'max_skew'],
                  ['clock', 'kind', 'source', 'period', 'master', 'sinks', 'ICG', 'mux', 'inv', 'minStg', 'maxStg',
                   'minLat', 'maxLat', 'skew'])
    for r in rows:
        text += '\n%s: stage histogram %s; leaf drivers %d (max fanout %d); reconvergent nets %d\n' % (
            r['name'], r['stage_histogram'], r['leaf_drivers'], r['max_leaf_fanout'], r['reconvergent_nets'])
    if args.sinks:
        sinks = []
        for name in [r['name'] for r in rows]:
            cd = cm.clocks[name]
            for reg, lst in cm.reg_clocks.items():
                for c, n, lat, st, inv in lst:
                    if c == name:
                        p = cm.path(cd, n)
                        sinks.append(dict(clock=c, register=nl.regs[reg].name, kind=nl.regs[reg].kind,
                                          latency=round(lat, 4), stages=st, edge='fall' if inv else 'rise',
                                          path=['%s(%s)' % (nl.cells[ci].name, nl.cells[ci].ctype)
                                                for _, ci in p if ci is not None]))
        sinks.sort(key=lambda s: (s['clock'], -s['latency']))
        out['sinks'] = sinks
        text += '\nSinks\n' + table(sinks[:args.rows] if args.rows else sinks,
                                    ['clock', 'register', 'kind', 'stages', 'latency', 'edge', 'path'], maxw=90)
    if cm.unclocked:
        text += '\nUnclocked registers (%d): %s\n' % (len(cm.unclocked), ', '.join(out['unclocked'][:20]))
    for k, why in cm.dropped:
        text += 'auto-detect ignored %s: %s\n' % (k, why)
    emit(args, out, text)


def cmd_skew(args, ctx):
    rows, trunc, total = ctx.an.skew_pairs(args.from_, args.to, args.clock, args.rows, args.hold_levels,
                                           args.limit, args.same_clock)
    if args.flag:
        rows = [r for r in rows if args.flag in r['flags']]
    text = 'Launch/capture skew for register pairs with a data path (%d pairs total%s); ' \
           'skew = capture latency - launch latency\n' % (total, ', TRUNCATED' if trunc else '')
    text += table(rows, ['launch', 'capture', 'launch_clock', 'capture_clock', 'launch_latency', 'capture_latency',
                         'skew', 'launch_stages', 'capture_stages', 'common_point', 'data_levels', 'flags',
                         'exceptions'],
                  ['launch', 'capture', 'Lclk', 'Cclk', 'Llat', 'Clat', 'skew', 'Lstg', 'Cstg', 'common point (CPPR)',
                   'lvls', 'flags', 'exceptions'], maxw=48)
    if args.verbose_paths:
        for r in rows:
            text += '\n%s -> %s\n  launch branch : %s\n  capture branch: %s\n' % (
                r['launch'], r['capture'], ' > '.join(r['launch_branch']) or '(at common point)',
                ' > '.join(r['capture_branch']) or '(at common point)')
    emit(args, dict(pairs=rows, total=total, truncated=trunc), text)


def cmd_paths(args, ctx):
    rows = ctx.an.worst_paths(args.rows, args.from_, args.to, args.through, include_async=args.include_async)
    text = 'Deepest data paths (levels = cells on the longest path; delay in delay-model units)\n'
    text += table(rows, ['startpoint', 'endpoint', 'endpoint_type', 'launch_clocks', 'capture_clocks', 'relation',
                         'levels', 'delay', 'exceptions'],
                  ['startpoint', 'endpoint', 'type', 'Lclk', 'Cclk', 'relation', 'lvls', 'delay', 'exceptions'])
    if args.verbose_paths:
        for r in rows:
            text += '\n%s -> %s (%d levels)\n    %s\n' % (r['startpoint'], r['endpoint'], r['levels'],
                                                         '\n    '.join(r['path']) or '(direct)')
    emit(args, dict(paths=rows), text)


def cmd_pairs(args, ctx):
    an = ctx.an
    prs, trunc = an.pairs(args.from_, args.to, args.limit, args.include_async)
    rows = []
    for s, sn, key, nets, kind, dv in prs:
        lclk = an.start_clocks(s, sn)
        cclk = an.end_clocks(key, nets)
        exc = an.exceptions_for(s, sn, lclk, key, nets, cclk) if an.rexc else []
        rows.append(dict(startpoint=an.start_name(s), endpoint=an.end_name(key), endpoint_type=kind,
                         launch_clocks=sorted(lclk), capture_clocks=sorted(cclk),
                         relation=an.relation_of(lclk, cclk), levels=dv[3], delay=round(dv[0], 4),
                         exceptions=an.exc_label(exc)))
    if args.relation:
        rows = [r for r in rows if r['relation'] == args.relation]
    if args.unconstrained:
        rows = [r for r in rows if not r['exceptions']]
    rows.sort(key=lambda r: (-r['levels'], r['endpoint']))
    text = '%d structural start/end pairs%s\n' % (len(rows), ' (TRUNCATED)' if trunc else '')
    text += table(rows[:args.rows] if args.rows else rows,
                  ['startpoint', 'endpoint', 'launch_clocks', 'capture_clocks', 'relation', 'levels', 'exceptions'],
                  ['startpoint', 'endpoint', 'Lclk', 'Cclk', 'relation', 'lvls', 'exceptions'])
    emit(args, dict(pairs=rows, truncated=trunc), text)


def cmd_cdc(args, ctx):
    rows, div, trunc = ctx.an.cdc(args.limit)
    text = 'Clock-domain crossings (capture registers fed from unrelated / async clocks)%s\n' % (
        ' TRUNCATED' if trunc else '')
    text += table(rows, ['capture', 'capture_clock', 'source_clocks', 'n_sources', 'max_levels', 'status',
                         'sync_chain', 'constraints'],
                  ['capture reg', 'Cclk', 'src clks', '#src', 'lvls', 'status', 'sync chain', 'constraints'], maxw=50)
    if div:
        text += '\nDivergence: source registers feeding several crossing captures (reconvergence risk)\n'
        for k, v in sorted(div.items()):
            text += '  %s -> %s\n' % (k, ', '.join(v[:6]))
    emit(args, dict(crossings=rows, divergence=div, truncated=trunc), text)


def cmd_check(args, ctx):
    F, matrix = ctx.an.sdc_check(args.limit)
    if args.severity:
        order = {'ERROR': 0, 'WARN': 1, 'INFO': 2}
        F = [f for f in F if order[f['severity']] <= order[args.severity]]
    text = 'Constraint / structure checks\n'
    text += table(F, ['severity', 'category', 'line', 'message'], ['sev', 'category', 'sdc line', 'message'], maxw=140)
    text += '\nClock-pair path matrix (pairs = structural start/end pairs)\n'
    text += table(matrix, ['launch', 'capture', 'relation', 'pairs', 'false', 'maxmin', 'mcp', 'unconstrained',
                           'max_levels'],
                  ['launch', 'capture', 'relation', 'pairs', 'false', 'max/min', 'mcp', 'no-exc', 'maxLvls'])
    if ctx.an.rexc:
        ex = [dict(line=r.e.line, kind=r.e.kind, matched=r.matched, clock_pairs=sorted(r.clock_pairs)[:4],
                   text=r.e.text) for r in ctx.an.rexc]
        text += '\nPath exceptions\n' + table(ex, ['line', 'kind', 'matched', 'clock_pairs', 'text'], maxw=90)
    else:
        ex = []
    emit(args, dict(findings=F, clock_pairs=matrix, exceptions=ex), text)


def resolve_name(nl, name):
    """net ids for a net/port/pin/register name (glob ok)."""
    ids = set()
    if name in nl.alias:
        ids.add(nl.alias[name])
    if '/' in name:
        c, p = name.rsplit('/', 1)
        if c in nl.cell_index:
            ids |= set(nl.cells[nl.cell_index[c]].pins.get(p, []))
    if name in nl.cell_index:
        c = nl.cells[nl.cell_index[name]]
        ids |= {n for p, ns in c.pins.items() if c.info.pin_dir.get(p) == 'output' for n in ns}
    if not ids and any(ch in name for ch in '*?'):
        ids |= {i for n, i in nl.alias.items() if fnmatch.fnmatchcase(n, name)}
    return ids


def cmd_cone(args, ctx):
    nl, an = ctx.nl, ctx.an
    seeds = resolve_name(nl, args.name)
    if not seeds:
        raise SystemExit('no net/pin/cell matches %s' % args.name)
    pe = an.pe
    if args.dir == 'in':
        cone = pe.back_cone(seeds)
        dist = pe.dist_to(list(seeds), cone)
        items = [dict(point=an.start_name(s), net=nl.name(n), levels=dist[n][3] if n in dist else None,
                      clocks=sorted(an.start_clocks(s, n))) for s, n in pe.starts_in(cone)]
    else:
        cone = pe.fwd_cone(seeds)
        items = []
        for n in cone:
            for key in nl.end_of.get(n, ()):
                items.append(dict(point=an.end_name(key), net=nl.name(n),
                                  clocks=sorted(an.end_clocks(key, [n]))))
        if items:
            for it in items:
                d = pe.dist_to([nl.alias[it['net']]], pe.back_cone([nl.alias[it['net']]]))
                it['levels'] = max((d[s][3] for s in seeds if s in d), default=None)
    items.sort(key=lambda r: (-(r.get('levels') or 0), r['point']))
    cells = sorted({nl.cells[ci].name for n in cone for _, ci in (nl.bwd[n] if args.dir == 'in' else nl.fwd[n])
                    if (args.dir == 'in') or True})
    text = '%s cone of %s: %d nets, %d cells, %d %s\n' % (
        'fan-in' if args.dir == 'in' else 'fan-out', args.name, len(cone), len(cells), len(items),
        'startpoints' if args.dir == 'in' else 'endpoints')
    text += table(items[:args.rows] if args.rows else items, ['point', 'levels', 'clocks', 'net'])
    emit(args, dict(seeds=[nl.name(s) for s in seeds], nets=len(cone), cells=len(cells), points=items), text)


def cmd_export(args, ctx):
    nl, cm = ctx.nl, ctx.cm
    if args.format == 'dot':
        if not args.clock:
            raise SystemExit('export --format dot needs --clock NAME (clock tree)')
        cd = cm.clocks[args.clock]
        lines = ['digraph "%s" {' % args.clock, '  rankdir=LR; node [shape=box,fontsize=9];']
        seen = set()
        if cd.prefix and cd.roots:          # generated clock: dashed source path from the master root
            prev = None
            for pn, pci in cd.prefix:
                if pci is None:
                    node = nl.name(pn)
                    lines.append('  "%s" [shape=ellipse,style=dashed];' % node)
                else:
                    c = nl.cells[pci]
                    node = c.name
                    if node not in seen:
                        seen.add(node)
                        lines.append('  "%s" [label="%s\\n%s",style=dashed];' % (node, node, c.ctype))
                if prev is not None and prev != node:
                    lines.append('  "%s" -> "%s" [style=dashed];' % (prev, node))
                prev = node
            if prev is not None and prev != nl.name(cd.roots[0]):
                lines.append('  "%s" -> "%s" [style=dashed];' % (prev, nl.name(cd.roots[0])))
        for n, t in cd.tree.items():
            if t[2] is None:
                lines.append('  "%s" [shape=ellipse,style=filled,fillcolor=lightblue];' % nl.name(n))
                continue
            c = nl.cells[t[3]]
            color = {'icg': 'orange', 'mux': 'yellow', 'inv': 'pink'}.get(c.info.kind, 'white')
            if c.name not in seen:
                seen.add(c.name)
                lines.append('  "%s" [label="%s\\n%s",style=filled,fillcolor=%s];' % (c.name, c.name, c.ctype, color))
            prev = t[2]
            pt = cd.tree[prev]
            src = nl.name(prev) if pt[2] is None else nl.cells[pt[3]].name
            lines.append('  "%s" -> "%s";' % (src, c.name))
            for reg, pin in nl.clkpin_loads.get(n, ()):
                r = nl.regs[reg]
                if r.kind == 'icg':
                    continue
                lines.append('  "%s" [shape=box3d,fillcolor=palegreen,style=filled];' % r.name)
                lines.append('  "%s" -> "%s" [label="%s"];' % (c.name, r.name, pin))
        for r in cd.roots:
            for reg, pin in nl.clkpin_loads.get(r, ()):
                lines.append('  "%s" -> "%s" [label="%s"];' % (nl.name(r), nl.regs[reg].name, pin))
        lines.append('}')
        text = '\n'.join(lines)
        obj = {'dot': text}
        args.json = False
        emit(args, obj, text)
        return
    data = dict(
        top=ctx.design.top,
        ports=[dict(name=n, dir=d, bits=b) for n, d, b, _ in nl.ports],
        cells=[dict(name=c.name, type=c.ctype, kind=c.info.kind,
                    pins={p: [nl.name(x) for x in ns] for p, ns in c.pins.items()},
                    dirs={p: c.info.pin_dir.get(p) for p in c.pins}) for c in nl.cells],
        registers=[dict(name=r.name, kind=r.kind, clocks=cm.clocks_of(r.idx)) for r in nl.regs],
        clocks=[cm.summary(n) for n in cm.order],
    )
    args.json = True
    emit(args, data, '')


def cmd_report(args, ctx):
    an, cm, nl = ctx.an, ctx.cm, ctx.nl
    s = summary_data(ctx)
    md = ['# Structural timing report: `%s`' % s['top'], '',
          '_Generated by rtlna %s. Latencies/delays are in delay-model units (%s); stages/levels are cell '
          'counts. This is a structural analysis, not sign-off STA._' % (
              VERSION, 'Liberty table averages' if args.delay_model == 'liberty' else
              'cellmap delays' if ctx.lib.delays or ctx.lib.delay_globs else '1 per cell'), '',
          '## 1. Design summary', '']
    md.append(md_table([dict(k=k, v=s[k]) for k in ('files', 'modules_parsed', 'hier_instances', 'leaf_cells', 'nets',
                                                    'inputs', 'outputs', 'liberty_cells', 'unclocked_registers',
                                                    'comb_loop_nets', 'warnings')], ['k', 'v'], ['item', 'value']))
    md.append('Cell kinds: ' + ', '.join('%s=%d' % kv for kv in sorted(s['cell_kinds'].items())) + '  ')
    md.append('Registers: ' + ', '.join('%s=%d' % kv for kv in sorted(s['registers'].items())) + '\n')
    if s['heuristic_cell_types']:
        md.append('> Cell types classified by name heuristics (verify): ' +
                  ', '.join('`%s`' % t for t in list(s['heuristic_cell_types'])[:20]) + '\n')
    md += ['## 2. Clocks', '']
    rows = [cm.summary(n) for n in cm.order]
    md.append(md_table(rows, ['name', 'kind', 'source', 'period', 'master', 'sinks', 'icgs', 'muxes', 'inverted_sinks',
                              'min_stages', 'max_stages', 'min_latency', 'max_latency', 'max_skew'],
                       ['clock', 'kind', 'source', 'period', 'master', 'sinks', 'ICG', 'mux', 'inv', 'min stg',
                        'max stg', 'min lat', 'max lat', 'tree skew']))
    F, matrix = an.sdc_check(args.limit)
    md += ['## 3. Clock-pair path matrix', '']
    md.append(md_table(matrix, ['launch', 'capture', 'relation', 'pairs', 'false', 'maxmin', 'mcp', 'unconstrained',
                                'max_levels'],
                       ['launch', 'capture', 'relation', 'pairs', 'false', 'max/min', 'mcp', 'no exception',
                        'max levels']))
    md += ['## 4. Constraint and structure findings', '']
    md.append(md_table([f for f in F if f['severity'] != 'INFO'][:200], ['severity', 'category', 'line', 'message'],
                       ['sev', 'category', 'SDC line', 'message'], maxw=200))
    info = [f for f in F if f['severity'] == 'INFO']
    if info:
        md.append('<details><summary>%d informational items</summary>\n\n' % len(info) +
                  md_table(info, ['category', 'line', 'message'], maxw=200) + '\n</details>\n')
    md += ['## 5. Deepest data paths (top %d)' % args.rows, '']
    wp = an.worst_paths(args.rows)
    md.append(md_table(wp, ['startpoint', 'endpoint', 'launch_clocks', 'capture_clocks', 'relation', 'levels', 'delay',
                            'exceptions'],
                       ['start', 'end', 'L clk', 'C clk', 'relation', 'levels', 'delay', 'exceptions']))
    md += ['## 6. Clock skew on connected register pairs (top %d by |skew|)' % args.rows, '']
    sk, trunc, total = an.skew_pairs(top=args.rows, hold_levels=args.hold_levels, limit=args.limit)
    md.append('%d launch/capture pairs analysed%s. skew = capture latency - launch latency '
              '(positive helps setup, hurts hold).\n' % (total, ' (truncated)' if trunc else ''))
    md.append(md_table(sk, ['launch', 'capture', 'launch_clock', 'capture_clock', 'launch_latency', 'capture_latency',
                            'skew', 'common_point', 'data_levels', 'flags'],
                       ['launch', 'capture', 'L clk', 'C clk', 'L lat', 'C lat', 'skew', 'common point', 'data lvls',
                        'flags']))
    md += ['## 7. Clock-domain crossings', '']
    cd, div, _ = an.cdc(args.limit)
    md.append(md_table(cd, ['capture', 'capture_clock', 'source_clocks', 'n_sources', 'max_levels', 'status',
                            'constraints'],
                       ['capture reg', 'clock', 'source clocks', '#src', 'levels', 'status', 'constraints']))
    if div:
        md.append('Divergent sources: ' + '; '.join('`%s` -> %d captures' % (k, len(v)) for k, v in div.items()))
    text = '\n'.join(md) + '\n'
    obj = dict(summary=s, clocks=rows, clock_pairs=matrix, findings=F, worst_paths=wp, skew=sk, cdc=cd)
    emit(args, obj, text)


# ----------------------------------------------------------------------------- argparse

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    g = common.add_argument_group('design inputs')
    g.add_argument('files', nargs='*', help='Verilog/SystemVerilog RTL or gate-level netlist files (.v/.sv/.gz)')
    g.add_argument('-f', '--filelist', action='append', help='simulator-style file list (.f)')
    g.add_argument('--top', help='top module (default: auto)')
    g.add_argument('-I', '--incdir', action='append', help='include directory')
    g.add_argument('-D', '--define', action='append', help='macro define NAME[=VALUE]')
    g.add_argument('--no-synthesis', action='store_true',
                   help='do not define SYNTHESIS (defined by default, as a synthesis tool would)')
    g.add_argument('--lib', action='append', help='Liberty file (.lib/.lib.gz) for cell function/pins')
    g.add_argument('--cellmap', help='JSON cell map overriding cell kinds/pins/delays')
    g.add_argument('--sdc', action='append', help='SDC constraint file(s), read in order')
    g.add_argument('--define-clock', action='append', metavar='NAME=NET[,NET]',
                   help='manual clock definition (used when no SDC clocks); repeatable')
    g.add_argument('--delay-model', choices=('unit', 'liberty'), default='unit',
                   help='cell delay for latency/depth: unit (1/cell, default) or liberty table averages')
    g.add_argument('--no-cache', action='store_true', help='do not cache parsed Liberty')
    o = common.add_argument_group('output')
    o.add_argument('--json', action='store_true', help='JSON output')
    o.add_argument('-o', '--out', help='write output to file')
    o.add_argument('-v', '--verbose', action='store_true', help='print parse/elaboration warnings to stderr')
    o.add_argument('--limit', type=int, default=200000, help='max start/end pairs enumerated (default 200000)')

    p = argparse.ArgumentParser(prog='rtlna', description='RTL / gate-level netlist structural timing analyzer: '
                                'clock trees & skew, data paths, SDC constraint coverage, CDC.')
    p.add_argument('--version', action='version', version='rtlna ' + VERSION)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('summary', parents=[common], help='design statistics and cell classification')
    s = sub.add_parser('hier', parents=[common], help='instance hierarchy')
    s.add_argument('--pattern')
    s = sub.add_parser('clocks', parents=[common], help='clock trees: sinks, stages, latency, ICG/mux, skew')
    s.add_argument('--clock', dest='clock_filter')
    s.add_argument('--sinks', action='store_true', help='list every sink with its clock path')
    s.add_argument('-n', '--rows', type=int, default=0, help='max rows (0 = all)')
    s = sub.add_parser('skew', parents=[common], help='launch/capture clock skew for connected register pairs')
    s.add_argument('--from', dest='from_', help='startpoint glob')
    s.add_argument('--to', help='endpoint glob')
    s.add_argument('--clock', dest='clock_filter')
    s.add_argument('-n', '--rows', type=int, default=50, help='max rows (0 = all)')
    s.add_argument('--hold-levels', type=int, default=2, help='data levels <= N with positive skew => HOLD-RISK')
    s.add_argument('--same-clock', action='store_true', help='only same/synchronous clock pairs')
    s.add_argument('--flag', help='only rows with this flag (HOLD-RISK, SETUP-SKEW, HALF-CYCLE, CDC, ICG-DIFF)')
    s.add_argument('--verbose-paths', action='store_true', help='print divergent clock branches')
    s = sub.add_parser('paths', parents=[common], help='deepest data paths with clocks and SDC exceptions')
    s.add_argument('--from', dest='from_')
    s.add_argument('--to')
    s.add_argument('--through', action='append', help='net or cell/pin glob that the path must pass')
    s.add_argument('-n', '--rows', type=int, default=20, help='max rows (0 = all)')
    s.add_argument('--include-async', action='store_true', help='include async reset/set endpoints')
    s.add_argument('--verbose-paths', action='store_true', help='print cells along each path')
    s = sub.add_parser('pairs', parents=[common], help='all structural start/end pairs (constraint path analysis)')
    s.add_argument('--from', dest='from_')
    s.add_argument('--to')
    s.add_argument('--relation', choices=('same', 'sync', 'unrelated', 'async-declared', 'exclusive-declared',
                                          'unclocked'))
    s.add_argument('--unconstrained', action='store_true', help='only pairs without any path exception')
    s.add_argument('--include-async', action='store_true')
    s.add_argument('-n', '--rows', type=int, default=100, help='max rows (0 = all)')
    s = sub.add_parser('cdc', parents=[common], help='clock-domain crossings and synchronizer detection')
    s = sub.add_parser('check', parents=[common], help='SDC consistency + coverage checks')
    s.add_argument('--severity', choices=('ERROR', 'WARN', 'INFO'))
    s = sub.add_parser('cone', parents=[common], help='fan-in / fan-out cone of a net, pin or cell')
    s.add_argument('--of', dest='name', required=True, help='net, port, cell/pin or register name (glob ok)')
    s.add_argument('--dir', choices=('in', 'out'), default='in')
    s.add_argument('-n', '--rows', type=int, default=50, help='max rows (0 = all)')
    s = sub.add_parser('export', parents=[common], help='export netlist JSON or clock-tree DOT')
    s.add_argument('--format', choices=('json', 'dot'), default='json')
    s.add_argument('--clock', dest='clock_filter')
    s = sub.add_parser('report', parents=[common], help='full Markdown report (all analyses)')
    s.add_argument('-n', '--rows', type=int, default=25, help='max rows (0 = all)')
    s.add_argument('--hold-levels', type=int, default=2)
    return p


def main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    args.clock = getattr(args, 'clock_filter', None)
    ctx = load(args)
    {'summary': cmd_summary, 'hier': cmd_hier, 'clocks': cmd_clocks, 'skew': cmd_skew, 'paths': cmd_paths,
     'pairs': cmd_pairs, 'cdc': cmd_cdc, 'check': cmd_check, 'cone': cmd_cone, 'export': cmd_export,
     'report': cmd_report}[args.cmd](args, ctx)


if __name__ == '__main__':
    main()

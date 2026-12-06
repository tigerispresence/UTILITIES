"""Command line interface for the RTL / netlist structural timing analyzer."""
import argparse
import fnmatch
import json
import os
import re
import sys
import time
from collections import Counter

from .vparse import read_filelist
from . import vparse as vparse_mod
from .frontend import parse_design, split_prefix, VHDL_EXT, VERILOG_EXT
from . import design as design_mod
from .liberty import parse_liberty
from .cells import CellLibrary
from .design import Design, Netlist
from .sdc import SDCReader
from .analysis import ClockModel, Analyzer

VERSION = '1.4.0'


# ----------------------------------------------------------------------------- loading

class Ctx:
    pass


def load(args):
    t0 = time.time()
    roots = list(args.allow_root or [])
    if any(not r.strip() for r in roots):
        raise SystemExit('--allow-root needs a directory (an empty value would allow everything)')
    env = os.environ.get('RTLNA_ALLOWED_DIRS')
    if env is not None:
        ev = [d for d in env.split(os.pathsep) if d.strip()]
        if not ev:
            raise SystemExit('RTLNA_ALLOWED_DIRS is set but names no directory; unset it or give a directory')
        roots += ev
    vparse_mod.ALLOWED_ROOTS[:] = [os.path.realpath(os.path.expanduser(r)) for r in roots]
    if roots:
        args.no_cache = True         # the Liberty cache lives outside the allowed directories
    if args.out:
        vparse_mod.check_allowed(args.out if os.path.isabs(args.out) else os.path.join('.', args.out))
        if os.path.lexists(args.out) and (os.path.isfile(args.out) or os.path.islink(args.out)) and not args.force:
            raise SystemExit('%s exists: give --force to overwrite it, or another -o path' % args.out)
        if os.path.exists(args.out) and not os.path.isfile(args.out) and not os.path.isdir(args.out) and \
                os.path.realpath(args.out) not in ('/dev/null', '/dev/stdout', '/dev/stderr'):
            raise SystemExit('cannot write %s: not a regular file (a FIFO, socket or device); give another -o path'
                             % args.out)
    for extra in list(args.sdc or []) + list(args.lib or []) + ([args.cellmap] if args.cellmap else []):
        vparse_mod.check_allowed(extra)
    ctx = Ctx()
    ctx.warnings = []

    seen_w = set()

    def warn(m):
        if m in seen_w:             # the same message from several elaboration passes: once
            return
        seen_w.add(m)
        ctx.warnings.append(m)
        if args.verbose:
            print('warning:', m, file=sys.stderr)

    def warn_always(m):
        if m not in seen_w:
            warn(m)
            if not args.verbose:
                print('warning:', m, file=sys.stderr)
    ctx.warn_always = warn_always

    files = [f for f in args.files or [] if not f.lower().endswith('.f')]
    incs = list(args.incdir or [])
    defs = {}
    for d in args.define or []:
        k, _, v = d.partition('=')
        defs[k] = v
    seen_lists = set()
    for f in list(args.filelist or []) + [f for f in args.files or [] if f.lower().endswith('.f')]:
        vparse_mod.check_allowed(f)
        if not os.path.isfile(f):
            raise SystemExit('file list not found: %s%s' % (f, ' (a $VAR in the path is expanded only with '
                                                                '--expand-env)' if '$' in f else ''))
        try:
            fl, i2, d2 = read_filelist(f, seen_lists, expand_env=args.expand_env)
        except OSError as e:
            fn = vparse_mod.shown(getattr(e, 'filename', None) or '')
            raise SystemExit('file list %s: cannot read %s%s' % (f, os.path.basename(fn) or 'an entry',
                                                                 ' (a $VAR is expanded only with --expand-env)'
                                                                 if '$' in fn else ''))
        except ValueError as e:
            raise SystemExit('file list %s: %s' % (f, e))
        files += fl
        incs += i2
        for k, v in d2.items():
            defs.setdefault(k, v)
    if not args.no_synthesis:
        # structure of the synthesized design: drops simulation-only code (`ifndef SYNTHESIS),
        # assertion/coverage macro bodies (e.g. lowRISC prim_assert) and behavioural models
        defs.setdefault('SYNTHESIS', '1')
    if not files:
        raise SystemExit('no RTL input (give Verilog/SystemVerilog/VHDL files or -f filelist)')
    uniq, seen_files = [], set()
    for f in files:                     # the same file listed twice is read once
        path, forced = split_prefix(f)
        key = (os.path.realpath(path), forced)
        if key not in seen_files:
            seen_files.add(key)
            uniq.append(f)
    if len(uniq) < len(files):
        warn('input: %d duplicate file entries ignored' % (len(files) - len(uniq)))
    files = uniq
    for f in files:
        path, forced = split_prefix(f)
        vparse_mod.check_allowed(path)
        if os.path.isdir(path):
            raise SystemExit('%s is a directory: give the RTL files (or a -f file list)' % vparse_mod.shown(f))
        if not os.path.isfile(path):
            fs = vparse_mod.shown(f)
            raise SystemExit('file not found: %s%s' % (fs, ' (a $VAR in a file list is expanded only with '
                                                            '--expand-env)' if '$' in fs and not args.expand_env
                                                       else ''))
        low = path.lower()
        if not (forced or args.lang) and not low.endswith(VHDL_EXT + VERILOG_EXT):
            print('warning: input: %s has no Verilog/VHDL extension (.v .sv .vh .svh .vg .vhd .vhdl); read as '
                  'Verilog - use --lang vhdl or vhdl:%s if it is VHDL' % (f, f), file=sys.stderr)
    arch = {}
    for a in args.arch or []:
        e, _, n = a.rpartition('=')
        arch[(e or '*').lower()] = n
    gens = {}
    for g in args.generic or []:
        k, sep, v = g.partition('=')
        if not sep:
            raise SystemExit('-G/--generic needs NAME=VALUE (got %r)' % g)
        gens[k.strip()] = v.strip()
    design_mod.ARRAY_BITS[0] = args.max_array_bits
    size = 0
    for f in files:
        try:
            size += os.path.getsize(split_prefix(f)[0])
        except OSError:
            pass
    # one wall-clock budget for the whole run (Liberty, parsing, elaboration, SDC, analysis, export): 8 s by default
    tsize = size
    for f in args.sdc or []:            # SDC text takes time too
        try:
            tsize += os.path.getsize(f)
        except OSError:
            pass
    time_limit = args.time_limit or DEFAULT_TIME_LIMIT        # the default does not grow with the input
    time_limit = min(time_limit, MAX_TIME_LIMIT)
    TIME_LIMIT[0] = time_limit
    vparse_mod.DEADLINE[0] = t0 + time_limit
    _arm_alarm(t0 + time_limit - time.time())          # before anything is parsed (Liberty, cell map, HDL, SDC)
    libcells = {}
    for lp in args.lib or []:
        libcells.update(parse_liberty(lp, use_cache=not args.no_cache))
    lib = CellLibrary(libcells, args.cellmap, warn)
    lib.use_lib_delay = args.delay_model == 'liberty'
    ctx.lib = lib
    try:
        ctx.modules = parse_design(files, defs, incs, warn, args.lang, arch)
    except vparse_mod.InputBudget as e:
        raise SystemExit('parsing stopped: %s' % e)
    except ValueError as e:
        raise SystemExit('input rejected: %s' % e)
    except RecursionError:
        raise SystemExit('parsing stopped: input nested too deeply')
    if not ctx.modules:
        hint = ''
        for f in files:
            try:
                with open(split_prefix(f)[0], 'rb') as fh:
                    if any(c > 127 for c in fh.read(1 << 20)):
                        hint = ' (%s contains non-ASCII characters: identifiers must be ASCII; is it Latin-1/UTF-8 ' \
                               'text with accented names, or not an HDL file?)' % os.path.basename(f)
                        break
            except OSError:
                pass
        raise SystemExit('no module/entity found in the input files' + hint)
    d = Design(ctx.modules, lib, warn)
    d.time_limit = time_limit
    d.start_time = t0
    d.max_cells = max(d.max_cells, size // 20)            # per-design budgets scale with the input size
    d.max_pins = max(d.max_pins, size * 2)
    d.max_insts = max(d.max_insts, size // 50)
    d.max_netbits = max(d.max_netbits, size * 2)
    if getattr(args, 'cmd', None) == 'export' and getattr(args, 'format', None) == 'schematic':
        from .schematic import Builder
        d.schem = Builder(d)
        d.schem.max_cells = max(1000, args.max_cells * 2)     # collected before --instance/--depth filtering
    try:
        ctx.design = d.elaborate(args.top, gens)
    except design_mod.ElabBudget as e:
        raise SystemExit('elaboration stopped: %s' % e)
    except RecursionError:
        raise SystemExit('elaboration stopped: design nesting too deep (recursive instantiation or expression)')
    ctx.nl = Netlist(ctx.design)
    und = ctx.nl.undriven()
    ctx.undriven = und
    if und:
        grp = bus_ranges(und)
        warn('undriven: %d internal net bit(s) are read but never driven (not a port): %s%s' % (
            len(und), ', '.join(grp[:12]), ' ...' if len(grp) > 12 else ''))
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
    ctx.doubt = doubtful(ctx.warnings)
    if ctx.doubt:
        print('warning: results may be wrong: %s%s' % (
            doubt_text(ctx.doubt),
            '' if args.verbose else ' (run with -v to list the warnings)'), file=sys.stderr)
    return ctx


def bus_ranges(names):
    """['a[3]', 'a[2]', 'b'] -> ['a[3:2]', 'b'] (bits of one base name in contiguous runs)."""
    by, order = {}, []
    for n in names:
        m = re.match(r'^(.*)\[(-?\d+)\]$', n)
        base, idx = (m.group(1), int(m.group(2))) if m else (n, None)
        if base not in by:
            by[base] = []
            order.append(base)
        by[base].append(idx)
    out = []
    for base in order:
        idx = by[base]
        if None in idx:
            out.append(base)
        ints = sorted(i for i in idx if i is not None)
        k = 0
        while k < len(ints):
            j = k
            while j + 1 < len(ints) and ints[j + 1] == ints[j] + 1:
                j += 1
            out.append('%s[%d]' % (base, ints[k]) if j == k else '%s[%d:%d]' % (base, ints[j], ints[k]))
            k = j + 1
    return out


# warning categories after which counts / widths / connections can be wrong (shown without -v)
_DOUBT = (('range: ', 'unresolved widths'), ('type: cannot resolve', 'unresolved types'),
          ('array: cannot evaluate', 'unresolved array sizes'), ('struct: ', 'unresolved selections'),
          ('param: cannot use -G', 'refused -G values'), ('undriven: ', 'undriven nets'),
          ('blackbox: ', 'undefined modules/entities'), ('package: ', 'missing packages'),
          ('param: ', 'parameter problems'),
          ('elab: ', 'elaboration errors'), ('loop: ', 'loops connected conservatively'))


def doubtful(warnings):
    out = {}
    names = {}
    for w in warnings:
        for pre, label in _DOUBT:
            if w.startswith(pre):
                if pre == 'param: ' and 'has no default' not in w and 'cannot evaluate' not in w:
                    break
                if pre == 'undriven: ':
                    m = re.match(r'undriven: (\d+)', w)
                    out[label] = out.get(label, 0) + (int(m.group(1)) if m else 1)
                else:
                    out[label] = out.get(label, 0) + 1
                if pre in ('blackbox: ', 'package: '):          # name them: the fix is to give that file
                    m = re.match(r'(?:blackbox: module/entity|package:) (\S+)', w)
                    if m:
                        names.setdefault(label, []).append(m.group(1))
                break
    DOUBT_NAMES.clear()
    DOUBT_NAMES.update(names)
    return out


DOUBT_NAMES = {}


def doubt_text(d):
    """'label count (names)' parts of the results-may-be-wrong line."""
    out = []
    for k, v in d.items():
        ns = DOUBT_NAMES.get(k)
        out.append('%s %d' % (k, v) + (' (%s%s)' % (', '.join(ns[:5]), ', ...' if len(ns) > 5 else '') if ns else ''))
    return '; '.join(out)


TIME_LIMIT = [None]


class Deadline(BaseException):
    """--time-limit reached (raised by SIGALRM anywhere; BaseException so no `except Exception` swallows it)."""


def _on_alarm(signum, frame):
    raise Deadline()


def _arm_alarm(seconds):
    """Hard stop for the whole run - parsing, elaboration, SDC, analysis, export - where SIGALRM exists."""
    try:
        import signal
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, max(0.05, seconds))
    except (ImportError, AttributeError, ValueError, OSError):
        pass             # no SIGALRM (Windows) or not the main thread: the cooperative checks remain


def _disarm_alarm():
    try:
        import signal
        signal.setitimer(signal.ITIMER_REAL, 0)
    except (ImportError, AttributeError, ValueError, OSError):
        pass


def resolve_clock(pat, ctx, single=True):
    """--clock NAME / GLOB -> the clock name (exact, else case-insensitive); error with the list of clocks when
    nothing matches (or, for commands that need one clock, when a glob matches several)."""
    names = list(ctx.cm.order)
    if pat in names:
        return pat
    if any(c in pat for c in '*?['):
        hits = [n for n in names if fnmatch.fnmatchcase(n, pat)] or \
            [n for n in names if fnmatch.fnmatchcase(n.lower(), pat.lower())]
    else:
        hits = [n for n in names if n.lower() == pat.lower()]
    if not hits:
        raise SystemExit('unknown clock %r; clocks in this design: %s' % (pat, ', '.join(names[:30]) or '(none)'))
    if single and len(hits) > 1:
        raise SystemExit('--clock %r matches several clocks (%s); give one name' % (pat, ', '.join(hits[:10])))
    if len(hits) == 1:
        return hits[0]
    return pat if hits == [n for n in names if fnmatch.fnmatchcase(n, pat)] else '|'.join(hits)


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
    if args.json:       # streamed: a large JSON document is never held as one string
        chunks = _JSON_ENC.iterencode(obj)
        parts = _chain_nl(chunks)
    else:
        parts = [text if text.endswith('\n') else text + '\n']
    if args.out:
        write_out(args.out, parts, getattr(args, 'force', False))
        print('written: %s' % args.out, file=sys.stderr)
    else:
        w = sys.stdout.write
        for x in parts:
            w(x)


def _chain_nl(chunks):
    buf = []
    size = 0
    for c in chunks:
        buf.append(c)
        size += len(c)
        if size > 1 << 16:
            yield ''.join(buf)
            buf, size = [], 0
    buf.append('\n')
    yield ''.join(buf)


def write_out(path, data, force=False):
    """Write -o: refuse an existing file unless --force; never follow a symlink at the target; write a temp file
    in the target directory and rename it (no partial file, and a link swapped in during the run is replaced,
    not followed)."""
    d = os.path.dirname(os.path.abspath(path))
    if os.path.isdir(path):
        raise SystemExit('cannot write %s: it is a directory' % path)
    if os.path.exists(path) and not os.path.isfile(path) and not os.path.islink(path):
        if os.path.realpath(path) in ('/dev/null', '/dev/stdout', '/dev/stderr') or path in (os.devnull,):
            vparse_mod.check_allowed(path)
            with open(path, 'w') as f:      # the null device / standard output: written as it is
                for x in ([data] if isinstance(data, str) else data):
                    f.write(x)
            return
        raise SystemExit('cannot write %s: not a regular file (a FIFO, socket or device); give another -o path'
                         % path)
    if os.path.lexists(path) and not force:
        raise SystemExit('%s exists: give --force to overwrite it, or another -o path' % path)
    vparse_mod.check_allowed(path if os.path.isabs(path) else os.path.join('.', path))
    if not os.path.isdir(d):
        raise SystemExit('cannot write %s: directory %s does not exist' % (path, os.path.dirname(path) or '.'))
    tmp = os.path.join(d, '.%s.%d.tmp' % (os.path.basename(path), os.getpid()))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(tmp, flags, 0o644)
    try:
        with os.fdopen(fd, 'w') as f:
            for x in ([data] if isinstance(data, str) else data):
                f.write(x)
        if os.path.lexists(path) and not force:
            raise SystemExit('%s appeared during the run: not overwritten (give --force)' % path)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _jdefault(o):
    if isinstance(o, set):
        return sorted(o)
    return str(o)


_JSON_ENC = json.JSONEncoder(indent=1, default=_jdefault)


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
        undriven_nets=len(getattr(ctx, 'undriven', ())),
        results_may_be_wrong=dict(getattr(ctx, 'doubt', {}) or {}),
        results_may_be_wrong_names={k: list(v) for k, v in DOUBT_NAMES.items()},
    )


def cmd_summary(args, ctx):
    s = summary_data(ctx)
    lines = ['Design summary', '==============']
    for k in ('top', 'files', 'modules_parsed', 'hier_instances', 'leaf_cells', 'nets', 'inputs', 'outputs',
              'liberty_cells', 'sdc', 'unclocked_registers', 'comb_loop_nets', 'undriven_nets', 'warnings',
              'load_seconds'):
        lines.append('%-22s %s' % (k, s[k]))
    if s['results_may_be_wrong']:
        lines.append('%-22s %s' % ('RESULTS MAY BE WRONG', doubt_text(s['results_may_be_wrong'])))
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
        n = len(ctx.warnings)
        lines.append('\nWarnings (%s):' % (n if n <= 15 else 'first 15 of %d' % n))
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
    rows = [cm.summary(n) for n in cm.order if not args.clock or n in args.clock.split('|') or
            fnmatch.fnmatchcase(n, args.clock)]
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
    if not (args.json or args.relation or args.unconstrained) and args.rows:
        # text table of the first rows only: order the pairs first, build the rows that are shown
        total = len(prs)
        prs.sort(key=lambda x: (-x[5][3], an.end_name(x[2])))
        prs = prs[:args.rows]
    else:
        total = None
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
    text = '%d structural start/end pairs%s\n' % (total if total is not None else len(rows),
                                                  ' (TRUNCATED)' if trunc else '')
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
    if ctx.sdc is None and ctx.nl.pi:
        text += ('\nnote: input ports are checked only with an SDC that gives them `set_input_delay -clock C` '
                 '(for an asynchronous input: a virtual clock, `create_clock -name async_vclk -period 10`); '
                 'here only register-to-register crossings are listed\n')
    if div:
        text += '\nDivergence: source registers feeding several crossing captures (reconvergence risk)\n'
        for k, v in sorted(div.items()):
            text += '  %s -> %s\n' % (k, ', '.join(v[:6]))
    emit(args, dict(crossings=rows, divergence=div, truncated=trunc), text)


def resets_data(ctx):
    """Reset nets of all registers: async (R / clear / preset pins) and synchronous (first `if` of a clocked
    RTL block on one reset-named signal).  -> list of rows sorted by flop count."""
    nl, d, cm = ctx.nl, ctx.design, ctx.cm
    pol = {}
    for b, ps in d.reset_pol.items():
        i = nl.alias.get(b)
        if i is not None:
            pol.setdefault(i, set()).update(ps)
    rows = {}
    pis = set(nl.pi)

    def row(net, typ):
        r = rows.get((net, typ))
        if r is None:
            r = rows[(net, typ)] = dict(reset=nl.net_names[net], type=typ, active=set(), flops=0, clocks=set(),
                                        driver=_driver_of(nl, net, pis), examples=[], net=net)
        return r

    for reg in nl.regs:
        if reg.kind not in ('flop', 'latch'):
            continue
        clks = {c for c, *_ in cm.reg_clocks.get(reg.idx, [])}
        for p, n in reg.async_:
            info = nl.cells[reg.cell].info
            if info.source == 'rtl':
                act = pol.get(n, {'?'})
                typ = 'async'
            else:            # library / heuristic cell: polarity from the pin name (RN, CDN, SN, RB ... low)
                act = {'low?' if re.search(r'(N|B|_L)$', p) else 'high?'}
                typ = 'async-set' if re.match(r'(S|SET|PRE|SD)', p, re.I) else 'async'
            if n in nl.const:            # tied to a constant: never asserted (or always asserted)
                lv = {a.rstrip('?') for a in act}
                cv = str(nl.const[n])
                on = (lv == {'high'} and cv == '1') or (lv == {'low'} and cv == '0')
                typ = '%s (tied %s)' % (typ, 'ACTIVE' if on else 'inactive' if lv <= {'high', 'low'} and lv
                                        else 'constant')
            r = row(n, typ)
            r['active'] |= act
            r['flops'] += 1
            r['clocks'] |= clks
            if len(r['examples']) < 3:
                r['examples'].append(reg.name)
        sr = d.sync_resets.get(nl.cells[reg.cell].name)
        if sr is not None and sr[0] in nl.alias:
            sn = nl.alias[sr[0]]
            typ = 'sync'
            if sn in nl.const:
                on = (sr[1] == 'high') == (str(nl.const[sn]) == '1')
                typ = 'sync (tied %s)' % ('ACTIVE' if on else 'inactive')
            r = row(sn, typ)
            r['active'].add(sr[1])
            r['flops'] += 1
            r['clocks'] |= clks
            if len(r['examples']) < 3:
                r['examples'].append(reg.name)
    out = []
    for k, r in enumerate(sorted(rows.values(), key=lambda r: -r['flops'])):
        net = r.pop('net')
        r['sources'] = _reset_sources(ctx, net, pis) if k < 200 and r['driver'].startswith('logic') else ''
    for r in rows.values():
        a = sorted(r['active'])
        r['active'] = a[0] if len(a) == 1 else ('mixed (%s)' % ', '.join(a))
        r['clocks'] = ', '.join(sorted(r['clocks'])) or '-'
        r['examples'] = ', '.join(r['examples'])
        out.append(r)
    out.sort(key=lambda r: (-r['flops'], r['reset'], r['type']))
    return out


def _reset_sources(ctx, net, pis, limit=6):
    """Ports and registers in the fan-in of an internally generated reset (bounded walk)."""
    nl = ctx.nl
    seen, todo, out = {net}, [net], []
    while todo and len(seen) < 4096:
        n = todo.pop()
        hit = None
        if n != net and n in pis:
            hit = '%s (port)' % nl.port_of_net.get(n, nl.net_names[n])
        else:
            for k, idx in nl.start_of.get(n, ()):
                if k == 'R':
                    hit = '%s (register)' % nl.regs[idx].name
                    break
        if hit is not None and n != net:
            if hit not in out:
                out.append(hit)
            continue
        for src, _ in nl.bwd[n]:
            if src not in seen:
                seen.add(src)
                todo.append(src)
    out.sort()
    return ', '.join(out[:limit]) + (' ...' if len(out) > limit else '')


def _driver_of(nl, net, pis=None):
    if net in nl.const:
        return 'constant %s' % nl.const[net]
    if net in nl.port_of_net and net in (pis if pis is not None else set(nl.pi)):
        return 'input port'
    for k, idx in nl.start_of.get(net, []):
        if k == 'R':
            return 'register %s' % nl.regs[idx].name
    drv = nl.drivers.get(net)
    if drv:
        c = nl.cells[drv[0][0]]
        return 'logic %s (%s)' % (c.name, c.ctype)
    return 'undriven'


def cmd_resets(args, ctx):
    rows = resets_data(ctx)
    text = ('Resets (async = R / clear / preset pin; sync = first `if` of a clocked block on one reset-named '
            'signal; active: high / low, "?" = taken from the edge keyword or pin name only)\n')
    text += table(rows[:args.rows] if args.rows else rows,
                  ['reset', 'type', 'active', 'flops', 'clocks', 'driver', 'sources', 'examples'],
                  ['reset', 'type', 'active', 'flops', 'clocks', 'driven by', 'from (ports/registers)',
                   'example registers'], maxw=60)
    nregs = sum(1 for r in ctx.nl.regs if r.kind in ('flop', 'latch'))
    nasync = sum(1 for r in ctx.nl.regs if r.kind in ('flop', 'latch') and
                 any(n not in ctx.nl.const for _, n in r.async_))      # a reset tied to a constant is not counted
    text += '\n%d of %d registers have an async reset/set; %d have a recognised sync reset\n' % (
        nasync, nregs, sum(r['flops'] for r in rows if r['type'] == 'sync'))
    emit(args, dict(resets=rows, registers=nregs, async_registers=nasync), text)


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
    if not ids and not any(ch in name for ch in '*?['):
        # a bus / port / register name without a bit select: all of its bits
        pre = name + '['
        for pn, _, bits, pids in nl.ports:
            if pn == name:
                ids |= set(pids)
        if not ids:
            ids |= {i for n, i in nl.alias.items() if n.startswith(pre) and n.endswith(']')}
        if not ids:
            c, _, p = name.rpartition('/')
            for cn, k in nl.cell_index.items():
                if c and cn.startswith(c + '[') and cn.endswith(']') and '/' not in cn[len(c):]:
                    ids |= set(nl.cells[k].pins.get(p, []))
                elif cn.startswith(pre) and cn.endswith(']'):
                    cc = nl.cells[k]
                    ids |= {n for q, ns in cc.pins.items() if cc.info.pin_dir.get(q) == 'output' for n in ns}
    return ids


def cmd_cone(args, ctx):
    nl, an = ctx.nl, ctx.an
    seeds = resolve_name(nl, args.name)
    if not seeds:
        raise SystemExit('no net/pin/cell matches %s (names are as in `summary -v` / `hier`; use a bit select '
                         'name[3] or a glob \'name*\')' % args.name)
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
    if args.format == 'schematic':
        from .schematic import build_json
        if args.depth is not None and args.depth < 0:
            raise SystemExit('--depth must be 0 or more (got %d)' % args.depth)
        if args.max_cells is not None and args.max_cells < 1:
            raise SystemExit('--max-cells must be 1 or more')
        sch = build_json(ctx.design, nl, cm, dict(flatten=args.flatten, instance=args.instance, cone=args.cone,
                                                   depth=args.depth, max_cells=args.max_cells))
        from .schematic import validate, repair_drivers
        fixed = repair_drivers(sch)
        for m in fixed[:20]:
            ctx.warn_always('schematic: multiple drivers: %s' % m)
        if len(fixed) > 20:
            ctx.warn_always('schematic: %d more multiple-driver repairs' % (len(fixed) - 20))
        errs, notes = validate(sch)
        for m in notes[:20]:
            ctx.warn_always('schematic: %s' % m)
        if len(notes) > 20:
            ctx.warn_always('schematic: %d more undriven nets' % (len(notes) - 20))
        if errs:
            for m in errs[:20]:
                print('error: schematic self-check: %s' % m, file=sys.stderr)
            raise SystemExit('schematic export refused: %d rule violation(s) in the generated JSON (shown above%s); '
                             'nothing written. Fix the elaboration warnings (-v) or narrow the export with '
                             '--instance/--cone' % (len(errs), ', first 20' if len(errs) > 20 else ''))
        n = sch['stats']
        print('schematic: %d view(s), %d cells, %d nets%s' % (n['views'], n['cells'], n['nets'],
                                                                ' (TRUNCATED: raise --max-cells or narrow with '
                                                                '--instance/--cone)' if sch['truncated'] else ''),
              file=sys.stderr)
        args.json = True
        emit(args, sch, '')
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
    g.add_argument('files', nargs='*', help='RTL / netlist files: Verilog/SystemVerilog (.v .sv .svh .vh .vg .gz) '
                   'and VHDL (.vhd .vhdl); prefix vhdl:FILE or verilog:FILE to override the extension')
    g.add_argument('-f', '--filelist', action='append', help='simulator-style file list (.f)')
    g.add_argument('--allow-root', action='append', metavar='DIR',
                   help='only read/write files inside DIR (repeatable; also env RTLNA_ALLOWED_DIRS, os.pathsep '
                        'separated): applies to inputs, .f entries, includes, --lib/--sdc/--cellmap and -o')
    g.add_argument('--expand-env', action='store_true',
                   help='expand $VAR / ${VAR} in .f file lists (off by default: a file list cannot read the '
                        'environment unless you allow it)')
    g.add_argument('--top', help='top module / entity (default: auto)')
    g.add_argument('--lang', choices=('verilog', 'vhdl'), help='language of every input file (default: by extension)')
    g.add_argument('--arch', action='append', metavar='[ENTITY=]ARCH',
                   help='VHDL architecture to use (default: the last one analysed); repeatable')
    g.add_argument('-G', '--generic', action='append', metavar='NAME=VALUE',
                   help='override a top-level parameter / VHDL generic (repeatable)')
    g.add_argument('--max-array-bits', type=int, default=16384,
                   help='unpacked arrays / VHDL arrays up to this many bits become registers; larger ones are one '
                        'memory node (default 16384)')
    g.add_argument('--time-limit', type=int, default=None,
                   help='wall-clock limit for the whole run - Liberty, parsing, elaboration, SDC, analysis, export - in seconds '
                        '(default 8 s, whatever the input size; 1..300)')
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
    o.add_argument('-o', '--out', help='write output to file (an existing file is kept unless --force)')
    o.add_argument('--force', action='store_true', help='let -o overwrite an existing file')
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
    s = sub.add_parser('resets', parents=[common], help='reset nets: async/sync, active level, flop count, driver')
    s.add_argument('-n', '--rows', type=int, default=50, help='max rows (0 = all)')
    s = sub.add_parser('check', parents=[common], help='SDC consistency + coverage checks')
    s.add_argument('--severity', choices=('ERROR', 'WARN', 'INFO'))
    s = sub.add_parser('cone', parents=[common], help='fan-in / fan-out cone of a net, pin or cell')
    s.add_argument('--of', dest='name', required=True, help='net, port, cell/pin or register name (glob ok)')
    s.add_argument('--dir', choices=('in', 'out'), default='in')
    s.add_argument('-n', '--rows', type=int, default=50, help='max rows (0 = all)')
    s = sub.add_parser('export', parents=[common],
                       help='export flat netlist JSON, clock-tree DOT, or a bus-level schematic JSON for drawing')
    s.add_argument('--format', choices=('json', 'dot', 'schematic'), default='json')
    s.add_argument('--clock', dest='clock_filter')
    s.add_argument('--instance', help='schematic: only this instance path and its subtree')
    s.add_argument('--flatten', dest='flatten', action='store_true', help='schematic: one flat view')
    s.add_argument('--no-flatten', dest='flatten', action='store_false',
                   help='schematic: one view per instance (default)')
    s.add_argument('--cone', help='schematic: keep only the fan-in/fan-out cone of nets matching this name/glob')
    s.add_argument('--depth', type=int, help='schematic: instance levels below the root to include; with --cone '
                   'the number of cell levels of the cone (default 4)')
    s.add_argument('--max-cells', type=int, default=20000, help='schematic: cell limit (default 20000)')
    s.set_defaults(flatten=False)
    s = sub.add_parser('report', parents=[common], help='full Markdown report (all analyses)')
    s.add_argument('-n', '--rows', type=int, default=25, help='max rows (0 = all)')
    s.add_argument('--hold-levels', type=int, default=2)
    return p


def main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    _check_option_caps(args)
    try:
        _main(args)
    except Deadline:
        raise SystemExit('stopped: time limit of %s s exceeded (--time-limit S raises it, default %d s, at most %d s)'
                         % (TIME_LIMIT[0] or args.time_limit, DEFAULT_TIME_LIMIT, MAX_TIME_LIMIT))
    except vparse_mod.InputBudget as e:
        raise SystemExit('stopped: %s' % e)
    except design_mod.ElabBudget as e:
        raise SystemExit('stopped: %s' % e)
    except RecursionError:
        raise SystemExit('stopped: input nested too deeply')
    except MemoryError:
        raise SystemExit('stopped: out of memory - use --top on a sub-module or narrow the input')
    except IsADirectoryError as e:
        raise SystemExit('cannot write %s: it is a directory' % (e.filename or args.out))
    except OSError as e:
        raise SystemExit('cannot access %s: %s' % (e.filename or '', e.strerror or e))
    except (ValueError, UnicodeError) as e:
        raise SystemExit('input rejected: %s' % e)
    finally:
        _disarm_alarm()


MAX_TIME_LIMIT = 300
DEFAULT_TIME_LIMIT = 8
OPTION_CAPS = (('time_limit', 1, MAX_TIME_LIMIT), ('max_array_bits', 1, 1 << 20), ('limit', 1, 5000000),
               ('max_cells', 1, 1000000))


def _check_option_caps(args):
    """Budget options are bounded: a caller cannot switch the resource limits off."""
    for name, lo, hi in OPTION_CAPS:
        v = getattr(args, name, None)
        if v is not None and not lo <= v <= hi:
            raise SystemExit('--%s must be between %d and %d (got %d)' % (name.replace('_', '-'), lo, hi, v))


def _main(args):
    args.clock = getattr(args, 'clock_filter', None)
    ctx = load(args)
    if args.clock:
        args.clock = resolve_clock(args.clock, ctx, single=args.cmd != 'clocks')
    {'summary': cmd_summary, 'hier': cmd_hier, 'clocks': cmd_clocks, 'skew': cmd_skew, 'paths': cmd_paths,
     'pairs': cmd_pairs, 'cdc': cmd_cdc, 'check': cmd_check, 'cone': cmd_cone, 'export': cmd_export,
     'report': cmd_report, 'resets': cmd_resets}[args.cmd](args, ctx)

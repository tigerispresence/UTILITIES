#!/usr/bin/env python3
"""Regression tests for rtlna with hand-checked expected values.

Usage:  python3 tests/run_tests.py [-v]

Runs scripts/rtlna.py on the small designs in tests/cases/ and compares the results with numbers
worked out by hand (see the comments in each case file).  Prints one line per check and exits 1 if
any check fails.  Standard library only; writes nothing.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
RTLNA = os.path.join(SKILL, 'scripts', 'rtlna.py')
CASES = os.path.join(HERE, 'cases')
LIB = os.path.join(SKILL, 'examples', 'demo.lib')


def run(args, want_json=True):
    cmd = [sys.executable, '-I', '-B', RTLNA] + args + (['--json'] if want_json else [])
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError('rtlna %s failed (exit %d): %s' % (' '.join(args), p.returncode, p.stderr[-500:]))
    return (json.loads(p.stdout) if want_json else p.stdout), p.stderr


def case(name):
    return os.path.join(CASES, name)


RESULTS = []


def check(label, got, want):
    ok = got == want
    RESULTS.append(ok)
    print('%s  %s' % ('PASS' if ok else 'FAIL', label))
    if not ok:
        print('      expected: %r\n      got:      %r' % (want, got))


def t_ternary_polarity():
    """F1: case analysis through `s ? a : b` with negated / compared selects."""
    d, _ = run(['clocks', case('tern_polarity.sv'), '--sdc', case('tern_polarity.sdc'), '--sinks'])
    clk = defaultdict(set)
    for s in d['sinks']:
        clk[s['register']].add(s['clock'])
    for i in range(9):
        check('tern: q_reg[%d] only on CLKA (test_mode=0)' % i, sorted(clk['q_reg[%d]' % i]), ['CLKA'])
    for i in (9, 10):
        check('tern: q_reg[%d] only on CLKB (scan_en=1)' % i, sorted(clk['q_reg[%d]' % i]), ['CLKB'])
    for i in (11, 12):
        check('tern: q_reg[%d] unresolved select keeps both clocks' % i, sorted(clk['q_reg[%d]' % i]), ['CLKA', 'CLKB'])


def t_packed_widths():
    """F2: packed multi-dim arrays, typedefs, structs, unions, enums."""
    d, err = run(['clocks', case('packed_types.sv'), '--sinks', '-v'])
    cnt = Counter(re.sub(r'(\[\d+\])+$', '', s['register']) for s in d['sinks'])
    want = {'arr_q_reg': 32, 'bytes_q_reg': 16, 'pkt_q_reg': 15, 'u_q_reg': 12, 'pr_q_reg': 6, 'st_q_reg': 3,
            'fsm_q_reg': 3, 'bad_q_reg': 1, 'raw_q_reg': 8, 'u_leaf/dout_reg': 8}
    check('packed: register bits per signal', dict(cnt), want)
    check('packed: total register bits', sum(cnt.values()), 104)
    regs = {s['register'] for s in d['sinks']}
    check('packed: synthesis names of a 2-D array', all('arr_q_reg[%d][%d]' % (i, b) in regs
                                                        for i in range(4) for b in range(8)), True)
    tw = [ln for ln in err.splitlines() if 'type:' in ln]
    check('packed: one warning, naming the unresolved type and the signal',
          (len(tw), bool(tw and 'no_such_t' in tw[0] and 'bad_q' in tw[0])), (1, True))
    x, _ = run(['export', case('packed_types.sv'), '--format', 'json'])
    cells = {c['name']: c['pins'] for c in x['cells']}
    check('packed: arr_q[3:1] <= arr_q[2:0] is bit-exact', cells['arr_q_reg[3][7]']['D'], ['arr_q[2][7]'])
    check('packed: {b_i, arr_q[3]} into byte_t [1:0]', (cells['bytes_q_reg[1][7]']['D'], cells['bytes_q_reg[0][0]']['D']),
          (['b_i[7]'], ['arr_q[3][0]']))
    check('packed: 6-bit typedef-of-typedef from b_i[5:0]', (cells['pr_q_reg[2][1]']['D'], cells['pr_q_reg[0][0]']['D']),
          (['b_i[5]'], ['b_i[0]']))
    check('packed: struct port bit 14 (1+6+8 bits)', cells['pkt_q_reg[14]']['D'], ['p_i[14]'])
    check('packed: non-ANSI pkg::byte_t port', cells['u_leaf/dout_reg[7]']['D'], ['bytes_q[1][7]'])


def t_generated_clock_cppr():
    """F3: generated clock keeps the cell driving its source; CPPR symmetric in launch/capture clock."""
    d, _ = run(['skew', case('gen_cppr.v'), '--lib', LIB, '--sdc', case('gen_cppr.sdc'), '-n', '0', '--no-cache'])
    rows = next(v for v in d.values() if isinstance(v, list))
    got = {}
    for r in rows:
        got[(r['launch'], r['capture'], r['launch_clock'], r['capture_clock'])] = (
            r['common_point'], r['cppr_common_latency'], [c.split('(')[0] for c in r['clock_root_path']],
            [c.split('(')[0] for c in r['launch_branch']], [c.split('(')[0] for c in r['capture_branch']], r['skew'])
    ab = ('n2', 2.0, ['b0', 'b1'], ['b2'], ['b3', 'b4'], 1.0)
    bc = ('n1', 1.0, ['b0'], ['b1', 'b3', 'b4'], [], -3.0)
    want = {('ra', 'rb/D', l, c): ab for l in ('CLK', 'GEN') for c in ('CLK', 'GEN')}
    want.update({('rb', 'rc/D', l, 'CLK'): bc for l in ('CLK', 'GEN')})
    check('gen: 6 skew records, CPPR/branches identical for every clock combination', got, want)
    c, _ = run(['clocks', case('gen_cppr.v'), '--lib', LIB, '--sdc', case('gen_cppr.sdc'), '--sinks', '--no-cache'])
    paths = {(s['clock'], s['register']): ([p.split('(')[0] for p in s['path']], s['stages']) for s in c['sinks']}
    check('gen: GEN rb clock path includes b1', paths[('GEN', 'rb')], (['b0', 'b1', 'b3', 'b4'], 4))
    dot, _ = run(['export', case('gen_cppr.v'), '--lib', LIB, '--sdc', case('gen_cppr.sdc'), '--format', 'dot',
                  '--clock', 'GEN', '--no-cache'], want_json=False)
    check('gen: DOT shows source path clk > b0 > b1 > n2',
          all(e in dot for e in ('"clk" -> "b0"', '"b0" -> "b1"', '"b1" -> "n2"')), True)


def flops(export):
    """{register base name: bit count} for flops and latches of an `export --format json` result."""
    return dict(Counter(re.sub(r'(\[\d+\])+$', '', c['name']) for c in export['cells']
                        if c['kind'] in ('flop', 'latch')))


def t_sv_r1():
    """R1: interfaces/modports, parameter type, casts, struct fields, $bits, unpacked arrays, enums, generate."""
    x, err = run(['export', case('sv_r1.sv'), '--format', 'json', '-v'])
    want = {'u_bus.data_reg': 8, 'u_bus.valid_reg': 1, 'u_snk/q_reg': 6, 'u_arr[1].data_reg': 8,
            'u_arr[1].valid_reg': 1, 'hi_q_reg': 4, 'mid_q_reg': 2, 'b_q_reg': 8, 'nw_q_reg': 15, 'arr_q_reg': 16,
            'st_q_reg': 2, 'lat_q_latch': 3, 'g_fast.w_q_reg': 4, 'g_c_fast.c_q_reg': 2}
    check('r1: register bits per signal (iface, type param, unpacked array, generate if/case)', flops(x), want)
    cells = {c['name']: c['pins'] for c in x['cells']}
    check('r1: nested struct fields n_i.a.hi[3] / n_i.a.mid[1] / 15\'(n_i)[14]',
          (cells['hi_q_reg[3]']['D'], cells['mid_q_reg[1]']['D'], cells['nw_q_reg[14]']['D']),
          (['n_i[14]'], ['n_i[10]'], ['n_i[14]']))
    check('r1: T\'(s.data) through a modport into the type-parameter sink', cells['u_snk/q_reg[5]']['D'],
          ['u_bus.data[5]'])
    check('r1: no warnings', [ln for ln in err.splitlines() if ln.startswith('warning')], [])


def t_preproc():
    """R1: attributes, multi-line macro arguments with defaults, `ifdef in macro bodies, labelled assertions."""
    x, err = run(['export', case('sv_preproc.sv'), '--format', 'json', '-v'])
    check('preproc: 2 sync flops + 4 generate flops (baseline lost one)', flops(x),
          {'sync_q_reg': 2, 'g_on.q_q_reg': 4})
    cells = {c['name']: c['pins'] for c in x['cells']}
    check('preproc: multi-line macro argument {sync_q[0], d[0]}', cells['sync_q_reg[0]']['D'], ['d[0]'])
    check('preproc: no warnings', [ln for ln in err.splitlines() if ln.startswith('warning')], [])


def _strip(d):
    """Drop timing / file fields and the source line inside generated cell names (assign_L50 vs assign_L106)."""
    if isinstance(d, dict):
        return {k: _strip(v) for k, v in d.items() if k not in ('load_seconds', 'files')}
    if isinstance(d, list):
        return [_strip(v) for v in d]
    if isinstance(d, str):
        return re.sub(r'_L\d+', '_L#', d)
    return d


def t_eq_pair():
    """R2/A: the VHDL design and its hand-written Verilog equivalent give identical results."""
    for cmd in (['summary'], ['clocks', '--sinks'], ['skew', '-n', '0'], ['paths', '-n', '20'], ['pairs', '-n', '0'],
                ['cdc']):
        a, _ = run([cmd[0], case('eq_pair.vhd')] + cmd[1:])
        b, _ = run([cmd[0], case('eq_pair.sv')] + cmd[1:])
        check('eq_pair: `%s` identical for VHDL and SV' % ' '.join(cmd), _strip(a), _strip(b))
    a, _ = run(['export', case('eq_pair.vhd'), '--format', 'json'])
    b, _ = run(['export', case('eq_pair.sv'), '--format', 'json'])
    da = {c['name']: (c['kind'], c['pins'].get('D')) for c in a['cells'] if c['kind'] == 'flop'}
    db = {c['name']: (c['kind'], c['pins'].get('D')) for c in b['cells'] if c['kind'] == 'flop'}
    check('eq_pair: 57 register bits with identical D-pin nets', (len(da), da == db), (57, True))


def t_vhdl_features():
    """R2: records, package functions, variables, generics, architectures, open ports, edges."""
    x, err = run(['export', case('vhdl_feat.vhd'), '--format', 'json', '-v'])
    check('vhdl: register bits per signal', flops(x),
          {'cnt_reg': 4, 'acc_reg': 8, 'g_acc.v_reg': 8, 'u_leaf/q_reg': 3, 'nq_o_reg': 1})
    cells = {c['name']: c for c in x['cells']}
    check('vhdl: read-before-write variable is a register: v := din xor v',
          sorted(cells['g_acc.v_reg[0]']['pins']['D']), ['din[0]', 'g_acc.v[0]'])
    check('vhdl: record field cfg.mode(1) = cfg[1], falling edge', (cells['nq_o_reg']['pins']['D'],
                                                                    cells['nq_o_reg']['type']), (['cfg[1]'], 'RTL_FF_NEG'))
    check('vhdl: architecture warning names the choice', any('using the last one (rtl)' in ln for ln in err.splitlines()),
          True)
    s, err = run(['summary', case('vhdl_feat.vhd'), '--top', 'feat_leaf', '-v'])
    check('vhdl: generic without default -> named warning with the -G hint',
          any('has no default' in ln and '-G w=' in ln for ln in err.splitlines()), True)
    x, _ = run(['export', case('vhdl_feat.vhd'), '--top', 'feat_leaf', '-G', 'W=5', '--format', 'json'])
    check('vhdl: -G W=5 (case-insensitive) -> 5 flops', flops(x), {'q_reg': 5})
    x, _ = run(['export', case('vhdl_feat.vhd'), '--top', 'feat_leaf', '-G', 'W=5', '--arch', 'feat_leaf=first',
                '--format', 'json'])
    check('vhdl: --arch feat_leaf=first selects the flop-less architecture', flops(x), {})


def t_mixed():
    """R3: VHDL top over a Verilog module and a Verilog top over a VHDL entity, from one .f file."""
    c, _ = run(['clocks', '-f', case('mixed.f'), '--top', 'mix_top', '--sinks'])
    n = Counter(s['clock'] for s in c['sinks'])
    check('mixed: VHDL top, sinks per clock', dict(n), {'clk_a': 5, 'clk_b': 3})
    d, _ = run(['cdc', '-f', case('mixed.f'), '--top', 'mix_top'])
    rows = next(v for v in d.values() if isinstance(v, list))
    check('mixed: Verilog synchronizer seen as SYNC-3FF from clk_a',
          [(r.get('capture') or r.get('register'), r.get('verdict') or r.get('status')) for r in rows][:1],
          [('u_sync/r_reg[0]', ['SYNC-3FF'])])
    x, _ = run(['export', '-f', case('mixed.f'), '--top', 'mix_vtop', '--format', 'json'])
    cells = {c['name']: c['pins'] for c in x['cells']}
    check('mixed: Verilog top, 16 flops in the VHDL entity', sum(flops(x).values()), 16)
    check('mixed: positional + named connections', (cells['u_pos/q_reg[7]']['D'], cells['u_named/q_reg[0]']['D']),
          (['q[7]'], ['d[0]']))


def t_vhdl_sdc():
    """R4: SDC object names resolve against VHDL names case-insensitively."""
    d, _ = run(['check', case('eq_pair.vhd'), '--sdc', case('eq_pair_vhd.sdc')])
    rows = d.get('matrix') or next(v for k, v in d.items() if isinstance(v, list) and v and 'launch' in v[0])
    m = {(r['launch'], r['capture']): r for r in rows}
    check('vhdl sdc: get_ports CLK / Clk_B create both clocks; groups declared async',
          (m[('CLK', 'CLKB')]['relation'], m[('CLKB', 'CLK')]['relation']), ('async-declared', 'async-declared'))
    check('vhdl sdc: get_pins G_LANE[0].U_ST/Q_REG[0]/D and get_cells ACC_Q_REG* matched',
          (m[('CLK', 'CLK')]['false'], m[('CLK', 'CLK')]['mcp']), (2, 36))


def t_cdc_sync_reset():
    """R4: a synchronizer flop may carry its own synchronous reset / enable; combined crossings are not sync."""
    d, _ = run(['cdc', case('cdc_syncrst.sv')])
    rows = next(v for v in d.values() if isinstance(v, list))
    got = {r['capture']: r['status'] for r in rows}
    check('cdc: sync reset from a port keeps SYNC-2FF without a comb-logic flag', got['s1_reg[0]'], ['SYNC-2FF'])
    check('cdc: enable in the second stage keeps SYNC-2FF', got['e1_reg'], ['SYNC-2FF'])
    check('cdc: XOR of two source bits stays COMB-LOGIC + CONVERGENCE', got['x1_reg'][1:],
          ['COMB-LOGIC-BEFORE-SYNC', 'CONVERGENCE(2 sources)'])
    check('cdc: second stage fed by another capture flop is no synchronizer', (got['y1_reg'], got['z1_reg']),
          (['NO-SYNC'], ['NO-SYNC']))


def schematic(args):
    d, err = run(['export'] + args + ['--format', 'schematic'])
    sys.path.insert(0, HERE)
    import schematic_check
    return d, schematic_check.problems(d), err


def t_schematic():
    """R5: bus-level schematic JSON: cell types, widths, hierarchy, flatten, instance, cone, depth."""
    d, pr, _ = schematic([case('eq_pair.vhd')])
    check('schematic: structural checks pass (nets declared, widths, single drivers)', pr, [])
    top = d['views'][0]
    cells = {c['name']: c for c in top['cells']}
    check('schematic: 8-bit register is one DFFR cell with a constant reset value',
          (cells['a_q_reg']['type'], cells['a_q_reg']['width'], cells['a_q_reg']['params']['reset_value']),
          ('DFFR', 8, "{8{1'b0}}"))
    pins = {p['name']: p for p in cells['data_q_reg']['pins']}
    check('schematic: enable flop DFFE, D = pkt_i[7:0] slice', (cells['data_q_reg']['type'], pins['D']['net'],
                                                                 pins['D']['bits']), ('DFFE', 'pkt_i', [7, 0]))
    fsm = [c for c in top['cells'] if c['type'] == 'MUX' and c['params'].get('inputs') == 4]
    check('schematic: case statements -> 4:1 MUX with case labels', [c['params']['cases'] for c in fsm],
          [['s_idle', 's_load', 's_run', 'default']] * 2)
    nets = {n['name']: n for n in top['nets']}
    check('schematic: clock and reset nets marked', (nets['clk'].get('clock'), nets['clk_b'].get('clock'),
                                                     nets['rst_n'].get('reset')), (True, True, True))
    check('schematic: hierarchy -> top + 2 instance views, INST cells name their module',
          ([v['path'] for v in d['views']], sorted(c['params']['module'] for c in top['cells'] if c['type'] == 'INST')),
          (['', 'g_lane[0].u_st', 'g_lane[1].u_st'], ['eq_stage', 'eq_stage']))
    check('schematic: every cell has a source file:line', all(re.search(r'eq_pair\.vhd:\d+$', c['src'] or '')
                                                              for v in d['views'] for c in v['cells']), True)
    s, _, _ = schematic([case('eq_pair.sv')])
    sig = lambda dd: sorted((c['type'], c['width']) for v in dd['views'] for c in v['cells'])
    check('schematic: VHDL and SV versions give the same cell types and widths', sig(d), sig(s))
    f, pr, _ = schematic([case('eq_pair.vhd'), '--flatten'])
    names = {c['name'] for c in f['views'][0]['cells']}
    check('schematic --flatten: one view, no INST, child register under its path',
          (len(f['views']), 'INST' in {c['type'] for c in f['views'][0]['cells']}, 'g_lane[1].u_st/q_reg' in names, pr),
          (1, False, True, []))
    i, pr, _ = schematic([case('eq_pair.vhd'), '--instance', 'g_lane[1].u_st'])
    check('schematic --instance: only that subtree, ports of the instance',
          ([v['path'] for v in i['views']], [p['name'] for p in i['views'][0]['ports']], pr),
          (['g_lane[1].u_st'], ['clk', 'rst_n', 'd', 'q'], []))
    k, pr, _ = schematic([case('eq_pair.vhd'), '--depth', '0'])
    check('schematic --depth 0: top view only, instances stay boxes', ([v['path'] for v in k['views']],
                                                                        sum(c['type'] == 'INST' for c in k['views'][0]['cells'])), ([''], 2))
    c, pr, _ = schematic([case('eq_pair.vhd'), '--cone', 'sum_q', '--depth', '3'])
    check('schematic --cone sum_q --depth 3: register, its D-side mux + adder/compare, and the output buffer',
          sorted(x['type'] for x in c['views'][0]['cells']), ['ADD', 'BUF', 'DFF', 'EQ', 'MUX'])
    r, pr, _ = schematic([case('sv_r1.sv')])
    inst = {x['name']: x for x in r['views'][0]['cells'] if x['type'] == 'INST'}
    ip = [p for p in inst['u_snk']['pins'] if p.get('interface')]
    check('schematic: interface port is a bundle pin listing the interface nets',
          (ip[0]['name'], ip[0]['nets'], pr), ('s', ['u_bus.clk', 'u_bus.data', 'u_bus.valid'], []))
    m, pr, _ = schematic(['-f', case('mixed.f'), '--top', 'mix_top'])
    check('schematic: mixed-language design, views carry their language',
          (sorted((v['path'], v['lang']) for v in m['views']), pr),
          ([('', 'vhdl'), ('u_reg', 'vhdl'), ('u_sync', 'verilog')], []))


def run_rc(args, env=None):
    """-> (exit code, stdout, stderr) without raising."""
    cmd = [sys.executable, '-I', '-B', RTLNA] + args
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=120,
                       env=e)
    return p.returncode, p.stdout, p.stderr


def dpins(x):
    return {c['name']: c['pins'] for c in x['cells']}


def t_r2_reset_forms():
    """Round 2 F1: VHDL async reset with the constant on either side, generic polarity, OR-ed resets."""
    x, err = run(['export', case('r2_arst.vhd'), '--format', 'json', '-v'])
    p = dpins(x)
    for i in range(1, 9):
        r = p['q%d_reg' % i]
        check('reset form q%d: reset on R, only d on D' % i, (r['D'], bool(r['R'])), (['d'], True))
    check('reset forms: no unrecognised-reset warning', 'not recognised' in err, False)
    d, _ = run(['resets', case('r2_arst.vhd')])
    got = {(r['reset'], r['type']): (r['active'], r['flops']) for r in d['resets']}
    check('resets: rst_n async low 6 flops, rst async high 3 flops', got,
          {('rst_n', 'async'): ('low', 6), ('rst', 'async'): ('high', 3)})
    d, _ = run(['resets', case('r2_arst.vhd'), '-G', "RST_ACTIVE='1'"])
    got = {r['reset']: r['active'] for r in d['resets']}
    check("resets: -G RST_ACTIVE='1' flips the generic-polarity processes", got['rst_n'], 'mixed (high, low)')
    sch, pr, _ = schematic([case('r2_arst.vhd')])
    check('reset forms: schematic draws 8 DFFR', (sorted({c['type'] for c in sch['views'][0]['cells']
                                                          if c['type'].startswith('DFF')}), pr), (['DFFR'], []))
    rc, out, err = run_rc(['summary', '-v', '-'] + [])
    vh = os.path.join(CASES, 'r2_arst.vhd')
    with open(vh) as f:
        text = f.read()
    bad = text.replace("if rst = '1' or rst_n = '0' then", "if (rst and rst_n) = '1' then")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        fn = os.path.join(td, 'odd.vhd')
        with open(fn, 'w') as f:
            f.write(bad)
        rc, out, err = run_rc(['summary', fn, '-v'])
    check('reset forms: an unrecognised reset condition gives a named vhdl: warning',
          'asynchronous reset condition not recognised' in err, True)


def t_r2_resets_report():
    """Round 2: `resets` lists reset nets, async/sync, active level, flop count and driver."""
    d, _ = run(['resets', case('r2_resets.sv')])
    got = [(r['reset'], r['type'], r['active'], r['flops'], r['driver']) for r in d['resets']]
    check('resets: table matches the hand count', got,
          [('rst_ni', 'async', 'low', 6, 'input port'), ('rst_q', 'async', 'low', 3, 'register sync_q_reg[1]'),
           ('srst', 'sync', 'high', 2, 'input port'), ('arst', 'async', 'high', 1, 'input port')])
    check('resets: register totals', (d['registers'], d['async_registers']), (12, 10))
    d, _ = run(['resets', os.path.join(SKILL, 'examples', 'gate_demo.v'), '--lib', LIB])
    check('resets: gate-level library flop with RN pin -> async low? (pin name)',
          [(r['reset'], r['active']) for r in d['resets']], [('rst_n', 'low?')])


def t_r2_loops():
    """Round 2 F2/N5: constant-bound for loops in clocked processes are unrolled; others conservative + warning."""
    x, err = run(['export', case('r2_loop.vhd'), '--format', 'json', '-v'])
    p = dpins(x)
    check('loop (VHDL array of std_logic, bound r\'high): r_reg[i]/D = r[i-1]',
          [p['r_reg[%d]' % i]['D'] for i in range(4)], [['d'], ['r[0]'], ['r[1]'], ['r[2]']])
    check('loop (VHDL nested, generic bound, slv elements): v_reg[i][j]/D = v[i-1][j]',
          [p['v_reg[%d][%d]' % (i, j)]['D'] for i in (1, 2, 3) for j in (0, 1)],
          [['v[%d][%d]' % (i - 1, j)] for i in (1, 2, 3) for j in (0, 1)])
    check('loop with exit: conservative (e_reg[2] depends on e[0], e[1] and k) and a loop: warning',
          (all(b in p['e_reg[2]']['D'] for b in ('e[0]', 'e[1]', 'k[0]')), 'loop: ' in err), (True, True))
    x, _ = run(['export', case('r2_loop.sv'), '--format', 'json'])
    p = dpins(x)
    check('loop (SV always_ff, localparam bound): exact shift chain',
          [p['r_reg[%d]' % i]['D'] for i in range(4)], [['d'], ['r[0]'], ['r[1]'], ['r[2]']])
    d, _ = run(['cdc', case('r2_loop.vhd')])
    sch, pr, err = schematic([case('r2_loop.vhd'), '-v'])
    check('loop: schematic of the unrolled loops is valid, only the exit loop is approximated',
          (pr, err.count('schematic: loop')), ([], 1))


def t_r2_casts():
    """Round 2 F3/N4: signed operands are sign-extended by size casts and by assignment; unsigned zero-extended."""
    x, _ = run(['export', case('r2_cast.sv'), '--format', 'json'])
    p = dpins(x)
    for q, src in (('q1', 'a[3]'), ('q2', 's[3]'), ('q3', 'a[3]'), ('q4', 's[3]'), ('q5', 's[3]'), ('q6', 'a[3]')):
        check('cast: %s_reg[7..4]/D = %s' % (q, src), [p['%s_reg[%d]' % (q, i)]['D'] for i in (7, 6, 5, 4)],
              [[src]] * 4)
    check('cast: unsigned 8\'(a) leaves u_reg[7..4] constant (no D)',
          [p['u_reg[%d]' % i]['D'] for i in (7, 4)] + [p['u_reg[0]']['D']], [[], [], ['a[0]']])
    sch, pr, _ = schematic([case('r2_cast.sv')])
    cells = {c['name']: c for c in sch['views'][0]['cells']}
    dn = [q['net'] for q in cells['q3_reg']['pins'] if q['name'] == 'D'][0]
    cat = [c for c in sch['views'][0]['cells'] if any(q['name'] == 'Y' and q.get('net') == dn for q in c['pins'])]
    check('cast: schematic D of q3 is a CONCAT repeating a[3:3]',
          (pr, cat[0]['type'], [(q.get('net'), q.get('bits')) for q in cat[0]['pins'] if q['dir'] == 'in'][:2]),
          ([], 'CONCAT', [('a', [3, 3]), ('a', [3, 3])]))


def t_r2_sdc_expr():
    """Round 2 F4/S8: SDC expr is evaluated without eval(); huge exponents fail fast."""
    import time as _t
    t = _t.time()
    d, _ = run(['check', case('r2_cast.sv'), '--sdc', case('r2_pow.sdc')])
    dt = _t.time() - t
    msgs = [f['message'] for f in d['findings'] if f['category'] == 'sdc-parse']
    check('sdc expr: 9**9**9**9 and 10**10**7 rejected with a message', sum('exponent too large' in m for m in msgs), 2)
    clocks, _ = run(['clocks', case('r2_cast.sv'), '--sdc', case('r2_pow.sdc')])
    check('sdc expr: [expr 2*5] still works (period 10)', clocks['clocks'][0]['period'], 10.0)
    check('sdc expr: finishes in < 5 s', dt < 5, True)


def t_r2_cli():
    """Round 2: clock names, --define-clock message, file lists (env, duplicates, prefixes), -G literals, `--`."""
    vh = case('eq_pair.vhd')
    rc, out, err = run_rc(['clocks', vh, '--clock', 'nosuch'])
    check('cli: unknown --clock is an error listing the clocks', (rc, 'unknown clock' in err and 'clk_b' in err),
          (1, True))
    rc, out, err = run_rc(['skew', vh, '--clock', 'nosuch'])
    check('cli: skew with an unknown --clock is an error', rc, 1)
    d, _ = run(['clocks', vh, '--clock', 'CLK'])
    check('cli: --clock matches case-insensitively on VHDL', [c['name'] for c in d['clocks']], ['clk'])
    rc, out, err = run_rc(['clocks', vh, '--define-clock', 'c200=clk_200'])
    check('cli: --define-clock error names --define-clock', (rc, err.strip().startswith('--define-clock')), (1, True))
    d, _ = run(['clocks', vh, '--define-clock', 'C=CLK'])
    check('cli: --define-clock net name matched case-insensitively on VHDL', d['clocks'][0]['sinks'], 55)
    rc, out, err = run_rc(['summary', '-f', case('r2_env.f')], env={'RTLNA_T_DIR': CASES})
    check('cli: $VAR in a .f is not expanded by default', (rc, '$RTLNA_T_DIR' in err), (1, True))
    rc, out, err = run_rc(['summary', '-f', case('r2_env.f'), '--expand-env'], env={'RTLNA_T_DIR': CASES})
    check('cli: --expand-env expands it', rc, 0)
    d, err = run(['summary', '-f', case('r2_dup.f'), '-v'])
    check('cli: duplicate .f entries read once (named warning)', ('2 duplicate file entries' in err,
                                                                  d['registers']), (True, {'flop': 56}))
    d, _ = run(['summary', '-f', case('r2_prefix.f'), '--top', 'mr'])
    check('cli: vhdl: prefix inside a .f', d['registers'], {'flop': 8})
    for v in ("'1'", 'true', '1'):
        d, _ = run(['resets', case('r2_arst.vhd'), '-G', 'RST_ACTIVE=%s' % v])
        check('cli: -G RST_ACTIVE=%s accepted' % v, {r['reset']: r['active'] for r in d['resets']}['rst_n'],
              'mixed (high, low)')
    rc, out, err = run_rc(['summary', '--', '-o-not-an-option.v'])
    check('cli: after -- a name starting with - is a file', (rc, 'file not found: -o-not-an-option.v' in err),
          (1, True))
    d, _ = run(['check', os.path.join(SKILL, 'examples', 'rtl_demo.sv')])
    sev = Counter(f['severity'] for f in d['findings'])
    io = [f['message'] for f in d['findings'] if f['category'] == 'io']
    check('cli: check without SDC has no ERROR and lists io ports needing delays',
          (sev.get('ERROR', 0), 'input x (8 bits) reaches registers (needs set_input_delay in the SDC)' in io),
          (0, True))
    rc, out, err = run_rc(['summary', case('r2_mathreal.vhd')])
    check('cli: few warnings -> header without "first 15 of"', 'first 15 of' in out, False)
    d, _ = run(['summary', case('r2_mathreal.vhd'), '-v'])
    check('math_real realmax/realmin/ceil(log2): 3 + 3 + 2 flops, no warnings', (d['registers'], d['warnings']),
          ({'flop': 8}, 0))


def t_r2_budgets():
    """Round 2 S1/S2/S7/S5/A3: hostile sizes stay bounded and give messages (generated inputs)."""
    import tempfile
    import time as _t
    with tempfile.TemporaryDirectory() as td:
        def w(name, text):
            fn = os.path.join(td, name)
            with open(fn, 'w') as f:
                f.write(text)
            return fn
        wide = w('wide.v', 'module top(input clk, input [8191:0] d, output reg [8191:0] q, output reg [4095:0] s);\n'
                           ' always @(posedge clk) begin q <= d; s <= d[4095:0] + 1; end endmodule\n')
        t = _t.time()
        x, _ = run(['export', wide, '--format', 'json'])
        p = dpins(x)
        check('budget: 8192-bit register is bit-exact (q_reg[100]/D = d[100]) and fast',
              (p['q_reg[100]']['D'], _t.time() - t < 10), (['d[100]'], True))
        check('budget: 4096-bit adder goes through one hub (s_reg[7]/D is one net)', len(p['s_reg[7]']['D']), 1)
        pw = w('pow.v', 'module top #(parameter P = ((2**4096)**4096)**4096)(input clk, input d, output reg q);\n'
                        ' always @(posedge clk) q <= d; endmodule\n')
        d, _ = run(['summary', pw])
        check('budget: ((2**4096)**4096)**4096 parameter is refused quickly', d['registers'], {'flop': 1})
        rc, out, err = run_rc(['summary', '-G', 'N=((2**4096)**4096)**4096', case('r2_mathreal.vhd'), '-v'])
        check('budget: huge -G value gives a param: warning', (rc, 'param: cannot use -G N=' in err), (0, True))
        dc = w('dc.v', 'module top(input clk, input d, output reg q); always @(posedge clk) q <= ' + '{' * 5000 + 'd' +
               '}' * 5000 + '; endmodule\n')
        d, err = run(['summary', dc, '-v'])
        check('budget: 5000-deep concatenation connected conservatively with an expr: warning',
              (d['registers'], 'nested more than 200 levels' in err), ({'flop': 1}, True))
        ch = []
        for i in range(40):
            ch.append(w('c%d.f' % i, ('-f c%d.f\n' % (i + 1)) if i < 39 else os.path.join(CASES, 'r2_cast.sv') + '\n'))
        rc, out, err = run_rc(['summary', '-f', ch[0]])
        check('budget: file lists nested 40 deep -> message, no traceback',
              (rc, 'nested deeper than 32' in err, 'Traceback' in err), (1, True, False))
        dg = w('dangle.f', os.path.join(CASES, 'r2_cast.sv') + '\n-f\n')
        rc, out, err = run_rc(['summary', '-f', dg])
        check('budget: trailing -f in a .f -> message', (rc, 'has no argument' in err, 'Traceback' in err),
              (1, True, False))
        rc, out, err = run_rc(['summary', case('r2_cast.sv'), '-o', td])
        check('budget: -o a directory -> message', (rc, 'is a directory' in err, 'Traceback' in err), (1, True, False))
        import gzip
        gz = os.path.join(td, 'bomb.v.gz')
        with gzip.open(gz, 'wb') as f:
            for _ in range(40):
                f.write(b' ' * (1 << 20))
        rc, out, err = run_rc(['summary', gz])
        check('budget: gzip bomb rejected while streaming', (rc, 'after decompression' in err), (1, True))
        inside = os.path.join(td, 'in')
        os.makedirs(inside)
        w('in/top.v', '`include "%s"\nmodule top(input clk, input d, output reg q); always @(posedge clk) q <= d; '
                      'endmodule\n' % os.path.join(CASES, 'r2_cast.sv'))
        w('in/l.f', 'top.v\n%s\n' % os.path.join(CASES, 'r2_cast.sv'))
        rc, out, err = run_rc(['summary', '-f', os.path.join(inside, 'l.f'), '--allow-root', inside])
        check('allow-root: a .f entry outside the root is refused', (rc, 'outside the allowed directories' in err),
              (1, True))
        rc, out, err = run_rc(['summary', os.path.join(inside, 'top.v'), '-v'], env={'RTLNA_ALLOWED_DIRS': inside})
        check('allow-root (env): an include outside the root is skipped with a warning',
              (rc, 'include:' in err and 'outside the allowed' in err), (0, True))


def _sch(args):
    """schematic export -> (json, package self-check errors, undriven notes, stderr)."""
    d, err = run(['export'] + args + ['--format', 'schematic'])
    sys.path.insert(0, os.path.join(SKILL, 'scripts'))
    from rtlna.schematic import validate
    errs, notes = validate(d)
    return d, errs, notes, err


def _cells(d, view=0):
    return d['views'][view]['cells']


def _pin(c, name):
    return next(p for p in c['pins'] if p['name'] == name)


def t_r3_variables():
    """Round 3 A: values built through variables / blocking assignments reach their target (elaborator + export)."""
    vl = case('r3_varloop.vhd')
    d, _ = run(['summary', vl])
    check('A: varloop: 20 flops (no register for a variable written before it is read), no undriven nets',
          (d['registers'], d['undriven_nets']), ({'flop': 20}, 0))
    d, _ = run(['cone', vl, '--of', 'rdata_reg[0]/D'])
    check('A: rdata_reg[0]/D <- the 4 memory words bit 0 and raddr',
          sorted(p['point'] for p in d['points']),
          sorted(['mem_reg[0][0]', 'mem_reg[1][0]', 'mem_reg[2][0]', 'mem_reg[3][0]', 'raddr[0]', 'raddr[1]']))
    x, errs, notes, _ = _sch([vl])
    regs = sorted(c['name'] for c in _cells(x) if c['type'].startswith('DFF'))
    check('A: schematic: no rule violation, no undriven net, registers mem_reg + rdata_reg only',
          (errs, notes, regs), ([], [], ['mem_reg', 'rdata_reg']))
    xors = [c for c in _cells(x) if c['type'] == 'XOR']
    first = [c for c in xors if any(p.get('net') == 'wdata' and p.get('bits') == [0, 0] for p in c['pins'])]
    check('A: parity chain starts from the constant 0 (no feedback through the variable)',
          [_pin(c, 'A').get('const') for c in first], ["1'b0"])
    x, errs, notes, _ = _sch([case('r3_comb_we.sv')])
    muxes = [c for c in _cells(x) if c['type'] == 'MUX']
    sels = sorted(_pin(c, 'S').get('net') for c in muxes)
    check('A (SV): always_comb value read later in the block: mux selects are the driven nets we / we_b / inc',
          (errs, notes, sels), ([], [], ['inc', 'we', 'we_b']))
    d, _ = run(['cone', case('r3_comb_we.sv'), '--of', 'cnt_q_reg[0]/D'])
    check('A (SV): elaborated fan-in of cnt_q_reg[0]/D', sorted(p['point'] for p in d['points']),
          sorted(['cnt_q_reg[0]', 'inc', 'val[0]', 'we_a', 'we_b']))


def t_r3_unit_params():
    """Round 3 E/G: compilation-unit parameters, results-may-be-wrong line, one driver per net bit."""
    top = case('r3_cu_top.sv')
    d, err = run(['summary', top, '-I', CASES])
    check('E: $unit parameter / localparam / typedef / function from an included header: 41 flops, 0 warnings',
          (d['registers'], d['warnings']), ({'flop': 41}, 0))
    d, _ = run(['summary', top, '-I', CASES, '-G', 'CU_N=8'])
    check('E: -G sets a $unit parameter: 24 flops', d['registers'], {'flop': 24})
    d, _ = run(['resets', top, '-I', CASES])
    check('E: resets counts all 41 flops on rst_n', [(r['reset'], r['flops']) for r in d['resets']], [('rst_n', 41)])
    rc, out, err = run_rc(['resets', case('r3_unres.sv')])
    check('E: unresolved width -> "results may be wrong" on stderr without -v', (rc, 'results may be wrong' in err),
          (0, True))
    rc, out, err = run_rc(['summary', case('r3_unres.sv')])
    check('E: summary prints RESULTS MAY BE WRONG', 'RESULTS MAY BE WRONG' in out, True)
    x, errs, notes, err = _sch([case('r3_unres.sv')])
    check('G: collapsed part-selects: export keeps one driver per net bit and says so',
          (errs, 'multiple drivers' in err), ([], True))


def t_r3_blackbox():
    """Round 3 B: undefined modules/entities are named, pin directions guessed or taken from the component."""
    bb = case('r3_bb.vhd')
    rc, out, err = run_rc(['summary', bb])
    check('B: results-may-be-wrong line names the undefined entities', 'undefined modules/entities 2' in err, True)
    d, err = run(['summary', bb, '-v'])
    check('B: warning per missing entity, with the guessed directions',
          ('cdc_bit_sync not found' in err and 'dout=out' in err and 'sync_comp not found' in err and
           'from its component declaration' in err and 'spare=out' in err), True)
    x, errs, notes, _ = _sch([bb])
    bbc = {c['name']: {p['name']: p['dir'] for p in c['pins']} for c in _cells(x)
           if c.get('params', {}).get('blackbox')}
    check('B: schematic black boxes with pin directions', (errs, bbc),
          ([], {'u_sync': {'clk': 'in', 'din': 'in', 'dout': 'out'},
                'u_comp': {'clk': 'in', 'din': 'in', 'dout': 'out', 'spare': 'out'}}))
    d, _ = run(['cone', bb, '--of', 'q_reg/D'])
    check('B/F10: a black box with a clock pin is clocked: its output is launched by the box (no clock-as-data)',
          sorted(p['point'] for p in d['points']), ['u_sync'])
    d, _ = run(['summary', os.path.join(SKILL, 'examples', 'gate_demo.v'), '--lib', LIB, '--no-cache'])
    check('B: gate netlist with library cells has no black-box warning', d['results_may_be_wrong'], {})


def t_r3_types():
    """Round 3 C (F7) and D (F9): VHDL signed resize/sxt, -G type checks."""
    rs = case('r3_resize.vhd')
    got = {}
    for q in ('q1', 'q2', 'q4', 'u1', 'u2'):
        rc, out, err = run_rc(['cone', rs, '--of', '%s_reg[7]/D' % q, '--json'])
        got[q] = sorted(p['point'] for p in json.loads(out)['points']) if rc == 0 else 'const'
    check('C: resize of signed sign-extends; of unsigned zero-extends', got,
          dict(q1=['s[3]'], q2=['sv[3]'], q4=['sv[3]'], u1='const', u2='const'))
    gk = case('r3_generic_kind.vhd')
    out = {}
    for g in ('N=6', 'N=abc', 'N=true', 'MODE=slow'):
        d, err = run(['summary', gk, '-G', g])
        out[g] = (d['registers']['flop'], 'param: cannot use -G' in ' '.join(d['warning_list']))
    check('D: -G checked against the generic type (bare word only for strings)', out,
          {'N=6': (6, False), 'N=abc': (4, True), 'N=true': (4, True), 'MODE=slow': (5, False)})
    d, _ = run(['summary', os.path.join(SKILL, 'examples', 'rtl_demo.sv'), '-G', 'NOPE=abc'])
    check('D: -G of an unknown name still warns', any('has no parameter' in w for w in d['warning_list']), True)


def t_r3_checks():
    """Round 3 F, H, L: output port names, cdc on async input ports, internal reset sources, cone of a bus."""
    d, _ = run(['check', case('r3_ft.vhd')])
    io = sorted(f['message'] for f in d['findings'] if f['category'] == 'io')
    check('F: feed-through output named by its output port, no input named as an output',
          (any(m.startswith('output slot_addr (8 bits) is a combinational feed-through of input jtag_addr')
               for m in io), any(m.startswith('output jtag_addr') for m in io),
           'output q is driven from registers (needs set_output_delay in the SDC)' in io), (True, False, True))
    d, _ = run(['cdc', case('r3_irq.sv'), '--sdc', case('r3_irq.sdc')])
    check('H: async input ports with a virtual clock: SYNC-2FF from irq_vclk',
          sorted((r['capture'], r['source_clocks'][0], r['status'][0]) for r in d['crossings']),
          [('s1_reg[%d]' % i, 'irq_vclk', 'SYNC-2FF') for i in range(4)])
    rc, out, err = run_rc(['cdc', case('r3_irq.sv')])
    check('H: without SDC, cdc says that input ports need set_input_delay', 'input ports are checked only' in out,
          True)
    d, _ = run(['resets', case('r3_intrst.vhd')])
    check('L: internal reset lists its sources', [(r['reset'], r['flops'], r['sources']) for r in d['resets']],
          [('mgr_rst', 4, 'jtag_rst (port), req_reg (register)')])
    d, _ = run(['cone', case('r3_ft.vhd'), '--of', 'slot_addr'])
    check('L: cone --of a bus port name', sorted(p['point'] for p in d['points']),
          sorted('jtag_addr[%d]' % i for i in range(8)))


def t_r3_schematic():
    """Round 3 I/J: bit loops fold into bus cells; every CONST cell carries its value."""
    x, errs, notes, _ = _sch([case('r3_rev.sv')])
    kinds = Counter(c['type'] for c in _cells(x))
    mux = [c for c in _cells(x) if c['type'] == 'MUX']
    check('I: per-bit loop cells folded: one 8-bit MUX (D1 = a, D0 = b), no 1-bit BUF',
          (errs, notes, [(c['width'], _pin(c, 'D1').get('net'), _pin(c, 'D0').get('net')) for c in mux],
           any(c['type'] == 'BUF' and c['width'] == 1 for c in _cells(x))), ([], [], [(8, 'a', 'b')], False))
    gb = [c for c in _cells(x) if c['name'].startswith('g_rev.')]
    check('I: generate-for bit reverse -> one 8-bit cell', [(c['type'], c['width']) for c in gb], [('BUF', 8)])
    consts = []
    for f in ('r3_rev.sv', 'r3_varloop.vhd', 'r3_cu_top.sv', 'eq_pair.vhd'):
        y, _, _, _ = _sch([case(f), '-I', CASES])
        consts += [c for v in y['views'] for c in v['cells'] if c['type'] == 'CONST']
    check('J: every CONST cell has a non-empty value', (len(consts) >= 2,
                                                       all((c.get('params') or {}).get('value') for c in consts),
                                                       sorted(c['params']['value'] for c in consts)[:2]),
          (True, True, ["'0", "4'h5"]))


def t_r3_security():
    """Round 3 K / advisories: SDC budgets, linear matching, loop budgets, option caps, -o, roots."""
    import tempfile
    import time as _t
    with tempfile.TemporaryDirectory() as td:
        def w(name, text):
            p = os.path.join(td, name)
            with open(p, 'w') as f:
                f.write(text)
            return p
        ok = w('ok.v', 'module top(input clk, input [39:0] aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa, input d, '
                       'output reg q); always @(posedge clk) q <= d; endmodule\n')
        sdc = {
            'list': 'set a x\n' + 'set a [list $a $a]\n' * 45 + 'create_clock -name c -period 1 $a\n',
            'concat': 'set a x\n' + 'set a [concat $a $a]\n' * 45,
            'nest': 'set x ' + '[expr ' * 3000 + '1' + ']' * 3000 + '\n',
            'glob': 'get_ports {*a*a*a*a*a*a*a*a*a*a*a*a*a*a*a*a*b}\n',
            'redos': 'get_ports -regexp {(a+)+b}\nget_ports -regexp {(a|aa)*c}\n',
            'dollars': 'set x "' + '$' * 300000 + '"\n',
        }
        res = {}
        for k, text in sorted(sdc.items()):
            t = _t.time()
            rc, out, err = run_rc(['check', '--sdc', w(k + '.sdc', text), '--json', ok])
            res[k] = (rc, _t.time() - t < 5)
        check('K: hostile SDC (list/concat doubling, 3000-deep [expr], glob and regexp ReDoS, 300k $) each < 5 s',
              res, {k: (0, True) for k in sdc})
        rc, out, err = run_rc(['check', '--sdc', w('r.sdc', 'get_ports -regexp {(a+)+b}\n'), '--json', ok])
        msgs = [f['message'] for f in json.loads(out)['findings'] if f['category'] == 'sdc-parse']
        check('K: nested-quantifier -regexp is refused with a message', any('nested quantifier' in m for m in msgs), True)
        flops = w('many.v', 'module top(input clk, input [1999:0] d, output reg [1999:0] q); '
                            'always @(posedge clk) q <= d; endmodule\n')
        rc, out, err = run_rc(['check', '--sdc', w('m.sdc', 'set x [get_cells *]\n' * 600), '--json', flops])
        msgs = [f['message'] for f in json.loads(out)['findings'] if f['category'] == 'sdc-parse']
        check('K: SDC work budget stops runaway object lists', any('work budget' in m for m in msgs), True)
        nest = w('nest.sv', 'module nest (input logic clk, input logic [1023:0] d, output logic [1023:0] q);\n'
                            ' logic [1023:0] r;\n always_ff @(posedge clk)\n  for (int i = 0; i < 1024; i++)\n'
                            '   for (int j = 0; j < 1024; j++)\n    for (int k = 0; k < 1024; k++)\n'
                            '     r[i] <= r[j] ^ d[k];\n assign q = r;\nendmodule\n')
        t = _t.time()
        d, _ = run(['summary', nest, '--time-limit', '5'])
        check('K/F8: 3 nested 1024 loops: conservative, fast', (d['registers'], _t.time() - t < 5),
              ({'flop': 1024}, True))
        rc, out, err = run_rc(['summary', nest, '--time-limit', '100000'])
        check('K/A13: --time-limit is capped', (rc, 'between' in err), (1, True))
        o = w('out.txt', 'keep\n')
        rc, out, err = run_rc(['summary', ok, '-o', o])
        check('A2/A12: -o refuses an existing file', (rc, 'exists' in err, open(o).read()), (1, True, 'keep\n'))
        rc, out, err = run_rc(['summary', ok, '-o', o, '--force'])
        check('A2/A12: --force overwrites', (rc, 'Design summary' in open(o).read()), (0, True))
        rc, out, err = run_rc(['summary', ok, '--allow-root', ''])
        check('A10: an empty --allow-root is an error', (rc, 'needs a directory' in err), (1, True))
        rc, out, err = run_rc(['summary', ok], env={'RTLNA_ALLOWED_DIRS': ':'})
        check('A10: RTLNA_ALLOWED_DIRS=":" is an error', (rc, 'names no directory' in err), (1, True))
        rc, out, err = run_rc(['summary', '-f', os.path.join(td, 'nope', 'x.f'), '--allow-root', os.path.join(td, 'in2')])
        rc2, out2, err2 = run_rc(['summary', '-f', w('x.f', 'ok.v\n'), '--allow-root', os.path.join(td, 'in2')])
        check('A8: missing and existing files outside the root give the same "not allowed" message',
              ('not allowed' in err, 'not allowed' in err2, 'not found' in err), (True, True, False))


def t_r3_loops():
    """Round 3: loop variable named like a generic (N14), generic loop drawing, assignment-pattern keys."""
    ls = case('r3_loopshadow.vhd')
    d, _ = run(['summary', ls])
    check('N14: for r in 0 to R-1: 8 flops, no undriven net', (d['registers'], d['undriven_nets']), ({'flop': 8}, 0))
    d, _ = run(['cone', ls, '--of', 'm_reg[1][2]/D'])
    check('N14: m_reg[1][2]/D <- d[2]', [p['point'] for p in d['points']], ['d[2]'])
    lv = case('r3_loopvar.sv')
    d, _ = run(['summary', lv])
    check('loop not unrolled + pattern keys: no undriven net', d['undriven_nets'], 0)
    d, _ = run(['cone', lv, '--of', 'r_reg[2]/D'])
    check('N15: conservative loop: bound n is in the D cone', sorted(p['point'] for p in d['points']),
          sorted(['d[%d]' % i for i in range(4)] + ['n[0]', 'n[1]']))
    x, errs, notes, _ = _sch([lv])
    idx = [c for c in _cells(x) if (c.get('params') or {}).get('op') == 'loop_index']
    check('schematic: generic loop iteration has a loop_index driver, no undriven net', (errs, notes, len(idx)),
          ([], [], 1))
    rc, out, err = run_rc(['summary', lv, '-o', os.devnull])
    check('-o to a device (/dev/null) is written without --force', rc, 0)


def t_r4_blackbox_clock():
    """Round 4 F10: black-box clock pins are clock pins (no clock-as-data, no clock-flagged data nets, cdc tags)."""
    bb = case('r4_bbclk.vhd')
    d, _ = run(['check', bb])
    check('F10: no clock-as-data finding behind black boxes',
          [f['message'][:60] for f in d['findings'] if f['category'] == 'clock-as-data'], [])
    x, errs, notes, _ = _sch([bb])
    check('F10: only clk is a clock net in the schematic (dout, dx are data)',
          sorted(n['name'] for v in x['views'] for n in v['nets'] if n.get('clock')), ['clk'])
    d, _ = run(['cone', bb, '--of', 'y_reg[0]/D'])
    check('F10: y_reg[0]/D is launched by the clocked black box u_ram', [p['point'] for p in d['points']],
          ['u_ram'])
    d, _ = run(['summary', bb])
    check('F10: flop count unchanged (17), both black boxes in the doubt line',
          (d['registers'].get('flop'), d['results_may_be_wrong_names'].get('undefined modules/entities')),
          (17, ['ram16x8', 'missing_ent']))
    d, _ = run(['cdc', case('r4_bbcdc.sv')])
    check('F10: cdc rows through / into black boxes are tagged, not NO-SYNC',
          sorted((r['capture'], r['status'][0]) for r in d['crossings']),
          [('m_q_reg', 'THROUGH-BLACKBOX(u_mix: unknown)'), ('u_sync', 'INTO-BLACKBOX(u_sync: unknown)')])
    rc, out, err = run_rc(['summary', case('r4_bbcdc.sv')])
    check('F10/N27: the stderr doubt line names the undefined modules without -v',
          'undefined modules/entities 2 (sync_cell, mix_cell)' in err or
          'undefined modules/entities 2 (mix_cell, sync_cell)' in err, True)


def t_r4_package_generate():
    """Round 4 F11/F12: missing VHDL package named and counted; unknown function width from context; generate
    indices in constants (VHDL and SV)."""
    pk = case('r4_pkg.vhd')
    rc, out, err = run_rc(['summary', pk])
    check('F11: missing package named on stderr without -v and in RESULTS MAY BE WRONG',
          ('missing packages 1 (missing_pkg)' in err, 'RESULTS MAY BE WRONG   missing packages 1 (missing_pkg)' in out),
          (True, True))
    x, errs, notes, _ = _sch([pk])
    cells = {c['name']: c for c in _cells(x)}
    sub = [c for c in cells.values() if c['type'] == 'SUB'][0]
    fn = [c for c in cells.values() if (c.get('params') or {}).get('op') == 'function'][0]
    check('F11: f_w(b) result is 4 bits (width of the other operand), SUB B pin 4 bits',
          (fn['width'], _pin(sub, 'B')['width'], errs), (4, 4, []))
    check('F12: VHDL generate copies compare with 0 and 1',
          [_pin(c, 'B').get('const') for c in sorted((c for c in cells.values() if c['type'] == 'EQ'),
                                                     key=lambda c: c['name'])], ['0', '1'])
    x, errs, notes, _ = _sch([case('r4_genv.sv')])
    eqs = sorted((c['name'], _pin(c, 'B').get('const')) for c in _cells(x) if c['type'] == 'EQ')
    check('F12: SV genvar copies compare with 0..3', [v for _, v in eqs], ['0', '1', '2', '3'])
    ands = sorted(_pin(c, 'B').get('const') for c in _cells(x) if c['type'] == 'AND')
    check('F12: (i + 1 == W) evaluated per copy (one true, three false), no expression text',
          ands, ["1'd0", "1'd0", "1'd0", "1'd1"])
    allc = []
    for f in ('r4_pkg.vhd', 'r4_genv.sv', 'r3_rev.sv', 'eq_pair.vhd', 'r4_unsized.sv'):
        y, _, _, _ = _sch([case(f)])
        allc += [c for v in y['views'] for c in v['cells'] if c['type'] == 'CONST']
    check('F12: every CONST value is a literal or a number (never expression text)',
          [c['params']['value'] for c in allc if not re.match(r"^(\d+'[sS]?[bodhBODH][0-9a-fA-FxXzZ_?]+|'[01xXzZ]|"
                                                              r"\d+|'[bodhBODH][0-9a-fA-F_]+|\{.*\})$",
                                                              c['params']['value'])], [])


def t_r4_blocking():
    """Round 4 F13/F14: SV blocking temporaries in always_ff; block-local declarations keep their width."""
    bk = case('r4_blk.sv')
    d, _ = run(['summary', bk])
    check('F13: 32 flops (no t / u registers; tq is read outside its block and stays), no undriven net',
          (d['registers'], d['undriven_nets']), ({'flop': 32}, 0))
    got = {}
    for pin in ('m1_reg[0]/D', 'm2_reg[0]/D', 'tq_reg[2]/D', 'y_reg[3]/D', 'cnt_reg[3]/D'):
        d, _ = run(['cone', bk, '--of', pin])
        got[pin] = sorted(p['point'] for p in d['points'])
    check('F13/F14: cones read the new value of the temporaries and the full width of block locals', got,
          {'m1_reg[0]/D': ['d[0]'], 'm2_reg[0]/D': ['d[7]'], 'tq_reg[2]/D': ['d[2]'],
           'y_reg[3]/D': ['a[3]', 'b[3]'], 'cnt_reg[3]/D': ['d[%d]' % i for i in range(8)]})
    x, errs, notes, _ = _sch([bk])
    check('F13: schematic registers agree with the timing graph',
          (errs, notes, sorted(c['name'] for c in _cells(x) if c['type'].startswith('DFF'))),
          ([], [], ['cnt_reg', 'm1_reg', 'm2_reg', 'tq_reg', 'y_reg']))


def t_r4_resets():
    """Round 4 F15: sync reset under an async reset; constant (tied) resets are not counted."""
    rs = case('r4_rst.vhd')
    d, _ = run(['resets', rs])
    check('F15: SYNC_RESET=1: async reset tied inactive, sync resets listed',
          (sorted((r['reset'], r['type'], r['flops']) for r in d['resets']), d['async_registers']),
          ([('arst', 'async (tied inactive)', 4), ('arst2', 'async', 4), ('srst', 'sync', 4),
            ('srst2', 'sync', 4)], 4))
    d, _ = run(['resets', rs, '-G', 'SYNC_RESET=0'])
    check('F15: SYNC_RESET=0: async on rst_i, sync tied inactive',
          (sorted((r['reset'], r['type'], r['flops']) for r in d['resets']), d['async_registers']),
          ([('arst', 'async', 4), ('arst2', 'async', 4), ('srst', 'sync (tied inactive)', 4),
            ('srst2', 'sync', 4)], 8))
    d, _ = run(['resets', case('r3_intrst.vhd')])
    check('F15: earlier reset report unchanged', [(r['reset'], r['type'], r['flops']) for r in d['resets']],
          [('mgr_rst', 'async', 4)])


def t_r4_unsized():
    """Round 4 F16: unsized literals / narrower values zero-extend to the target."""
    us = case('r4_unsized.sv')
    rc, out, err = run_rc(['summary', us])
    check('F16: no undriven bits, no doubt line', ('undriven_nets          0' in out, 'results may be wrong' in err),
          (True, False))
    d, _ = run(['cone', us, '--of', 'q4_reg[2]/D'])
    d2, _ = run(['cone', us, '--of', 'q4_reg[40]/D'])
    check('F16: q4 = n zero-extended: bit 2 from n[2], bit 40 constant',
          ([p['point'] for p in d['points']], d2['points']), (['n[2]'], []))
    d, _ = run(['summary', case('r3_generic_kind.vhd'), '-G', 'N=2.5'])
    check('N18: -G N=2.5 for an integer generic is refused, default kept',
          (d['registers']['flop'], any('2.5 is not an integer' in w for w in d['warning_list'])), (4, True))


def t_r4_security():
    """Round 4 S18-S20, A14-A16, N19: wide black boxes, Liberty parser/gz, cooperative stops, -o FIFO, time limit."""
    import tempfile
    import time as _t
    import gzip
    with tempfile.TemporaryDirectory() as td:
        def w(name, text, gz=False):
            p = os.path.join(td, name)
            with (gzip.open(p, 'wt') if gz else open(p, 'w')) as f:
                f.write(text)
            return p
        res = {}
        for W in (4096, 65536):
            half = min(W, 32768)
            n = W // half
            decl = ', '.join('input [%d:0] din%d' % (half - 1, k) for k in range(n))
            outs = ', '.join('output reg [%d:0] q%d' % (half - 1, k) for k in range(n))
            conn = ', '.join('.a%d(din%d), .y%d(w%d)' % (k, k, k, k) for k in range(n))
            src = 'module top(input clk, %s, %s);\n%s\nbb u0(%s);\nalways @(posedge clk) begin %s end\nendmodule\n' % (
                decl, outs, '\n'.join('wire [%d:0] w%d;' % (half - 1, k) for k in range(n)), conn,
                ' '.join('q%d <= w%d;' % (k, k) for k in range(n)))
            f = w('bb%d.v' % W, src)
            for cmd in (['summary'], ['export', '--format', 'schematic', '-o', os.devnull], ['paths', '-n', '3'],
                        ['cdc'], ['check'], ['resets'], ['pairs', '-n', '3'], ['skew', '-n', '3']):
                t = _t.time()
                p = subprocess.run(['/usr/bin/time', '-l', sys.executable, '-I', '-B', RTLNA] + cmd + [f],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                                   timeout=60) if sys.platform == 'darwin' else \
                    subprocess.run([sys.executable, '-I', '-B', RTLNA] + cmd + [f], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
                m = re.search(r'(\d+)\s+maximum resident set size', p.stderr)
                mb = int(m.group(1)) >> 20 if m else 0
                res[(W, cmd[0])] = (p.returncode, _t.time() - t < 10, mb < 500)
        check('S18: 4096- and 65536-bit black-box buses: every command < 10 s and < 500 MB',
              sorted(k for k, v in res.items() if v != (0, True, True)), [])
        stack = w('stack.lib', 'library(x){ cell(c){ ' + 'g(){ ' * 20000 + 'pin(a){} ' * 20000 + '} ' * 20000 +
                  '} }\n')
        ok = w('ok.v', 'module top(input clk, input d, output reg q); always @(posedge clk) q <= d; endmodule\n')
        t = _t.time()
        rc, out, err = run_rc(['summary', '--no-cache', '--lib', stack, ok])
        check('S19: deeply nested Liberty groups parse in linear time', (rc, _t.time() - t < 5), (0, True))
        big = w('dense.lib.gz', 'library(x){ cell(c){ ' + 'ab;' * 3600000 + ' } }\n', gz=True)
        rc, out, err = run_rc(['summary', '--no-cache', '--lib', big, ok])
        check('S20: a Liberty .gz expanding past 12x / 8 MB is refused', (rc, '12x its size' in err), (1, True))
        rc, out, err = run_rc(['summary', '--no-cache', '--lib', stack, '--time-limit', '1', ok])
        check('S19: the time limit is armed before Liberty is read (1 s limit, no traceback)',
              'Traceback' in err, False)
        res = {}
        for k, pat in (('opt', 'a?' * 40 + 'a' * 40), ('bounded', 'a{0,99}' * 6), ('grp_opt', '(a|aa)?c'),
                       ('grp_rng', '(a+){1,5}b'), ('named_backref', '(?P<x>a*)(?P=x)c')):
            rc, out, err = run_rc(['check', '--json', '--sdc', w(k + '.sdc', 'get_ports -regexp {%s}\n' % pat), ok])
            res[k] = any('not supported' in f['message'] for f in json.loads(out)['findings'])
        check('A14: regexp guard refuses ?, {m,n} chains and quantified groups, named back-references', res,
              dict(opt=True, bounded=True, grp_opt=True, grp_rng=True, named_backref=True))
        rc, out, err = run_rc(['check', '--json', '--sdc', w('ok.sdc', 'get_ports -regexp {(?:d|clk)}\n'), ok])
        check('A14: ordinary -regexp still works', [f['message'] for f in json.loads(out)['findings']
                                                    if 'not supported' in f['message']], [])
        cf = w('cf.v', 'module top(input clk, input [3:0] d, output reg [3:0] q);\n'
                       'function automatic integer f4(input integer n); integer i, s; begin s = 0;\n'
                       'for (i = 0; i < 3000; i = i + 1) s = s + n; f4 = s; end endfunction\n'
                       'function automatic integer f3(input integer n); integer i, s; begin s = 0;\n'
                       'for (i = 0; i < 3000; i = i + 1) s = s + f4(i); f3 = s; end endfunction\n'
                       'localparam integer P = f3(1);\nalways @(posedge clk) q <= d + P;\nendmodule\n')
        t = _t.time()
        rc, out, err = run_rc(['summary', cf])
        check('A14: nested constant functions stop at the run budget (no SIGALRM needed)',
              (rc, _t.time() - t < 8), (0, True))
        esc = w('esc.v', 'module top(input clk, input d, output q);\nreg \\r' + '[0]' * 30000 + 'x ;\n'
                         'always @(posedge clk) \\r' + '[0]' * 30000 + 'x  <= d;\nassign q = \\r' + '[0]' * 30000 +
                         'x ;\nendmodule\n')
        t = _t.time()
        rc, out, err = run_rc(['summary', esc])
        check('A14: register naming is linear (30000 bracket pairs in an escaped name)', (rc, _t.time() - t < 5),
              (0, True))
        if hasattr(os, 'mkfifo'):
            ff = os.path.join(td, 'fifo')
            os.mkfifo(ff)
            t = _t.time()
            rc, out, err = run_rc(['summary', ok, '-o', ff, '--force'])
            check('A15: -o onto a FIFO is refused at once (also with --force)',
                  (rc, 'not a regular file' in err, _t.time() - t < 5), (1, True, True))
        rc, out, err = run_rc(['--help'])
        p = subprocess.run([sys.executable, '-I', '-B', RTLNA, 'summary', '--help'], stdout=subprocess.PIPE,
                           universal_newlines=True)
        check('A16: the default time limit is a fixed 8 s',
              'default 8 s, whatever the input size' in ' '.join(p.stdout.split()), True)
        with open(os.path.join(SKILL, 'INSTALL.md')) as f:
            inst = f.read()
        check('N19: INSTALL Verify export line can run twice (--force)',
              all('--force' in ln for ln in inst.splitlines() if ' -o ' in ln and 'rtlna.py' in ln), True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.parse_args()
    for t in (t_ternary_polarity, t_packed_widths, t_generated_clock_cppr, t_sv_r1, t_preproc, t_eq_pair,
              t_vhdl_features, t_mixed, t_vhdl_sdc, t_cdc_sync_reset, t_schematic, t_r2_reset_forms,
              t_r2_resets_report, t_r2_loops, t_r2_casts, t_r2_sdc_expr, t_r2_cli, t_r2_budgets,
              t_r3_variables, t_r3_unit_params, t_r3_blackbox, t_r3_types, t_r3_checks, t_r3_schematic,
              t_r3_security, t_r3_loops,
              t_r4_blackbox_clock, t_r4_package_generate, t_r4_blocking, t_r4_resets, t_r4_unsized,
              t_r4_security):
        print('## %s - %s' % (t.__name__, t.__doc__))
        try:
            t()
        except Exception as e:          # report and continue with the next group
            RESULTS.append(False)
            print('FAIL  %s raised %s: %s' % (t.__name__, type(e).__name__, e))
    bad = RESULTS.count(False)
    print('\n%d checks, %d failed' % (len(RESULTS), bad))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())

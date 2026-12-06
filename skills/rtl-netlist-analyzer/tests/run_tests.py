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


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.parse_args()
    for t in (t_ternary_polarity, t_packed_widths, t_generated_clock_cppr):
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

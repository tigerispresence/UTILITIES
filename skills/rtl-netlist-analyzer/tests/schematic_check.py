#!/usr/bin/env python3
"""Structural checks for an `export --format schematic` JSON file (test helper).

Usage:  python3 tests/schematic_check.py FILE.json [--quiet]

Checks every view: unique net names, every pin/port names a declared net, pin width equals the net
width or the [hi, lo] slice, slices inside the net, each net bit driven at most once (cell outputs and
input ports), required fields present.  Prints the problems (at most 30) and exits 1 if there are any.
"""
import json
import sys

REQ_CELL = ('id', 'name', 'type', 'width', 'src', 'pins')
TYPES = {'DFF', 'DFFR', 'DFFE', 'DFFRE', 'LATCH', 'MUX', 'ADD', 'SUB', 'MUL', 'CMP', 'EQ', 'AND', 'OR', 'XOR',
         'XNOR', 'NOT', 'BUF', 'REDUCE', 'CONCAT', 'SPLIT', 'SHIFT', 'CONST', 'LOGIC', 'INST', 'CELL', 'ICG'}


def problems(d):
    out = []
    if d.get('schema') != 'rtlna-schematic/1':
        out.append('schema field is %r' % d.get('schema'))
    for v in d['views']:
        where = 'view %r' % v['path']
        nets = {}
        for n in v['nets']:
            if n['name'] in nets:
                out.append('%s: duplicate net %s' % (where, n['name']))
            nets[n['name']] = n['width']
        drv = {}

        def chk(owner, p, driving):
            if p.get('interface'):
                for nn in p['nets']:
                    if nn not in nets:
                        out.append('%s: %s pin %s names undeclared net %s' % (where, owner, p['name'], nn))
                return
            if 'const' in p or p.get('unconnected'):
                return
            if 'net' not in p:
                out.append('%s: %s pin %s has no net/const' % (where, owner, p['name']))
                return
            if p['net'] not in nets:
                out.append('%s: %s pin %s names undeclared net %s' % (where, owner, p['name'], p['net']))
                return
            w = nets[p['net']]
            if 'bits' in p:
                hi, lo = p['bits']
                if not (0 <= lo <= hi < w) or hi - lo + 1 != p['width']:
                    out.append('%s: %s pin %s bad slice %s of %s[%d]' % (where, owner, p['name'], p['bits'],
                                                                          p['net'], w))
                rng = range(lo, hi + 1)
            else:
                if p['width'] != w:
                    out.append('%s: %s pin %s width %d != net %s width %d' % (where, owner, p['name'], p['width'],
                                                                              p['net'], w))
                rng = range(w)
            if driving:
                for b in rng:
                    k = (p['net'], b)
                    if k in drv:
                        out.append('%s: net %s[%d] driven by %s and %s' % (where, p['net'], b, drv[k], owner))
                    drv[k] = owner
        for p in v['ports']:
            chk('port', p, p['dir'] == 'in')
        for c in v['cells']:
            for f in REQ_CELL:
                if f not in c:
                    out.append('%s: cell %s lacks %s' % (where, c.get('name'), f))
            if c.get('type') not in TYPES:
                out.append('%s: cell %s has unknown type %s' % (where, c.get('name'), c.get('type')))
            for p in c['pins']:
                chk('%s(%s)' % (c['name'], c['id']), p, p['dir'] == 'out')
    return out


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ('-h', '--help'):
        print(__doc__)
        return 0
    try:
        with open(sys.argv[1]) as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        print('cannot read %s: %s' % (sys.argv[1], e))
        return 2
    pr = problems(d)
    for p in pr[:30]:
        print(p)
    if '--quiet' not in sys.argv:
        print('%d problem(s); %s' % (len(pr), d.get('stats')))
    return 1 if pr else 0


if __name__ == '__main__':
    sys.exit(main())

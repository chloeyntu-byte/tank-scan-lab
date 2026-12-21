"""Netlist-level headless tank scan: netlist rewriting and result reading (no simulator needed)."""
import os
import tempfile
import unittest
from types import SimpleNamespace

from caplab import headless

DATA = os.path.join(os.path.dirname(__file__), 'data')


def args(**kw):
    base = dict(netlist=os.path.join(DATA, 'headless_tank.scs'), tb=os.path.join(DATA, 'headless_tb.scs'), subckt='TANK',
                port=['OUTP', 'OUTN'], port2=None, roles=None, code_param='BANK', codes='0:2', code_sets=None,
                start='2G', stop='8G', points='11', sweep='linear', f_ref='10M')
    base.update(kw)
    return SimpleNamespace(**base)


class Build(unittest.TestCase):
    def test_modules_probes_and_fixture(self):
        spec = {'modules': {'CORE': ['G*']}, 'roles': {'CORE': 'gm', 'CA': 'array', 'RA': 'load'}}
        m = headless.build(args(), spec)
        # the coupled windings and their series resistors form one inductor module only if grouped; K1 joins LP/LN
        self.assertEqual(m['roles']['CORE'], 'gm')
        self.assertIn('inductor', m['roles'].values())
        coupled = [k for k in m['members'] if k.startswith('Coupled')]
        self.assertEqual(len(coupled), 1)
        self.assertEqual(sorted(m['members'][coupled[0]]), ['K1', 'LN', 'LP'])
        nets = {p['net'] for p in m['probes']}
        self.assertTrue({'CAL_P', 'CAL_N'} <= nets)
        self.assertNotIn('VSS', nets)             # tied to ground in the testbench
        self.assertNotIn('VDD', nets)             # ideal supply: AC ground
        self.assertIn('zp', nets)                 # shared by LP and RSP (different modules)
        self.assertIn('TSLI0 (OUTN OUTP) isource', m['circuit'])
        self.assertIn('dcblock', m['circuit'])

    def test_testbench_rewrite(self):
        a = args()
        m = headless.build(a, {})
        text = headless.tb_text(a, m, [1e9, 2e9], headless.parse_codes(a))
        self.assertNotIn(' hb ', text)
        self.assertNotIn('dcOp dc', text)
        self.assertIn('include "tsl_circuit.scs"', text)
        self.assertIn('tslc2_BANK alter param=BANK value=2', text)
        self.assertEqual(text.count(' ac values='), 3 * 2)
        self.assertIn('save DUT.OUTN', text)

    def test_port2_needs_four_modes(self):
        a = args(port2=['OUTP', 'OUTN'], port=['OUTP', 'OUTN'])
        m = headless.build(a, {})
        text = headless.tb_text(a, m, [1e9], [{}])
        self.assertEqual(text.count(' ac values='), 4)


class Read(unittest.TestCase):
    def test_nutascii(self):
        raw = ('Title: x\nPlotname: AC Analysis `ac_0_0\': freq = (1 GHz -> 2 GHz)\nFlags: complex\nNo. Variables:        3\n'
               'No. Points:        2\nVariables:\t0\tfreq\tHz\n\t\t1\tDUT.TSLP0:p\tA\n\t\t2\tDUT.OUTP\tV\nValues:\n'
               ' 0\t1000000000,0\n\t0.5,-0.25\n\t1.2344281244982,-0.013135091095613\n'
               ' 1\t2000000000,0\n\t1,0\n\t2,3\n')
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'tsl.raw')
            open(path, 'w').write(raw)
            plots = headless.read_nutascii(path)
        rows = plots['ac_0_0']
        self.assertEqual([f for f, _ in rows], [1e9, 2e9])
        self.assertEqual(rows[0][1]['DUT.OUTP'], complex(1.2344281244982, -0.013135091095613))
        self.assertEqual(rows[1][1]['DUT.TSLP0:p'], 1 + 0j)



class Safety(unittest.TestCase):
    def test_spectre_value_is_quoted(self):
        self.assertEqual(headless.spectre_command('spectre'), 'spectre')
        self.assertEqual(headless.spectre_command('spectre +aps'), 'spectre +aps')
        tmp = tempfile.mkdtemp(prefix='tsl_hl_')
        self.addCleanup(__import__('shutil').rmtree, tmp, True)
        exe = os.path.join(tmp, 'my tools', 'spectre')
        os.makedirs(os.path.dirname(exe))
        open(exe, 'w').close()
        self.assertEqual(headless.spectre_command(exe), "'%s'" % exe)
        self.assertEqual(headless.spectre_command('spectre; touch x'), "'spectre;' touch x")
        self.assertEqual(headless.spectre_command('$(touch x)'), "'$(touch' 'x)'")
        with self.assertRaises(headless.HeadlessError):
            headless.spectre_command('')

    def test_no_shell_injection_through_spectre(self):
        import shutil
        tmp = tempfile.mkdtemp(prefix='tsl_hl_')
        self.addCleanup(shutil.rmtree, tmp, True)
        flag = os.path.join(tmp, 'pwned')
        folder = os.path.join(tmp, "run 1; touch '%s'" % flag)
        a = SimpleNamespace(spectre='/bin/true; touch %s; $(touch %s)' % (flag, flag), env_script=None, lock_prefix='')
        with self.assertRaises(headless.HeadlessError):
            headless.run_spectre(a, folder, '', '')
        self.assertFalse(os.path.exists(flag))
        self.assertTrue(os.path.isfile(os.path.join(folder, 'tsl.scs')))

    def test_points_at_least_two(self):
        from unittest import mock
        base = ['--netlist', 'n', '--tb', 't', '--subckt', 'S', '--port', 'P', 'N', '--out', 'o']
        self.assertEqual(headless._parser().parse_args(base).points, 121)
        self.assertEqual(headless._parser().parse_args(base + ['--points', '2']).points, 2)
        with mock.patch('sys.stderr'):
            for bad in ('1', '0', '-3', 'many'):
                with self.assertRaises(SystemExit):
                    headless._parser().parse_args(base + ['--points', bad])
        g, a, b = headless.grid(args(points=2, sweep='log', f_ref=''))
        self.assertEqual(g, [2e9, 8e9])


if __name__ == '__main__':
    unittest.main()


TAIL = dict(netlist=os.path.join(DATA, 'headless_tail.scs'), tb=os.path.join(DATA, 'headless_tail_tb.scs'),
            subckt='TAILVCO', code_param='MAIN_CODE', codes='0')


class CommonNodes(unittest.TestCase):
    def test_build_with_common_node(self):
        a = args(common=['S'], **TAIL)
        spec = {'modules': {'CORE': ['G*', 'RD*'], 'TAIL': ['LT', 'CT', 'RT'], 'IND': ['LP', 'LN', 'RS*']},
                'roles': {'CORE': 'gm', 'IND': 'inductor', 'CA': 'array', 'RA': 'array', 'TAIL': 'load'}}
        m = headless.build(a, spec)
        self.assertEqual(m['plan']['extra_nets'], ['CAL_X1'])
        self.assertFalse(m['plan']['port2'])
        nets = {p['net'] for p in m['probes'] if p['instance'] in ('CORE', 'TAIL')}
        self.assertIn('CAL_X1', nets)
        self.assertNotIn('S', nets)
        self.assertIn('TSLIX1 (0 S) isource', m['circuit'])
        self.assertIn('TSLR_CAL_X1 (TSLF_CAL_X1 0) resistor r=50', m['circuit'])
        text = headless.tb_text(a, m, [1e9, 2e9], headless.parse_codes(a))
        self.assertEqual(text.count(' ac values='), 3)
        # the same through roles.json "common"
        m2 = headless.build(args(**TAIL), dict(spec, common=['S']))
        self.assertEqual(m2['common'], ['S'])

    def test_common_net_checks(self):
        with self.assertRaises(headless.HeadlessError):
            headless.build(args(common=['OUTP'], **TAIL), {})
        with self.assertRaises(headless.HeadlessError):
            headless.build(args(common=['nonexistent'], **TAIL), {})

    def test_mode_gain_is_an_exact_indicator(self):
        for n in (2, 3, 4, 5, 6):
            for m in range(n):
                expr = headless.mode_gain(m, n)
                for k in range(n):
                    self.assertEqual(eval(expr.replace('TSL_MODE', str(k))), 1 if k == m else 0, (n, m, k, expr))

    def test_samples_for_three_nets(self):
        from caplab.linalg import kron_reduce, solve
        from caplab.loss_native import state_layout
        y = [[0.02 + 0.01j, -0.015, -0.003], [-0.012, 0.021 - 0.004j, -0.004], [-0.002, -0.005, 0.03 + 0.02j]]
        st = []
        for keys, key3, src in state_layout(False, 1):
            a = [[y[i][j] + (0.02 if i == j else 0) for j in range(3)] for i in range(3)]
            st.append((solve(a, list(src)), {}))
        a = SimpleNamespace(port2=None)
        spectrum, loss = headless.samples_for(a, {1e9: st}, {'code': 0}, n_extra=1)
        row = spectrum[0]
        red = kron_reduce(y, [0, 1])
        self.assertAlmostEqual(complex(row['Y12_G_S'], row['Y12_B_S']), red[0][1], places=12)
        self.assertEqual(row['Y_full_nets'], ['CAL_P', 'CAL_N', 'CAL_X1'])
        self.assertAlmostEqual(complex(*row['Y_full'][2 * 3 + 1]), y[2][1], places=12)
        self.assertEqual(sorted(k for k in loss[0] if 'input3' in k), ['cm_input3', 'input3', 'x1_input3'])


class MultiParamCodes(unittest.TestCase):
    def test_tracking_registers(self):
        codes = headless.parse_codes(args(code_param='MAIN_CODE,AUX_CODE', codes='0:2,7'))
        self.assertEqual(codes, [{'MAIN_CODE': v, 'AUX_CODE': v} for v in (0, 1, 2, 7)])
        a = args(code_param='MAIN_CODE, AUX_CODE', codes='3', **{k: v for k, v in TAIL.items() if k not in ('code_param', 'codes')})
        m = headless.build(a, {})
        text = headless.tb_text(a, m, [1e9], headless.parse_codes(a))
        self.assertIn('tslc0_MAIN_CODE alter param=MAIN_CODE value=3', text)
        self.assertIn('tslc0_AUX_CODE alter param=AUX_CODE value=3', text)

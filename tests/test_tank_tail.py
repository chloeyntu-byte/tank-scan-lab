"""Tail-current gm core (sources on a common node S, S -> tail impedance), against an analytic network.

The synthetic records use the native format.  With S measured as a common node ("--common S", plan
extra_nets = ['CAL_X1']) there are three raw excitations (P->N, into P, into S) and 50-ohm ground
ports on P, N and S; without it only P/N are measured (two excitations) and S is an internal net.

Expected values follow a device-level cancellation: the gm (V_g - V_S) stamps are removed from the
full nodal matrix, the floating 1 A drive is solved, G_loss = Re(1/Z11_off), G_neg = G_loss - Re(1/Z11_on).
Without the common node the identified P/N cross terms read about gm/2 (the old behaviour).
"""
import math
import unittest

from caplab import tank_scan
from caplab.linalg import kron_reduce, solve
from caplab.loss_native import state_layout

L_HALF, R_SER = 0.5e-9, 1.0          # inductor halves P-VDD, N-VDD (VDD = AC ground)
C_ARR, G_ARR = 0.6e-12, 0.2e-3       # array P-N
GM, GDS, CGS = 15.6e-3, 1.2e-3, 0.1e-12
LT, CT, GT = 1.0e-9, 1.0e-12, 0.3e-3  # tail: series L from S, then C || G to ground


def modules(f, v, cp=0.0):
    """instance -> [(pin, node index or ground label, voltage, current INTO the terminal)]; v = (P, N, S)."""
    w = 2 * math.pi * f
    vp, vn, vs = v
    yl = 1 / (R_SER + 1j * w * L_HALF)
    ya = G_ARR + 1j * w * C_ARR
    yt = 1 / (1j * w * LT + 1 / (GT + 1j * w * CT))
    d1 = GM * (vn - vs) + GDS * (vp - vs)       # M1: drain P, gate N, source S
    d2 = GM * (vp - vs) + GDS * (vn - vs)       # M2: drain N, gate P, source S
    g1 = 1j * w * CGS * (vn - vs)
    g2 = 1j * w * CGS * (vp - vs)
    out = {
        'IND': [('A', 0, vp, yl * vp), ('B', 1, vn, yl * vn), ('CT', 'CAL_VDD', 0j, -yl * (vp + vn))],
        'ARR': [('P', 0, vp, ya * (vp - vn)), ('N', 1, vn, ya * (vn - vp))],
        'GM': [('DP', 0, vp, d1), ('DN', 1, vn, d2), ('GN', 1, vn, g1), ('GP', 0, vp, g2),
               ('S', 2, vs, -(d1 + d2 + g1 + g2))],
        'TAIL': [('S', 2, vs, yt * vs), ('G', 'CAL_VSS', 0j, -yt * vs)],
    }
    if cp:
        out['PAR'] = [('P', 0, vp, 1j * w * cp * vp), ('G', 'CAL_VSS', 0j, -1j * w * cp * vp)]
    return out


def matrix(f, cp=0.0):
    cols = []
    for k in range(3):
        v = [1.0 if i == k else 0.0 for i in range(3)]
        cur = modules(f, v, cp)
        cols.append([sum(i for pins in cur.values() for _, net, _, i in pins if net == n) for n in range(3)])
    return [[cols[j][i] for j in range(3)] for i in range(3)]


def cancelled(y):
    """Device-level cancellation: remove the gm (V_g - V_S) stamps of both devices."""
    off = [row[:] for row in y]
    for d, g in ((0, 1), (1, 0)):
        off[d][g] -= GM
        off[d][2] += GM
        off[2][g] += GM
        off[2][2] -= GM
    return off


def z11(y):
    v = solve(y, [1, -1, 0])
    return v[0] - v[1]


def records(freqs, common=True, cp=0.0):
    labels = ['CAL_P', 'CAL_N', 'CAL_X1' if common else 'S']
    probes, order = [], []
    for inst, pins in modules(1e9, [1, 0, 0], cp).items():
        for pin, net, _, _ in pins:
            probes.append({'instance': inst, 'pin': pin, 'net': labels[net] if isinstance(net, int) else net})
            order.append((inst, pin))
    plan = {'probes': probes, 'port_fixture': 'ground_50ohm_each', 'port2': False,
            'instances': [{'id': i, 'kind': None, 'cell': i.lower()} for i in modules(1e9, [1, 0, 0], cp)]}
    if common:
        plan['extra_nets'] = ['CAL_X1']
    layout = state_layout(False, 1 if common else 0)
    nfix = 3 if common else 2
    loss, spectrum = [], []
    for f in freqs:
        y = matrix(f, cp)
        a = [[y[i][j] + (1 / 50 if i == j and i < nfix else 0) for j in range(3)] for i in range(3)]
        item = {'frequency_Hz': f}
        for keys, key3, src in layout:
            v = solve(a, list(src) + [0] * (3 - len(src)))
            cur = modules(f, v, cp)
            pins = {}
            for idx, (inst, pin) in enumerate(order):
                _, _, vv, ii = next(x for x in cur[inst] if x[0] == pin)
                pins[str(idx)] = [vv.real, vv.imag, ii.real, ii.imag]
            item[keys[0]] = [v[0].real, v[0].imag, v[1].real, v[1].imag]
            if common:
                item[key3] = [v[2].real, v[2].imag]
            item[keys[2]] = pins
        loss.append(item)
        red = kron_reduce(y, [0, 1])
        row = {'code': 0, 'frequency_Hz': f}
        for (i, j), ij in zip(((0, 0), (0, 1), (1, 0), (1, 1)), ('11', '12', '21', '22')):
            row['Y%s_G_S' % ij], row['Y%s_B_S' % ij] = red[i][j].real, red[i][j].imag
        if common:
            row['Y_full'] = [[y[i][j].real, y[i][j].imag] for i in range(3) for j in range(3)]
            row['Y_full_nets'] = labels
        spectrum.append(row)
    return plan, loss, spectrum


def expected(f, cp=0.0):
    y = matrix(f, cp)
    on, off = z11(y), z11(cancelled(y))
    g_loss = (1 / off).real
    return g_loss, g_loss - (1 / on).real


ROLES = {'IND': 'inductor', 'ARR': 'array', 'GM': 'gm', 'TAIL': 'load', 'PAR': 'load'}
FREQS = [10e6] + [4e9 + k * 2e6 for k in range(2501)]


class TailCore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plan, loss, spectrum = records(FREQS, common=True)
        cls.common = tank_scan.analyze_samples(spectrum, loss, plan, ROLES, 'active', sweep_start=4e9)['result']
        plan, loss, spectrum = records(FREQS, common=False)
        cls.plain = tank_scan.analyze_samples(spectrum, loss, plan, ROLES, 'active', sweep_start=4e9)['result']

    def test_common_node_gives_device_gm_and_split(self):
        r = self.common
        self.assertTrue(r['available'], r.get('reason'))
        self.assertAlmostEqual(r['gm_ref_S'] / GM, 1, places=6)
        g_loss, g_neg = expected(r['f0_Hz'])
        self.assertLess(abs(r['G_loss_S'] / g_loss - 1), 1e-3)
        self.assertLess(abs(r['G_neg_S'] / g_neg - 1), 1e-3)
        self.assertLess(abs(r['margin'] / (g_neg / g_loss) - 1), 1e-3)
        self.assertLess(abs(r['gain'] / (GM / g_loss) - 1), 1e-3)     # gm * Rp(LC+loading)
        self.assertLess(r['module_sum_error'], 1e-9)
        shares = {c['module']: c['share_pct'] for c in r['contributions']}
        self.assertAlmostEqual(sum(shares.values()), 100, places=5)

    def test_without_common_node_gm_reads_about_half(self):
        """The old behaviour, documented: only P/N measured, the tail pair's cross terms read ~gm/2."""
        r = self.plain
        self.assertTrue(r['available'], r.get('reason'))
        self.assertLess(r['gm_ref_S'] / GM, 0.7)
        self.assertAlmostEqual(r['f0_Hz'] / self.common['f0_Hz'], 1, places=6)
        g_loss, g_neg = expected(r['f0_Hz'])
        self.assertGreater(abs(r['G_neg_S'] / g_neg - 1), 0.2)
        # here G_loss even turns negative (the halved G_neg no longer covers the core loading): no margin
        self.assertTrue(r['margin'] is None or r['margin'] < 0.8 * self.common['margin'])
        self.assertLess(r['G_loss_S'], 0.5 * g_loss)

    def test_asymmetric_tank(self):
        """Extra P-side capacitance: S moves under the differential drive; the split still matches."""
        plan, loss, spectrum = records(FREQS, common=True, cp=0.05e-12)
        r = tank_scan.analyze_point(spectrum, loss, plan, ROLES, 'active', sweep_start=4e9)
        self.assertTrue(r['available'], r.get('reason'))
        self.assertAlmostEqual(r['gm_ref_S'] / GM, 1, places=6)
        g_loss, g_neg = expected(r['f0_Hz'], 0.05e-12)
        self.assertLess(abs(r['G_loss_S'] / g_loss - 1), 1e-3)
        self.assertLess(abs(r['margin'] / (g_neg / g_loss) - 1), 1e-3)


class Port2WithCommonNode(unittest.TestCase):
    def test_lim_core_with_a_common_node_uses_the_full_matrix(self):
        """Lim core (gates on port 2) plus a load P - X - ground with X measured as a common node."""
        import tests.test_tank_port2 as L
        from caplab import twoport
        nets = ('CAL_P', 'CAL_N', 'CAL_P2', 'CAL_N2', 'CAL_X1')
        r1, r2 = 300.0, 500.0

        def mods(f, v):
            out = L.modules(f, v[:4])
            i = (v[0] - v[4]) / r1
            out['RX'] = [('A', 'CAL_P', v[0], i), ('B', 'CAL_X1', v[4], -i)]
            out['RG'] = [('A', 'CAL_X1', v[4], v[4] / r2), ('B', 'CAL_VSS', 0j, -v[4] / r2)]
            return out

        def mat(f):
            cols = []
            for k in range(5):
                cur = mods(f, [1.0 if i == k else 0.0 for i in range(5)])
                cols.append([sum(i for pins in cur.values() for _, net, _, i in pins if net == n) for n in nets])
            return [[cols[j][i] for j in range(5)] for i in range(5)]
        probes, order = [], []
        for inst, pins in mods(1e9, [1, 0, 0, 0, 0]).items():
            for pin, net, _, _ in pins:
                probes.append({'instance': inst, 'pin': pin, 'net': net})
                order.append((inst, pin))
        plan = {'probes': probes, 'port_fixture': 'ground_50ohm_each', 'port2': True, 'extra_nets': ['CAL_X1'],
                'instances': [{'id': i, 'kind': None, 'cell': i.lower()} for i in mods(1e9, [1, 0, 0, 0, 0])]}
        loss, spectrum = [], []
        for f in [10e6] + [1e9 + k * 5e6 for k in range(3801)]:
            y = mat(f)
            a = [[y[i][j] + (1 / 50 if i == j else 0) for j in range(5)] for i in range(5)]
            item = {'frequency_Hz': f}
            for keys, key3, src in state_layout(True, 1):
                v = solve(a, list(src))
                cur = mods(f, v)
                pins = {}
                for idx, (inst, pin) in enumerate(order):
                    _, _, vv, ii = next(x for x in cur[inst] if x[0] == pin)
                    pins[str(idx)] = [vv.real, vv.imag, ii.real, ii.imag]
                item[keys[0]] = [v[0].real, v[0].imag, v[1].real, v[1].imag]
                item[keys[1]] = [v[2].real, v[2].imag, v[3].real, v[3].imag]
                item[key3] = [v[4].real, v[4].imag]
                item[keys[2]] = pins
            loss.append(item)
            row = {'code': 0, 'frequency_Hz': f}
            row.update(twoport.row_fields(kron_reduce(y, [0, 1, 2, 3])))
            row['Y_full'] = [[y[i][j].real, y[i][j].imag] for i in range(5) for j in range(5)]
            row['Y_full_nets'] = list(nets)
            spectrum.append(row)
        roles = dict(L.ROLES, RX='load', RG='load')
        r = tank_scan.analyze_point(spectrum, loss, plan, roles, 'active', sweep_start=1e9)
        self.assertTrue(r['available'], r.get('reason'))
        self.assertEqual(r['gain_kind'], 'gm*Z21')
        y = mat(r['f0_Hz'])
        on = solve(y, [1, -1, 0, 0, 0])
        off = [row[:] for row in y]
        off[0][3] -= L.GM
        off[1][2] -= L.GM
        v = solve(off, [1, -1, 0, 0, 0])
        g_loss = (1 / (v[0] - v[1])).real
        g_neg = g_loss - (1 / (on[0] - on[1])).real
        self.assertAlmostEqual(r['gm_ref_S'] / L.GM, 1, places=6)
        self.assertLess(abs(r['G_loss_S'] / g_loss - 1), 1e-3)
        self.assertLess(abs(r['margin'] / (g_neg / g_loss) - 1), 1e-3)
        self.assertLess(abs(r['gain'] / (L.GM * (v[2] - v[3]).real) - 1), 1e-3)
        self.assertLess(r['module_sum_error'], 1e-9)


class Layout(unittest.TestCase):
    def test_state_layout(self):
        self.assertEqual([s[2] for s in state_layout(False, 0)], [(1, -1), (1, 0)])
        self.assertEqual([s[2] for s in state_layout(False, 1)], [(1, -1, 0), (1, 0, 0), (0, 0, 1)])
        lay = state_layout(True, 2)
        self.assertEqual([s[0][0] for s in lay], ['input', 'cm_input', 'p2_input', 'p2cm_input', 'x1_input', 'x2_input'])
        self.assertEqual(lay[5][2], (0, 0, 0, 0, 0, 1))
        self.assertEqual(lay[1][1], 'cm_input3')


if __name__ == '__main__':
    unittest.main()

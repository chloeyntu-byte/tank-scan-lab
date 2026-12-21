"""Import of VCO Design Studio designs (caplab/ds_import.py): parsing, flattening, short merging, roles, codes.

The netlists in tests/data/ds_*.scs are trimmed, anonymised copies of real DS / TB Generator output with the
PDK devices replaced by ideal stand-ins, so no PDK and no simulator are needed.  Set CAPLAB_TEST_SPECTRE=1 to
also run the split-vs-flat comparison through Spectre.
"""
import json
import os
import shutil
import tempfile
import time
import unittest

from caplab import ds_import as D
from caplab import headless

DATA = os.path.join(os.path.dirname(__file__), 'data')
FLAT = os.path.join(DATA, 'ds_flat_tb.scs')
SPLIT = os.path.join(DATA, 'ds_split_tb.scs')
PRIM = os.path.join(DATA, 'ds_prim_tb.scs')
XFMR = os.path.join(DATA, 'ds_xfmr_tb.scs')
PARAM = os.path.join(DATA, 'ds_split_param_tb.scs')


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    with open(path, 'w') as f:
        f.write(text)


def load(path):
    return json.loads(read(path))


def tmpdir(test):
    path = tempfile.mkdtemp(prefix='tsl_ds_')
    test.addCleanup(shutil.rmtree, path, True)
    return path


def design(path, **options):
    return D.Design(D.load_netlist(path), options, {'kind': 'netlist', 'path': path})


def canonical(d):
    """Primitive devices of the wrapper with nets in wrapper scope; DUT pins named by their bus bit."""
    alias = {'MAIN_1': 'B1', 'MAIN_0': 'B0', 'MAIN_B1': 'B1', 'MAIN_B0': 'B0'}
    out = []
    for item in d.elems:
        for lf in item['leaves']:
            nodes = []
            for kind, name in lf.nodes:
                name = d.netmap.get(name, name) if kind == 'w' else name
                nodes.append((kind, alias.get(name, name)))
            # internal nets are named by the leaf path below the module, which is the same in both designs
            nodes = [(k, n.split('/', 1)[1] if k == 'i' else n) for k, n in nodes]
            out.append((item['name'], lf.path[-1] if len(lf.path) == 1 else '/'.join(lf.path[1:]) if lf.path[0] in ('IB0', 'IB1') else
                        '/'.join(lf.path), lf.master, tuple(nodes), tuple(sorted(lf.params.items()))))
    return sorted(out)


class Parse(unittest.TestCase):
    def test_continuations_and_escaped_names(self):
        net = D.load_netlist(FLAT)
        self.assertIn('VCO_tail_CT_MAIN', net.subckts)
        self.assertEqual(net.subckts['VCO_tail_CT_MAIN'].pins, ['MAIN\\<1\\>', 'MAIN\\<0\\>', 'N', 'P', 'VDD', 'VSS'])
        ct = [e for e in net.subckts['VCO_tail'].elems if e.name == 'CT_MAIN'][0]
        self.assertEqual(ct.master, 'VCO_tail_CT_MAIN')
        hb = [e for e in net.top_elems() if e.master == 'hb'][0]
        self.assertIn('pinnodeminus', hb.params)            # '+' continuation joined
        self.assertEqual(net.parameters['MAIN_CODE'], '1')
        self.assertEqual(D.eval_expr('F_GUESS', net.parameters), 10e9)
        self.assertAlmostEqual(D.eval_expr('2*VDC+1m', net.parameters), 1.201, places=12)

    def test_numbers_and_tokens(self):
        self.assertEqual(D.number('1.5G'), 1.5e9)
        self.assertEqual(D.number('2M'), 2e6)           # Spectre: M = mega
        self.assertAlmostEqual(D.number('3m'), 3e-3)
        self.assertEqual(D.split_tokens('a=[1 2] b = "x y" c=(1+2)'), ['a=[1 2]', 'b="x y"', 'c=(1+2)'])
        e = D.parse_element('K1 mutual_inductor coupling=0.2 ind1=LA ind2=LB')
        self.assertEqual((e.name, e.nodes, e.master), ('K1', [], 'mutual_inductor'))
        e = D.parse_element('R1 a b resistor r=1k')
        self.assertEqual((e.nodes, e.master), (['a', 'b'], 'resistor'))

    def test_device_classes(self):
        # generic, made-up device names: the classes come from name hints, terminals and parameters
        self.assertEqual(D.classify('nmos_hf', 'dgsb', {'lr': '1', 'wr': '1', 'nr': '2'}), 'mos')
        self.assertEqual(D.classify('n33_core_hf', 'dgsb', {'lr': '1', 'wr': '1', 'nf': '2'}), 'mos')
        self.assertEqual(D.classify('nfet_lvt', 'dgsb', {'l': '1', 'w': '1'}), 'mos')
        self.assertEqual(D.classify('momcap_hf', 'abc', {'nv': '1'}), 'cap')
        self.assertEqual(D.classify('mim_cap_3t', 'abc', {'lt': '1'}), 'cap')
        self.assertEqual(D.classify('mim1_hf', 'ab', {'lr': '1', 'wr': '1'}), 'cap')
        self.assertEqual(D.classify('rpoly_hi', 'ab', {'l': '1', 'w': '1'}), 'res')
        self.assertEqual(D.classify('rpoly_lo', 'ab', {'l': '1', 'w': '1'}), 'res')
        self.assertEqual(D.classify('nport', 'abcdef', {}), 'nport')
        self.assertTrue(D.is_short(D.parse_element('S (a b) iprobe')))
        self.assertTrue(D.is_short(D.parse_element('S (a b) vsource dc=0 type=dc')))
        self.assertFalse(D.is_short(D.parse_element('S (a b) vsource dc=0 type=dc mag=1')))
        self.assertTrue(D.is_short(D.parse_element('S (a b) resistor r=0')))


class Flat(unittest.TestCase):
    def setUp(self):
        self.d = design(FLAT)

    def test_dut_tree_roles(self):
        d = self.d
        self.assertEqual((d.dut.name, d.dut.master), ('DUT', 'VCO_tail'))
        self.assertEqual(d.expanded_paths, [])
        roles = {m['name']: m['role'] for m in d.modules}
        self.assertEqual(roles, {'L_TANK': 'inductor', 'CT_MAIN': 'array', 'C0': 'load', 'GM': 'gm', 'MB': 'load'})
        gm = [m for m in d.modules if m['name'] == 'GM'][0]
        self.assertGreaterEqual(gm['confidence'], 0.9)
        self.assertIn('cross-coupled', gm['reason'])
        self.assertEqual(d.ports, ['OUTP', 'OUTN'])
        self.assertEqual(d.common, ['SN'])               # tail node: gm sources not at AC ground
        self.assertIsNone(d.port2)

    def test_codes(self):
        d = self.d
        self.assertEqual(list(d.codes), ['MAIN_CODE'])
        c = d.codes['MAIN_CODE']
        self.assertEqual((c['width'], c['min'], c['max'], c['value']), (2, 0, 3, 1))
        self.assertEqual(c['drives'], ['CT_MAIN'])
        self.assertEqual(d.code_sets(), [{'MAIN_CODE': v} for v in range(4)])
        d2 = design(FLAT, sweep={'MAIN_CODE': [0, 3]}, fix={'VDC': 0.7})
        self.assertEqual(d2.code_sets(), [{'MAIN_CODE': 0, 'VDC': 0.7}, {'MAIN_CODE': 3, 'VDC': 0.7}])

    def test_frequency_guess(self):
        fr = self.d.freq_settings()
        self.assertEqual(fr['guess_Hz'], 10e9)
        self.assertAlmostEqual(fr['start'], 10e9 / 3)
        self.assertAlmostEqual(fr['stop'], 30e9)

    def test_written_inputs(self):
        out = tmpdir(self)
        argv, plan = D.write_inputs(self.d, out)
        tb = read(plan['files']['tb'])
        self.assertTrue(tb.startswith('simulator lang=spectre'))
        self.assertIn('DUT (MAIN\\<1\\> MAIN\\<0\\> OUTN OUTP VDC VDD 0) TSL_DUT', tb)
        self.assertNotIn('ds_ic.scs', tb)                # ic-only stimulus include dropped
        self.assertNotIn(' hb ', tb)
        self.assertNotIn('save=allpub', tb)
        self.assertNotIn('sensfile', tb)
        self.assertIn('include "%s"' % os.path.join(DATA, 'ds_common_models.scs'), tb)
        # missing Verilog-A register -> ideal bit driver with the same outputs and code parameter
        self.assertIn('REG_main (MAIN\\<1\\> MAIN\\<0\\> VDD 0) TSL_REG_W2 DEC_CODE=MAIN_CODE INVERT=0', tb)
        self.assertIn('subckt TSL_REG_W2 b1 b0 vdd vss', tb)
        self.assertNotIn('ahdl_include', tb)
        circuit = read(plan['files']['circuit'])
        self.assertIn('subckt TSL_DUT MAIN_1 MAIN_0 OUTN OUTP VDC VDD VSS', circuit)
        self.assertIn('CT_MAIN (MAIN_1 MAIN_0 OUTN OUTP VDD VSS) VCO_tail_CT_MAIN', circuit)
        self.assertIn('subckt VCO_tail_CTB0_MAIN N P SW VDD VSS', circuit)      # originals verbatim
        self.assertEqual(argv[argv.index('--common') + 1], 'SN')
        roles = load(plan['files']['roles'])
        self.assertEqual(roles['roles']['GM'], 'gm')
        # the headless engine accepts the files as they are
        args = headless._parser().parse_args(argv)
        model = headless.build(args, roles)
        self.assertEqual(model['common'], ['SN'])
        self.assertEqual(model['roles'], {'L_TANK': 'inductor', 'CT_MAIN': 'array', 'C0': 'load', 'GM': 'gm', 'MB': 'load'})
        text = headless.tb_text(args, model, [1e9], headless.parse_codes(args))
        self.assertTrue(text.startswith('simulator lang=spectre\ninclude "tsl_circuit.scs"'))

    def test_select_keep_expand(self):
        d = design(FLAT, select={'C0': 'array'}, expand=['CT_MAIN'])
        names = {m['name']: m for m in d.modules}
        self.assertEqual(names['C0']['role'], 'array')
        self.assertEqual(names['C0']['reason'], 'selected by the user')
        self.assertIn('IB0', names)                       # CT_MAIN inlined: its bits are modules
        self.assertEqual(names['IB0']['role'], 'array')
        self.assertEqual(d.code_sets()[0], {'MAIN_CODE': 0})
        with self.assertRaises(D.DSImportError):
            design(FLAT, select={'NOPE': 'gm'})
        with self.assertRaises(D.DSImportError):
            design(FLAT, select={'GM': 'tank'})
        with self.assertRaises(D.DSImportError):
            design(FLAT, expand=['C0'])

    def test_plan_text(self):
        text = D.format_plan(self.d.plan())
        self.assertIn('GM', text)
        self.assertIn('MAIN_CODE', text)
        self.assertIn('common: SN', text)


class Split(unittest.TestCase):
    def test_flatten_and_merge(self):
        d = design(SPLIT)
        self.assertEqual(d.expanded_paths, ['Active_TOP', 'Passive_TOP'])
        self.assertEqual(len(d.merged), 8)
        self.assertEqual(sorted(m['name'] for m in d.modules), ['C0', 'CT_MAIN', 'GM', 'L_TANK', 'MB'])
        nets = {m['name']: m['nets'] for m in d.modules}
        self.assertEqual(nets['GM'], ['OUTN', 'OUTP', 'SN', 'VSS'])
        self.assertEqual(nets['L_TANK'], ['VDD', 'OUTN', 'OUTP'])
        self.assertEqual(nets['CT_MAIN'], ['MAIN_B0', 'OUTN', 'OUTP', 'MAIN_B1', 'OUTN', 'OUTP', 'VDD', 'VSS'])
        self.assertEqual(d.ports, ['OUTP', 'OUTN'])
        self.assertEqual(d.common, ['SN'])
        self.assertNotIn('iprobe', d.wrapper_text())

    def test_split_equals_flat(self):
        """The same circuit flat and split gives the same wrapper circuit, modules, roles, ports and codes,
        hence the same headless analysis."""
        f, s = design(FLAT), design(SPLIT)
        for d in (f, s):
            d.wrapper_text()
        self.assertEqual(canonical(f), canonical(s))
        rf, rs = f.roles_json(), s.roles_json()
        self.assertEqual(rf, rs)
        self.assertEqual((f.ports, f.common, f.port2), (s.ports, s.common, s.port2))
        self.assertEqual(f.code_sets(), s.code_sets())
        # and the headless engine builds the same probes / plan
        of, os_ = tmpdir(self), tmpdir(self)
        af, _ = D.write_inputs(f, of)
        as_, _ = D.write_inputs(s, os_)
        mf = headless.build(headless._parser().parse_args(af), load(os.path.join(of, 'ds_roles.json')))
        ms = headless.build(headless._parser().parse_args(as_), load(os.path.join(os_, 'ds_roles.json')))
        alias = lambda probes: sorted((p['instance'], {'MAIN_1': 'B1', 'MAIN_0': 'B0', 'MAIN_B1': 'B1', 'MAIN_B0': 'B0'}.get(p['pin'], p['pin']),
                                       {'MAIN_1': 'B1', 'MAIN_0': 'B0', 'MAIN_B1': 'B1', 'MAIN_B0': 'B0'}.get(p['net'], p['net']))
                                      for p in probes)
        self.assertEqual(alias(mf['plan']['probes']), alias(ms['plan']['probes']))
        self.assertEqual(mf['roles'], ms['roles'])

    def test_keep_container_and_no_merge(self):
        d = design(SPLIT, keep=['Passive_TOP'])
        self.assertEqual(d.expanded_paths, ['Active_TOP'])
        self.assertIn('Passive_TOP', [m['name'] for m in d.modules])
        self.assertEqual([m['role'] for m in d.modules if m['name'] == 'Passive_TOP'], ['inductor'])
        d = design(SPLIT, merge_shorts=False)
        self.assertEqual(d.merged, [])
        self.assertEqual(sum(1 for m in d.modules if m['master'] == 'iprobe'), 8)

    def test_select_deep_path_inlines_parents(self):
        d = design(SPLIT, select={'Active_TOP/CT_MAIN/IB1': 'load'})
        self.assertIn('Active_TOP/CT_MAIN', d.expanded_paths)
        self.assertEqual([m['role'] for m in d.modules if m['path'] == 'Active_TOP/CT_MAIN/IB1'], ['load'])

    @unittest.skipUnless(os.environ.get('CAPLAB_TEST_SPECTRE') == '1', 'set CAPLAB_TEST_SPECTRE=1 to run Spectre')
    def test_split_equals_flat_spectre(self):
        res = {}
        for name, path in (('flat', FLAT), ('split', SPLIT)):
            out = tmpdir(self)
            argv, _ = D.write_inputs(design(path), out)
            rc = headless.run(argv + ['--points', '81', '--lock-prefix', 'none'], log=lambda m: None)
            self.assertEqual(rc, 0)
            res[name] = load(os.path.join(out, 'tank_scan.json'))['points']
        self.assertEqual(len(res['flat']), 4)
        for a, b in zip(res['flat'], res['split']):
            self.assertTrue(a['available'] and b['available'])
            for key in ('f0_Hz', 'Rp_loaded_ohm', 'margin', 'gm_ref_S', 'G_loss_S', 'G_neg_S'):
                self.assertAlmostEqual(a[key] / b[key], 1.0, places=9, msg=key)
            self.assertLess(abs(a['module_sum_error']), 1e-9)


class OtherShapes(unittest.TestCase):
    def test_primitive_tank_and_pair(self):
        """DS internal flat netlist: tb includes the DUT file; gm pair and inductor network are primitives;
        codes come from vsource bit drivers."""
        d = design(PRIM)
        groups = {m['name']: (m['group'], m['role']) for m in d.modules}
        for name in ('LDA', 'LDB', 'RSLDA', 'RSLDB', 'RPLDA', 'RPLDB', 'KDADB'):
            self.assertEqual(groups[name], ('L_TANK', 'inductor'), name)
        self.assertEqual(groups['MN1'], ('GM', 'gm'))
        self.assertEqual(groups['MN2'], ('GM', 'gm'))
        self.assertEqual(groups['RLOAD'][1], 'load')      # a load across P/N is not part of the inductor
        self.assertEqual(groups['ICT'], ('ICT', 'array'))
        c = d.codes['MAIN_CODE']
        self.assertEqual((c['width'], c['max'], c['value']), (2, 3, 2))
        self.assertEqual(d.ports, ['OUTP', 'OUTN'])
        self.assertEqual(d.common, [])
        out = tmpdir(self)
        D.write_inputs(d, out)
        tb = read(os.path.join(out, 'ds_tb.scs'))
        self.assertNotIn('ds_prim_circuit.scs', tb)         # merged into the circuit file
        self.assertIn('subckt CT_main', read(os.path.join(out, 'ds_circuit.scs')))
        roles = load(os.path.join(out, 'ds_roles.json'))
        self.assertEqual(sorted(roles['modules']['L_TANK']), ['KDADB', 'LDA', 'LDB', 'RPLDA', 'RPLDB', 'RSLDA', 'RSLDB'])

    def test_transformer_port2(self):
        d = design(XFMR)
        roles = {m['name']: m['role'] for m in d.modules}
        self.assertEqual(roles['T1'], 'inductor')
        self.assertEqual(roles['GM'], 'gm')
        self.assertIn('transformer', [m for m in d.modules if m['name'] == 'T1'][0]['reason'])
        self.assertEqual(d.ports, ['OUTP', 'OUTN'])
        self.assertEqual(d.port2, ['GN', 'GP'])          # P2 = gate of the device whose drain is N
        d = design(XFMR, port2=None)
        self.assertIsNone(d.port2)


class Sources(unittest.TestCase):
    def test_newest_netlist_in_results_tree(self):
        root = tmpdir(self)
        with open(FLAT) as f:
            body = f.read()
        paths = []
        for k, sub in enumerate(('Interactive.0/1/HB/netlist', 'Interactive.1/1/HB/netlist', 'Interactive.1/1/HB/netlist/cli',
                                 '.tmpADEDir_x/HB/netlist')):
            os.makedirs(os.path.join(root, sub))
            p = os.path.join(root, sub, 'input.scs')
            with open(p, "w") as f:
                f.write(body if "cli" not in sub else "include \"x\"\n")
            os.utime(p, (time.time() - 100 + 10 * k, time.time() - 100 + 10 * k))
            paths.append(p)
        self.assertEqual(D.newest_netlist(root), paths[1])
        path, info = D.find_source([root])
        self.assertEqual((path, info['kind']), (paths[1], 'results-dir'))
        path, info = D.find_source([FLAT])
        self.assertEqual(info['kind'], 'netlist')

    def test_lib_cell_lookup(self):
        root = tmpdir(self)
        lib = os.path.join(root, 'libs', 'MYLIB')
        mae = os.path.join(lib, 'TB', 'maestro')
        res = os.path.join(root, 'sim', 'MYLIB', 'TB', 'maestro', 'results', 'maestro')
        os.makedirs(mae)
        os.makedirs(os.path.join(res, 'Interactive.3', '1', 'HB', 'netlist'))
        shutil.copy(FLAT, os.path.join(res, 'Interactive.3', '1', 'HB', 'netlist', 'input.scs'))
        write(os.path.join(mae, 'maestro.sdb'), '<path>%s/Interactive.3</path>' % res)
        write(os.path.join(root, 'cds.lib'), 'SOFTINCLUDE missing.lib\nDEFINE MYLIB ./libs/MYLIB\n')
        self.assertEqual(D.cds_libraries(os.path.join(root, 'cds.lib')), {'MYLIB': lib})
        path, info = D.find_source(['MYLIB', 'TB'], workspace=root)
        self.assertEqual(path, os.path.join(res, 'Interactive.3', '1', 'HB', 'netlist', 'input.scs'))
        self.assertEqual(info['results_roots'], [res])

    def test_path_map_and_moved_tree(self):
        root = tmpdir(self)
        os.makedirs(os.path.join(root, 'a', 'b', 'netlist'))
        os.makedirs(os.path.join(root, 'a', 'oa', 'LIB', 'reg', 'veriloga'))
        va = os.path.join(root, 'a', 'oa', 'LIB', 'reg', 'veriloga', 'veriloga.va')
        write(va, '//')
        base = os.path.join(root, 'a', 'b', 'netlist')
        self.assertEqual(D.resolve_path('/old/host/a/oa/LIB/reg/veriloga/veriloga.va', base), va)
        self.assertEqual(D.resolve_path('/X/reg/veriloga/veriloga.va', '/', [('/X', os.path.join(root, 'a', 'oa', 'LIB'))]), va)
        self.assertIsNone(D.resolve_path('/nope/zz.scs', base))


class Choices(unittest.TestCase):
    def test_remembered_choices(self):
        root = tmpdir(self)
        old = D.choices_dir
        D.choices_dir = lambda: root
        self.addCleanup(setattr, D, 'choices_dir', old)
        d = design(FLAT)
        D.save_choices(d, {'select': {'C0': 'array'}, 'sweep': {'MAIN_CODE': [1, 2]}})
        again = D.import_design([FLAT])
        self.assertEqual([m['role'] for m in again.modules if m['name'] == 'C0'], ['array'])
        self.assertEqual(again.code_sets(), [{'MAIN_CODE': 1}, {'MAIN_CODE': 2}])
        fresh = D.import_design([FLAT], options={})
        self.assertEqual([m['role'] for m in fresh.modules if m['name'] == 'C0'], ['load'])


class Environment(unittest.TestCase):
    def test_auto_environment(self):
        from types import SimpleNamespace
        a = SimpleNamespace(spectre='auto', env_script='none', lock_prefix='none')
        old = os.environ.get('CAPLAB_SPECTRE')
        os.environ['CAPLAB_SPECTRE'] = '/bin/true'
        try:
            headless.resolve_environment(a)
        finally:
            if old is None:
                os.environ.pop('CAPLAB_SPECTRE')
            else:
                os.environ['CAPLAB_SPECTRE'] = old
        self.assertEqual((a.spectre, a.env_script, a.lock_prefix), ('/bin/true', None, ''))
        old_lock = os.environ.pop('CAPLAB_LOCK_PREFIX', None)
        try:
            b = SimpleNamespace(spectre='spectre', env_script='/x/env.sh', lock_prefix='auto')
            headless.resolve_environment(b)
            self.assertEqual(b.lock_prefix, '')                     # no lock unless the user configures one
            os.environ['CAPLAB_LOCK_PREFIX'] = 'mylock {resource} --'
            c = SimpleNamespace(spectre='spectre', env_script='/x/env.sh', lock_prefix='auto')
            headless.resolve_environment(c)
            self.assertEqual(c.lock_prefix, 'mylock sim:slots --')
            self.assertEqual(headless.auto_lock_prefix('lib:LIB'), 'mylock lib:LIB --')
            d = SimpleNamespace(spectre='spectre', env_script='/x/env.sh', lock_prefix='none')
            headless.resolve_environment(d)
            self.assertEqual(d.lock_prefix, '')
        finally:
            if old_lock is None:
                os.environ.pop('CAPLAB_LOCK_PREFIX', None)
            else:
                os.environ['CAPLAB_LOCK_PREFIX'] = old_lock


class Parameters(unittest.TestCase):
    """DUT subckt parameters and parameterized inlined containers (ds_split_param_tb.scs: same circuit as
    ds_split_tb.scs, values passed as parameters)."""

    def test_substitute_keeps_keys(self):
        self.assertEqual(D.substitute('w=w l=0.1u', {'w': '40u'}), 'w=(40u) l=0.1u')
        self.assertEqual(D.substitute('c=cc*2 m=1', {'cc': 'CV'}), 'c=(CV)*2 m=1')
        self.assertEqual(D.substitute('r=a==b', {'b': '1'}), 'r=a==(1)')

    def test_wrapper_carries_dut_parameters(self):
        d = design(PARAM)
        self.assertEqual(d.expanded_paths, ['Active_TOP', 'Passive_TOP'])
        w = d.wrapper_text()
        self.assertIn('    parameters CV=10f WG=4u\n', w)                    # DUT defaults
        self.assertIn('C0 (OUTP OUTN) capacitor c=(CV)', w)                 # inlined Active_TOP: cc=CV
        self.assertIn('GM (OUTN OUTP SN VSS) VCO_DUT_GM w=(WG)', w)         # kept module: w=w -> WG
        self.assertIn('MB (SN VDC VSS VSS) nmos_t w=100u l=0.2u', w)        # a key is never substituted
        self.assertIn('L_TANK (VDD OUTN OUTP) VCO_DUT_IND_TANK l=(0.5n)', w)  # inlined Passive_TOP default
        tb = d.tb_text()
        self.assertIn('DUT (MAIN_B0 MAIN_B1 OUTN OUTP VDC VDD 0) TSL_DUT CV=50f WG=40u\n', tb)   # instance overrides
        kept = design(PARAM, keep=['Active_TOP'])
        self.assertIn('VCO_DUT_ACTIVE cc=CV w=WG', kept.wrapper_text())
        # the headless engine accepts the wrapper (parameters line) and the instance with parameters
        out = tmpdir(self)
        argv, _ = D.write_inputs(d, out)
        m = headless.build(headless._parser().parse_args(argv), load(os.path.join(out, 'ds_roles.json')))
        self.assertEqual(sorted(m['members']), ['C0', 'CT_MAIN', 'GM', 'L_TANK', 'MB'])

    def test_override_in_parent_scope_defaults_in_own_scope(self):
        d = design(PARAM)
        node = d.nodes['Active_TOP']
        self.assertEqual(d._subst_for(node, {'CV': '7f', 'WG': '1u'}), {'cc': '(7f)', 'w': '(1u)'})
        node.sub.params['k'] = 'cc*2'           # a default refers to a sibling parameter (its instance value)
        try:
            self.assertEqual(d._subst_for(node, None)['k'], '(CV)*2')
            self.assertEqual(d._subst_for(node, {'CV': '7f'})['k'], '((7f))*2')
        finally:
            del node.sub.params['k']

    @unittest.skipUnless(os.environ.get('CAPLAB_TEST_SPECTRE') == '1', 'set CAPLAB_TEST_SPECTRE=1 to run Spectre')
    def test_inlined_equals_reference_spectre(self):
        res = {}
        for name, path, opts in (('inlined', PARAM, {}), ('keep_passive', PARAM, {'keep': ['Passive_TOP']}),
                                 ('keep_active', PARAM, {'keep': ['Active_TOP']}), ('plain', SPLIT, {})):
            out = tmpdir(self)
            argv, _ = D.write_inputs(design(path, **opts), out)
            rc = headless.run(argv + ['--points', '81', '--lock-prefix', 'none'], log=lambda m: None)
            self.assertEqual(rc, 0, name)
            res[name] = load(os.path.join(out, 'tank_scan.json'))['points']
        self.assertEqual(len(res['inlined']), 4)
        # the non-inlined containers (parameters passed by the instance) and the hard-coded circuit agree
        for other, keys in (('keep_passive', ('f0_Hz', 'margin')), ('keep_active', ('f0_Hz',)),
                            ('plain', ('f0_Hz', 'margin', 'Rp_loaded_ohm', 'gm_ref_S', 'G_loss_S', 'G_neg_S'))):
            self.assertEqual(len(res[other]), len(res['inlined']))
            for a, b in zip(res['inlined'], res[other]):
                self.assertTrue(a['available'] and b['available'])
                for key in keys:
                    self.assertAlmostEqual(a[key] / b[key], 1.0, places=6, msg='%s %s' % (other, key))


class Registers(unittest.TestCase):
    def test_only_missing_registers_are_replaced(self):
        root = tmpdir(self)
        va = os.path.join(root, 'lib', 'aux_reg', 'veriloga', 'veriloga.va')
        os.makedirs(os.path.dirname(va))
        write(va, '`include "disciplines.vams"\nmodule aux_reg(b1, b0, vdd, vss);\nendmodule\n')
        text = read(SPLIT).replace('include "ds_common_models.scs"', 'include "%s"' % os.path.join(DATA, 'ds_common_models.scs'))
        text = text.replace('parameters MAIN_CODE=1', 'parameters MAIN_CODE=1 AUX_CODE=2')
        text += ('REG_aux (AUX_B1 AUX_B0 VDD 0) aux_reg WIDTH=2 DEC_CODE=AUX_CODE INVERT=0\n'
                 'ahdl_include "%s"\n' % va)
        path = os.path.join(root, 'tb.scs')
        write(path, text)
        d = design(path)
        self.assertEqual(sorted(r['instance'] for r in d.registers), ['REG_aux', 'REG_main'])
        tb = d.tb_text()
        self.assertIn('REG_main (MAIN_B1 MAIN_B0 VDD 0) TSL_REG_W2 DEC_CODE=MAIN_CODE INVERT=0', tb)
        self.assertIn('REG_aux (AUX_B1 AUX_B0 VDD 0) aux_reg WIDTH=2 DEC_CODE=AUX_CODE INVERT=0', tb)
        self.assertIn('ahdl_include "%s"' % va, tb)
        self.assertEqual(d.replaced_registers, ['TSL_REG_W2'])
        self.assertEqual([w for w in d.warnings if w.startswith('register')],
                         ['register REG_main: Verilog-A source not found, replaced by an ideal bit driver TSL_REG_W2 '
                          '(MSB first, bit = V(vdd) when set)'])
        regs = {r['instance']: r for r in d.registers}
        missing = ['/nonexistent/lib/isf_decimal_register/veriloga/veriloga.va']
        self.assertEqual([r['instance'] for r in D.missing_registers(d, missing, [va])], ['REG_main'])
        self.assertEqual([r['instance'] for r in D.missing_registers(d, [], [va])], [])
        # an unmatched missing file: only registers that no present source declares
        self.assertEqual([r['instance'] for r in D.missing_registers(d, ['/x/renamed.va'], [va])], ['REG_main'])
        self.assertIn('aux_reg', D.ahdl_modules(va))
        self.assertTrue(regs)


class OutputFolders(unittest.TestCase):
    def test_names_are_sanitized_and_confined(self):
        base = tmpdir(self)
        for bad in ('../x', 'a/b', '/abs', '..', '.', 'a\\b', 'x y;rm -rf ~', ''):
            comp = D.safe_component(bad)
            self.assertRegex(comp, r'^[A-Za-z0-9_.-]+$')
            self.assertNotIn('..', comp)
            path = D.safe_dir(base, bad, 'CELL', '20261221-000000')
            self.assertEqual(os.path.dirname(path), os.path.realpath(base), bad)
        self.assertEqual(D.safe_component('VCO_TB-1.2'), 'VCO_TB-1.2')
        # a name that resolves outside the base (symlink planted in it) is refused
        outside = tmpdir(self)
        os.symlink(outside, os.path.join(base, 'link'))
        with self.assertRaises(D.DSImportError):
            D.safe_dir(base, 'link')
        d = design(SPLIT)
        d.dut.master = '../../evil/x'          # hostile subckt name
        run = D.default_run_dir(d, base)
        self.assertEqual(os.path.dirname(run), os.path.realpath(base))
        self.assertRegex(os.path.basename(run), r'^_+evil_x_\d{8}-\d{6}$')

    def test_generated_netlist_folder(self):
        root = tmpdir(self)
        old = D.choices_dir
        D.choices_dir = lambda: os.path.join(root, 'choices')
        self.addCleanup(setattr, D, 'choices_dir', old)
        seen = {}

        def fake_generate(lib, cell, workspace, folder, log=None, **kw):
            seen['folder'] = folder
            raise D.DSImportError('stop here')
        old_gen, old_find = D.generate_netlist, D.find_source
        D.generate_netlist = fake_generate
        D.find_source = lambda source, workspace=None, cds_lib=None: (None, {'lib': source[0], 'cell': source[1], 'results_roots': []})
        self.addCleanup(setattr, D, 'generate_netlist', old_gen)
        self.addCleanup(setattr, D, 'find_source', old_find)
        with self.assertRaises(D.DSImportError):
            D.import_design(['../../LIB', 'a/b'], workspace=root)
        self.assertEqual(os.path.dirname(seen['folder']), os.path.realpath(root))
        self.assertRegex(os.path.basename(seen['folder']), r'^netlist_[A-Za-z0-9_.-]+$')


class Points(unittest.TestCase):
    def test_points_at_least_two(self):
        with mock_stderr():
            with self.assertRaises(SystemExit):
                D._parser().parse_args(['--ds-import', FLAT, '--points', '1'])
            with self.assertRaises(SystemExit):
                D._parser().parse_args(['--ds-import', FLAT, '--points', 'x'])
        self.assertEqual(D._parser().parse_args(['--ds-import', FLAT, '--points', '2']).points, 2)
        d = design(FLAT, points=1)
        with self.assertRaises(D.DSImportError):
            d.freq_settings()


def mock_stderr():
    from unittest import mock
    return mock.patch('sys.stderr')


if __name__ == '__main__':
    unittest.main()

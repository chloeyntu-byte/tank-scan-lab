"""Import DS design window (caplab/ds_import_ui.py): detection result shown, user edits rebuild the plan."""
import os
import shutil
import tempfile
import unittest

DATA = os.path.join(os.path.dirname(__file__), 'data')


@unittest.skipUnless(os.environ.get('DISPLAY'), 'needs a display')
class Window(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from tkinter import ttk
        from caplab import ds_import as D
        from caplab.ds_import_ui import DSImportWindow
        self.D = D
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.libs = {'LIB': {'path': '/x', 'cells': ['VCO', 'VCO_TB']}}
        ttk.Style(self.root)
        self.tmp = tempfile.mkdtemp(prefix='tsl_dsui_')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.win = DSImportWindow(self.root, run_root=self.tmp)
        self.addCleanup(self._close)

    def _close(self):
        import gc
        if self.win.worker is not None:
            self.win.worker.join(30)
        self.root.destroy()
        gc.collect()        # Tk objects must be collected on this (the Tk) thread

    def show(self, path):
        d = self.D.Design(self.D.load_netlist(path), {}, {'kind': 'netlist', 'path': path})
        self.win.set_design(d)
        self.root.update()
        return d

    def test_fill_and_edit(self):
        w = self.win
        self.show(os.path.join(DATA, 'ds_split_tb.scs'))
        self.assertTrue(w.tree.exists('Active_TOP/GM'))
        self.assertEqual(w.tree.set('Active_TOP/GM', 'role'), 'gm')
        self.assertTrue(w.tree.exists('Passive_TOP/=shorts'))
        self.assertEqual((w.port_p.get(), w.port_n.get(), w.common.get()), ('OUTP', 'OUTN', 'SN'))
        self.assertEqual(w.codes.set('MAIN_CODE', 'mode'), 'sweep')
        self.assertTrue(w.out_dir.get().startswith(self.tmp))
        # role edit
        w.tree.selection_set('Active_TOP/C0')
        self.root.update()
        w.sel_role.set('array')
        w.apply_selection()
        self.assertEqual(w.tree.set('Active_TOP/C0', 'role'), 'array')
        self.assertEqual(w.options['select'], {'Active_TOP/C0': 'array'})
        # keep a container as one module
        w.sel_path.set('Passive_TOP')
        w.sel_inline.set(False)
        w.sel_role.set('')
        w.apply_selection()
        self.assertIn('Passive_TOP', [m['path'] for m in w.design.modules])
        # code edit: sweep 1..2 only
        w.codes.selection_set('MAIN_CODE')
        w.code_mode.set('sweep')
        w.code_values.set('1:2')
        w.apply_code()
        self.assertEqual(w.design.code_sets(), [{'MAIN_CODE': 1}, {'MAIN_CODE': 2}])
        # ports / common
        w.common.set('')
        w.apply_ports()
        self.assertEqual(w.design.common, [])
        # frequency knobs
        w.start.set('2G')
        w.points.set('51')
        w.apply_sim()
        fr = w.design.freq_settings()
        self.assertEqual((fr['start'], fr['points']), (2e9, 51))
        w.reset()
        self.assertEqual(w.design.common, ['SN'])

    def test_netlists_only(self):
        w = self.win
        self.show(os.path.join(DATA, 'ds_flat_tb.scs'))
        out = os.path.join(self.tmp, 'out')
        w.out_dir.set(out)
        w.run(dry=True)
        w.worker.join(30)
        for _ in range(20):
            self.root.update()
            w._poll()
        self.assertTrue(os.path.isfile(os.path.join(out, 'ds_circuit.scs')))
        self.assertTrue(os.path.isfile(os.path.join(out, 'run1', 'tsl.scs')))
        self.assertIn('Netlists written', w.status.get())


    def test_points_and_hostile_names(self):
        w = self.win
        d = self.show(os.path.join(DATA, 'ds_flat_tb.scs'))
        before = w.design.freq_settings()['points']
        w.points.set('1')
        w.apply_sim()
        self.assertIn('at least 2', w.status.get())
        self.assertEqual(w.design.freq_settings()['points'], before)
        d.dut.master = '../../x/y'           # the default output folder stays inside the run root
        w.out_dir.set('')
        w.set_design(d)
        out = w.out_dir.get()
        self.assertEqual(os.path.dirname(out), os.path.realpath(self.tmp))
        self.assertNotIn('..', os.path.basename(out))

class Page(unittest.TestCase):
    def test_page_from_samples(self):
        from caplab.ds_import_ui import page_from_samples
        samples = {'roles': {'GM': 'gm', 'L': 'inductor'}, 'members': {'GM': ['MN1', 'MN2'], 'L': ['L']},
                   'plan': {'probes': []}, 'sweep_start': 1e9, 'f_ref': '10M',
                   'points': [{'code': 0, 'spectrum': [{'code': 0, 'frequency_Hz': 1e7}], 'loss': [{'frequency_Hz': 1e7}]},
                              {'code': 1, 'spectrum': [{'code': 1, 'frequency_Hz': 1e7}], 'loss': []}]}
        page = page_from_samples(samples)
        project = page['project']
        self.assertEqual(sorted(project['private']['loss_spectrum']), ['0', '1'])
        self.assertEqual(len(project['private']['spectrum']['rows']), 2)
        self.assertEqual(page['tank']['contains'], {'inductor': True, 'array': False, 'gm': True})
        self.assertEqual(project['settings']['tank_gm_ref'], '10M')
        self.assertEqual([i['cell'] for i in project['instances']], ['MN1, MN2', 'L'])


if __name__ == '__main__':
    unittest.main()

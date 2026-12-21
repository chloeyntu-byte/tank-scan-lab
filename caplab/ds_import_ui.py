"""Tank Scan Lab: "Import DS design..." window (VCO Design Studio / TB Generator designs).

Pick a testbench (library / cell) or a netlist file / results folder; the hierarchy, tank roles, ports,
common nodes, code parameters and the frequency range are detected (caplab/ds_import.py) and can be
changed.  Run executes the netlist-level headless scan in a background thread; the results open in the
normal Tank Scan view (plots, KPI tiles, results and module-loss tables).  Tk 8.5 compatible.
"""
import json
import os
import queue
import threading
import time
import tkinter as tk
from collections import OrderedDict
from tkinter import filedialog, messagebox, ttk

from . import ds_import as D
from . import fieldwork_tk as fw
from . import tank_scan

ROLE_CHOICES = list(D.ROLE_NAMES)


def _match_palette(window, app):
    """Widgets are built in the dark palette; recolor a new window when the workbench is in another theme."""
    from . import product_theme as pt
    name = getattr(app, 'ui_palette_name', 'dark')
    if name != 'dark' and name in pt.PALETTES:
        pt.recolor(window, pt.color_map(pt.DARK, pt.PALETTES[name]))


def _ensure_styles(app):
    """Card / badge styles shared with the Tank Scan view (also when the workbench is in Cap Array Lab mode)."""
    from . import product_theme as pt
    from .tank_view import ensure_styles
    ensure_styles(app, pt.palette(getattr(app, 'ui_palette_name', 'dark')))


def _collect_tk_garbage():
    """Collect cyclic garbage on the Tk thread before starting a worker.

    Tk variables and widgets of closed windows can sit in reference cycles; if the collector ran
    first in a worker thread, their __del__ would call Tcl off the main thread (a crash with a
    non-threaded Tk 8.5).
    """
    import gc
    gc.collect()


def _run_root():
    from .model import ROOT
    return os.path.join(str(ROOT), '.work', 'ds_import', 'runs')


class DSImportWindow(tk.Toplevel):
    """Import a DS design and run its tank scan."""

    def __init__(self, app, source=None, workspace=None, run_root=None):
        super().__init__(app)
        self.app = app
        self.title('Tank Scan Lab \u2014 Import DS design')
        self.geometry('1560x940')
        self.events = queue.Queue()
        self.worker = None
        self.stop_event = threading.Event()
        self.design = None
        self.options = {}
        self.result_windows = []
        self.run_root = run_root or _run_root()
        self.workspace = workspace
        _ensure_styles(app)
        self._layout()
        _match_palette(self, app)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.after(80, self._poll)
        if source:
            if len(source) == 2:
                self.kind.set('tb')
                self.lib.set(source[0])
                self.cell.set(source[1])
            else:
                self.kind.set('file')
                self.path.set(source[0])
            self.detect()

    # ------------------------------------------------------------------------------------- layout
    def _layout(self):
        fw.header(self, 'Import DS design', 'VCO Design Studio / TB Generator testbench -> tank scan (f0, Rp, gm, margin, loss split)',
                  product='cap').pack(fill='x')
        outer = ttk.Frame(self, padding=(12, 8))
        outer.pack(fill='both', expand=True)
        # --- source
        src = ttk.Frame(outer, style='Card.TFrame', padding=(10, 8))
        src.pack(fill='x', pady=(8, 6))
        self.kind = tk.StringVar(value='tb')
        ttk.Radiobutton(src, text='Testbench', value='tb', variable=self.kind).grid(row=0, column=0, sticky='w')
        ttk.Label(src, text='Library', style='CardMuted.TLabel').grid(row=0, column=1, padx=(10, 4))
        libs = sorted(getattr(self.app, 'libs', {}) or {})
        self.lib = tk.StringVar()
        self.lib_box = ttk.Combobox(src, textvariable=self.lib, values=libs, width=22)
        self.lib_box.grid(row=0, column=2)
        self.lib_box.bind('<<ComboboxSelected>>', lambda e: self._cells())
        ttk.Label(src, text='Cell', style='CardMuted.TLabel').grid(row=0, column=3, padx=(10, 4))
        self.cell = tk.StringVar()
        self.cell_box = ttk.Combobox(src, textvariable=self.cell, width=30)
        self.cell_box.grid(row=0, column=4)
        self.cell_box.bind('<<ComboboxSelected>>', lambda e: self.detect())
        ttk.Radiobutton(src, text='Netlist / results folder', value='file', variable=self.kind).grid(row=0, column=5, padx=(18, 4))
        self.path = tk.StringVar()
        ttk.Entry(src, textvariable=self.path, width=46).grid(row=0, column=6, sticky='ew')
        ttk.Button(src, text='File...', style='Ghost.TButton', command=self.browse_file).grid(row=0, column=7, padx=2)
        ttk.Button(src, text='Folder...', style='Ghost.TButton', command=self.browse_dir).grid(row=0, column=8, padx=2)
        ttk.Button(src, text='Detect', command=self.detect).grid(row=0, column=9, padx=(10, 0))
        src.columnconfigure(6, weight=1)
        self.source_note = tk.StringVar(value='Choose a testbench (library / cell) or a netlist; everything else is detected.')
        ttk.Label(src, textvariable=self.source_note, style='CardMuted.TLabel').grid(row=1, column=0, columnspan=10, sticky='w', pady=(6, 0))
        # --- body
        body = ttk.Panedwindow(outer, orient='horizontal')
        body.pack(fill='both', expand=True)
        self.body = body
        self._sash = False

        def sash(event=None):
            if not self._sash and body.winfo_width() > 600:
                self._sash = True
                try:
                    body.sashpos(0, body.winfo_width() - 500)
                except tk.TclError:
                    pass
        body.bind('<Configure>', sash, add='+')
        left = ttk.Frame(body)
        right = ttk.Frame(body, width=520)
        body.add(left, weight=3)
        body.add(right, weight=2)
        ttk.Label(left, text='DESIGN HIERARCHY  (+ inlined container, = merged zero-volt short; one row per module)',
                  style='Muted.TLabel').pack(anchor='w')
        tf = ttk.Frame(left)
        tf.pack(fill='both', expand=True)
        cols = ('role', 'conf', 'module', 'master', 'nets', 'reason')
        self.tree = ttk.Treeview(tf, columns=cols, show='tree headings', selectmode='browse')
        for key, label, width in (('#0', 'INSTANCE', 200), ('role', 'ROLE', 90), ('conf', 'CONF.', 55), ('module', 'MODULE', 110),
                                  ('master', 'SUBCKT / DEVICE', 190), ('nets', 'NETS', 220), ('reason', 'WHY', 300)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=40, stretch=key in ('reason', 'nets'))
        sy = ttk.Scrollbar(tf, orient='vertical', command=self.tree.yview)
        sy.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=sy.set)
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<<TreeviewSelect>>', self.selected)
        ed = ttk.Frame(left, style='Card.TFrame', padding=(8, 6))
        ed.pack(fill='x', pady=(4, 0))
        ttk.Label(ed, text='Path', style='CardMuted.TLabel').pack(side='left')
        self.sel_path = tk.StringVar()
        ttk.Entry(ed, textvariable=self.sel_path, width=34).pack(side='left', padx=(4, 10))
        ttk.Label(ed, text='Role', style='CardMuted.TLabel').pack(side='left')
        self.sel_role = tk.StringVar()
        ttk.Combobox(ed, textvariable=self.sel_role, values=ROLE_CHOICES, state='readonly', width=9).pack(side='left', padx=(4, 10))
        ttk.Label(ed, text='Module', style='CardMuted.TLabel').pack(side='left')
        self.sel_group = tk.StringVar()
        ttk.Entry(ed, textvariable=self.sel_group, width=14).pack(side='left', padx=(4, 10))
        self.sel_inline = tk.BooleanVar()
        ttk.Checkbutton(ed, text='Inline (children become modules)', variable=self.sel_inline, style='Card.TCheckbutton').pack(side='left')
        ttk.Button(ed, text='Apply', command=self.apply_selection).pack(side='left', padx=(10, 4))
        ttk.Button(ed, text='Auto (reset all)', style='Ghost.TButton', command=self.reset).pack(side='left')
        # right column
        pn = ttk.Frame(right, style='Card.TFrame', padding=(10, 8))
        pn.pack(fill='x', padx=(8, 0))
        ttk.Label(pn, text='PORTS AND NODES', style='CardMuted.TLabel').grid(row=0, column=0, columnspan=6, sticky='w')
        self.port_p, self.port_n, self.p2, self.n2 = tk.StringVar(), tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.common = tk.StringVar()
        self.net_boxes = []
        for k, (label, var) in enumerate((('P', self.port_p), ('N', self.port_n), ('P2', self.p2), ('N2', self.n2))):
            row, col = 1 + k // 2, k % 2
            ttk.Label(pn, text=label if k < 2 else label + ' (port 2)', style='CardMuted.TLabel').grid(
                row=row, column=2 * col, sticky='e', padx=(0 if col == 0 else 12, 4), pady=2)
            box = ttk.Combobox(pn, textvariable=var, width=14)
            box.grid(row=row, column=2 * col + 1, sticky='w', pady=2)
            box.bind('<<ComboboxSelected>>', lambda e: self.apply_ports())
            self.net_boxes.append(box)
        ttk.Label(pn, text='Common nodes', style='CardMuted.TLabel').grid(row=3, column=0, sticky='e', padx=(0, 4), pady=2)
        ce = ttk.Entry(pn, textvariable=self.common, width=24)
        ce.grid(row=3, column=1, columnspan=2, sticky='ew', pady=2)
        ce.bind('<Return>', lambda e: self.apply_ports())
        ttk.Button(pn, text='Apply', style='Ghost.TButton', command=self.apply_ports).grid(row=3, column=3, sticky='w', padx=4)
        self.port_note = tk.StringVar()
        ttk.Label(pn, textvariable=self.port_note, style='CardMuted.TLabel', wraplength=470, justify='left').grid(
            row=4, column=0, columnspan=4, sticky='w', pady=(4, 0))
        cc = ttk.Frame(right, style='Card.TFrame', padding=(10, 8))
        cc.pack(fill='both', expand=True, padx=(8, 0), pady=(6, 0))
        ttk.Label(cc, text='CODE PARAMETERS', style='CardMuted.TLabel').pack(anchor='w')
        self.codes = ttk.Treeview(cc, columns=('range', 'tb', 'mode', 'values', 'drives'), show='tree headings', height=5,
                                  selectmode='browse')
        for key, label, width in (('#0', 'PARAMETER', 100), ('range', 'RANGE', 55), ('tb', 'TB', 35), ('mode', 'MODE', 55),
                                  ('values', 'VALUES', 70), ('drives', 'DRIVES', 90)):
            self.codes.heading(key, text=label)
            self.codes.column(key, width=width, minwidth=30, stretch=key in ('drives', 'values'))
        self.codes.pack(fill='both', expand=True)
        self.codes.bind('<<TreeviewSelect>>', self.code_selected)
        crow = ttk.Frame(cc, style='Card.TFrame')
        crow.pack(fill='x', pady=(4, 0))
        self.code_mode = tk.StringVar(value='fixed')
        ttk.Combobox(crow, textvariable=self.code_mode, values=('sweep', 'fixed'), state='readonly', width=7).pack(side='left')
        self.code_values = tk.StringVar()
        ttk.Entry(crow, textvariable=self.code_values, width=14).pack(side='left', padx=4)
        ttk.Button(crow, text='Apply', style='Ghost.TButton', command=self.apply_code).pack(side='left')
        self.track = tk.BooleanVar()
        ttk.Checkbutton(crow, text='Step swept codes together', variable=self.track, style='Card.TCheckbutton',
                        command=self.apply_code).pack(side='left', padx=8)
        ttk.Label(cc, text='Select a parameter, choose sweep (values e.g. 0:15 or 0,3,7) or fixed (one value), Apply.',
                  style='CardMuted.TLabel').pack(anchor='w')
        self.code_note = tk.StringVar()
        ttk.Label(cc, textvariable=self.code_note, style='CardMuted.TLabel').pack(anchor='w')
        sim = ttk.Frame(right, style='Card.TFrame', padding=(10, 8))
        sim.pack(fill='x', padx=(8, 0), pady=(6, 0))
        ttk.Label(sim, text='SIMULATION', style='CardMuted.TLabel').grid(row=0, column=0, columnspan=8, sticky='w')
        self.start, self.stop_f, self.points = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.refine = tk.BooleanVar(value=True)
        for col, (label, var, w) in enumerate((('Start', self.start, 8), ('Stop', self.stop_f, 8), ('Points', self.points, 5))):
            ttk.Label(sim, text=label, style='CardMuted.TLabel').grid(row=1, column=2 * col, sticky='e', padx=(0 if col == 0 else 8, 3))
            e = ttk.Entry(sim, textvariable=var, width=w)
            e.grid(row=1, column=2 * col + 1, sticky='w')
            e.bind('<Return>', lambda ev: self.apply_sim())
            e.bind('<FocusOut>', lambda ev: self.apply_sim())
        ttk.Checkbutton(sim, text='Refine at each f0', variable=self.refine, style='Card.TCheckbutton',
                        command=self.apply_sim).grid(row=2, column=0, columnspan=4, sticky='w', pady=(4, 0))
        self.sim_note = tk.StringVar()
        ttk.Label(sim, textvariable=self.sim_note, style='CardMuted.TLabel', wraplength=470, justify='left').grid(
            row=3, column=0, columnspan=8, sticky='w', pady=(4, 0))
        self.notes = tk.StringVar()
        ttk.Label(right, textvariable=self.notes, style='Muted.TLabel', wraplength=500, justify='left').pack(fill='x', padx=(8, 0), pady=(6, 0))
        # --- run bar + log
        bar = ttk.Frame(outer, style='Card.TFrame', padding=(10, 8))
        bar.pack(fill='x', pady=(8, 4))
        self.run_button = ttk.Button(bar, text='Run tank scan', style='Primary.TButton', command=self.run)
        self.run_button.pack(side='left')
        ttk.Button(bar, text='Stop', command=self.stop).pack(side='left', padx=6)
        ttk.Button(bar, text='Write netlists only', style='Ghost.TButton', command=lambda: self.run(dry=True)).pack(side='left', padx=6)
        ttk.Button(bar, text='Open results...', style='Ghost.TButton', command=self.open_results_dialog).pack(side='left', padx=6)
        self.progress = ttk.Progressbar(bar, mode='indeterminate', length=160)
        self.progress.pack(side='left', padx=10)
        self.status = tk.StringVar(value='Ready')
        ttk.Label(bar, textvariable=self.status, style='CardMuted.TLabel').pack(side='left', padx=6)
        self.out_dir = tk.StringVar()
        ttk.Entry(bar, textvariable=self.out_dir, width=50).pack(side='right')
        ttk.Label(bar, text='Output folder', style='CardMuted.TLabel').pack(side='right', padx=4)
        from .product_theme import DARK
        # built in the dark palette like every Tank Scan widget; _match_palette() recolors it for Light
        self.log = tk.Text(outer, height=7, bg=DARK['LOG'], fg=DARK['MUTED'], relief='flat',
                           highlightthickness=0, font=(getattr(self.app, 'mono_family', 'DejaVu Sans Mono'), 9), wrap='none')
        self.log.pack(fill='x')

    # ------------------------------------------------------------------------------------- source
    def _cells(self):
        info = (getattr(self.app, 'libs', {}) or {}).get(self.lib.get(), {})
        cells = sorted(info.get('cells', []), key=lambda c: (not c.upper().endswith('TB'), c))
        self.cell_box.configure(values=cells)
        self.kind.set('tb')

    def browse_file(self):
        path = filedialog.askopenfilename(parent=self, title='Spectre netlist (input.scs)',
                                          filetypes=[('Spectre netlist', '*.scs'), ('All files', '*')])
        if path:
            self.path.set(path)
            self.kind.set('file')
            self.detect()

    def browse_dir(self):
        path = filedialog.askdirectory(parent=self, title='Maestro results / simulation folder')
        if path:
            self.path.set(path)
            self.kind.set('file')
            self.detect()

    def _workspace(self):
        if self.workspace:
            return self.workspace
        project = getattr(self.app, 'project', None) or {}
        if project.get('workspace'):
            try:
                from .backend import Backend
                return Backend.context(project)
            except (ValueError, OSError):
                return project.get('workspace')
        return D.default_workspace()

    def source(self):
        if self.kind.get() == 'tb':
            lib, cell = self.lib.get().strip(), self.cell.get().strip()
            if not lib or not cell:
                raise D.DSImportError('choose a library and a testbench cell')
            return [lib, cell]
        path = self.path.get().strip()
        if not path:
            raise D.DSImportError('choose a netlist file or a results folder')
        return [path]

    def detect(self):
        if self.worker and self.worker.is_alive():
            return
        try:
            source = self.source()
        except D.DSImportError as ex:
            self.status.set(str(ex))
            return
        self.status.set('Detecting ...')
        self.progress.start(12)
        workspace = self._workspace()
        folder = os.path.join(self.run_root, '..', 'netlist_%s' % time.strftime('%Y%m%d-%H%M%S'))

        def work():
            try:
                d = D.import_design(source, None, workspace=workspace, log=lambda m: self.events.put(('log', m)),
                                    folder=folder)
                self.events.put(('design', d))
            except Exception as ex:   # parse / netlist errors are shown, not raised in the Tk loop
                self.events.put(('error', str(ex)))
        _collect_tk_garbage()
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    # ------------------------------------------------------------------------------------- view
    def set_design(self, d):
        self.design = d
        self.options = dict(d.options)
        self.fill()
        src = d.source
        where = '%s/%s' % (src.get('lib'), src.get('cell')) if src.get('kind') == 'lib-cell' else src.get('path')
        gen = '  (netlisted now with Virtuoso, read-only)' if src.get('generated') else ''
        self.source_note.set('%s  ->  netlist %s%s' % (where, d.net.path, gen))
        if not self.out_dir.get() or self.out_dir.get().startswith(self.run_root):
            self.out_dir.set(D.default_run_dir(d, self.run_root))
        self.status.set('Ready: check the detected roles, then Run.')

    def fill(self):
        d = self.design
        plan = d.plan()
        self.plan = plan
        self.tree.delete(*self.tree.get_children())
        mods = {m['path']: m for m in plan['modules']}
        self.tree.insert('', 'end', iid='.', text='%s  (%s)' % (d.dut.name, d.dut.master), open=True,
                         values=('', '', '', d.dut.master, ' '.join(d.dut.nodes), 'DUT instance of the testbench'))
        for t in plan['tree']:
            parent = t['path'].rsplit('/', 1)[0] if '/' in t['path'] else '.'
            leaf = t['path'].split('/')[-1]
            m = mods.get(t['path'])
            if t['expanded']:
                vals = ('', '', '', t['master'], '', 'inlined container')
                text = '+ ' + leaf
            elif t['short'] and t['path'] in plan['merged_shorts']:
                group = parent + '/=shorts' if parent != '.' else '=shorts'
                if not self.tree.exists(group):
                    n = sum(1 for x in plan['merged_shorts'] if (x.rsplit('/', 1)[0] if '/' in x else '.') == parent)
                    self.tree.insert(parent, 'end', iid=group, text='= %d zero-volt shorts' % n, open=False, tags=('container',),
                                     values=('', '', '', t['master'], '', 'merged: the split nets they join are one net'))
                vals = ('', '', '', t['master'], '', 'zero-volt short: nets merged')
                text = '= ' + leaf
                parent = group
            elif m:
                vals = (m['role'], '%d%%' % round(100 * m['confidence']), m['group'], m['master'], ' '.join(m['nets']), m['reason'])
                text = leaf
            else:
                continue
            tags = ('module',) if m else ('container',)
            self.tree.insert(parent, 'end', iid=t['path'], text=text, values=vals, open=True, tags=tags)
        pal = getattr(self.app, 'palette', None) or {}
        self.tree.tag_configure('container', foreground=pal.get('MUTED', '#8b9aa8'))   # set per fill: current palette
        nets = sorted({n for m in plan['modules'] for n in m['nets']})
        for box in self.net_boxes:
            box.configure(values=[''] + nets)
        self.port_p.set(plan['ports'][0])
        self.port_n.set(plan['ports'][1])
        self.p2.set((plan['port2'] or ['', ''])[0])
        self.n2.set((plan['port2'] or ['', ''])[1])
        self.common.set(' '.join(plan['common']))
        self.port_note.set('Tank port P/N = gm drains; port 2 only with gates on a transformer secondary; common nodes = '
                           'gm source nets that are not at AC ground (tail node). %s' % ('Mode: ' + plan['mode']))
        self.codes.delete(*self.codes.get_children())
        for c in plan['codes']:
            rng = '%s..%s' % (c['min'], c['max']) if c['max'] is not None else '?'
            vals = D.compact_range(c['points']) if c['mode'] == 'sweep' else str(c['fixed_value'])
            self.codes.insert('', 'end', iid=c['name'], text=c['name'], values=(rng, c['value'], c['mode'], vals, ', '.join(c['drives'])))
        self.track.set(bool(self.options.get('track')))
        self.code_note.set('%d point(s) per run; the unswept codes keep the value shown.' % len(plan['code_sets']))
        fr = plan['frequency']
        self.start.set(D.fmt_hz(fr['start']))
        self.stop_f.set(D.fmt_hz(fr['stop']))
        self.points.set(str(fr['points']))
        self.refine.set(bool(fr['refine']))
        self.sim_note.set('Range from %s (%s); %s sweep, gm reference %s.' % (
            fr.get('guess_source') or 'default', D.fmt_hz(fr.get('guess_Hz')) if fr.get('guess_Hz') else 'no guess',
            fr['sweep'], fr['f_ref'] or 'off'))
        lines = list(plan['notes']) + ['WARNING: ' + w for w in plan['warnings']]
        self.notes.set('\n'.join(lines))

    def selected(self, event=None):
        sel = self.tree.selection()
        if not sel:
            return
        path = '' if sel[0] == '.' or '=shorts' in sel[0] else sel[0]
        self.sel_path.set(path)
        m = next((x for x in self.plan['modules'] if x['path'] == path), None)
        self.sel_role.set(m['role'] if m else '')
        self.sel_group.set(m['group'] if m else '')
        self.sel_inline.set(path in self.plan['expanded'])

    def code_selected(self, event=None):
        sel = self.codes.selection()
        if sel:
            vals = self.codes.item(sel[0], 'values')
            self.code_mode.set(vals[2])
            self.code_values.set(vals[3])

    # ------------------------------------------------------------------------------------- edits
    def rebuild(self, options):
        if self.design is None:
            return False
        try:
            d = D.Design(self.design.net, options, self.design.source)
        except D.DSImportError as ex:
            messagebox.showerror('Import DS design', str(ex), parent=self)
            return False
        self.design = d
        self.options = dict(options)
        self.fill()
        return True

    def apply_selection(self):
        path = self.sel_path.get().strip().strip('/')
        if not path or self.design is None:
            return
        o = json.loads(json.dumps(self.options))
        if self.sel_inline.get():
            o.setdefault('expand', [])
            if path not in o['expand']:
                o['expand'].append(path)
            o['keep'] = [p for p in o.get('keep', []) if p != path]
        else:
            o['expand'] = [p for p in o.get('expand', []) if p != path]
            if path in self.plan['expanded']:
                o.setdefault('keep', []).append(path)
            role = self.sel_role.get()
            m = next((x for x in self.plan['modules'] if x['path'] == path), None)
            if role and (m is None or role != m['role']):
                o.setdefault('select', {})[path] = role
            group = self.sel_group.get().strip()
            if group and (m is None or group != m['group']):
                o.setdefault('groups', {})[path] = D.sanitize(group)
        self.rebuild(o)

    def reset(self):
        keep = {k: v for k, v in self.options.items() if k in ('start', 'stop', 'points', 'refine')}
        self.rebuild(keep)

    def apply_ports(self):
        o = dict(self.options)
        p, n = self.port_p.get().strip(), self.port_n.get().strip()
        if p and n and [p, n] != self.design.ports:
            o['port'] = [p, n]
        p2, n2 = self.p2.get().strip(), self.n2.get().strip()
        if (p2 and n2) and [p2, n2] != (self.design.port2 or []):
            o['port2'] = [p2, n2]
        elif not p2 and not n2 and self.design.port2:
            o['port2'] = None
        common = self.common.get().split()
        if common != list(self.design.common):
            o['common'] = common
        self.rebuild(o)

    def apply_code(self):
        if self.design is None:
            return
        o = dict(self.options)
        sel = self.codes.selection()
        sweep = OrderedDict((c['name'], c['points']) for c in self.plan['codes'] if c['mode'] == 'sweep')
        fix = dict(o.get('fix') or {})
        if sel:
            name = sel[0]
            try:
                values = D.parse_values(self.code_values.get()) if self.code_values.get().strip() else None
            except ValueError:
                messagebox.showerror('Import DS design', 'Values: e.g. 0:15 or 0,3,7', parent=self)
                return
            if self.code_mode.get() == 'sweep':
                info = self.design.codes.get(name, {})
                sweep[name] = values if values else (list(range(info['min'], info['max'] + 1)) if info.get('max') is not None else None)
                fix.pop(name, None)
            else:
                sweep.pop(name, None)
                if values:
                    fix[name] = values[0]
        o['sweep'] = sweep
        o['fix'] = fix
        o['track'] = bool(self.track.get())
        self.rebuild(o)

    def apply_sim(self):
        if self.design is None:
            return
        from .model import number
        o = dict(self.options)
        try:
            start, stop, points = number(self.start.get()), number(self.stop_f.get()), int(self.points.get())
        except ValueError:
            self.status.set('Start / stop / points: e.g. 2G, 12G, 201')
            return
        if points < 2:
            self.status.set('Points must be at least 2.')
            return
        fr = self.plan['frequency']
        if abs(start - fr['start']) > 1e-6 * start:
            o['start'] = start
        if abs(stop - fr['stop']) > 1e-6 * stop:
            o['stop'] = stop
        if points != fr['points']:
            o['points'] = points
        if bool(self.refine.get()) != bool(fr['refine']):
            o['refine'] = bool(self.refine.get())
        if o != self.options:
            self.rebuild(o)

    # ------------------------------------------------------------------------------------- run
    def run(self, dry=False):
        if self.design is None:
            self.status.set('Detect a design first.')
            return
        if self.worker and self.worker.is_alive():
            self.status.set('A job is running.')
            return
        try:
            out = self.out_dir.get().strip() or D.default_run_dir(self.design, self.run_root)
            if os.path.isdir(out) and os.listdir(out) and not dry:
                out = D.default_run_dir(self.design, self.run_root)
                self.out_dir.set(out)
        except D.DSImportError as ex:
            self.status.set(str(ex))
            return
        design = self.design
        self.stop_event.clear()
        self.progress.start(12)
        self.run_button.configure(state='disabled')
        self.status.set('Writing netlists ...' if dry else 'Running Spectre ...')
        try:
            D.save_choices(design, self.options)
        except OSError:
            pass

        def work():
            try:
                argv, plan = D.write_inputs(design, out)
                self.events.put(('log', D.format_plan(plan, tree=False)))
                extra = ['--dry-run'] if dry else []
                rc = D.run_headless(argv + extra, log=lambda m: self.events.put(('log', m)), stop=self.stop_event)
                self.events.put(('done', (rc, out, plan, dry)))
            except Exception as ex:
                self.events.put(('error', str(ex)))
        _collect_tk_garbage()
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def stop(self):
        self.stop_event.set()
        self.status.set('Stopping ...')

    def open_results_dialog(self):
        path = filedialog.askdirectory(parent=self, title='Tank scan output folder (with tank_scan_samples.json.gz)',
                                       initialdir=self.run_root if os.path.isdir(self.run_root) else None)
        if path:
            self.open_results(path)

    def open_results(self, out, plan=None):
        try:
            win = DSResultsWindow(self.app, out, plan=plan, importer=self)
        except (OSError, ValueError, KeyError) as ex:
            messagebox.showerror('Import DS design', 'Cannot open results: %s' % ex, parent=self)
            return None
        self.result_windows = [w for w in self.result_windows if w.winfo_exists()] + [win]
        return win

    def _poll(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == 'log':
                    self.log.insert('end', payload + '\n')
                    self.log.see('end')
                elif kind == 'design':
                    self.progress.stop()
                    self.set_design(payload)
                elif kind == 'error':
                    self.progress.stop()
                    self.run_button.configure(state='normal')
                    self.status.set('Error: ' + payload)
                    self.log.insert('end', 'ERROR: %s\n' % payload)
                    self.log.see('end')
                elif kind == 'done':
                    rc, out, plan, dry = payload
                    self.progress.stop()
                    self.run_button.configure(state='normal')
                    if dry:
                        self.status.set('Netlists written to %s' % out)
                    elif rc in (0, 1) and os.path.isfile(os.path.join(out, 'tank_scan_samples.json.gz')):
                        self.status.set('Done (%s): results in %s' % ('all points analyzed' if rc == 0 else 'no point analyzed', out))
                        self.open_results(out, plan)
                    else:
                        self.status.set('Run failed (exit %s); see the log' % rc)
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(120, self._poll)

    def close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno('Import DS design', 'Stop the running job and close?', parent=self):
                return
            self.stop_event.set()
        self.destroy()


# ============================================================================================ results

class _ViewHost(object):
    """The part of the main application that TankView uses, for one finished DS-import run."""

    def __init__(self, window, app, page):
        self.window, self.main, self._page = window, app, page
        self.tank_app = True
        self.tk = window.tk                     # ttk.Style(host) in the Tank Scan view
        self.ui_palette_name = getattr(app, 'ui_palette_name', 'dark')
        self.font_family = getattr(app, 'font_family', 'DejaVu Sans')
        self.mono_family = getattr(app, 'mono_family', self.font_family)
        self.project = page['project']
        self.status = window.status

    def page(self):
        return self._page

    def run(self):
        self.window.rerun()

    def stop(self):
        self.window.stop()

    def update_measurement_view(self):
        self.window.refresh()

    def error(self, text, page_id=None):
        messagebox.showerror('Tank Scan Lab', text, parent=self.window)


def page_from_samples(samples, plan=None):
    """A Tank Scan page (project + tank settings) holding a headless run's raw samples."""
    roles = dict(samples['roles'])
    members = samples.get('members') or {}
    instances = [{'id': ident, 'kind': 'netlist', 'cell': ', '.join(members.get(ident, [])) or ident, 'enabled': True}
                 for ident in sorted(roles)]
    rows, loss = [], {}
    for p in samples['points']:
        rows.extend(p['spectrum'])
        loss[str(p['code'])] = p['loss']
    settings = {'sweep_mode': 'cartesian', 'simulation_sweep': 'log'}
    if samples.get('sweep_start'):
        settings['simulation_start'] = repr(samples['sweep_start'])
        settings['tank_gm_ref'] = samples.get('f_ref') or '10M'
    project = {'instances': instances, 'registers': [], 'settings': settings,
               'private': {'spectrum': {'rows': rows}, 'loss_spectrum': loss, 'loss_plan': samples['plan']}}
    contains = {k: any(v == k for v in roles.values()) for k in tank_scan.CONTENT_KEYS}
    page = {'id': 'ds-import', 'project': project, 'tank': {'roles': roles, 'contains': contains, 'loss_split': True}}
    return page


class DSResultsWindow(tk.Toplevel):
    """Results of a DS-import run in the normal Tank Scan view."""

    def __init__(self, app, out, plan=None, importer=None):
        super().__init__(app)
        from .headless import read_samples
        from .tank_view import TankView
        self.app, self.out, self.importer = app, out, importer
        samples = read_samples(os.path.join(out, 'tank_scan_samples.json.gz'))
        if plan is None:
            try:
                with open(os.path.join(out, 'ds_plan.json')) as f:
                    plan = json.load(f)
            except (OSError, ValueError):
                plan = {}
        self.plan = plan
        dut = (plan.get('dut') or {}).get('subckt', '')
        self.title('Tank Scan Lab \u2014 %s (DS import)' % (dut or os.path.basename(out)))
        self.geometry('1600x980')
        self.status = tk.StringVar(value='')
        banner = ttk.Frame(self, style='Card.TFrame', padding=(12, 6))
        banner.pack(fill='x')
        src = plan.get('source') or {}
        where = '%s/%s' % (src.get('lib'), src.get('cell')) if src.get('kind') == 'lib-cell' else (plan.get('netlist') or '')
        ttk.Label(banner, text='DS IMPORT', style='Badge.TLabel').pack(side='left')
        ttk.Label(banner, text='  %s  ·  DUT %s  ·  output %s' % (where, dut, out), style='CardMuted.TLabel').pack(side='left')
        ttk.Label(banner, textvariable=self.status, style='CardMuted.TLabel').pack(side='right')
        self.page = page_from_samples(samples, plan)
        self.host = _ViewHost(self, app, self.page)
        self.view = TankView(self, self.host)
        pal = getattr(app, 'palette', None)
        if pal:
            self.view.colors = dict(pal)
        self.view.pack(fill='both', expand=True)
        _match_palette(self, app)
        self._traces = []
        for var in (getattr(app, 'plot_theme', None),):
            if var is not None:
                try:
                    self._traces.append((var, var.trace_add('write', lambda *a: self.after_idle(self.retheme))))
                except (AttributeError, tk.TclError):
                    pass
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.refresh()

    def theme(self):
        var = getattr(self.app, 'plot_theme', None)
        return var.get().lower() if var is not None else 'neon'

    def retheme(self):
        if not self.winfo_exists():
            return
        pal = getattr(self.app, 'palette', None)
        if pal:
            self.view.colors = dict(pal)
        self.view.set_theme(self.theme())
        self.view.refresh_tiles()

    def refresh(self):
        project = self.page['project']
        settings = tank_scan.tank_settings(self.page, project)
        try:
            data = tank_scan.tank_data(project, settings)
        except (ValueError, KeyError, TypeError, ZeroDivisionError) as ex:
            data = {'rows': [], 'names': [], 'mode': tank_scan.backend_mode(settings), 'issues': [],
                    'message': 'Tank analysis failed: %s' % ex}
        self.view.set_data(data, 'cartesian', self.theme())

    def rerun(self):
        if self.importer is not None and self.importer.winfo_exists():
            self.importer.lift()
            self.importer.run()
        else:
            self.status.set('Run again from the Import DS design window.')

    def stop(self):
        if self.importer is not None and self.importer.winfo_exists():
            self.importer.stop()

    def close(self):
        for var, ident in self._traces:
            try:
                var.trace_remove('write', ident)
            except (AttributeError, tk.TclError):
                pass
        self.destroy()

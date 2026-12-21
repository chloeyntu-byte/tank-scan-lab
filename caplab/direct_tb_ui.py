"""Tk window for the explicit "Open existing TB..." direct-edit mode (caplab/direct_tb.py).

The original TB is copied into a private cell first; the window shows and edits only the
copy (banner "PRIVATE COPY of LIB/CELL"), with no measurement Run.
Edits are collected in the edits.json structure; "Apply to copy" writes them to the copy.
"""
import copy
import json
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

from . import direct_tb as D
from . import fieldwork_tk as fw

WARN_BG, WARN_FG = '#e0a526', '#1a1200'
EMPTY_EDITS = {'schematic': {'add': [], 'delete': [], 'params': {}, 'connect': {}},
               'maestro': {'vars': {}, 'test_vars': {}, 'analyses': {}, 'corners': {}}}


def _colors(app):
    from .product_theme import palette
    pal = getattr(app, 'palette', None) or palette(getattr(app, 'ui_palette_name', 'dark'))
    return {'BG': pal.get('BG', '#101820'), 'INK': pal.get('INK', '#dce6ed'), 'MUTED': pal.get('MUTED', '#9caebb'),
            'ACCENT': pal.get('ACCENT', '#70c6d5'), 'GOOD': pal.get('GOOD', '#5fcf8a'), 'BAD': pal.get('BAD', '#ff7b72'),
            'LINE': pal.get('LINE', '#2a3642')}


def compact_edits(edits):
    """Drop empty sections so saved edits.json stay readable."""
    out = {'format': D.EDITS_FORMAT}
    for section in ('schematic', 'maestro'):
        part = {k: v for k, v in edits.get(section, {}).items() if v}
        if part:
            out[section] = part
    return out


class OpenTBDialog(tk.Toplevel):
    """Ask for lib / cell / views of an existing TB."""

    def __init__(self, app, on_open):
        super().__init__(app)
        self.app, self.on_open = app, on_open
        self.title('Tank Scan Lab \u2014 Open existing TB (private copy)')
        self.transient(app)
        box = ttk.Frame(self, padding=14)
        box.pack(fill='both', expand=True)
        tk.Label(box, text='The schematic and Maestro view are copied into a new private cell;\n'
                           'all edits go to the copy. The original is not modified.', bg=WARN_BG, fg=WARN_FG,
                 justify='left', padx=8, pady=6).grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 10))
        libs = sorted(getattr(app, 'libs', {}) or {})
        self.vars = {}
        project = getattr(app, 'project', {}) or {}
        for row, (key, label, default) in enumerate((('lib', 'Library', ''), ('cell', 'Cell', ''),
                                                     ('sch', 'Schematic view', 'schematic'), ('mae', 'Maestro view', 'maestro'),
                                                     ('to_lib', 'Copy to library', project.get('library', '')),
                                                     ('name', 'Copy name (empty = <CELL>_TSL_<time>)', '')), 1):
            ttk.Label(box, text=label).grid(row=row, column=0, sticky='w', pady=3, padx=(0, 8))
            var = tk.StringVar(value=default)
            self.vars[key] = var
            widget = ttk.Combobox(box, textvariable=var, values=libs, width=34) if key == 'lib' else ttk.Entry(box, textvariable=var, width=36)
            widget.grid(row=row, column=1, sticky='ew', pady=3)
        ttk.Label(box, text='Workspace: {}'.format(project.get('workspace', '?')), style='Muted.TLabel').grid(row=7, column=0, columnspan=2, sticky='w', pady=(8, 0))
        buttons = ttk.Frame(box)
        buttons.grid(row=8, column=0, columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(buttons, text='Cancel', command=self.destroy).pack(side='right', padx=4)
        ttk.Button(buttons, text='Open', style='Primary.TButton', command=self.ok).pack(side='right')
        self.bind('<Return>', lambda e: self.ok())

    def ok(self):
        values = {k: v.get().strip() for k, v in self.vars.items()}
        values['to_lib'] = values['to_lib'] or values['lib']
        values['name'] = values['name'] or D.copy_name(values['cell'])
        if not all(D.NAME_RE.fullmatch(values[k]) for k in ('lib', 'cell', 'to_lib', 'name')):
            messagebox.showerror('Open existing TB', 'Enter valid library / cell / copy names.', parent=self)
            return
        if not D.VIEW_RE.fullmatch(values['sch']) or not D.VIEW_RE.fullmatch(values['mae']):
            messagebox.showerror('Open existing TB', 'Invalid view name.', parent=self)
            return
        self.destroy()
        self.on_open(values['lib'], values['cell'], values['sch'], values['mae'], values['to_lib'], values['name'])


class DirectTBWindow(tk.Toplevel):
    """An existing TB copied into a private cell; the copy is shown and edited."""

    def __init__(self, app, project, lib, cell, schematic_view='schematic', maestro_view='maestro', to_lib=None, name=None,
                 backend=None, dump=None):
        super().__init__(app)
        self.app, self.lib, self.cell = app, lib, cell
        self.to_lib, self.copy_name = to_lib or lib, name or D.copy_name(cell)
        self.direct_edit = True          # page flag: never a measurement page
        self.colors = _colors(app)
        self.title('Tank Scan Lab \u2014 private copy of {}/{}'.format(lib, cell))
        self.geometry('1400x900')
        if backend is None:
            from .backend import Backend
            backend = Backend(self._progress)
            context = Backend.context(project)
        else:
            context = getattr(backend, 'context_value', '/ctx')
        self.tb = D.DirectTB(backend, context, lib, cell, schematic_view, maestro_view, log=self._log)
        self.edits = copy.deepcopy(EMPTY_EDITS)
        self.dump = None
        self.selected = None
        self.scale, self.origin = 40.0, [0.0, 0.0]
        self.events = queue.Queue()
        self.worker = None
        self.writing = False
        self._layout()
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.after(50, self._poll)
        if dump is not None:          # tests: a ready dump of an existing copy
            self.tb.copy_lib, self.tb.copy_cell = self.to_lib, self.copy_name
            self.tb.dump = dump
            self.set_dump(dump)
        else:
            self.status.set('Copying {}/{} to {}/{} ...'.format(lib, cell, self.to_lib, self.copy_name))
            self.run_async(self._copy_and_read, self.set_dump)

    def _copy_and_read(self):
        self.copy_info = self.tb.make_copy(self.to_lib, self.copy_name)
        return self.tb.read()

    # ------------------------------------------------------------ layout
    def _layout(self):
        c = self.colors
        fw.header(self, 'Open existing TB', 'Schematic and Maestro setup of a private copy', product='cap').pack(fill='x')
        banner = tk.Label(self, text='PRIVATE COPY of {}/{}  ->  {}/{}  ({} + {})  -  edits are applied to the copy only; '
                                     'the original is not modified.  No measurement Run on this page.'.format(
                                         self.lib, self.cell, self.to_lib, self.copy_name, self.tb.sch_view, self.tb.mae_view),
                          bg=WARN_BG, fg=WARN_FG, font=('TkDefaultFont', 10, 'bold'), anchor='w', padx=10, pady=6)
        banner.pack(fill='x')
        self.banner = banner
        bar = ttk.Frame(self, padding=(8, 6))
        bar.pack(fill='x')
        self.buttons = {}
        for key, label, fn in (('reload', 'Reload', self.reload), ('fit', 'Fit', self.fit),
                               ('add', 'Add instance...', self.add_instance), ('delete', 'Delete / undelete', self.toggle_delete),
                               ('param', 'Set parameter...', self.set_param), ('connect', 'Connect pin...', self.connect_pin),
                               ('load', 'Load edits...', self.load_edits), ('save', 'Save edits...', self.save_edits),
                               ('clear', 'Clear edits', self.clear_edits)):
            self.buttons[key] = ttk.Button(bar, text=label, command=fn)
            self.buttons[key].pack(side='left', padx=2)
        self.buttons['write'] = ttk.Button(bar, text='Apply to copy', style='Primary.TButton', command=self.write_back)
        self.buttons['write'].pack(side='right', padx=2)
        self.buttons['dump'] = ttk.Button(bar, text='Export dump...', command=self.export_dump)
        self.buttons['dump'].pack(side='right', padx=2)
        pane = ttk.PanedWindow(self, orient='horizontal')
        pane.pack(fill='both', expand=True)
        left = ttk.Frame(pane)
        self.canvas = tk.Canvas(left, bg=c['BG'], highlightthickness=0)
        self.canvas.pack(fill='both', expand=True)
        pane.add(left, weight=3)
        right = ttk.Frame(pane, width=480)
        pane.add(right, weight=1)
        self.tabs = ttk.Notebook(right)
        self.tabs.pack(fill='both', expand=True)
        inst = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(inst, text='Instance')
        self.inst_label = tk.StringVar(value='Click an instance on the canvas.')
        ttk.Label(inst, textvariable=self.inst_label, style='Section.TLabel').pack(anchor='w')
        self.param_tree = self._tree(inst, ('param', 'value', 'pending'), 9)
        self.param_tree.bind('<Double-1>', lambda e: self.set_param())
        self.pin_tree = self._tree(inst, ('pin', 'net', 'pending'), 8)
        self.pin_tree.bind('<Double-1>', lambda e: self.connect_pin())
        mae = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(mae, text='Maestro setup')
        self.mae_tree = ttk.Treeview(mae, columns=('value', 'pending'), height=26)
        for col, width in (('#0', 230), ('value', 230), ('pending', 120)):
            self.mae_tree.heading(col, text={'#0': 'item'}.get(col, col))
            self.mae_tree.column(col, width=width, stretch=True)
        self.mae_tree.pack(fill='both', expand=True)
        self.mae_tree.bind('<Double-1>', self.mae_double)
        row = ttk.Frame(mae)
        row.pack(fill='x', pady=4)
        ttk.Button(row, text='Edit selected...', command=self.mae_double).pack(side='left', padx=2)
        ttk.Button(row, text='Add global variable...', command=lambda: self.add_var(None)).pack(side='left', padx=2)
        ttk.Button(row, text='Add test variable...', command=self.add_test_var).pack(side='left', padx=2)
        pend = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(pend, text='Pending edits')
        self.pending_text = tk.Text(pend, wrap='none', height=30)
        self.pending_text.pack(fill='both', expand=True)
        self.status = tk.StringVar(value='Reading testbench...')
        ttk.Label(self, textvariable=self.status, style='Muted.TLabel', padding=(10, 4)).pack(fill='x')
        self.canvas.bind('<Button-1>', self.canvas_click)
        self.canvas.bind('<Double-1>', lambda e: self.selected and self.zoom_to(self.selected))
        self.canvas.bind('<ButtonPress-3>', self._pan_start)
        self.canvas.bind('<B3-Motion>', self._pan_move)
        self.canvas.bind('<MouseWheel>', lambda e: self._zoom(e, 1.2 if e.delta > 0 else 1 / 1.2))
        self.canvas.bind('<Button-4>', lambda e: self._zoom(e, 1.2))
        self.canvas.bind('<Button-5>', lambda e: self._zoom(e, 1 / 1.2))
        self.canvas.bind('<Configure>', lambda e: self.redraw())

    @staticmethod
    def _tree(parent, columns, height):
        tree = ttk.Treeview(parent, columns=columns, show='headings', height=height)
        for col in columns:
            tree.heading(col, text=col)
            tree.column(col, width=150 if col != 'pending' else 110, stretch=True)
        tree.pack(fill='both', expand=True, pady=4)
        return tree

    # ------------------------------------------------------------ worker plumbing
    def _progress(self, event):
        if event.get('kind') == 'activity' and event.get('message'):
            self.events.put(('status', event['message']))

    def _log(self, message):
        self.events.put(('status', message))

    def run_async(self, work, done, failed=None):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo('Private copy', 'Busy - wait for the current operation.', parent=self)
            return False

        def target():
            try:
                self.events.put(('done', done, work()))
            except Exception as exc:   # report every failure in the UI
                self.events.put(('failed', failed, exc))
        self._set_busy(True)
        import gc
        gc.collect()      # collect Tk garbage here, not in the worker thread (Tcl is not thread-safe on Tk 8.5)
        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()
        return True

    def _poll(self):
        try:
            while True:
                item = self.events.get_nowait()
                if item[0] == 'status':
                    self.status.set(item[1])
                elif item[0] == 'done':
                    self._set_busy(False)
                    item[1](item[2])
                else:
                    self._set_busy(False)
                    (item[1] or self._show_error)(item[2])
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(80, self._poll)

    def _set_busy(self, busy):
        for key in ('reload', 'write', 'add'):
            self.buttons[key].configure(state='disabled' if busy else 'normal')

    def _show_error(self, exc):
        self.status.set('Error: ' + str(exc).splitlines()[0][:200])
        messagebox.showerror('Private copy', str(exc), parent=self)

    # ------------------------------------------------------------ data
    def reload(self):
        def done(dump):
            self.set_dump(dump)
        self.status.set('Reading {}/{} ...'.format(self.to_lib, self.copy_name))
        self.run_async(self.tb.read, done)

    def set_dump(self, dump):
        self.dump = dump
        self.status.set('Private copy {}/{}: {} instances, {} tests'.format(
            dump['library'], dump['cell'], len(dump['schematic']['instances']), len(dump['maestro'].get('tests', {}))))
        self.fill_maestro()
        self.refresh()
        self.fit()

    def plan(self):
        return D.plan_edits(self.dump, compact_edits(self.edits), self.tb.symbols)

    def refresh(self):
        self.fill_instance()
        self.fill_maestro()
        self.last_plan = None
        try:
            self.last_plan = self.plan()
            text = D.diff_text(self.last_plan)
        except D.DirectTBError as exc:
            text = str(exc)
        self.pending_text.delete('1.0', 'end')
        self.pending_text.insert('1.0', text + '\n\nedits.json:\n' + json.dumps(compact_edits(self.edits), indent=1))
        self.redraw()

    # ------------------------------------------------------------ canvas
    def _to_screen(self, x, y):
        return (x - self.origin[0]) * self.scale, (self.origin[1] - y) * self.scale

    def _to_world(self, sx, sy):
        return sx / self.scale + self.origin[0], self.origin[1] - sy / self.scale

    def fit(self):
        if not self.dump:
            return
        boxes = [i['bbox'] for i in self.dump['schematic']['instances'].values() if i.get('bbox')]
        boxes += [[a['xy'], [a['xy'][0] + 1, a['xy'][1] + 1]] for a in self._planned_adds()]
        if not boxes:
            return
        x0, y0 = min(b[0][0] for b in boxes), min(b[0][1] for b in boxes)
        x1, y1 = max(b[1][0] for b in boxes), max(b[1][1] for b in boxes)
        w, h = max(self.canvas.winfo_width(), 200), max(self.canvas.winfo_height(), 200)
        self.scale = max(2.0, min(400.0, 0.9 * min(w / max(x1 - x0, 0.5), h / max(y1 - y0, 0.5))))
        self.origin = [(x0 + x1) / 2 - w / 2 / self.scale, (y0 + y1) / 2 + h / 2 / self.scale]
        self.redraw()

    def zoom_to(self, name, margin=2.0):
        """Centre the view on one instance and its neighbourhood (double-click on the canvas)."""
        inst = self.dump and self.dump['schematic']['instances'].get(name)
        if not inst or not inst.get('bbox'):
            return
        (x0, y0), (x1, y1) = inst['bbox']
        w, h = max(self.canvas.winfo_width(), 200), max(self.canvas.winfo_height(), 200)
        self.scale = max(2.0, min(400.0, min(w, h) / (max(x1 - x0, y1 - y0) + 2 * margin)))
        self.origin = [(x0 + x1) / 2 - w / 2 / self.scale, (y0 + y1) / 2 + h / 2 / self.scale]
        self.redraw()

    def _zoom(self, event, factor):
        wx, wy = self._to_world(event.x, event.y)
        self.scale = max(1.0, min(2000.0, self.scale * factor))
        self.origin = [wx - event.x / self.scale, wy + event.y / self.scale]
        self.redraw()

    def _pan_start(self, event):
        self._pan = (event.x, event.y, list(self.origin))

    def _pan_move(self, event):
        x, y, origin = self._pan
        self.origin = [origin[0] - (event.x - x) / self.scale, origin[1] + (event.y - y) / self.scale]
        self.redraw()

    def redraw(self):
        cv, c = self.canvas, self.colors
        cv.delete('all')
        if not self.dump:
            return
        sch = self.dump['schematic']
        small = ('TkDefaultFont', max(6, min(10, int(self.scale / 6))))
        for wire in sch['wires']:
            pts = [v for p in wire if p for v in self._to_screen(*p)]
            if len(pts) >= 4:
                cv.create_line(*pts, fill=c['MUTED'])
        deleted = set(self.edits['schematic']['delete'])
        params, connect = self.edits['schematic']['params'], self.edits['schematic']['connect']
        for name, inst in sch['instances'].items():
            if not inst.get('bbox'):
                continue
            (x0, y0), (x1, y1) = inst['bbox']
            a, b = self._to_screen(x0, y1)
            d, e = self._to_screen(x1, y0)
            gone = name in deleted
            touched = name in params or name in connect
            outline = c['BAD'] if gone else c['ACCENT'] if name == self.selected else '#e0a526' if touched else c['INK']
            cv.create_rectangle(a, b, d, e, outline=outline, width=2 if name == self.selected else 1,
                                dash=(4, 3) if gone else None, tags=('inst', 'inst:' + name))
            if self.scale >= 12 or gone or touched or name == self.selected:
                cv.create_text(a, b - 2, text=name + ('  (delete)' if gone else ''), anchor='sw', fill=outline, font=small)
            if self.scale >= 30:
                cv.create_text((a + d) / 2, (b + e) / 2, text=inst['cell'], fill=c['MUTED'], font=small)
            for pin, xy in inst.get('pins', {}).items():
                if not xy:
                    continue
                px, py = self._to_screen(*xy)
                cv.create_rectangle(px - 2, py - 2, px + 2, py + 2, fill=c['ACCENT'], outline='')
                net = inst['terms'].get(pin)
                new = connect.get(name, {}).get(pin)
                if self.scale < 30 and new is None:
                    continue
                label = '{}={}'.format(pin, net or '-') if new is None else '{}: {} -> {}'.format(pin, net or '-', new)
                cv.create_text(px + 4, py, text=label, anchor='w', font=small, fill='#e0a526' if new else c['INK'])
        for item in self._planned_adds():
            sym = self.tb.symbols.get(item['lib'] + '/' + item['cell'])
            bx = sym['bbox'] if sym and sym.get('bbox') else [-0.5, -0.5, 0.5, 0.5]
            a, b = self._to_screen(item['xy'][0] + bx[0], item['xy'][1] + bx[3])
            d, e = self._to_screen(item['xy'][0] + bx[2], item['xy'][1] + bx[1])
            cv.create_rectangle(a, b, d, e, outline=c['GOOD'], dash=(4, 3), width=2)
            cv.create_text(a, b - 2, text='+ ' + item['name'], anchor='sw', fill=c['GOOD'], font=small)
            conn = ', '.join('{}={}'.format(p, n) for p, n in item.get('connect', {}).items())
            cv.create_text((a + d) / 2, e + 2, text=item['cell'] + ('  ' + conn if conn else ''), anchor='n', fill=c['GOOD'], font=small)

    def _planned_adds(self):
        """Added instances with their resolved (default) placement."""
        plan = getattr(self, 'last_plan', None)
        return [a for a in (plan['edits']['schematic']['add'] if plan else []) if a.get('xy')]

    def canvas_click(self, event):
        if not self.dump:
            return
        x, y = self._to_world(event.x, event.y)
        hits = []
        for name, inst in self.dump['schematic']['instances'].items():
            if inst.get('bbox'):
                (x0, y0), (x1, y1) = inst['bbox']
                if x0 <= x <= x1 and y0 <= y <= y1:
                    hits.append(((x1 - x0) * (y1 - y0), name))
        self.select(min(hits)[1] if hits else None)

    def select(self, name):
        self.selected = name
        self.tabs.select(0)
        self.fill_instance()
        self.redraw()

    # ------------------------------------------------------------ instance panel
    def fill_instance(self):
        for tree in (self.param_tree, self.pin_tree):
            tree.delete(*tree.get_children())
        inst = self.dump and self.dump['schematic']['instances'].get(self.selected)
        if not inst:
            self.inst_label.set('Click an instance on the canvas.')
            return
        flag = '  [to be deleted]' if self.selected in self.edits['schematic']['delete'] else ''
        self.inst_label.set('{}  {}/{}/{}  {}{}'.format(self.selected, inst['lib'], inst['cell'], inst['view'], inst.get('orient', ''), flag))
        pend = self.edits['schematic']['params'].get(self.selected, {})
        for key in list(inst['params']) + [k for k in pend if k not in inst['params']]:
            new = pend.get(key, '')
            shown = '(remove)' if key in pend and pend[key] is None else json.dumps(new) if key in pend else ''
            self.param_tree.insert('', 'end', iid=key, values=(key, json.dumps(inst['params'].get(key)) if key in inst['params'] else '(unset)', shown))
        conn = self.edits['schematic']['connect'].get(self.selected, {})
        for pin, net in inst['terms'].items():
            self.pin_tree.insert('', 'end', iid=pin, values=(pin, net or '(unconnected)', conn.get(pin, '')))

    def _need_instance(self):
        if not self.selected or not self.dump or self.selected not in self.dump['schematic']['instances']:
            messagebox.showinfo('Private copy', 'Select an instance on the canvas first.', parent=self)
            return None
        return self.dump['schematic']['instances'][self.selected]

    def toggle_delete(self):
        if not self._need_instance():
            return
        dl = self.edits['schematic']['delete']
        if self.selected in dl:
            dl.remove(self.selected)
        else:
            dl.append(self.selected)
            self.edits['schematic']['params'].pop(self.selected, None)
            self.edits['schematic']['connect'].pop(self.selected, None)
        self.refresh()

    def set_param(self, key=None, value=None):
        inst = self._need_instance()
        if not inst:
            return
        sel = self.param_tree.selection()
        key = key or (sel[0] if sel else simpledialog.askstring('Set parameter', 'Parameter name:', parent=self))
        if not key:
            return
        if value is None:
            current = self.edits['schematic']['params'].get(self.selected, {}).get(key, inst['params'].get(key, ''))
            value = simpledialog.askstring('Set parameter', '{}.{} (empty = remove the property):'.format(self.selected, key),
                                           initialvalue='' if current is None else str(current), parent=self)
            if value is None:
                return
            if value == '':
                value = None
        target = self.edits['schematic']['params'].setdefault(self.selected, {})
        if value == inst['params'].get(key) or (value is None and key not in inst['params']):
            target.pop(key, None)
        else:
            target[key] = value
        if not target:
            self.edits['schematic']['params'].pop(self.selected)
        self.refresh()

    def connect_pin(self, pin=None, net=None):
        inst = self._need_instance()
        if not inst:
            return
        sel = self.pin_tree.selection()
        pin = pin or (sel[0] if sel else None)
        if not pin:
            messagebox.showinfo('Private copy', 'Select a pin in the pin table.', parent=self)
            return
        if net is None:
            net = simpledialog.askstring('Connect pin', 'New net for {}.{}:'.format(self.selected, pin),
                                         initialvalue=inst['terms'].get(pin) or '', parent=self)
            if not net:
                return
        target = self.edits['schematic']['connect'].setdefault(self.selected, {})
        if net == inst['terms'].get(pin):
            target.pop(pin, None)
        else:
            target[pin] = net.strip()
        if not target:
            self.edits['schematic']['connect'].pop(self.selected)
        self.refresh()

    def add_instance(self, spec=None):
        if spec is None:
            spec = AddInstanceDialog(self).result
            if not spec:
                return

        def work():
            self.tb.symbols[spec['lib'] + '/' + spec['cell']] = self.tb.backend.symbol(self.tb.context, spec['lib'], spec['cell'])
            trial = copy.deepcopy(self.edits)
            trial['schematic']['add'].append(spec)
            D.plan_edits(self.dump, compact_edits(trial), self.tb.symbols)   # validates pins / name
            return spec

        def done(item):
            self.edits['schematic']['add'].append(item)
            self.refresh()
        self.run_async(work, done)

    # ------------------------------------------------------------ Maestro panel
    def fill_maestro(self):
        tree = self.mae_tree
        tree.delete(*tree.get_children())
        if not self.dump:
            return
        m, pend = self.dump['maestro'], self.edits['maestro']
        if not m.get('available'):
            tree.insert('', 'end', text='Maestro not readable', values=(m.get('error', ''), ''))
            return
        tests = tree.insert('', 'end', text='Tests', open=True)
        for test, t in m['tests'].items():
            node = tree.insert(tests, 'end', iid='test|' + test, text=test, open=True,
                               values=('{}  design {}'.format('enabled' if t['enabled'] else 'disabled', '/'.join(map(str, t['design']))), ''))
            anas = tree.insert(node, 'end', text='Analyses', open=True)
            pa = pend['analyses'].get(test, {})
            for ana in list(t['analyses']) + [a for a in pa if a not in t['analyses']]:
                opts = t['analyses'].get(ana, {})
                state = pa.get(ana, {}).get('@enabled')
                anode = tree.insert(anas, 'end', iid='ana|{}|{}'.format(test, ana), text=ana,
                                    values=('enabled' if ana in t['analyses'] else 'disabled',
                                            '' if state is None else ('enable' if state else 'disable')))
                for key in list(opts) + [k for k in pa.get(ana, {}) if k not in opts and k != '@enabled']:
                    new = pa.get(ana, {}).get(key)
                    tree.insert(anode, 'end', iid='opt|{}|{}|{}'.format(test, ana, key), text=key,
                                values=(D._show(opts.get(key), 70), '' if key not in pa.get(ana, {}) else D._show(new, 40)))
            tv = tree.insert(node, 'end', text='Test variables', open=True)
            ptv = pend['test_vars'].get(test, {})
            for key in list(t['vars']) + [k for k in ptv if k not in t['vars']]:
                tree.insert(tv, 'end', iid='tvar|{}|{}'.format(test, key), text=key,
                            values=(D._show(t['vars'].get(key), 70), D._show(ptv[key]) if key in ptv else ''))
            outs = t['outputs']
            onode = tree.insert(node, 'end', text='Outputs', values=(outs if isinstance(outs, str) else '{} outputs'.format(len(outs)), ''))
            if not isinstance(outs, str):
                for k, out in enumerate(outs):
                    tree.insert(onode, 'end', text=str(out.get('name') or '(unnamed)'), values=(out.get('expression') or out.get('signal') or '', ''))
            jp = t.get('job_policy')
            if isinstance(jp, dict):
                tree.insert(node, 'end', text='Job policy', values=(jp.get('name', ''), ''))
        gv = tree.insert('', 'end', text='Global variables', open=True)
        for key in list(m['vars']) + [k for k in pend['vars'] if k not in m['vars']]:
            tree.insert(gv, 'end', iid='gvar|' + key, text=key,
                        values=(D._show(m['vars'].get(key), 70), D._show(pend['vars'][key]) if key in pend['vars'] else ''))
        cn = tree.insert('', 'end', text='Corners', open=True)
        for corner, spec in m['corners'].items():
            new = pend['corners'].get(corner, {}).get('enabled')
            tree.insert(cn, 'end', iid='corner|' + corner, text=corner,
                        values=('enabled' if spec['enabled'] else 'disabled', '' if new is None else ('enable' if new else 'disable')))
        tree.insert('', 'end', text='Run mode', values=(m.get('run_mode') or '', ''))
        jp = m.get('job_policy')
        jnode = tree.insert('', 'end', text='Job policy', values=(jp.get('name', '') if isinstance(jp, dict) else str(jp), ''))
        if isinstance(jp, dict):
            for key, value in jp.items():
                tree.insert(jnode, 'end', text=key, values=(value, ''))

    def mae_double(self, event=None):
        sel = self.mae_tree.selection()
        if not sel or '|' not in sel[0]:
            return
        self.edit_maestro_item(sel[0])

    def edit_maestro_item(self, iid, value=None):
        kind, *parts = iid.split('|')
        m, pend = self.dump['maestro'], self.edits['maestro']
        if kind == 'corner':
            current = m['corners'][parts[0]]['enabled']
            new = not pend['corners'].get(parts[0], {}).get('enabled', current) if value is None else value
            if new == current:
                pend['corners'].pop(parts[0], None)
            else:
                pend['corners'][parts[0]] = {'enabled': new}
        elif kind == 'ana':
            test, ana = parts
            current = ana in m['tests'][test]['analyses']
            entry = pend['analyses'].setdefault(test, {}).setdefault(ana, {})
            new = not entry.get('@enabled', current) if value is None else value
            if new == current:
                entry.pop('@enabled', None)
            else:
                entry.clear()
                entry['@enabled'] = new
            if not entry:
                pend['analyses'][test].pop(ana)
            if not pend['analyses'][test]:
                pend['analyses'].pop(test)
        elif kind in ('gvar', 'tvar', 'opt'):
            if kind == 'gvar':
                current, holder, key = m['vars'].get(parts[0]), pend['vars'], parts[0]
            elif kind == 'tvar':
                current, holder, key = m['tests'][parts[0]]['vars'].get(parts[1]), pend['test_vars'].setdefault(parts[0], {}), parts[1]
            else:
                current = m['tests'][parts[0]]['analyses'].get(parts[1], {}).get(parts[2])
                holder, key = pend['analyses'].setdefault(parts[0], {}).setdefault(parts[1], {}), parts[2]
                if isinstance(current, (list, dict)) and value is None:
                    messagebox.showinfo('Private copy', 'List values are edited through edits.json (Load edits...).', parent=self)
                    return
            if value is None:
                value = simpledialog.askstring('Maestro', '{}:'.format(iid.replace('|', ' / ')),
                                               initialvalue='' if current is None else str(current), parent=self)
                if value is None:
                    return
                if isinstance(current, bool):
                    value = value.strip().lower() in ('t', 'true', 'yes', '1')
            if value == current:
                holder.pop(key, None)
            else:
                holder[key] = value
            for section in ('test_vars', 'analyses'):
                for test in list(pend[section]):
                    if isinstance(pend[section][test], dict):
                        for ana in [a for a, v in pend[section][test].items() if isinstance(v, dict) and not v]:
                            pend[section][test].pop(ana)
                    if not pend[section][test]:
                        pend[section].pop(test)
        self.refresh()

    def add_var(self, test):
        name = simpledialog.askstring('Add variable', 'Variable name:', parent=self)
        if not name:
            return
        value = simpledialog.askstring('Add variable', 'Value of {}:'.format(name), parent=self)
        if value is None:
            return
        if test:
            self.edits['maestro']['test_vars'].setdefault(test, {})[name] = value
        else:
            self.edits['maestro']['vars'][name] = value
        self.refresh()

    def add_test_var(self):
        tests = list(self.dump['maestro'].get('tests', {})) if self.dump else []
        if not tests:
            return
        sel = self.mae_tree.selection()
        test = next((t for t in tests if sel and ('|' + t + '|' in sel[0] + '|')), None)
        test = test or simpledialog.askstring('Add test variable', 'Test ({}):'.format(', '.join(tests)), initialvalue=tests[0], parent=self)
        if test in tests:
            self.add_var(test)

    # ------------------------------------------------------------ edits files
    def load_edits(self, path=None):
        path = path or filedialog.askopenfilename(parent=self, title='Load edits.json', filetypes=[('JSON', '*.json'), ('All', '*')])
        if not path:
            return
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        try:
            D.plan_edits(self.dump, data, self.tb.symbols)
        except D.DirectTBError as exc:
            if 'has no pin' not in str(exc) and 'add[' not in str(exc):
                messagebox.showerror('Load edits', str(exc), parent=self)
                return
        merged = copy.deepcopy(EMPTY_EDITS)
        for section in ('schematic', 'maestro'):
            merged[section].update(copy.deepcopy(data.get(section) or {}))
        self.edits = merged
        missing = [a for a in self.edits['schematic']['add'] if a.get('lib', '') + '/' + a.get('cell', '') not in self.tb.symbols]
        if missing:
            self.run_async(lambda: [self.tb.fetch_symbols({'schematic': {'add': missing}})], lambda _: self.refresh())
        self.refresh()

    def save_edits(self, path=None):
        path = path or filedialog.asksaveasfilename(parent=self, title='Save edits.json', defaultextension='.json')
        if path:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(compact_edits(self.edits), f, indent=1)

    def export_dump(self, path=None):
        path = path or filedialog.asksaveasfilename(parent=self, title='Export TB dump', defaultextension='.json')
        if path and self.dump:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(self.dump, f, indent=1, default=str)

    def clear_edits(self):
        self.edits = copy.deepcopy(EMPTY_EDITS)
        self.refresh()

    # ------------------------------------------------------------ write back
    def write_back(self):
        """Apply the pending edits to the private copy (no confirmation needed: the original is untouched)."""
        if not self.dump:
            return
        try:
            plan = self.plan()
        except D.DirectTBError as exc:
            messagebox.showerror('Apply to copy', str(exc), parent=self)
            return
        if not plan['diff']:
            self.status.set('No changes to apply.')
            return
        edits = compact_edits(self.edits)
        self.writing = True

        def work():
            result = self.tb.apply(edits)
            return result, self.tb.read()

        def done(value):
            self.writing = False
            self.last_result, dump = value
            self.edits = copy.deepcopy(EMPTY_EDITS)
            self.set_dump(dump)
            self.status.set('Applied to {}/{}: {}'.format(self.tb.copy_lib, self.tb.copy_cell, '; '.join(self.last_result['changes'])))

        def failed(exc):
            self.writing = False
            self.last_error = exc
            self._show_error(exc)
        self.status.set('Applying to the copy ...')
        self.run_async(work, done, failed)

    def close(self):
        if self.writing:
            messagebox.showwarning('Private copy', 'Edits are being applied; wait for it to finish.', parent=self)
            return
        if any(compact_edits(self.edits).get(s) for s in ('schematic', 'maestro')):
            if not messagebox.askyesno('Private copy', 'Discard the pending (not applied) edits?', parent=self):
                return
        self.destroy()


class AddInstanceDialog(simpledialog.Dialog):
    """lib / cell / view / name / orient / xy / params / connections for a new instance."""

    def body(self, master):
        self.title('Add instance')
        self.fields = {}
        rows = (('lib', 'Library', 'analogLib'), ('cell', 'Cell', 'res'), ('view', 'View', 'symbol'), ('name', 'Name (optional)', ''),
                ('orient', 'Orientation', 'R0'), ('xy', 'x, y (optional)', ''), ('params', 'Parameters  k=v, k=v', ''),
                ('connect', 'Connections  PIN=net, PIN=net', ''))
        for row, (key, label, default) in enumerate(rows):
            ttk.Label(master, text=label).grid(row=row, column=0, sticky='w', padx=4, pady=2)
            var = tk.StringVar(value=default)
            ttk.Entry(master, textvariable=var, width=40).grid(row=row, column=1, sticky='ew', padx=4, pady=2)
            self.fields[key] = var
        return None

    @staticmethod
    def pairs(text):
        out = {}
        for part in [p.strip() for p in text.split(',') if p.strip()]:
            key, sep, value = part.partition('=')
            if not sep:
                raise ValueError('Expected key=value: ' + part)
            out[key.strip()] = value.strip()
        return out

    def validate(self):
        try:
            v = {k: f.get().strip() for k, f in self.fields.items()}
            spec = {'lib': v['lib'], 'cell': v['cell'], 'view': v['view'] or 'symbol', 'orient': v['orient'] or 'R0',
                    'params': self.pairs(v['params']), 'connect': self.pairs(v['connect'])}
            if v['name']:
                spec['name'] = v['name']
            if v['xy']:
                spec['xy'] = [float(x) for x in v['xy'].split(',')]
            self.result = spec
            return True
        except ValueError as exc:
            messagebox.showerror('Add instance', str(exc), parent=self)
            return False

    def apply(self):
        pass

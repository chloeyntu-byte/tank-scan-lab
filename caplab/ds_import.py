"""Import a VCO Design Studio (DS) design into a Tank Scan Lab headless run.

    tank-scan-lab.sh --ds-import <netlist | results-dir | LIB CELL> [--select ROLE=PATH ...] [--expand PATH ...]
                     [--keep PATH ...] [--sweep MAIN_CODE[=0:15]] [--fix AUX_CODE=3] [--out DIR] [--dry-run]

The source is a complete Spectre netlist (testbench + DUT, e.g. a Maestro ``input.scs``), a directory
that contains one (a Maestro results / simulation directory: the newest ``input.scs`` is used), or a
testbench LIB CELL (its newest Maestro netlist; generated read-only through a Virtuoso batch job when
none exists).  Pure Python apart from that optional netlisting step.

What is inferred (every item can be overridden):
  * the DUT instance of the testbench (the top-level instance whose subckt holds the tank),
  * the instance tree and the flattening depth: intermediate containers such as Active_TOP /
    Passive_TOP are inlined so that the gm core, the tank inductor and the capacitor arrays become direct
    instances of a generated wrapper subckt ``TSL_DUT``; zero-volt shorts (``iprobe``, 0 V vsources,
    0 ohm resistors) that join per-module split nets are collapsed by net merging,
  * a tank role per module with a confidence and a reason, the tank ports P/N, port 2 (transformer
    secondary on the gm gates) and common nodes (gm source net that is not at AC ground),
  * code parameters from the global ``parameters`` and the register instances (``DEC_CODE=<param>``,
    ``WIDTH``) with their full range; default sweep = the main code over its full range, the others at
    their testbench value,
  * the frequency range from the testbench's hb ``fundfreqs`` (with a wide margin).

The run itself is the netlist-level headless engine (caplab/headless.py): the wrapper netlist and the
rewritten testbench are passed to it unchanged in meaning; everything else of the original netlist
(subckt definitions, models, includes, parameters, options) is copied verbatim.
"""
import argparse
import copy
import glob
import hashlib
import json
import math
import os
import re
import shlex
import sys
import time
from collections import OrderedDict

PLAN_FORMAT = 'tank-scan-lab.ds-plan/1'
WRAPPER = 'TSL_DUT'
GROUND = ('0', 'gnd!')
BUILTIN = {
    'resistor': 'res', 'capacitor': 'cap', 'inductor': 'ind', 'mutual_inductor': 'mutual', 'nport': 'nport',
    'iprobe': 'iprobe', 'vsource': 'vsource', 'isource': 'isource', 'vcvs': 'controlled', 'vccs': 'controlled',
    'cccs': 'controlled', 'ccvs': 'controlled', 'pvcvs': 'controlled', 'pvccs': 'controlled', 'pcccs': 'controlled',
    'pccvs': 'controlled', 'bsource': 'controlled', 'dcblock': 'cap', 'dcfeed': 'ind', 'diode': 'diode',
    'bjt': 'bjt', 'mos1': 'mos', 'bsim3v3': 'mos', 'bsim4': 'mos', 'bsimcmg': 'mos', 'psp103': 'mos', 'port': 'port',
    'switch': 'other', 'tline': 'other', 'mtline': 'other', 'transformer': 'ind', 'winding': 'ind', 'core': 'ind',
}
TOP_KEYWORDS = ('simulator', 'global', 'include', 'ahdl_include', 'save', 'ic', 'nodeset', 'parameters', 'model',
                'statistics', 'library', 'section', 'endsection', 'endlibrary', 'real', 'paramset', 'check', 'checklimit')
ANALYSES = ('dc', 'ac', 'hb', 'hbnoise', 'hbac', 'hbsp', 'hbxf', 'hbstb', 'tran', 'sp', 'noise', 'pss', 'pnoise',
            'pac', 'pxf', 'psp', 'pstb', 'xf', 'stb', 'info', 'sweep', 'montecarlo', 'alter', 'altergroup', 'qpss',
            'qpnoise', 'qpac', 'qpxf', 'envlp', 'shell', 'loadpull', 'reliability')
ROLE_NAMES = ('inductor', 'array', 'gm', 'load', 'ignore')
SCALE = {'T': 1e12, 'G': 1e9, 'M': 1e6, 'K': 1e3, 'k': 1e3, '': 1.0, 'm': 1e-3, 'u': 1e-6, 'n': 1e-9, 'p': 1e-12,
         'f': 1e-15, 'a': 1e-18}


class DSImportError(RuntimeError):
    """A DS design cannot be imported (message for the user)."""


# ============================================================================================ parsing

def logical_lines(text):
    """Physical lines -> logical statements: trailing backslash and leading '+' continuations are joined."""
    out = []
    buf = None
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.lstrip()
        if stripped.startswith('+') and out and buf is None:
            out[-1] = out[-1] + ' ' + stripped[1:].strip()
            continue
        if buf is not None:
            line = buf + ' ' + stripped
            buf = None
        if line.endswith('\\') and not line.endswith('\\\\'):
            buf = line[:-1].rstrip()
            continue
        out.append(line)
    if buf is not None:
        out.append(buf)
    return out


def split_tokens(text):
    """Whitespace split that keeps quoted strings and (), [], {} groups together; '=' joins key and value."""
    text = re.sub(r'\s*=\s*', '=', text)
    tokens, cur, depth, quote = [], '', 0, None
    for ch in text:
        if quote:
            cur += ch
            if ch == quote:
                quote = None
            continue
        if ch in '"\'':
            quote = ch
            cur += ch
            continue
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth = max(0, depth - 1)
        if ch.isspace() and depth == 0:
            if cur:
                tokens.append(cur)
                cur = ''
            continue
        cur += ch
    if cur:
        tokens.append(cur)
    return tokens


def parse_params(text):
    out = OrderedDict()
    for tok in split_tokens(text or ''):
        if '=' in tok:
            k, v = tok.split('=', 1)
            out[k] = v
    return out


class Elem(object):
    __slots__ = ('name', 'nodes', 'master', 'params', 'ptext', 'line')

    def __init__(self, name, nodes, master, ptext, line=''):
        self.name, self.nodes, self.master, self.ptext, self.line = name, list(nodes), master, ptext.strip(), line
        self.params = parse_params(ptext)

    def __repr__(self):
        return 'Elem(%s (%s) %s)' % (self.name, ' '.join(self.nodes), self.master)


class Subckt(object):
    def __init__(self, name, pins, inline=False):
        self.name, self.pins, self.inline = name, list(pins), inline
        self.params = OrderedDict()
        self.elems = []
        self.other = []           # statements that are not elements (model, ic, ...)
        self.lines = []           # logical lines of the definition, verbatim


def parse_element(s):
    """'name (n1 n2) master k=v ...' or 'name n1 n2 master k=v' -> Elem, else None."""
    m = re.match(r'^(\S+?)\s*\(([^()]*)\)\s*(\S+)(.*)$', s)
    if m and '=' not in m.group(1):
        return Elem(m.group(1), m.group(2).split(), m.group(3), m.group(4), s)
    toks = split_tokens(s)
    if len(toks) < 2 or '=' in toks[0] or '=' in toks[1]:
        return None
    head = []
    for t in toks:
        if '=' in t:
            break
        head.append(t)
    rest = s[len(' '.join(head)):] if s.startswith(' '.join(head)) else ' '.join(toks[len(head):])
    if len(head) < 2:
        return None
    return Elem(head[0], head[1:-1], head[-1], rest, s)


class Netlist(object):
    """A Spectre netlist: subckt definitions, top-level statements and elements, global parameters."""

    def __init__(self, text, path=None):
        self.path = os.path.abspath(path) if path else None
        self.dir = os.path.dirname(self.path) if path else os.getcwd()
        self.text = text
        self.lines = logical_lines(text)
        self.subckts = OrderedDict()
        self.top = []              # ('line', text) | ('elem', Elem) | ('subckt', name)
        self.parameters = OrderedDict()
        self.globals = set(GROUND)
        self.lang_spice = False
        stack = []
        for line in self.lines:
            s = line.strip()
            if not s or s.startswith('//') or s.startswith('*'):
                if not stack:
                    self.top.append(('line', line))
                else:
                    stack[-1].lines.append(line)
                continue
            m = re.match(r'^(inline\s+)?subckt\s+(\S+)\s*(.*)$', s)
            if m:
                sub = Subckt(m.group(2), m.group(3).replace('(', ' ').replace(')', ' ').split(), bool(m.group(1)))
                sub.lines.append(line)
                if not stack:
                    self.top.append(('subckt', sub.name))
                else:
                    stack[-1].lines.append(line)
                stack.append(sub)
                self.subckts[sub.name] = sub
                continue
            if re.match(r'^ends\b', s):
                if stack:
                    sub = stack.pop()
                    sub.lines.append(line)
                    if stack:
                        stack[-1].lines.append(line)
                else:
                    self.top.append(('line', line))
                continue
            if stack:
                sub = stack[-1]
                sub.lines.append(line)
                if len(stack) > 1:
                    continue
                if s.startswith('parameters '):
                    sub.params.update(parse_params(s[len('parameters'):]))
                    continue
                word = s.split()[0]
                if word in TOP_KEYWORDS or s.startswith('}') or s.endswith('{'):
                    sub.other.append(line)
                    continue
                e = parse_element(s)
                if e is None:
                    sub.other.append(line)
                else:
                    sub.elems.append(e)
                continue
            word = s.split()[0]
            if word == 'parameters':
                self.parameters.update(parse_params(s[len('parameters'):]))
                self.top.append(('line', line))
                continue
            if word == 'global':
                self.globals.update(s.split()[1:])
                self.top.append(('line', line))
                continue
            if word == 'simulator' and 'spice' in s:
                self.lang_spice = True
            if word in TOP_KEYWORDS or s.startswith('}') or s.endswith('{'):
                self.top.append(('line', line))
                continue
            e = parse_element(s)
            self.top.append(('elem', e) if e is not None else ('line', line))
        self._merge_includes()

    def _merge_includes(self, depth=0):
        """Inline included circuit files (subckt definitions only, no section): a testbench that includes its
        DUT netlist (DS / TB Generator CLI output) imports like a single Maestro input.scs."""
        if depth > 5:
            return
        top = []
        for kind, x in self.top:
            m = re.match(r'^\s*include\s+"([^"]+)"\s*$', x) if kind == 'line' else None
            path = None
            if m:
                path = m.group(1) if os.path.isabs(m.group(1)) else os.path.join(self.dir, m.group(1))
            if path and os.path.isfile(path) and os.path.getsize(path) < 5e6:
                try:
                    with open(path, errors='replace') as stream:
                        sub = Netlist(stream.read(), path)
                except Exception:
                    sub = None
                rest = [y for k, y in sub.top if k != 'subckt' and y.strip() and not y.strip().startswith(('//', '*', 'simulator', 'global'))] \
                    if sub is not None else ['?']
                if sub is not None and sub.subckts and not rest and not sub.lang_spice:
                    for name, sc in sub.subckts.items():
                        self.subckts[name] = sc
                    top += [(k, y) for k, y in sub.top if k == 'subckt']
                    self.globals.update(sub.globals)
                    continue
            top.append((kind, x))
        self.top = top

    def top_elems(self):
        return [x for k, x in self.top if k == 'elem']

    def is_global(self, net):
        return net in self.globals or net in GROUND


def load_netlist(path):
    with open(path, errors='replace') as stream:
        return Netlist(stream.read(), path)


# ============================================================================================ numbers

def number(text):
    """Spectre number with an optional scale suffix (M = mega, m = milli) -> float, else None."""
    m = re.fullmatch(r'\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([TGMKkmunpfa]?)\s*', str(text))
    if not m:
        return None
    return float(m.group(1)) * SCALE[m.group(2)]


def eval_expr(expr, params, depth=0):
    """Evaluate a simple Spectre expression with global parameters (numbers, + - * / ** (), names)."""
    if expr is None:
        return None
    s = str(expr).strip().strip('"')
    v = number(s)
    if v is not None:
        return v
    if depth > 20:
        return None
    py = re.sub(r'(?<![A-Za-z_\d.])((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([TGMKkmunpfa])(?![A-Za-z_\d])',
                lambda m: '(%s*%r)' % (m.group(1), SCALE[m.group(2)]), s)
    names = {}
    for name in set(re.findall(r'(?<![\d.])[A-Za-z_][A-Za-z0-9_]*', re.sub(r'\d[eE][+-]?\d', '0', py))):
        if name in ('pow', 'sqrt', 'exp', 'log', 'abs', 'min', 'max', 'int', 'floor', 'ceil', 'pi'):
            continue
        if name not in params:
            return None
        names[name] = eval_expr(params[name], params, depth + 1)
        if names[name] is None:
            return None
    py = py.replace('^', '**')
    env = {'__builtins__': {}, 'pow': pow, 'sqrt': math.sqrt, 'exp': math.exp, 'log': math.log, 'abs': abs,
           'min': min, 'max': max, 'int': int, 'floor': math.floor, 'ceil': math.ceil, 'pi': math.pi}
    env.update(names)
    try:
        return float(eval(py, env))   # noqa: S307 (restricted namespace, netlist-local expression)
    except Exception:
        return None


def fmt_hz(f):
    if f is None:
        return '?'
    for scale, unit in ((1e9, 'G'), (1e6, 'M'), (1e3, 'k')):
        if abs(f) >= scale:
            return ('%.6g' % (f / scale)) + unit
    return '%.6g' % f


# ============================================================================================ devices

MOS_PARAMS = ('l', 'w', 'lr', 'wr', 'nf', 'nr', 'fingers', 'nfin', 'multi')


def classify(master, nodes, params):
    """Device class of a primitive / model instance (no PDK names: master-name hints + terminals + params)."""
    if master in BUILTIN:
        return BUILTIN[master]
    low = master.lower()
    n = len(nodes)
    keys = {k.lower() for k in params}
    if re.search(r'cap|mim|mom|varactor|vpp', low):
        return 'cap'
    if re.search(r'ind|spiral|coil|balun|xfmr|transf', low):
        return 'ind'
    if re.search(r'dio', low):
        return 'diode'
    if re.search(r'npn|pnp|hbt|bjt', low):
        return 'bjt'
    if n >= 4 and (re.search(r'mos|nch|pch|nfet|pfet|fet|^n\d|^p\d|_mac|lvt|hvt|svt|^nm|^pm', low) or
                   keys & set(MOS_PARAMS)):
        return 'mos'
    if re.search(r'res|poly|rpo|rnw|rhi|^r[a-z]*\d*$|^rm\d', low):
        return 'res'
    if 2 <= n <= 3 and keys & {'l', 'w', 'lr', 'wr'}:
        return 'res'
    return 'other'


def is_short(elem):
    """Zero-volt shorts that only split a net (iprobe, 0 V dc source without AC, 0 ohm resistor)."""
    if len(elem.nodes) != 2:
        return False
    if elem.master == 'iprobe':
        return True
    p = {k.lower(): v for k, v in elem.params.items()}
    if elem.master == 'vsource':
        if any(k in p for k in ('mag', 'acm', 'ac', 'pacmag', 'val0', 'val1', 'ampl', 'file', 'wave', 'sinedc')):
            return False
        if p.get('type', 'dc') not in ('dc', '"dc"'):
            return False
        return number(p.get('dc', '0')) == 0.0
    if elem.master == 'resistor':
        return number(p.get('r', '1')) == 0.0
    return False


class Leaf(object):
    __slots__ = ('path', 'cls', 'master', 'nodes', 'params')

    def __init__(self, path, cls, master, nodes, params):
        self.path, self.cls, self.master, self.nodes, self.params = path, cls, master, nodes, params


def leaf_view(net, subname, memo=None, depth=0):
    """Primitive devices inside a subckt; nodes are ('p', pin) | ('g', global) | ('i', internal path)."""
    memo = {} if memo is None else memo
    if subname in memo:
        return memo[subname]
    sub = net.subckts[subname]
    out = []
    memo[subname] = out   # recursion guard
    if depth > 30:
        return out
    pins = set(sub.pins)

    def local(n):
        if n in pins:
            return ('p', n)
        if net.is_global(n):
            return ('g', n)
        return ('i', n)
    for e in sub.elems:
        nodes = [local(n) for n in e.nodes]
        if e.master in net.subckts:
            child = net.subckts[e.master]
            cmap = dict(zip(child.pins, nodes))
            for lf in leaf_view(net, e.master, memo, depth + 1):
                mapped = []
                for kind, name in lf.nodes:
                    if kind == 'p':
                        mapped.append(cmap.get(name, ('i', e.name + '/' + name)))
                    elif kind == 'g':
                        mapped.append((kind, name))
                    else:
                        mapped.append(('i', e.name + '/' + name))
                out.append(Leaf((e.name,) + lf.path, lf.cls, lf.master, mapped, lf.params))
        else:
            out.append(Leaf((e.name,), classify(e.master, e.nodes, e.params), e.master, nodes, e.params))
    return out


def stats_of(leaves):
    st = {}
    for lf in leaves:
        st[lf.cls] = st.get(lf.cls, 0) + 1
    return st


def mos_pairs(leaves):
    """Cross-coupled pairs (d1=g2, d2=g1) and differential pairs (common source, distinct d and g)."""
    mos = [lf for lf in leaves if lf.cls == 'mos' and len(lf.nodes) >= 3]
    cross, diff = [], []
    for i, a in enumerate(mos):
        for b in mos[i + 1:]:
            if a.nodes[0] == b.nodes[1] and b.nodes[0] == a.nodes[1] and a.nodes[0] != b.nodes[0]:
                cross.append((a, b))
            elif a.nodes[2] == b.nodes[2] and a.nodes[0] != b.nodes[0] and a.nodes[1] != b.nodes[1] \
                    and a.nodes[1] not in (a.nodes[0], b.nodes[0]) and b.nodes[1] not in (a.nodes[0], b.nodes[0]):
                diff.append((a, b))
    return cross, diff


# ============================================================================================ design

class Node(object):
    """One instance of the DUT tree."""

    def __init__(self, path, elem, sub, parent=None):
        self.path, self.elem, self.sub, self.parent = path, elem, sub, parent
        self.children = []
        self.role = self.confidence = self.reason = None

    @property
    def name(self):
        return self.elem.name

    @property
    def master(self):
        return self.elem.master


def sanitize(name):
    s = name.replace('\\', '')
    s = re.sub(r'[<\[]', '_', s)
    s = re.sub(r'[>\]]', '', s)
    s = re.sub(r'[^A-Za-z0-9_]', '_', s)
    if not s or not re.match(r'[A-Za-z_]', s):
        s = 'n' + s
    return s


NAME_HINTS = (
    ('gm', r'(^|_)(X?GM|CORE|NEGR|XCP|XCOUPLE|CROSS)(_|\d|$)'),
    ('inductor', r'(^|_)(L|IND|LTANK|L_TANK|XFMR|TF|TRANS|TRANSFORMER|BALUN|COIL)(_|\d|$)|IND_TANK|^L_'),
    ('array', r'(^|_)(CT|CTA|CTM|CAP|CAPS|ARRAY|BANK|CDAC|CSW|SCA|VAR|VARACTOR)(_|\d|$)|^CT'),
    ('tail', r'(^|_)(TR|RT|RTAIL|TAIL|LTAIL|ITAIL|MB|MTAIL|BIAS|CS)(_|\d|$)'),
    ('decap', r'DECAP|DCAP|CDEC'),
    ('fixed', r'^C\d+$|^C_?FIX|^CFIX|^C0'),
)


def hint(name):
    up = name.upper()
    return [k for k, rx in NAME_HINTS if re.search(rx, up)]


class Design(object):
    """A parsed DS testbench netlist and the import plan derived from it (all choices overridable)."""

    def __init__(self, netlist, options=None, source=None):
        self.net = netlist
        self.options = copy.deepcopy(options or {})
        self.source = dict(source or {})
        self.memo = {}
        self.notes, self.warnings = [], []
        self._find_dut()
        self._tree()
        self._codes()
        self._acg = self._ac_ground_tb()
        self.reanalyze()

    # ---------------------------------------------------------------------------------- DUT and tree
    def _score(self, e):
        if e.master not in self.net.subckts:
            return -1
        leaves = leaf_view(self.net, e.master, self.memo)
        st = stats_of(leaves)
        cross, diff = mos_pairs(leaves)
        score = 0
        if st.get('ind') or st.get('nport') or st.get('mutual'):
            score += 2
        if cross or diff:
            score += 2
        if st.get('cap'):
            score += 1
        if e.name.upper() in ('DUT', 'XDUT', 'I0', 'XVCO', 'VCO'):
            score += 1
        return score

    def _find_dut(self):
        want = self.options.get('dut')
        tops = [e for e in self.net.top_elems() if e.master in self.net.subckts]
        if want:
            dut = next((e for e in tops if e.name == want), None)
            if dut is None:
                raise DSImportError('instance %s is not a subckt instance of the testbench' % want)
        else:
            if not tops:
                raise DSImportError('the netlist has no top-level subckt instance (is it a full testbench netlist?)')
            scored = sorted(((self._score(e), -i, e) for i, e in enumerate(tops)), key=lambda x: (x[0], x[1]), reverse=True)
            if scored[0][0] < 2:
                raise DSImportError('no instance of the testbench contains an inductor and a transistor pair; '
                                    'give the DUT instance (--dut)')
            dut = scored[0][2]
        self.dut = dut
        self.dut_sub = self.net.subckts[dut.master]
        if len(dut.nodes) != len(self.dut_sub.pins):
            raise DSImportError('DUT %s connects %d nodes, subckt %s has %d pins' % (dut.name, len(dut.nodes), dut.master,
                                                                                     len(self.dut_sub.pins)))
        self.pin_tb = dict(zip(self.dut_sub.pins, dut.nodes))

    def _tree(self):
        def build(node, depth):
            if node.sub is None or depth > 25:
                return
            for e in node.sub.elems:
                path = (node.path + '/' if node.path else '') + e.name
                child = Node(path, e, self.net.subckts.get(e.master), node)
                node.children.append(child)
                build(child, depth + 1)
        self.root = Node('', self.dut, self.dut_sub)
        build(self.root, 0)
        self.nodes = {}

        def index(node):
            self.nodes[node.path] = node
            for c in node.children:
                index(c)
        index(self.root)

    def _ac_ground_tb(self):
        """Testbench nets at AC ground: ground, ideal sources without AC, register outputs (derived from a rail)."""
        acg = set(GROUND) | set(self.net.globals)
        for e in self.net.top_elems():
            p = {k.lower() for k in e.params}
            if e.master == 'vsource' and len(e.nodes) == 2 and e.nodes[1] in acg and not p & {'mag', 'acm', 'ac'}:
                acg.add(e.nodes[0])
        for reg in self.registers:
            acg.update(reg['outputs'])
        return acg

    # ---------------------------------------------------------------------------------- codes
    def _codes(self):
        self.registers = []
        params = self.net.parameters
        for e in self.net.top_elems():
            code = None
            for k, v in e.params.items():
                if k.upper() in ('DEC_CODE', 'CODE', 'DCODE', 'VALUE') and re.fullmatch(r'[A-Za-z_]\w*', v.strip()):
                    code = v.strip()
            if code is None or e.master in self.net.subckts and e.name == self.dut.name:
                continue
            width = None
            for k, v in e.params.items():
                if k.upper() in ('WIDTH', 'BITS', 'NBITS', 'N'):
                    width = eval_expr(v, params)
            if width is None:
                m = re.search(r'_w(\d+)$', e.master)
                width = float(m.group(1)) if m else None
            outs = list(e.nodes[:-2]) if len(e.nodes) > 2 else list(e.nodes)
            if width is None:
                width = len(outs)
            inv = eval_expr(e.params.get('INVERT', '0'), params) or 0
            self.registers.append({'instance': e.name, 'master': e.master, 'param': code, 'width': int(width),
                                   'outputs': outs, 'supply': list(e.nodes[-2:]), 'invert': int(inv)})
        # bit drivers written as ideal sources: V_main_0 (MAIN_B0 0) vsource dc=VDDB*(floor(MAIN_CODE/1)-2*floor(...))
        bitsrc = OrderedDict()
        for e in self.net.top_elems():
            if e.master not in ('vsource', 'vcvs') or len(e.nodes) < 2:
                continue
            expr = ' '.join(e.params.values())
            for name, div in re.findall(r'(?:floor|int)\(\s*([A-Za-z_]\w*)\s*/\s*(\d+)\s*\)', expr):
                if name in params and div.isdigit() and int(div) & (int(div) - 1) == 0:
                    item = bitsrc.setdefault(name, {'bits': set(), 'outputs': [], 'sources': []})
                    item['bits'].add(int(math.log(int(div), 2)))
                    if e.nodes[0] not in item['outputs']:
                        item['outputs'].append(e.nodes[0])
                        item['sources'].append(e.name)
        for name, item in bitsrc.items():
            if any(r['param'] == name for r in self.registers):
                continue
            width = max(len(item['outputs']), max(item['bits']))
            self.registers.append({'instance': ','.join(item['sources']), 'master': 'vsource bits', 'param': name,
                                   'width': int(width), 'outputs': item['outputs'], 'supply': [], 'invert': 0})
        self.codes = OrderedDict()
        for reg in self.registers:
            name = reg['param']
            cur = eval_expr(params.get(name), params)
            info = self.codes.setdefault(name, {'name': name, 'value': None if cur is None else int(round(cur)),
                                                'width': reg['width'], 'min': 0, 'max': 2 ** reg['width'] - 1,
                                                'registers': [], 'drives': []})
            info['registers'].append(reg['instance'])
        main = next((n for n in self.codes if re.search(r'MAIN', n, re.I)), None)
        if main:
            self.codes.move_to_end(main, last=False)
        for name, value in params.items():
            if re.search(r'(^|_)CODE$', name, re.I) and name not in self.codes:
                cur = eval_expr(value, params)
                self.codes[name] = {'name': name, 'value': None if cur is None else int(round(cur)), 'width': None,
                                    'min': None, 'max': None, 'registers': [], 'drives': []}

    # ---------------------------------------------------------------------------------- flatten
    def default_expanded(self):
        """Containers to inline: nodes holding shorts or more than one kind of tank part."""
        out = set()

        def kind(node):
            if node.sub is None:
                cls = classify(node.master, node.elem.nodes, node.elem.params)
                return {'cap': 'cap', 'ind': 'inductor', 'nport': 'inductor', 'mutual': 'inductor'}.get(cls)
            leaves = leaf_view(self.net, node.master, self.memo)
            st = stats_of(leaves)
            cross, diff = mos_pairs(leaves)
            ks = set()
            if cross:
                ks.add('gm')
            if st.get('ind') or st.get('nport') or st.get('mutual'):
                ks.add('inductor')
            if (st.get('cap') and (st.get('mos') or 'array' in hint(node.name))) or 'array' in hint(node.name):
                ks.add('array')
            return '+'.join(sorted(ks)) if ks else None

        def visit(node):
            if node is not self.root:
                if node.sub is None:
                    return
                m = number((node.elem.params.get('m') or '1').strip('()'))
                if m not in (None, 1.0):
                    return
                if node.sub.other or node.sub.params and not self._inline_params_ok(node):
                    return
                shorts = any(c.sub is None and is_short(c.elem) for c in node.children)
                kinds = set()
                for c in node.children:
                    k = kind(c)
                    if k:
                        kinds.update(k.split('+'))
                own = kind(node) or ''
                if not (shorts or len(kinds & {'gm', 'inductor', 'array'}) >= 2 or ('+' in own and len(kinds) >= 2)):
                    return
                out.add(node.path)
            for c in node.children:
                visit(c)
        visit(self.root)
        return out

    def _inline_params_ok(self, node):
        return all(re.fullmatch(r'[A-Za-z_]\w*', k) for k in node.sub.params)

    def expanded(self):
        exp = set(self.default_expanded())
        exp -= set(self.options.get('keep') or [])
        exp |= set(self.options.get('expand') or [])
        # selecting a deeper path inlines its ancestors
        for path in list((self.options.get('select') or {}).keys()) + list((self.options.get('groups') or {}).keys()):
            parts = path.split('/')
            for i in range(1, len(parts)):
                exp.add('/'.join(parts[:i]))
        for path in sorted(exp):
            if path not in self.nodes:
                raise DSImportError('unknown hierarchy path %s (paths are relative to the DUT, e.g. Active_TOP/GM)' % path)
            node = self.nodes[path]
            if node.sub is None:
                raise DSImportError('%s is a primitive device, it cannot be expanded' % path)
            m = number((node.elem.params.get('m') or '1').strip('()'))
            if m not in (None, 1.0):
                raise DSImportError('%s has m=%s; an instance with a multiplier cannot be inlined' % (path, node.elem.params['m']))
            if node.sub.other:
                raise DSImportError('%s (%s) contains statements other than instances; keep it as one module' % (path, node.master))
        return exp

    def flatten(self, expanded):
        """Wrapper elements: [{'path', 'name', 'nodes', 'master', 'ptext', 'node'}] in wrapper-net names."""
        root_nets = set(self.dut_sub.pins)
        for e in self.dut_sub.elems:
            root_nets.update(e.nodes)
        used = set(root_nets)
        internal = {}
        out = []

        def alloc(net, path):
            base = net if net not in used else path.replace('/', '_') + '_' + net
            name, k = base, 1
            while name in used:
                k += 1
                name = '%s_%d' % (base, k)
            used.add(name)
            return name

        def walk(node, netmap, subst):
            for child in node.children:
                nodes = [netmap(n) for n in child.elem.nodes]
                ptext = substitute(child.elem.ptext, subst) if subst else child.elem.ptext
                if child.path in expanded:
                    cmap = dict(zip(child.sub.pins, nodes))
                    csubst = self._subst_for(child, subst)

                    def child_map(n, cmap=cmap, path=child.path):
                        if n in cmap:
                            return cmap[n]
                        if self.net.is_global(n):
                            return n
                        key = (path, n)
                        if key not in internal:
                            internal[key] = alloc(n, path)
                        return internal[key]
                    walk(child, child_map, csubst)
                else:
                    out.append({'path': child.path, 'nodes': nodes, 'master': child.master, 'ptext': ptext, 'node': child,
                                'scope': node.path})
        walk(self.root, lambda n: n, None)
        # element names: leaf name when unique, else the path
        count = {}
        for item in out:
            leaf = sanitize(item['node'].name)
            count[leaf] = count.get(leaf, 0) + 1
        names = set()
        for item in out:
            leaf = sanitize(item['node'].name)
            name = leaf if count[leaf] == 1 else sanitize(item['path'].replace('/', '_'))
            k = 1
            base = name
            while name in names:
                k += 1
                name = '%s_%d' % (base, k)
            names.add(name)
            item['name'] = name
        # mutual inductors refer to inductor names of the same scope
        by_scope = {}
        for item in out:
            by_scope.setdefault(item['scope'], {})[item['node'].name] = item['name']
        for item in out:
            if item['master'] == 'mutual_inductor':
                ren = by_scope.get(item['scope'], {})
                item['ptext'] = re.sub(r'\b(ind1|ind2)=(\S+)', lambda m: '%s=%s' % (m.group(1), ren.get(m.group(2), m.group(2))),
                                       item['ptext'])
        return out

    def _subst_for(self, node, outer):
        """Parameter values of an inlined container (lexical scope, as Spectre): its own defaults with the
        instance overrides applied; an override is evaluated in the parent's scope (outer), a default only
        sees its sibling parameters and the globals.  Names that are not parameters of the container keep
        referring to the testbench globals."""
        vals = OrderedDict((k, v) for k, v in node.sub.params.items())
        given = [k for k in node.elem.params if k in vals]
        for k in given:
            v = node.elem.params[k]
            vals[k] = substitute(v, outer) if outer else v
        for _ in range(5):
            for k in vals:
                if k not in given:
                    vals[k] = substitute(vals[k], {kk: vv for kk, vv in vals.items() if kk != k})
        shadow = sorted(set(self.dut_sub.params) - set(vals))
        if shadow:
            used = set()
            for e in node.sub.elems:
                used.update(re.findall(r'(?<![\w.])[A-Za-z_]\w*(?!\s*=(?!=))', e.ptext))
            clash = [n for n in shadow if n in used]
            if clash:
                self.warnings.append('%s refers to %s, which is not its own parameter but is a parameter of the DUT '
                                     'subckt: inlined into the wrapper it takes the DUT value' % (node.path, ', '.join(clash)))
        return vals

    def merge_shorts(self, elems):
        """Collapse zero-volt shorts by net merging; returns (elements, {net: representative}, merged list)."""
        pins = set(self.dut_sub.pins)
        parent = {}

        def root(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def better(a, b):
            ka = (a not in GROUND, a not in pins, '__' in a, len(a), a)
            kb = (b not in GROUND, b not in pins, '__' in b, len(b), b)
            return a if ka <= kb else b
        keep, merged = [], []
        if self.options.get('merge_shorts', True) is False:
            return elems, {}, []
        for item in elems:
            node = item['node']
            if node.sub is None and is_short(node.elem):
                a, b = root(item['nodes'][0]), root(item['nodes'][1])
                if a == b:
                    merged.append(item['path'])
                    continue
                if (a in pins and b in pins) or (a in pins and b in GROUND) or (b in pins and a in GROUND):
                    self.warnings.append('short %s joins two DUT pins (%s, %s); kept as a module' % (item['path'], a, b))
                    keep.append(item)
                    continue
                r = better(a, b)
                parent[a] = r
                parent[b] = r
                parent[r] = r
                merged.append(item['path'])
                continue
            keep.append(item)
        rename = {}
        for item in keep:
            item['nodes'] = [root(n) for n in item['nodes']]
        for n in list(parent):
            if root(n) != n:
                rename[n] = root(n)
        return keep, rename, merged

    # ---------------------------------------------------------------------------------- roles
    def _wrapper_acg(self):
        acg = set(GROUND) | set(self.net.globals)
        for pin, tb in self.pin_tb.items():
            if tb in self._acg:
                acg.add(pin)
        return acg

    def _leaves_of(self, item):
        node = item['node']
        if node.sub is None:
            return [Leaf((item['name'],), classify(node.master, node.elem.nodes, node.elem.params), node.master,
                         [('w', n) for n in item['nodes']], node.elem.params)]
        cmap = dict(zip(node.sub.pins, item['nodes']))
        out = []
        for lf in leaf_view(self.net, node.master, self.memo):
            mapped = []
            for kind, name in lf.nodes:
                if kind == 'p':
                    mapped.append(('w', cmap.get(name, name)))
                elif kind == 'g':
                    mapped.append(('w', name))
                else:
                    mapped.append(('i', item['name'] + '/' + name))
            out.append(Leaf(lf.path, lf.cls, lf.master, mapped, lf.params))
        return out

    def suggest(self, item, acg, reg_nets, tank=()):
        """(role, confidence, reason) for one wrapper element."""
        node = item['node']
        name = node.name
        hints = hint(name)
        nets = set(item['nodes'])
        live = nets - acg
        leaves = item['leaves']
        st = stats_of(leaves)
        cross, diff = mos_pairs(leaves)
        if not live:
            return 'ignore', 0.9, 'all terminals at AC ground' + (' (decap)' if st.get('cap') else '')
        if node.sub is None:
            cls = leaves[0].cls
            if cls in ('ind', 'nport', 'mutual'):
                return 'inductor', 0.9, '%s %s' % ('n-port' if cls == 'nport' else 'inductor', node.master)
            if cls == 'cap':
                return 'load', 0.8, 'fixed capacitor (%s); fixed caps are loads, as in VCO Design Studio' % node.master
            if cls == 'mos':
                if item.get('pair'):
                    return 'gm', 0.9, 'cross-coupled transistor pair'
                return 'load', 0.6, 'single transistor %s (bias / tail device)' % node.master
            if cls == 'res':
                return 'load', 0.6, 'resistor %s' % node.master
            return 'load', 0.4, '%s device %s' % (cls, node.master)
        if cross:
            a, b = cross[0]
            return 'gm', 0.95, 'cross-coupled pair %s / %s' % ('/'.join(a.path), '/'.join(b.path))
        has_l = st.get('ind') or st.get('nport') or st.get('mutual')
        if has_l and not st.get('mos'):
            what = 'n-port' if st.get('nport') else 'transformer' if st.get('mutual') and len(live) >= 4 else 'inductor'
            return 'inductor', 0.95 if 'inductor' in hints else 0.85, '%s subckt %s' % (what, node.master)
        if 'gm' in hints and st.get('mos'):
            if diff:
                return 'gm', 0.8, 'name %s, differential pair (gates on separate nets)' % name
            return 'gm', 0.6, 'name %s with %d transistors' % (name, st.get('mos'))
        driven = nets & reg_nets
        if st.get('cap') and (driven or 'array' in hints):
            why = 'switched capacitors%s' % (' driven by register bits' if driven else '')
            return 'array', 0.95 if driven and 'array' in hints else 0.85, '%s (%s)' % (why, node.master)
        if 'tail' in hints or (st.get('res') and driven and not st.get('cap')):
            return 'load', 0.8, 'tail / bias network %s' % node.master
        if 'decap' in hints:
            return 'load', 0.7, 'decoupling %s' % node.master
        if st.get('cap') and not st.get('mos') and not st.get('res'):
            return 'load', 0.7, 'fixed capacitors %s' % node.master
        if diff and len(live & set(tank)) >= 2:
            return 'gm', 0.6, 'differential pair on the tank nodes'
        return 'load', 0.5, 'other circuit %s' % node.master

    # ---------------------------------------------------------------------------------- analysis
    def reanalyze(self):
        self.notes, self.warnings = [], []
        expanded = self.expanded()
        elems = self.flatten(expanded)
        elems, rename, merged = self.merge_shorts(elems)
        self.elems, self.rename, self.merged, self.expanded_paths = elems, rename, merged, sorted(expanded)
        acg = self._wrapper_acg()
        reg_nets = set()
        reg_of = {}
        for reg in self.registers:
            for pin, tb in self.pin_tb.items():
                if tb in reg['outputs']:
                    reg_nets.add(pin)
                    reg_of[pin] = reg['param']
        for item in elems:
            item['leaves'] = self._leaves_of(item)
        # cross-coupled primitive transistors directly in the wrapper form one gm module
        prim = [Leaf((i['name'],), 'mos', i['master'], [('w', n) for n in i['nodes']], {}) for i in elems
                if i['node'].sub is None and classify(i['master'], i['nodes'], i['node'].elem.params) == 'mos']
        pcross, _ = mos_pairs(prim)
        paired = {}
        for a, b in pcross:
            paired[a.path[0]] = paired[b.path[0]] = 'GM'
        for item in elems:
            item['pair'] = item['name'] in paired
        lgroup = self._inductor_groups(elems, acg)
        # ports from the gm drains, else from the inductor
        tank, gates, sources = self._tank_nets(elems, acg)
        sel = self.options.get('select') or {}
        modules = []
        for item in elems:
            role, conf, reason = self.suggest(item, acg, reg_nets, tank)
            if item['name'] in lgroup and role != 'inductor':
                role, conf, reason = 'inductor', 0.85, 'part of the inductor network %s' % lgroup[item['name']]
            user = sel.get(item['path'])
            if user:
                if user not in ROLE_NAMES:
                    raise DSImportError('unknown role %s for %s (one of %s)' % (user, item['path'], ', '.join(ROLE_NAMES)))
                role, conf, reason = user, 1.0, 'selected by the user'
            codes = sorted({reg_of[n] for n in item['nodes'] if n in reg_of})
            modules.append({'path': item['path'], 'name': item['name'], 'master': item['master'], 'role': role,
                            'confidence': round(conf, 2), 'reason': reason, 'nets': list(item['nodes']), 'codes': codes,
                            'kind': 'subckt' if item['node'].sub is not None else 'device',
                            'devices': stats_of(item['leaves'])})
        for path in sel:
            if path not in {m['path'] for m in modules}:
                raise DSImportError('--select %s=%s: not a module at the chosen depth' % (sel[path], path))
        paired.update(lgroup)
        self._groups(modules, paired)
        for m in modules:
            if m['role'] == 'array':
                for c in m['codes']:
                    if c in self.codes and m['group'] not in self.codes[c]['drives']:
                        self.codes[c]['drives'].append(m['group'])
        self.modules = modules
        # ports / port 2 / common
        ports = self.options.get('port') or tank
        if not ports or len(ports) != 2:
            raise DSImportError('the tank nodes P/N could not be identified; give them with --port P N')
        self.ports = [self._wnet(p) for p in ports]
        if 'port2' in self.options:
            self.port2 = [self._wnet(p) for p in self.options['port2']] if self.options['port2'] else None
        else:
            self.port2 = gates if gates and not set(gates) & set(self.ports) else None
        if 'common' in self.options:
            self.common = [self._wnet(c) for c in (self.options['common'] or [])]
        else:
            self.common = [s for s in sources if s not in acg and s not in self.ports and s not in (self.port2 or [])]
        allnets = {n for i in elems for n in i['nodes']}
        for n in self.ports + (self.port2 or []) + self.common:
            if n not in allnets:
                raise DSImportError('net %s is not used inside the DUT' % n)
            if n in acg:
                raise DSImportError('net %s is at AC ground; it cannot be a port or a common node' % n)
        if not any(m['role'] == 'gm' for m in modules):
            self.notes.append('no gm core detected: passive tank scan (resonance, Rp and loss split)')
        if self.merged:
            self.notes.append('%d zero-volt shorts merged (split nets joined)' % len(self.merged))
        if self.expanded_paths:
            self.notes.append('inlined: ' + ', '.join(self.expanded_paths))
        self._freq()

    def _inductor_groups(self, elems, acg):
        """Primitive inductors placed directly in the DUT: inductors, their mutual couplings, series resistors on
        private nets and resistors across the winding form one module (as VCO Design Studio's tank inductor)."""
        prim = [i for i in elems if i['node'].sub is None]
        cls = {i['name']: i['leaves'][0].cls for i in prim}
        inds = [i for i in prim if cls[i['name']] in ('ind', 'mutual')]
        if not [i for i in inds if cls[i['name']] == 'ind']:
            return {}
        parent = {}

        def root(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        users = {}
        for i in elems:
            for n in i['nodes']:
                users.setdefault(n, set()).add(i['name'])
        pins = set(self.dut_sub.pins)
        by_orig = {i['node'].name: i['name'] for i in prim}
        for i in inds:
            root(i['name'])
            if cls[i['name']] == 'mutual':
                for k in ('ind1', 'ind2'):
                    other = i['node'].elem.params.get(k)
                    if other in by_orig:
                        parent[root(by_orig[other])] = root(i['name'])
        changed = True
        while changed:
            changed = False
            group_nets = {}
            for name in list(parent):
                item = next(x for x in elems if x['name'] == name)
                group_nets.setdefault(root(name), set()).update(item['nodes'])
            for i in prim:
                if i['name'] in parent and root(i['name']) != i['name'] or cls[i['name']] != 'res' or i['name'] in parent:
                    continue
                for g, nets in group_nets.items():
                    private = [n for n in i['nodes'] if n in nets and n not in pins and not self.net.is_global(n)
                               and users.get(n, set()) <= set(parent) | {i['name']}]
                    # across a winding to its (AC-grounded) centre tap, never a differential load across P/N
                    across = all(n in nets for n in i['nodes']) and any(n in acg for n in i['nodes'])
                    if private or across:
                        parent[root(i['name'])] = g
                        changed = True
                        break
        groups = {}
        for name in parent:
            groups.setdefault(root(name), []).append(name)
        out = {}
        taken = {i['name'] for i in elems}
        for k, (r, members) in enumerate(sorted(groups.items())):
            label = 'L_TANK' if 'L_TANK' not in taken and k == 0 else 'L_%d' % (k + 1)
            for m in members:
                out[m] = label
        return out

    def _wnet(self, name):
        """A user-given net (wrapper name, original DUT name, or hierarchical) -> wrapper net."""
        allnets = {n for i in self.elems for n in i['nodes']}
        if name in allnets:
            return name
        if name in self.rename:
            return self.rename[name]
        s = sanitize(name)
        if s in allnets:
            return s
        tb_map = {v: k for k, v in self.pin_tb.items()}
        if name in tb_map:
            n = tb_map[name]
            return self.rename.get(n, n)
        return name

    def _tank_nets(self, elems, acg):
        gm_leaves = []
        for item in elems:
            gm_leaves.extend(item['leaves'] if item['node'].sub is not None else
                             ([Leaf((item['name'],), 'mos', item['master'], [('w', n) for n in item['nodes']], {})]
                              if item.get('pair') else []))
        cross, diff = mos_pairs(gm_leaves)
        sources = []
        tank, gates = [], None
        if cross:
            for a, b in cross:
                for n in (a.nodes[2], b.nodes[2]):
                    if n[0] == 'w' and n[1] not in sources:
                        sources.append(n[1])
            a, b = cross[0]
            if a.nodes[0][0] == 'w' and b.nodes[0][0] == 'w':
                tank = [a.nodes[0][1], b.nodes[0][1]]
        elif diff:
            a, b = diff[0]
            if a.nodes[0][0] == 'w' and b.nodes[0][0] == 'w':
                tank = [a.nodes[0][1], b.nodes[0][1]]
                if a.nodes[1][0] == 'w' and b.nodes[1][0] == 'w':
                    # P2 = gate of the device whose drain is N (positive feedback through the secondary)
                    gates = [b.nodes[1][1], a.nodes[1][1]]
            sources = [a.nodes[2][1]] if a.nodes[2][0] == 'w' else []
        if not tank:
            for item in elems:
                st = stats_of(item['leaves'])
                if (st.get('ind') or st.get('nport') or st.get('mutual')) and not st.get('mos'):
                    live = [n for n in item['nodes'] if n not in acg]
                    if len(live) >= 2:
                        tank = live[:2]
                        break
        if len(tank) == 2:
            a, b = tank
            if re.search(r'N$|N_|NEG|M$', a.upper()) and re.search(r'P$|P_|POS', b.upper()):
                tank = [b, a]
            if gates and tank != [a, b]:
                gates = [gates[1], gates[0]]
        return tank, gates, sources

    def _groups(self, modules, paired):
        user = self.options.get('groups') or {}
        for m in modules:
            m['group'] = user.get(m['path']) or (paired.get(m['name']) if m['name'] in paired else m['name'])
        # arrays of the same master (single-ended halves) and several gm cores form one module
        by = {}
        for m in modules:
            if m['path'] in user:
                continue
            if m['role'] == 'array' and m['kind'] == 'subckt':
                by.setdefault(('array', m['master']), []).append(m)
        for (_, master), ms in by.items():
            if len(ms) > 1:
                name = re.sub(r'_?(OUT|O)?$', '', common_prefix([x['name'] for x in ms]).rstrip('_')) or ms[0]['name']
                for x in ms:
                    x['group'] = sanitize(name)
        gms = [m for m in modules if m['role'] == 'gm' and m['path'] not in user]
        if len(gms) > 1 and len({m['group'] for m in gms}) > 1:
            for m in gms:
                m['group'] = 'GM'
        # roles of a group must agree: take the most confident member's
        for g in {m['group'] for m in modules}:
            ms = [m for m in modules if m['group'] == g]
            roles = {m['role'] for m in ms}
            if len(roles) > 1:
                best = max(ms, key=lambda x: x['confidence'])
                for m in ms:
                    m['role'] = best['role']

    def _freq(self):
        f = None
        src = None
        for k, x in self.net.top:
            if k != 'elem':
                continue
            if x.master in ('hb', 'pss') and ('fundfreqs' in x.params or 'fund' in x.params):
                raw = x.params.get('fundfreqs') or x.params.get('fund')
                first = raw.strip('[]() ').split()[0] if raw.strip('[]() ') else None
                f = eval_expr(first, self.net.parameters)
                if f:
                    src = '%s fundfreqs %s' % (x.name, raw)
                    break
        if f is None:
            f = self._lc_estimate()
            if f:
                src = 'L/C estimate from ideal elements'
        self.f_guess, self.f_source = f, src

    def _lc_estimate(self):
        lsum, csum = 0.0, 0.0
        for item in self.elems:
            for lf in item['leaves']:
                if lf.master == 'inductor':
                    v = number(lf.params.get('l', ''))
                    lsum += v or 0.0
                elif lf.master == 'capacitor':
                    v = number(lf.params.get('c', ''))
                    csum += v or 0.0
        if lsum > 0 and csum > 0:
            return 1.0 / (2 * math.pi * math.sqrt(lsum * csum))
        return None

    # ---------------------------------------------------------------------------------- plan
    def code_sets(self):
        """Explicit {param: value} per point from options 'sweep' {param: [values] | None}, 'fix', 'track'."""
        sweep = self.options.get('sweep')
        fix = dict(self.options.get('fix') or {})
        if sweep is None:
            main = self.main_code()
            sweep = {main: None} if main else {}
        ranges = OrderedDict()
        for name, values in sweep.items():
            if name not in self.codes and name not in self.net.parameters:
                raise DSImportError('unknown code parameter %s (have: %s)' % (name, ', '.join(self.codes) or 'none'))
            if values is None:
                info = self.codes.get(name) or {}
                if info.get('max') is None:
                    raise DSImportError('the range of %s is unknown; give it as --sweep %s=0:15' % (name, name))
                values = list(range(info['min'], info['max'] + 1))
            ranges[name] = list(values)
        for name in fix:
            if name not in self.net.parameters:
                raise DSImportError('unknown parameter %s' % name)
        base = OrderedDict((k, v) for k, v in fix.items() if k not in ranges)
        if not ranges:
            return [dict(base)] if base else [{}]
        main = self.main_code()
        names = sorted(ranges, key=lambda n: (n != main, list(ranges).index(n)))
        if self.options.get('track') and len(names) > 1:
            n = min(len(v) for v in ranges.values())
            rows = [OrderedDict((k, ranges[k][i]) for k in names) for i in range(n)]
        else:
            rows = [OrderedDict()]
            for k in reversed(names):       # the first (main) code varies slowest
                rows = [OrderedDict(list(r.items()) + [(k, v)]) for v in ranges[k] for r in rows]
            rows = [OrderedDict((k, r[k]) for k in names) for r in rows]
        # swept parameters first (plot axes), then the fixed ones
        return [dict(list(r.items()) + list(base.items())) for r in rows]

    def main_code(self):
        names = list(self.codes)
        if not names:
            return None
        for n in names:
            if re.search(r'MAIN', n, re.I):
                return n
        drives = sorted(names, key=lambda n: -len(self.codes[n]['drives']))
        return drives[0]

    def freq_settings(self):
        o = self.options
        f = self.f_guess
        start = o.get('start')
        stop = o.get('stop')
        if start is None:
            start = f / 3.0 if f else 1e9
        if stop is None:
            stop = f * 3.0 if f else 30e9
        points = int(o.get('points') or 201)
        if points < 2:
            raise DSImportError('points must be at least 2 (got %d)' % points)
        return {'start': float(start), 'stop': float(stop), 'points': points,
                'sweep': o.get('sweep_kind') or 'log', 'refine': o.get('refine', True) is not False,
                'f_ref': o.get('f_ref', '10M'), 'f_eval': o.get('f_eval'), 'guess_Hz': f, 'guess_source': self.f_source}

    def roles_json(self):
        mods = OrderedDict()
        roles = OrderedDict()
        for m in sorted(self.modules, key=lambda x: (x['group'], x['name'])):
            mods.setdefault(m['group'], []).append(m['name'])
            roles[m['group']] = m['role']
        spec = {'modules': mods, 'roles': roles}
        if self.common:
            spec['common'] = list(self.common)
        return spec

    def plan(self):
        tree = []

        def walk(node, depth):
            for c in node.children:
                tree.append({'path': c.path, 'depth': depth, 'master': c.master, 'kind': 'subckt' if c.sub else 'device',
                             'expanded': c.path in self.expanded_paths,
                             'module': next((m['group'] for m in self.modules if m['path'] == c.path), None),
                             'short': c.sub is None and is_short(c.elem), 'children': len(c.children)})
                if c.path in self.expanded_paths:
                    walk(c, depth + 1)
        walk(self.root, 0)
        codes = [dict(v, sweep=None) for v in self.codes.values()]
        sets = self.code_sets()
        for c in codes:
            vals = sorted({s[c['name']] for s in sets if c['name'] in s})
            c['points'] = vals
            c['mode'] = 'sweep' if len(vals) > 1 else 'fixed'
            c['fixed_value'] = vals[0] if len(vals) == 1 else (c['value'] if not vals else None)
        return {'format': PLAN_FORMAT, 'source': self.source, 'netlist': self.net.path,
                'dut': {'instance': self.dut.name, 'subckt': self.dut.master, 'pins': self.dut_sub.pins},
                'wrapper': WRAPPER, 'expanded': self.expanded_paths, 'merged_shorts': self.merged, 'tree': tree,
                'modules': [{k: v for k, v in m.items()} for m in self.modules],
                'ports': self.ports, 'port2': self.port2, 'common': self.common,
                'codes': codes, 'code_sets': sets, 'frequency': self.freq_settings(),
                'mode': 'active' if any(m['role'] == 'gm' for m in self.modules) else 'passive',
                'notes': self.notes, 'warnings': self.warnings}

    # ---------------------------------------------------------------------------------- netlists
    def wrapper_text(self):
        pins = list(self.dut_sub.pins)
        spins = []
        used = set()
        for p in pins:
            s = sanitize(p)
            k, base = 1, s
            while s in used:
                k += 1
                s = '%s_%d' % (base, k)
            used.add(s)
            spins.append(s)
        pmap = dict(zip(pins, spins))
        allnets = {n for i in self.elems for n in i['nodes']}
        nmap = {}
        for n in sorted(allnets):
            if n in pmap:
                nmap[n] = pmap[n]
            elif self.net.is_global(n):
                nmap[n] = n
            else:
                s = sanitize(n)
                k, base = 1, s
                while s in used:
                    k += 1
                    s = '%s_%d' % (base, k)
                used.add(s)
                nmap[n] = s
        # a pin merged into another pin's net (never happens: pins are kept apart) or unused: tie nothing
        self.netmap = nmap
        lines = ['// Tank Scan Lab wrapper of %s (%s): %d modules%s%s' % (
            self.dut.name, self.dut.master, len({m['group'] for m in self.modules}),
            ('; inlined ' + ', '.join(self.expanded_paths)) if self.expanded_paths else '',
            ('; %d zero-volt shorts merged' % len(self.merged)) if self.merged else '')]
        lines.append('subckt %s %s' % (WRAPPER, ' '.join(spins)))
        if self.dut_sub.params:
            # the DUT's own parameters (defaults; the testbench instance keeps its overrides)
            lines.append('    parameters %s' % ' '.join('%s=%s' % kv for kv in self.dut_sub.params.items()))
        # pins whose net was merged into another net: connect through a 0 V source? Keep electrical identity:
        # a merged pin is renamed by merge_shorts only when it is not a pin, so pins always survive.
        for item in self.elems:
            nodes = ' '.join(nmap.get(n, n) for n in item['nodes'])
            if item['nodes'] or item['master'] != 'mutual_inductor':
                lines.append('    %s (%s) %s %s' % (item['name'], nodes, item['master'], item['ptext']))
            else:
                lines.append('    %s %s %s' % (item['name'], item['master'], item['ptext']))
        lines.append('ends %s' % WRAPPER)
        return '\n'.join(l.rstrip() for l in lines) + '\n'

    def circuit_text(self):
        """All original subckt definitions (verbatim) + the wrapper."""
        out = ['// Subckt definitions of %s (verbatim) and the Tank Scan Lab wrapper %s' % (self.net.path or 'netlist', WRAPPER),
               'simulator lang=spectre']
        for kind, x in self.net.top:
            if kind == 'subckt':
                out.extend(self.net.subckts[x].lines)
        out.append(self.wrapper_text())
        return '\n'.join(out) + '\n'

    def tb_text(self, path_map=None):
        """Top level of the original netlist: DUT -> TSL_DUT, includes resolved, analyses/saves/ic dropped."""
        out = ['simulator lang=spectre',
               '// Testbench of %s for Tank Scan Lab (DUT %s -> %s)' % (self.net.path or 'netlist', self.dut.name, WRAPPER)]
        missing_ahdl, found_ahdl = [], []
        replaced = set()
        for kind, x in self.net.top:
            if kind == 'subckt':
                continue
            if kind == 'elem':
                if x is self.dut:
                    out.append(('%s (%s) %s %s' % (x.name, ' '.join(x.nodes), WRAPPER, x.ptext)).rstrip())
                    continue
                if x.master in ANALYSES or x.master in ('info',) or x.name in ('saveOptions',):
                    continue
                if x.master == 'options' and 'save' in x.params and len(x.params) <= 2:
                    continue
                if x.master == 'options':
                    line = re.sub(r'\s(save|sensfile|checklimitdest)=\S+', '', x.line)
                    out.append(line)
                    continue
                out.append(x.line)
                continue
            s = x.strip()
            if not s or s.startswith('//') or s.startswith('*'):
                continue
            word = s.split()[0]
            if word in ('save', 'ic', 'nodeset'):
                continue
            if word in ('include', 'ahdl_include'):
                m = re.match(r'^(\S+)\s+"([^"]+)"(.*)$', s) or re.match(r'^(\S+)\s+(\S+)(.*)$', s)
                path = resolve_path(m.group(2), self.net.dir, path_map)
                if word == 'include' and path and only_ic(path):
                    continue
                if path is None:
                    if word == 'ahdl_include':
                        missing_ahdl.append(m.group(2))
                        continue
                    raise DSImportError('included file not found: %s (map the path with --path-map OLD=NEW)' % m.group(2))
                if word == 'ahdl_include':
                    found_ahdl.append(path)
                out.append('%s "%s"%s' % (word, path, m.group(3)))
                continue
            out.append(x)
        text = '\n'.join(out) + '\n'
        if missing_ahdl:
            text, replaced = replace_registers(text, self, missing_ahdl, found_ahdl)
        self.replaced_registers = sorted(replaced)
        return text


def common_prefix(names):
    if not names:
        return ''
    s1, s2 = min(names), max(names)
    for i, ch in enumerate(s1):
        if ch != s2[i]:
            return s1[:i]
    return s1


def substitute(text, values):
    if not values:
        return text

    def rep(m):
        name = m.group(0)
        return '(%s)' % values[name] if name in values else name
    # names only: not a function call, not the key of a key=value pair (w=w -> w=(40u))
    return re.sub(r'(?<![\w.])[A-Za-z_]\w*(?![\w(])(?!\s*=(?!=))', rep, text)


def resolve_path(path, base, path_map=None):
    """An include path as given, mapped (--path-map / CAPLAB_PATH_MAP), relative to the netlist, or found nearby."""
    cands = [path]
    pm = list(path_map or [])
    for item in (os.environ.get('CAPLAB_PATH_MAP') or '').split(os.pathsep):
        if '=' in item:
            pm.append(tuple(item.split('=', 1)))
    for old, new in pm:
        if path.startswith(old):
            cands.append(new + path[len(old):])
    if not os.path.isabs(path):
        cands.append(os.path.join(base, path))
    for c in cands:
        if os.path.isfile(c):
            return os.path.abspath(c)
    # moved run tree: same tail below an ancestor of the netlist directory
    parts = path.replace('\\', '/').split('/')
    for k in range(2, min(len(parts), 9)):
        tail = os.path.join(*parts[-k:])
        d = base
        for _ in range(10):
            c = os.path.join(d, tail)
            if os.path.isfile(c):
                return os.path.abspath(c)
            nd = os.path.dirname(d)
            if nd == d:
                break
            d = nd
    return None


def only_ic(path):
    """True for a stimulus include that holds only ic / nodeset statements (tran start-up hints)."""
    try:
        if os.path.getsize(path) > 200000:
            return False
        with open(path, errors='replace') as stream:
            text = stream.read()
    except OSError:
        return False
    body = [l.strip() for l in logical_lines(text) if l.strip() and not l.strip().startswith('//')]
    body = [l for l in body if not l.startswith('simulator')]
    return bool(body) and all(re.match(r'^(ic|nodeset)\b', l) for l in body)


def ahdl_modules(path):
    """Module names declared in a Verilog-A file (empty when unreadable)."""
    try:
        with open(path, errors='replace') as stream:
            return set(re.findall(r'^\s*module\s+([A-Za-z_]\w*)', stream.read(), re.M))
    except OSError:
        return set()


def source_names(path):
    """Names an ahdl_include path may stand for: the file name and its library-cell directories
    (lib/cell/veriloga/veriloga.va -> cell)."""
    parts = [p for p in path.replace('\\', '/').split('/') if p]
    names = {os.path.splitext(parts[-1])[0]} if parts else set()
    names.update(p for p in parts[:-1] if p not in ('veriloga', 'veriloga.va', 'ahdl'))
    return names


def missing_registers(design, missing, found=()):
    """Registers (Verilog-A instances) whose source is among the missing ahdl_include files.

    A register is missing when a missing path names its master (file or cell directory); a register no
    present file declares (module MASTER) is also missing when a missing path is left unmatched."""
    regs = [r for r in design.registers if r['master'] != 'vsource bits']
    declared = set()
    for path in found:
        declared |= ahdl_modules(path) | source_names(path)
    out, matched = [], set()
    for reg in regs:
        hit = [p for p in missing if reg['master'] in source_names(p)]
        if hit:
            out.append(reg)
            matched.update(hit)
    rest = [p for p in missing if p not in matched]
    if rest:
        out += [r for r in regs if r not in out and r['master'] not in declared and r['master'] not in design.net.subckts]
    return out


def replace_registers(text, design, missing, found=()):
    """Registers whose Verilog-A source is missing -> ideal vcvs bit drivers (same outputs, same code);
    registers whose source is present are kept."""
    todo = missing_registers(design, missing, found)
    lines = text.splitlines()
    replaced = set()
    defs = []
    for reg in todo:
        idx = next((i for i, l in enumerate(lines) if re.match(r'^\s*%s\s*\(' % re.escape(reg['instance']), l)), None)
        if idx is None:
            continue
        w = reg['width']
        name = 'TSL_REG_W%d' % w
        if name not in replaced:
            body = ['subckt %s %s vdd vss' % (name, ' '.join('b%d' % (w - 1 - i) for i in range(w))),
                    'parameters DEC_CODE=0 INVERT=0']
            for i in range(w):
                bit = '(int(DEC_CODE/%d) - 2*int(DEC_CODE/%d))' % (2 ** i, 2 ** (i + 1))
                body.append('E%d (b%d vss vdd vss) vcvs gain=abs(%s - INVERT)' % (i, i, bit))
            body.append('ends %s' % name)
            defs.append('\n'.join(body))
            replaced.add(name)
        lines[idx] = '%s (%s) %s DEC_CODE=%s INVERT=%d' % (reg['instance'], ' '.join(reg['outputs'] + reg['supply']), name,
                                                          reg['param'], reg['invert'])
        design.warnings.append('register %s: Verilog-A source not found, replaced by an ideal bit driver %s '
                               '(MSB first, bit = V(vdd) when set)' % (reg['instance'], name))
    return '\n'.join(lines + defs) + '\n', replaced


# ============================================================================================ sources

def newest_netlist(root, limit=4000):
    """Newest Maestro/ADE input.scs below root (skips cli/ stubs; temporary ADE dirs only as a fallback)."""
    best, fallback = None, None
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        n += 1
        if n > limit:
            break
        dirnames[:] = [d for d in dirnames if d not in ('raw', 'ihnl', 'amap', 'map', 'cli', 'sharedData', 'statAlters', 'documents')]
        if 'input.scs' in filenames:
            path = os.path.join(dirpath, 'input.scs')
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size < 1000:
                continue
            key = (st.st_mtime, path)
            if '.tmpADEDir' in path or '.tmpOCNDir' in path:
                fallback = max(fallback, key) if fallback else key
            else:
                best = max(best, key) if best else key
    pick = best or fallback
    return pick[1] if pick else None


def cds_libraries(cds_lib, seen=None):
    """{library: path} from a cds.lib (DEFINE, INCLUDE, SOFTINCLUDE; $VARS expanded)."""
    seen = set() if seen is None else seen
    out = {}
    cds_lib = os.path.abspath(os.path.expandvars(os.path.expanduser(cds_lib)))
    if cds_lib in seen or not os.path.isfile(cds_lib):
        return out
    seen.add(cds_lib)
    base = os.path.dirname(cds_lib)
    with open(cds_lib, errors='replace') as stream:
        lines = stream.read().splitlines()
    for line in lines:
        s = line.split('#')[0].strip()
        parts = shlex.split(s) if s else []
        if len(parts) >= 2 and parts[0].upper() in ('INCLUDE', 'SOFTINCLUDE'):
            p = os.path.expandvars(os.path.expanduser(parts[1]))
            out.update(cds_libraries(p if os.path.isabs(p) else os.path.join(base, p), seen))
        elif len(parts) >= 3 and parts[0].upper() == 'DEFINE':
            p = os.path.expandvars(os.path.expanduser(parts[2]))
            out[parts[1]] = p if os.path.isabs(p) else os.path.normpath(os.path.join(base, p))
        elif len(parts) >= 2 and parts[0].upper() == 'UNDEFINE':
            out.pop(parts[1], None)
    return out


def default_workspace():
    for cand in (os.environ.get('CAPLAB_WORKSPACE'), os.getcwd()):
        if cand and os.path.isfile(os.path.join(cand, 'cds.lib')):
            return cand
    try:
        from .model import DEFAULT_WORKSPACE
        if os.path.isfile(os.path.join(DEFAULT_WORKSPACE, 'cds.lib')):
            return DEFAULT_WORKSPACE
    except ImportError:
        pass
    return None


def results_roots(lib, cell, workspace, cds_lib=None):
    """Maestro result directories of LIB/CELL: paths recorded in the maestro view, then projectDir guesses."""
    roots = []
    libs = cds_libraries(cds_lib or os.path.join(workspace, 'cds.lib')) if (cds_lib or workspace) else {}
    libpath = libs.get(lib)
    if libpath:
        for mae in glob.glob(os.path.join(libpath, cell, 'maestro*')):
            files = glob.glob(os.path.join(mae, '*.s*')) + glob.glob(os.path.join(mae, '*.state')) + \
                glob.glob(os.path.join(mae, 'results', '*', '*.log')) + glob.glob(os.path.join(mae, 'test_states', '*'))
            for f in files:
                try:
                    if os.path.getsize(f) > 20e6:
                        continue
                    with open(f, errors='replace') as stream:
                        text = stream.read()
                except OSError:
                    continue
                for m in re.finditer(r'(/[^\s"\'<>]*?/results/maestro)/', text):
                    if m.group(1) not in roots and os.path.isdir(m.group(1)):
                        roots.append(m.group(1))
    guesses = [os.path.join(os.path.expanduser('~'), 'simulation')]
    if workspace:
        guesses += [os.path.join(workspace, 'simulation'), os.path.join(os.path.dirname(workspace), 'simulation'),
                    os.path.join(os.path.dirname(workspace), 'home', 'simulation')]
    for g in guesses:
        r = os.path.join(g, lib, cell, 'maestro', 'results', 'maestro')
        if os.path.isdir(r) and r not in roots:
            roots.append(r)
    return roots, libpath


def find_source(args_source, workspace=None, cds_lib=None):
    """Resolve the --ds-import source: (netlist path or None, info dict)."""
    if len(args_source) == 1:
        src = os.path.abspath(args_source[0])
        if os.path.isfile(src):
            return src, {'kind': 'netlist', 'path': src}
        if os.path.isdir(src):
            path = newest_netlist(src)
            if not path:
                raise DSImportError('no Maestro input.scs below %s' % src)
            return path, {'kind': 'results-dir', 'path': src, 'netlist': path}
        raise DSImportError('%s is neither a netlist file nor a directory (or give LIB CELL)' % args_source[0])
    if len(args_source) != 2:
        raise DSImportError('give a netlist, a results directory, or LIB CELL')
    lib, cell = args_source
    roots, libpath = results_roots(lib, cell, workspace, cds_lib)
    best = None
    for r in roots:
        p = newest_netlist(r)
        if p and (best is None or os.path.getmtime(p) > os.path.getmtime(best)):
            best = p
    info = {'kind': 'lib-cell', 'lib': lib, 'cell': cell, 'library_path': libpath, 'results_roots': roots,
            'workspace': workspace}
    if best:
        info['netlist'] = best
    return best, info


SKILL_NETLIST = r'''
envSetVal("asimenv.startup" "projectDir" 'string %(projdir)s)
calOut=outfile(%(info)s)
unless(calOut error("Cannot write the info file"))
calDone=nil
when(ddGetObj(%(lib)s %(cell)s %(mae)s)
 calS=maeOpenSetup(%(lib)s %(cell)s %(mae)s ?mode "r")
 when(calS
  calDb=axlGetMainSetupDB(calS)
  calTests=maeGetSetup(?typeName "tests" ?session calS)
  calT=car(setof(x calTests axlGetEnabled(axlGetTest(calDb x)))) || car(calTests)
  fprintf(calOut "TEST %%s\n" calT)
  when(calT
   calR=errset(asiCreateNetlist(maeGetTestSession(calT ?session calS)) t)
   fprintf(calOut "MAE %%L %%L\n" calR errset.errset)
   when(car(calR) calDone=t))
  errset(maeCloseSession(?session calS ?forceClose t))))
unless(calDone
 calView=if(ddGetObj(%(lib)s %(cell)s "config") "config" "schematic")
 fprintf(calOut "OCEAN %%s\n" calView)
 simulator('spectre)
 design(%(lib)s %(cell)s calView)
 resultsDir(%(ocean)s)
 calR=errset(createNetlist(?recreateAll t ?display nil))
 fprintf(calOut "OCEANR %%L\n" calR))
close(calOut)
'''


def generate_netlist(lib, cell, workspace, folder, log=None, maestro_view='maestro', backend=None, context=None):
    """Netlist LIB/CELL read-only through a Virtuoso batch job (Maestro test, else config/schematic via Ocean).

    The job runs in `folder` with the workspace's cds.lib; nothing is written to the libraries.  With
    CAPLAB_LOCK_PREFIX set, the job runs under that lock wrapper with the resource lib:<LIB>.
    """
    from .backend import Backend, sq
    os.makedirs(folder, exist_ok=True)
    log = log or (lambda m: None)
    b = backend or Backend(lambda ev: log(ev.get('message', '')) if ev.get('kind') == 'log' else None)
    b.native_workdir = folder
    from .headless import auto_lock_prefix
    b.command_prefix = shlex.split(auto_lock_prefix('lib:%s' % lib))
    netdir = os.path.join(folder, 'netlist')
    ocean = os.path.join(folder, 'ocean')
    body = SKILL_NETLIST % {'projdir': sq(os.path.join(folder, 'sim')), 'info': sq(os.path.join(folder, 'netlist_info.txt')),
                            'lib': sq(lib), 'cell': sq(cell), 'mae': sq(maestro_view), 'netdir': sq(netdir), 'ocean': sq(ocean)}
    log('Netlisting %s/%s with Virtuoso (read-only) ...' % (lib, cell))
    tmp = os.path.join(folder, 'tmp')
    os.makedirs(tmp, exist_ok=True)
    saved = {k: os.environ.get(k) for k in ('TMPDIR', 'CDS_TMP_DIR', 'TMP', 'TEMP')}
    os.environ.update({k: tmp for k in saved})     # Cadence writes temporary files to TMPDIR: keep them private
    try:
        b.native(context or workspace, body, folder, timeout=900)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    found = newest_netlist(os.path.join(folder, 'sim')) if os.path.isdir(os.path.join(folder, 'sim')) else None
    if not found and os.path.isfile(os.path.join(ocean, 'netlist', 'input.scs')):
        found = os.path.join(ocean, 'netlist', 'input.scs')
        log('WARNING: no Maestro view: netlisted the %s view without the Maestro variables and model files' % cell)
    if not found:
        found = newest_netlist(folder)
    if not found:
        raise DSImportError('Virtuoso did not produce a netlist for %s/%s; see %s' % (lib, cell, folder))
    return found


# ============================================================================================ run

def safe_component(name, fallback='x'):
    """One path component built from a design name: only [A-Za-z0-9_.-], no '..', no separators."""
    s = re.sub(r'[^A-Za-z0-9_.-]', '_', str(name))
    while '..' in s:
        s = s.replace('..', '_')
    s = s.strip('.')
    return s[:120] or fallback


def safe_dir(base, *names):
    """base/<names joined by '_'>, sanitized; refuses a result that resolves outside base."""
    base = os.path.realpath(os.path.abspath(base))
    leaf = '_'.join(safe_component(n) for n in names)
    path = os.path.realpath(os.path.join(base, leaf))
    if os.path.dirname(path) != base:
        raise DSImportError('output folder %s is outside %s' % (path, base))
    return path


def default_run_dir(design, base=None):
    """Default output folder of a run: <base>/<DUT subckt>_<time> (base: .work/ds_import/runs)."""
    if base is None:
        from .model import ROOT
        base = os.path.join(str(ROOT), '.work', 'ds_import', 'runs')
    return safe_dir(base, design.dut.master, time.strftime('%Y%m%d-%H%M%S'))


def design_key(design):
    src = design.source
    ident = '%s/%s' % (src.get('lib'), src.get('cell')) if src.get('lib') else os.path.dirname(design.net.path or '')
    return hashlib.sha1(('%s|%s' % (ident, design.dut.master)).encode('utf-8')).hexdigest()[:16]


def choices_dir():
    from .model import ROOT
    return os.path.join(str(ROOT), '.work', 'ds_import', 'choices')


def load_choices(design):
    path = os.path.join(choices_dir(), design_key(design) + '.json')
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_choices(design, options):
    os.makedirs(choices_dir(), exist_ok=True)
    keep = {k: v for k, v in options.items() if k in ('select', 'expand', 'keep', 'groups', 'port', 'port2', 'common', 'sweep',
                                                     'fix', 'track', 'start', 'stop', 'points', 'refine', 'f_ref', 'dut')}
    keep['saved'] = time.strftime('%Y-%m-%d %H:%M:%S')
    path = os.path.join(choices_dir(), design_key(design) + '.json')
    with open(path, 'w') as f:
        json.dump(keep, f, indent=1)
    return path


def write_inputs(design, out, path_map=None):
    """circuit.scs, tb.scs, roles.json, codes.json, plan.json in out; returns the headless argv."""
    os.makedirs(out, exist_ok=True)
    tb = design.tb_text(path_map)
    circuit = design.circuit_text()
    files = {'circuit': os.path.join(out, 'ds_circuit.scs'), 'tb': os.path.join(out, 'ds_tb.scs'),
             'roles': os.path.join(out, 'ds_roles.json'), 'codes': os.path.join(out, 'ds_codes.json'),
             'plan': os.path.join(out, 'ds_plan.json')}
    with open(files['circuit'], 'w') as f:
        f.write(circuit)
    with open(files['tb'], 'w') as f:
        f.write(tb)
    spec = design.roles_json()
    nm = design.netmap
    spec['common'] = [nm.get(c, c) for c in design.common] if design.common else []
    with open(files['roles'], 'w') as f:
        json.dump(spec, f, indent=1)
    sets = design.code_sets()
    with open(files['codes'], 'w') as f:
        json.dump(sets, f, indent=1)
    plan = design.plan()
    plan['replaced_registers'] = getattr(design, 'replaced_registers', [])
    plan['files'] = files
    plan['wrapper_nets'] = {'ports': [nm.get(p, p) for p in design.ports],
                            'port2': [nm.get(p, p) for p in design.port2] if design.port2 else None,
                            'common': spec['common']}
    fr = plan['frequency']
    argv = ['--headless', '--netlist', files['circuit'], '--tb', files['tb'], '--subckt', WRAPPER,
            '--port'] + plan['wrapper_nets']['ports']
    if design.port2:
        argv += ['--port2'] + plan['wrapper_nets']['port2']
    if spec['common']:
        argv += ['--common'] + spec['common']
    argv += ['--roles', files['roles'], '--code-sets', files['codes'], '--start', repr(fr['start']), '--stop', repr(fr['stop']),
             '--points', str(fr['points']), '--sweep', fr['sweep'], '--f-ref', str(fr['f_ref'] or ''), '--out', out]
    if not fr['refine']:
        argv.append('--no-refine')
    if fr.get('f_eval'):
        argv += ['--f-eval', str(fr['f_eval'])]
    plan['headless_argv'] = argv
    with open(files['plan'], 'w') as f:
        json.dump(plan, f, indent=1, default=str)
    return argv, plan


def format_plan(plan, tree=True):
    out = []
    src = plan.get('source') or {}
    out.append('Design   : DUT %s (%s)  from %s' % (plan['dut']['instance'], plan['dut']['subckt'], plan.get('netlist')))
    if src.get('kind') == 'lib-cell':
        out.append('Source   : %s/%s' % (src.get('lib'), src.get('cell')))
    mods = {m['path']: m for m in plan['modules']}
    if tree:
        out.append('Hierarchy (inlined containers marked +, modules with their role):')
        for t in plan['tree']:
            m = mods.get(t['path'])
            pad = '  ' * (t['depth'] + 1)
            if t['expanded']:
                out.append('%s+ %s  [%s] inlined' % (pad, t['path'].split('/')[-1], t['master']))
            elif t['short'] and t['path'] in plan['merged_shorts']:
                out.append('%s= %s  short merged' % (pad, t['path'].split('/')[-1]))
            elif m:
                out.append('%s- %-22s %-9s %3.0f%%  %s%s' % (pad, t['path'].split('/')[-1], m['role'], 100 * m['confidence'],
                                                         m['reason'], ('  -> module ' + m['group']) if m['group'] != m['name'] else ''))
    out.append('Modules  : ' + ', '.join('%s=%s' % (g, r) for g, r in OrderedDict((m['group'], m['role']) for m in plan['modules']).items()))
    out.append('Ports    : P=%s N=%s%s%s' % (plan['ports'][0], plan['ports'][1],
                                           ('  port 2: P2=%s N2=%s' % tuple(plan['port2'])) if plan.get('port2') else '',
                                           ('  common: ' + ' '.join(plan['common'])) if plan.get('common') else ''))
    for c in plan['codes']:
        rng = '%s..%s' % (c['min'], c['max']) if c['max'] is not None else '?'
        if c['mode'] == 'sweep':
            what = 'sweep %s (%d points)' % (compact_range(c['points']), len(c['points']))
        else:
            what = 'fixed %s' % (c['fixed_value'],)
        out.append('Code     : %-10s range %-6s tb=%-4s %s%s' % (c['name'], rng, c['value'], what,
                                                            ('  drives ' + ', '.join(c['drives'])) if c['drives'] else ''))
    fr = plan['frequency']
    out.append('Sweep    : %s..%s Hz, %d %s points%s, gm ref %s  (from %s)' % (
        fmt_hz(fr['start']), fmt_hz(fr['stop']), fr['points'], fr['sweep'], ' + f0 refinement' if fr['refine'] else '',
        fr['f_ref'] or 'off', fr.get('guess_source') or 'default'))
    out.append('Mode     : %s, %d code point(s)' % (plan['mode'], len(plan['code_sets'])))
    for n in plan.get('notes') or []:
        out.append('note: ' + n)
    for w in plan.get('warnings') or []:
        out.append('WARNING: ' + w)
    return '\n'.join(out)


def compact_range(values):
    if not values:
        return ''
    if all(isinstance(v, int) for v in values) and values == list(range(values[0], values[-1] + 1)) and len(values) > 2:
        return '%d:%d' % (values[0], values[-1])
    return ','.join(str(v) for v in values)


def parse_values(text):
    vals = []
    for part in str(text).split(','):
        part = part.strip()
        if not part:
            continue
        if ':' in part:
            a, b = part.split(':')
            vals += list(range(int(a), int(b) + 1))
        else:
            vals.append(int(part) if re.fullmatch(r'[+-]?\d+', part) else float(part))
    return vals


def options_from_args(args):
    o = {}
    if args.select:
        o['select'] = {}
        for item in args.select:
            role, sep, path = item.partition('=')
            if not sep:
                raise DSImportError('--select expects ROLE=PATH (e.g. gm=Active_TOP/GM)')
            o['select'][path.strip('/')] = role
    if args.expand:
        o['expand'] = [p.strip('/') for p in args.expand]
    if args.keep:
        o['keep'] = [p.strip('/') for p in args.keep]
    if args.group:
        o['groups'] = {}
        for item in args.group:
            name, sep, paths = item.partition('=')
            if not sep:
                raise DSImportError('--group expects NAME=PATH[,PATH...]')
            for p in paths.split(','):
                o['groups'][p.strip('/')] = name
    if args.dut:
        o['dut'] = args.dut
    if args.port:
        o['port'] = list(args.port)
    if args.port2:
        o['port2'] = list(args.port2) if args.port2 != ['none'] else None
    if args.common:
        o['common'] = [] if args.common == ['none'] else list(args.common)
    if args.sweep_code:
        o['sweep'] = OrderedDict()
        for item in args.sweep_code:
            name, sep, vals = item.partition('=')
            o['sweep'][name] = parse_values(vals) if sep else None
    if args.fix:
        o['fix'] = {}
        for item in args.fix:
            name, sep, val = item.partition('=')
            if not sep:
                raise DSImportError('--fix expects NAME=VALUE')
            o['fix'][name] = parse_values(val)[0]
    if args.track:
        o['track'] = True
    from .model import number as num
    if args.start:
        o['start'] = num(args.start)
    if args.stop:
        o['stop'] = num(args.stop)
    if args.points:
        o['points'] = int(args.points)
    if args.no_refine:
        o['refine'] = False
    if args.f_ref is not None:
        o['f_ref'] = args.f_ref
    if args.f_eval:
        o['f_eval'] = args.f_eval
    if args.no_merge:
        o['merge_shorts'] = False
    return o


def import_design(source, options=None, workspace=None, cds_lib=None, generate=True, log=None, folder=None,
                  remember=True, renetlist=False):
    """Resolve a source (list of 1-2 items), parse it and return a Design (remembered choices applied).

    LIB CELL without a Maestro netlist (or with renetlist=True) is netlisted read-only by a Virtuoso batch job."""
    log = log or (lambda m: None)
    path, info = find_source(source, workspace, cds_lib)
    if renetlist and len(source) == 2:
        path = None
    if path is None:
        if not generate:
            raise DSImportError('no netlist found for %s/%s (looked in %s)' % (info['lib'], info['cell'],
                                                                              ', '.join(info['results_roots']) or 'nothing'))
        if not workspace:
            raise DSImportError('no Maestro netlist of %s/%s found and no workspace (cds.lib) to netlist it' % tuple(source))
        folder = folder or safe_dir(os.path.dirname(choices_dir()), 'netlist', source[0], source[1],
                                    time.strftime('%Y%m%d-%H%M%S'))
        path = generate_netlist(source[0], source[1], workspace, os.path.abspath(folder), log)
        info['netlist'] = path
        info['generated'] = True
    log('Netlist: %s' % path)
    net = load_netlist(path)
    if remember and options is None:
        probe = Design(net, {}, info)
        saved = load_choices(probe)
        if saved:
            try:
                d = Design(net, saved, info)
                d.notes.append('remembered choices applied (%s)' % saved.get('saved', ''))
                return d
            except DSImportError as ex:
                probe.warnings.append('remembered choices ignored: %s' % ex)
        return probe
    return Design(net, options or {}, info)


def run_headless(argv, log=None, stop=None, extra=None):
    """Run caplab.headless with argv (in-process); returns its exit code."""
    from . import headless
    argv = list(argv) + list(extra or [])
    return headless.run(argv, log=log, stop=stop)


def _points_arg(text):
    from .headless import points_arg
    return points_arg(text)


def _parser():
    p = argparse.ArgumentParser(prog='tank-scan-lab.sh --ds-import', description='Tank scan of a VCO Design Studio design '
                                '(netlist, Maestro results directory, or testbench LIB CELL).')
    p.add_argument('--ds-import', nargs='+', metavar='SOURCE', required=True,
                   help='netlist file | results directory | LIB CELL')
    p.add_argument('--select', action='append', metavar='ROLE=PATH',
                   help='role of a module (inductor, array, gm, load, ignore); PATH is relative to the DUT, e.g. '
                        'gm=Active_TOP/GM; ancestors of PATH are inlined')
    p.add_argument('--expand', action='append', metavar='PATH', help='inline this subckt instance (its children become modules)')
    p.add_argument('--keep', action='append', metavar='PATH', help='keep this instance as one module (do not inline)')
    p.add_argument('--group', action='append', metavar='NAME=PATH[,PATH]', help='put modules into one named module')
    p.add_argument('--dut', help='DUT instance name in the testbench (default: auto)')
    p.add_argument('--port', nargs=2, metavar=('P', 'N'), help='tank nets (default: gm drains)')
    p.add_argument('--port2', nargs='+', metavar='NET', help='P2 N2 (default: gm gates when they are not on P/N); "none" disables')
    p.add_argument('--common', nargs='+', metavar='NET', help='common nodes (default: gm sources not at AC ground); "none" disables')
    p.add_argument('--sweep', dest='sweep_code', action='append', metavar='PARAM[=RANGE]',
                   help='code parameter to sweep (default: the main code over its full range), e.g. MAIN_CODE or AUX_CODE=0:7')
    p.add_argument('--fix', action='append', metavar='PARAM=VALUE', help='set a parameter for every point')
    p.add_argument('--track', action='store_true', help='step several --sweep parameters together (same index)')
    p.add_argument('--start')
    p.add_argument('--stop')
    p.add_argument('--points', type=_points_arg, help='frequency points (>= 2)')
    p.add_argument('--no-refine', action='store_true')
    p.add_argument('--f-ref', help='gm reference frequency (default 10M; empty disables)')
    p.add_argument('--f-eval', help='evaluate at this frequency instead of Im Z = 0')
    p.add_argument('--no-merge', action='store_true', help='keep zero-volt shorts as elements')
    p.add_argument('--path-map', action='append', metavar='OLD=NEW', help='rewrite include paths (other machine / moved run)')
    p.add_argument('--workspace', help='Virtuoso workspace with cds.lib (LIB CELL sources; default: $CAPLAB_WORKSPACE, '
                                       'the current directory, the configured default)')
    p.add_argument('--no-generate', action='store_true', help='LIB CELL: do not netlist with Virtuoso when no netlist exists')
    p.add_argument('--renetlist', action='store_true', help='LIB CELL: netlist with Virtuoso now even if a Maestro netlist exists')
    p.add_argument('--fresh', action='store_true', help='ignore remembered choices of this design')
    p.add_argument('--out', help='output directory (default .work/ds_import/runs/<dut>_<time>)')
    p.add_argument('--dry-run', action='store_true', help='print the detected plan and write the netlists; no simulation')
    p.add_argument('--json', action='store_true', help='print the plan as JSON')
    p.add_argument('--spectre', default='auto')
    p.add_argument('--env-script', default='auto')
    p.add_argument('--lock-prefix', default='auto')
    p.add_argument('--tank', action='store_true', help=argparse.SUPPRESS)
    return p


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        options = options_from_args(args)
        workspace = args.workspace or default_workspace()
        explicit = bool(options)
        design = import_design(args.ds_import, options if (explicit or args.fresh) else None, workspace=workspace,
                               generate=not args.no_generate, log=lambda m: print(m, file=sys.stderr),
                               remember=not args.fresh, renetlist=args.renetlist,
                               folder=os.path.join(os.path.abspath(args.out), 'netlist') if args.out else None)
        if explicit and not args.fresh:
            saved = load_choices(design) or {}
            # explicit options win; remembered ones fill the rest
            merged = dict(saved)
            merged.update(options)
            if saved:
                design = Design(design.net, merged, design.source)
        out = os.path.abspath(args.out) if args.out else default_run_dir(design)
        path_map = [tuple(x.split('=', 1)) for x in (args.path_map or []) if '=' in x]
        argv_h, plan = write_inputs(design, out, path_map)
        if args.json:
            print(json.dumps(plan, indent=1, default=str))
        else:
            print(format_plan(plan))
        print('inputs: %s' % out)
        save_choices(design, design.options)
        if args.dry_run:
            argv_h = argv_h + ['--dry-run']
        argv_h += ['--spectre', args.spectre, '--env-script', args.env_script, '--lock-prefix', args.lock_prefix]
        print('headless: tank-scan-lab.sh ' + ' '.join(shlex.quote(a) for a in argv_h), file=sys.stderr)
        rc = run_headless(argv_h, log=lambda m: print(m))
        return rc
    except DSImportError as ex:
        print('error: %s' % ex, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())

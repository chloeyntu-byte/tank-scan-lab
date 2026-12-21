"""Netlist-level headless tank scan (no Virtuoso, no Maestro, no display).

    tank-scan-lab.sh --headless --netlist circuit.scs --tb tb.scs --subckt TOP --port P N [--port2 P2 N2]
                     [--common S ...] --roles roles.json --code-param MAIN_CODE[,AUX_CODE] --codes 0:15 --out DIR
                     [--start 1G --stop 10G --points 121 --sweep log] [--lock-prefix "mylock {resource} --"]

The DUT is the subckt TOP of the netlist; the testbench supplies models, bias, codes and one instance of TOP.
Every top-level element of TOP belongs to one module (mutual_inductor clusters are merged automatically;
roles.json can group more elements and assign roles).  Each module gets a 0 V series probe on every net it
shares with another module, a port or the outside world (nets held at AC ground are skipped).  The port nets
get Tank Scan Lab's fixture (ideal dcblock + 50 ohm to ground each) and independent 1 A excitations: P->N and
into P, with port 2 also P2->N2 and into P2, and 1 A into every --common net (e.g. the tail / common-source
node of a tail-current core; fixture currents are removed, so these nets stay open).  All codes run in one Spectre process (``alter``); the port Y
matrix is solved from the same excitations, so no SP analysis is needed.  A second process adds dense points
around every f0 (Refine sweep at each f0).  Results use the public schema of caplab.tank_scan (API_VERSION).

roles.json: {"modules": {"XFMR": ["L*", "K*", "RS*", "RP*"], "CORE": ["MP", "MN"]},
             "roles": {"XFMR": "inductor", "CORE": "gm", "ICTS": "array", "C0": "load"}, "common": ["S"]}
Names in "modules" may use shell wildcards; an element not listed is its own module.  Default roles: a
module with an inductor or mutual inductor is 'inductor', anything else 'load'.
"""
import argparse
import fnmatch
import gzip
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

from . import tank_scan
from .linalg import solve
from .loss_native import state_layout
from .spectrum import refinement_points

GROUND = {'0', 'gnd!'}
PORT_LABELS = ('CAL_P', 'CAL_N', 'CAL_P2', 'CAL_N2')
ANALYSES = ('dc', 'ac', 'hb', 'hbnoise', 'hbac', 'hbsp', 'tran', 'sp', 'noise', 'pss', 'pnoise', 'pac', 'pxf', 'psp',
            'xf', 'stb', 'info', 'sweep', 'montecarlo', 'alter', 'altergroup', 'qpss', 'envlp')
MODE_GAIN4 = {0: '(1-TSL_MODE)*(2-TSL_MODE)*(3-TSL_MODE)/6', 1: 'TSL_MODE*(2-TSL_MODE)*(3-TSL_MODE)/2',
              2: 'TSL_MODE*(TSL_MODE-1)*(3-TSL_MODE)/2', 3: 'TSL_MODE*(TSL_MODE-1)*(TSL_MODE-2)/6'}
MODE_GAIN2 = {0: '1-TSL_MODE', 1: 'TSL_MODE'}


def mode_gain(m, n):
    """Indicator polynomial of excitation m among n (Lagrange; exactly 1 at TSL_MODE=m, 0 at the others)."""
    if n == 2:
        return MODE_GAIN2[m]
    if n == 4:
        return MODE_GAIN4[m]
    others = [j for j in range(n) if j != m]
    denom = 1
    for j in others:
        denom *= m - j
    return '*'.join('(TSL_MODE-%d)' % j for j in others) + '/(%d.0)' % denom


def common_nets(args, spec=None):
    """Extra measurement nets ("common nodes", e.g. a tail/common-source node): --common or roles.json "common"."""
    nets = list(getattr(args, 'common', None) or []) or list((spec or {}).get('common') or [])
    return nets


def net_count(args, spec=None):
    return (4 if args.port2 else 2) + len(common_nets(args, spec))


class HeadlessError(RuntimeError):
    pass


# ------------------------------------------------------------------------------------------------ netlist

def join_lines(text):
    out, buf = [], ''
    for line in text.splitlines():
        if line.rstrip().endswith('\\'):
            buf += line.rstrip()[:-1] + ' '
            continue
        out.append(buf + line)
        buf = ''
    if buf:
        out.append(buf)
    return out


def find_subckt(lines, name):
    start = next((i for i, l in enumerate(lines) if re.match(r'^\s*(inline\s+)?subckt\s+%s\b' % re.escape(name), l)), None)
    if start is None:
        raise HeadlessError('subckt %s not found in the netlist' % name)
    end = next((i for i in range(start + 1, len(lines)) if re.match(r'^\s*ends\b', lines[i])), None)
    if end is None:
        raise HeadlessError('subckt %s has no ends' % name)
    pins = re.sub(r'^\s*(inline\s+)?subckt\s+\S+', '', lines[start]).replace('(', ' ').replace(')', ' ').split()
    return start, end, pins


def parse_elements(lines, start, end):
    elems = []
    for i in range(start + 1, end):
        s = lines[i].strip()
        if not s or s.startswith('//') or s.startswith('*') or re.match(r'^(parameters|model|ic|nodeset|save)\b', s):
            continue
        m = re.match(r'^(\S+)\s+\(([^)]*)\)\s+(\S+)(.*)$', s)
        if m:
            elems.append({'line': i, 'name': m.group(1), 'nodes': m.group(2).split(), 'master': m.group(3), 'rest': m.group(4)})
            continue
        m = re.match(r'^(\S+)\s+mutual_inductor\b(.*)$', s)
        if m:
            kv = dict(re.findall(r'(\w+)=(\S+)', m.group(2)))
            elems.append({'line': i, 'name': m.group(1), 'nodes': [], 'master': 'mutual_inductor', 'rest': m.group(2),
                          'ind': [kv.get('ind1'), kv.get('ind2')]})
            continue
        raise HeadlessError('unparsed line in subckt (use "name (nodes) master params"): %s' % s)
    return elems


def ac_ground_nodes(tb_lines):
    out = set(GROUND)
    for line in tb_lines:
        m = re.match(r'^\s*\S+\s+\((\S+)\s+(\S+)\)\s+vsource\b(.*)$', line)
        if m and m.group(2) in GROUND and not re.search(r'\b(mag|acm|ac)\s*=', m.group(3)):
            out.add(m.group(1))
    return out


def modules_of(elems, spec):
    """element name -> module label."""
    label = {}
    for mod, patterns in (spec.get('modules') or {}).items():
        for e in elems:
            if any(fnmatch.fnmatchcase(e['name'], p) for p in patterns):
                if e['name'] in label and label[e['name']] != mod:
                    raise HeadlessError('element %s is listed in two modules' % e['name'])
                label[e['name']] = mod
    # mutual_inductor clusters stay together (in the user's module if any member is listed)
    parent = {}

    def root(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    names = {e['name'] for e in elems}
    for e in elems:
        if e['master'] == 'mutual_inductor':
            for ind in e['ind']:
                if ind in names:
                    parent[root(ind)] = root(e['name'])
    clusters = {}
    for n in list(parent):
        clusters.setdefault(root(n), []).append(n)
    for members in clusters.values():
        given = {label[m] for m in members if m in label}
        if len(given) > 1:
            raise HeadlessError('coupled elements %s are in different modules' % ', '.join(sorted(members)))
        mod = given.pop() if given else 'Coupled: ' + ', '.join(sorted(m for m in members if not m.startswith('K')) or sorted(members))
        for m in members:
            label[m] = mod
    for e in elems:
        label.setdefault(e['name'], e['name'])
    return label


def default_role(members, elems_by_name):
    if any(elems_by_name[m]['master'] in ('inductor', 'mutual_inductor') for m in members):
        return 'inductor'
    return 'load'


# ------------------------------------------------------------------------------------------------ build

def build(args, spec):
    net_text = open(args.netlist).read()
    lines = join_lines(net_text)
    start, end, pins = find_subckt(lines, args.subckt)
    elems = parse_elements(lines, start, end)
    if not elems:
        raise HeadlessError('subckt %s has no elements' % args.subckt)
    tb_lines = join_lines(open(args.tb).read())
    inst = None
    for l in tb_lines:
        m = re.match(r'^\s*(\S+)\s+\(([^)]*)\)\s+%s\b' % re.escape(args.subckt), l)
        if m:
            inst = (m.group(1), m.group(2).split())
            break
    if inst is None:
        raise HeadlessError('the testbench has no instance of %s' % args.subckt)
    if len(inst[1]) != len(pins):
        raise HeadlessError('instance %s connects %d nodes, subckt has %d pins' % (inst[0], len(inst[1]), len(pins)))
    pin_node = dict(zip(pins, inst[1]))
    acg = ac_ground_nodes(tb_lines)
    common = common_nets(args, spec)
    port_nets = list(args.port) + (list(args.port2) if args.port2 else []) + common
    labels = list(PORT_LABELS[:4 if args.port2 else 2]) + ['CAL_X%d' % (k + 1) for k in range(len(common))]
    if len(set(common)) != len(common) or set(common) & set(port_nets[:len(port_nets) - len(common)]):
        raise HeadlessError('a --common net is repeated or is also a port net')
    all_nets = {n for e in elems for n in e['nodes']}
    for n in port_nets:
        if n not in all_nets:
            raise HeadlessError('port or common net %s is not used inside %s' % (n, args.subckt))
    label = modules_of(elems, spec)
    byname = {e['name']: e for e in elems}
    members = {}
    for e in elems:
        members.setdefault(label[e['name']], []).append(e['name'])
    roles = {}
    for mod, ms in members.items():
        role = (spec.get('roles') or {}).get(mod)
        if role is None:
            given = {(spec.get('roles') or {}).get(m) for m in ms} - {None}
            role = given.pop() if len(given) == 1 else default_role(ms, byname)
        if role not in tank_scan.ROLES:
            raise HeadlessError('unknown role %s for %s' % (role, mod))
        roles[mod] = role

    def is_ground(net):
        return net in GROUND or (net in pin_node and pin_node[net] in acg)
    touch = {}
    for e in elems:
        for n in e['nodes']:
            touch.setdefault(n, set()).add(label[e['name']])
    for n in port_nets:
        if is_ground(n):
            raise HeadlessError('measurement net %s is at AC ground in the testbench' % n)
    boundary = {n for n, mods in touch.items() if not is_ground(n) and (len(mods) > 1 or n in port_nets or n in pins)}
    probes, new_lines, k = [], list(lines), 0
    rename = {}
    for mod in sorted(members):
        for n in sorted({x for m in members[mod] for x in byname[m]['nodes']} & boundary):
            node = '%s__TSL%d' % (n, k)
            rename[(mod, n)] = node
            probes.append({'instance': mod, 'pin': n, 'net': labels[port_nets.index(n)] if n in port_nets else n,
                           'name': 'TSLP%d' % k, 'node': n})
            k += 1
    for e in elems:
        if not e['nodes']:
            continue
        mod = label[e['name']]
        nodes = [rename.get((mod, n), n) for n in e['nodes']]
        new_lines[e['line']] = '%s (%s) %s%s' % (e['name'], ' '.join(nodes), e['master'], e['rest'])
    add = ['// --- Tank Scan Lab headless probes and port fixture ---']
    add += ['%s (%s %s) vsource dc=0 type=dc' % (p['name'], p['node'], rename[(p['instance'], p['node'])]) for p in probes]
    nmodes = len(port_nets)
    for lab, n in zip(labels, port_nets):
        # ideal DC block (an AC short), as in the native fixture; a huge capacitor would cost precision
        add += ['TSLC_%s (TSLF_%s %s) dcblock c=1u' % (lab, lab, n), 'TSLR_%s (TSLF_%s 0) resistor r=50' % (lab, lab)]
    add += ['TSLI0 (%s %s) isource dc=0 type=dc mag=%s' % (port_nets[1], port_nets[0], mode_gain(0, nmodes)),
            'TSLI1 (0 %s) isource dc=0 type=dc mag=%s' % (port_nets[0], mode_gain(1, nmodes))]
    if args.port2:
        add += ['TSLI2 (%s %s) isource dc=0 type=dc mag=%s' % (port_nets[3], port_nets[2], mode_gain(2, nmodes)),
                'TSLI3 (0 %s) isource dc=0 type=dc mag=%s' % (port_nets[2], mode_gain(3, nmodes))]
    base = 4 if args.port2 else 2
    for k, n in enumerate(common):
        # one more excitation per common node: 1 A into the node (fixture currents are removed later,
        # so the node is effectively open, as in the original circuit)
        add += ['TSLIX%d (0 %s) isource dc=0 type=dc mag=%s' % (k + 1, n, mode_gain(base + k, nmodes))]
    new_lines[end:end] = add
    plan = {'probes': [{'instance': p['instance'], 'pin': p['pin'], 'net': p['net']} for p in probes],
            'port_fixture': 'ground_50ohm_each', 'port2': bool(args.port2),
            'extra_nets': labels[base:],
            'instances': [{'id': m, 'kind': 'netlist', 'cell': ','.join(members[m])} for m in sorted(members)]}
    return {'circuit': '\n'.join(new_lines) + '\n', 'tb_lines': tb_lines, 'inst': inst[0], 'probes': probes,
            'plan': plan, 'roles': roles, 'members': members, 'port_nets': port_nets, 'common': common,
            'labels': labels}


def tb_text(args, model, freqs_by_run, codes):
    """Testbench without its analyses/saves, with our include, mode parameter, alters and AC analyses."""
    tbdir = os.path.dirname(os.path.abspath(args.tb))
    netlist = os.path.abspath(args.netlist)
    out, included = [], False
    for l in model['tb_lines']:
        s = l.strip()
        m = re.match(r'^include\s+"([^"]+)"(.*)$', s)
        if m:
            path = m.group(1) if os.path.isabs(m.group(1)) else os.path.normpath(os.path.join(tbdir, m.group(1)))
            if path == netlist:
                out.append('include "tsl_circuit.scs"')
                included = True
            else:
                out.append('include "%s"%s' % (path, m.group(2)))
            continue
        if re.match(r'^(save|ic|nodeset)\b', s):
            continue
        m = re.match(r'^(\S+)\s+(\([^)]*\)\s+)?(\w+)\b', s)
        if m and m.group(3) in ANALYSES:
            continue
        out.append(l)
    if not included:
        # Spectre takes the first line of the top file as a title: never put the include there
        out.insert(1 if out and (out[0].startswith('simulator') or out[0].lstrip().startswith(('//', '*'))) else 0,
                   'include "tsl_circuit.scs"')
    out.append('parameters TSL_MODE=0')
    modes = len(model['port_nets'])
    for ci, code in enumerate(codes):
        for name, value in code.items():
            out.append('tslc%d_%s alter param=%s value=%s' % (ci, name, name, value))
        for mode in range(modes):
            out.append('tslm%d_%d alter param=TSL_MODE value=%d' % (ci, mode, mode))
            out.append('ac_%d_%d ac values=[%s]' % (ci, mode, ' '.join('%.12g' % f for f in freqs_by_run)))
    nets = sorted({p['node'] for p in model['probes']} | set(model['port_nets']))
    saves = ['%s.%s' % (model['inst'], n) for n in nets] + ['%s.%s:p' % (model['inst'], p['name']) for p in model['probes']]
    out.append('save ' + ' '.join(saves))
    return '\n'.join(out) + '\n'


# ------------------------------------------------------------------------------------------------ run / read

# Environment variables naming a Cadence environment script, used when Spectre is not usable from PATH
# (first one set wins).  CAPLAB_CADENCE_ENV is the same script the Virtuoso launcher sources.
ENV_SCRIPT_VARIABLES = ('CAPLAB_SPECTRE_ENV', 'CAPLAB_CADENCE_ENV')


def auto_lock_prefix(resource):
    """Optional user lock wrapper from CAPLAB_LOCK_PREFIX, else ''.

    CAPLAB_LOCK_PREFIX is a command prefix such as "mylock {resource} --"; "{resource}" is replaced by the
    resource name ("sim:slots" for Spectre runs, "lib:<LIB>" for Virtuoso netlisting jobs).
    """
    template = os.environ.get('CAPLAB_LOCK_PREFIX', '').strip()
    if not template:
        return ''
    return template.replace('{resource}', resource)


def resolve_environment(args):
    """Fill args.spectre / env_script / lock_prefix when they are 'auto' (the default).

    Spectre: CAPLAB_SPECTRE, else `spectre` on PATH.  Environment script: CAPLAB_SPECTRE_ENV, else none
    when Spectre is on PATH and a Cadence license variable is set, else CAPLAB_CADENCE_ENV when it names
    an existing file (expected to put Spectre on PATH).  Lock: CAPLAB_LOCK_PREFIX with "{resource}" set to
    "sim:slots", else none.  'none' (or '') disables an item.  Returns a description.
    """
    notes = []
    if getattr(args, 'env_script', None) in (None, 'auto'):
        env = os.environ.get('CAPLAB_SPECTRE_ENV')
        licensed = any(os.environ.get(k) for k in ('CDS_LIC_FILE', 'LM_LICENSE_FILE', 'CDS_LIC_ONLY'))
        if not env and not (shutil.which('spectre') and licensed):
            env = next((os.path.expanduser(os.environ[v]) for v in ENV_SCRIPT_VARIABLES[1:]
                        if os.environ.get(v) and os.path.isfile(os.path.expanduser(os.environ[v]))), None)
        args.env_script = env
    elif args.env_script in ('none', ''):
        args.env_script = None
    if getattr(args, 'spectre', None) in (None, 'auto'):
        args.spectre = os.environ.get('CAPLAB_SPECTRE') or 'spectre'
        if not args.env_script and not shutil.which(args.spectre):
            raise HeadlessError('Spectre not found: put it on PATH, set CAPLAB_SPECTRE / CAPLAB_SPECTRE_ENV, or give '
                                '--spectre / --env-script')
    if getattr(args, 'lock_prefix', None) in (None, 'auto'):
        args.lock_prefix = auto_lock_prefix('sim:slots')
    elif args.lock_prefix == 'none':
        args.lock_prefix = ''
    else:
        args.lock_prefix = args.lock_prefix.replace('{resource}', 'sim:slots')
    notes.append('spectre=%s' % args.spectre)
    notes.append('env=%s' % (args.env_script or 'inherited'))
    notes.append('lock=%s' % (args.lock_prefix or 'none'))
    return ', '.join(notes)


def spectre_command(spectre):
    """--spectre / CAPLAB_SPECTRE as a shell-safe word list: a command with options ("spectre +aps") keeps
    its words, every word is quoted, so shell syntax in the value is never executed.  An existing file
    (a path with spaces) is one word."""
    if os.path.isfile(str(spectre)):
        return shlex.quote(str(spectre))
    try:
        words = shlex.split(str(spectre))
    except ValueError as ex:
        raise HeadlessError('bad Spectre command %r: %s' % (spectre, ex))
    if not words:
        raise HeadlessError('empty Spectre command')
    return ' '.join(shlex.quote(w) for w in words)


def points_arg(text):
    """argparse type of --points: an integer >= 2 (a sweep needs both ends)."""
    try:
        n = int(str(text).strip())
    except ValueError:
        raise argparse.ArgumentTypeError('--points expects an integer >= 2, got %r' % (text,))
    if n < 2:
        raise argparse.ArgumentTypeError('--points must be at least 2 (got %d)' % n)
    return n


def run_spectre(args, folder, text, circuit):
    os.makedirs(folder, exist_ok=True)
    open(os.path.join(folder, 'tsl_circuit.scs'), 'w').write(circuit)
    open(os.path.join(folder, 'tsl.scs'), 'w').write(text)
    env = args.env_script or os.environ.get('CAPLAB_SPECTRE_ENV')
    if env == 'auto':
        env = None
    cmd = ('source %s >/dev/null 2>&1; ' % shlex.quote(env) if env else '') + \
          'cd %s && %s -64 +escchars -format nutascii -raw tsl.raw tsl.scs > spectre.log 2>&1' % (
              shlex.quote(folder), spectre_command(args.spectre))
    full = shlex.split(args.lock_prefix or '') + ['bash', '-c', cmd]
    t0 = time.time()
    stop = getattr(args, 'stop_event', None)
    proc = subprocess.Popen(full, start_new_session=True)
    while True:
        try:
            rc = proc.wait(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            if stop is not None and stop.is_set():
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                proc.wait()
                raise HeadlessError('stopped by the user')
    log = open(os.path.join(folder, 'spectre.log'), errors='replace').read()
    if rc or not re.search(r'completes with 0 errors', log):
        tail = [l for l in log.splitlines() if 'ERROR' in l or 'FATAL' in l][-3:]
        raise HeadlessError('Spectre failed in %s: %s' % (folder, ' | '.join(tail) or 'see spectre.log'))
    return time.time() - t0


def read_nutascii(path):
    """nutascii raw file -> {analysis name: [(freq, {signal: complex})]} (full double precision;
    psfascii keeps only six digits, too few where large tank currents cancel)."""
    plots, name, names, rows, cur, nvars = {}, None, [], None, None, 0
    reading = False
    with open(path, errors='replace') as stream:
        for line in stream:
            if line.startswith('Plotname:'):
                m = re.search(r"`([^']+)'", line)
                name = m.group(1) if m else line.split(':', 1)[1].strip()
                names, reading, rows = [], False, plots.setdefault(name, [])
                continue
            if line.startswith('No. Variables:'):
                nvars = int(line.split(':')[1])
                continue
            if line.startswith('Variables:'):
                parts = line.split('\t')
                names = [parts[2]] if len(parts) > 2 else []
                continue
            if names and not reading and line.startswith('\t\t'):
                names.append(line.strip().split('\t')[1])
                continue
            if line.startswith('Values:'):
                reading, cur = True, None
                continue
            if reading and line.strip():
                fields = line.strip().split('\t')
                re_im = fields[-1].split(',')
                value = complex(float(re_im[0]), float(re_im[1]) if len(re_im) > 1 else 0.0)
                if len(fields) == 2 and not line.startswith('\t'):
                    cur = {'__freq': value.real, '__k': 0}
                    rows.append(cur)
                    continue
                cur['__k'] += 1
                cur[names[cur['__k']]] = value
    return {k: [(r['__freq'], {n: v for n, v in r.items() if not n.startswith('__')}) for r in rows]
            for k, rows in plots.items()}


def read_ac(path):
    """psfascii AC file -> [(freq, {signal: complex})]."""
    out, cur, section = [], None, None
    for line in open(path, errors='replace'):
        s = line.strip()
        if s in ('HEADER', 'TYPE', 'SWEEP', 'TRACE', 'VALUE', 'END'):
            section = s
            continue
        if section != 'VALUE':
            continue
        m = re.match(r'^"freq"\s+([-+\d.eE]+)', s)
        if m:
            cur = {}
            out.append((float(m.group(1)), cur))
            continue
        m = re.match(r'^"([^"]+)"\s+\(([-+\d.eE]+)\s+([-+\d.eE]+)\)', s)
        if m and cur is not None:
            cur[m.group(1)] = complex(float(m.group(2)), float(m.group(3)))
    return out


def collect(args, model, folder, ncodes):
    """Per code: {freq: [state dicts per mode]} from the AC results of one run."""
    modes = len(model['port_nets'])
    inst = model['inst']
    data = {}
    plots = read_nutascii(os.path.join(folder, 'tsl.raw'))
    for ci in range(ncodes):
        for mode in range(modes):
            key = 'ac_%d_%d' % (ci, mode)
            if key not in plots:
                raise HeadlessError('missing AC result %s in %s' % (key, folder))
            path = key
            for f, sig in plots[key]:
                v = [sig.get('%s.%s' % (inst, n)) for n in model['port_nets']]
                pins = {}
                for idx, p in enumerate(model['probes']):
                    vv, ii = sig.get('%s.%s' % (inst, p['node'])), sig.get('%s.%s:p' % (inst, p['name']))
                    if vv is None or ii is None:
                        raise HeadlessError('missing saved signal for probe %s' % p['name'])
                    pins[str(idx)] = [vv.real, vv.imag, ii.real, ii.imag]
                if any(x is None for x in v):
                    raise HeadlessError('missing port voltage in %s' % path)
                data.setdefault(ci, {}).setdefault(f, [None] * modes)[mode] = (v, pins)
    return data


def samples_for(args, states, identity, n_extra=0):
    """(spectrum rows, module-current rows) of one code from its per-frequency states.

    States are over the measurement nets P, N, [P2, N2], X1..Xk (n_extra common nodes).  Spectrum
    Y11..Y22 is port 1 with port 2 and the common nodes open; with port 2 the X keys are the 4x4 with
    the common nodes open; with common nodes the full n x n Y is stored as Y_full / Y_full_nets.
    """
    from .decomposition import decompose
    from .linalg import kron_reduce
    from .twoport import row_fields
    spectrum, loss = [], []
    base = 4 if args.port2 else 2
    n = base + n_extra
    layout = state_layout(bool(args.port2), n_extra)
    nets = ['CAL_P', 'CAL_N'] + (['CAL_P2', 'CAL_N2'] if args.port2 else []) + ['CAL_X%d' % (k + 1) for k in range(n_extra)]
    for f in sorted(states):
        st = states[f]
        if len(st) != n or any(s is None for s in st):
            raise HeadlessError('incomplete excitations at %.6g Hz' % f)
        item = {'frequency_Hz': f}
        for (keys, key3, src), (v, pins) in zip(layout, st):
            item[keys[0]] = [v[0].real, v[0].imag, v[1].real, v[1].imag]
            if args.port2:
                item[keys[1]] = [v[2].real, v[2].imag, v[3].real, v[3].imag]
            if n_extra:
                item[key3] = [x for z in v[base:n] for x in (z.real, z.imag)]
            item[keys[2]] = pins
        loss.append(item)
        # DUT admittance at the measurement nets: J_k = s_k - V_k / 50 = Y V_k  ->  Y^T = solve(V^T, J^T)
        vt = [list(st[k][0][:n]) for k in range(n)]
        jt = [[layout[k][2][i] - st[k][0][i] / 50.0 for i in range(n)] for k in range(n)]
        yt = solve(vt, jt)
        if yt is None:
            raise HeadlessError('port admittance is not identified at %.6g Hz' % f)
        y = [[yt[j][i] for j in range(n)] for i in range(n)]
        row = dict(identity, frequency_Hz=f)
        y4 = kron_reduce(y, list(range(base))) if n_extra else y
        if y4 is None:
            raise HeadlessError('common nodes have no admittance to the circuit at %.6g Hz' % f)
        if args.port2:
            row.update(row_fields(y4))
        else:
            for (i, j), ij in zip(((0, 0), (0, 1), (1, 0), (1, 1)), ('11', '12', '21', '22')):
                row['Y%s_G_S' % ij], row['Y%s_B_S' % ij] = y4[i][j].real, y4[i][j].imag
        if n_extra:
            row['Y_full'] = [[y[i][j].real, y[i][j].imag] for i in range(n) for j in range(n)]
            row['Y_full_nets'] = nets
        split = decompose(*([complex(row['Y%s_G_S' % ij], row['Y%s_B_S' % ij]) for ij in ('11', '12', '21', '22')] + [f]))
        total = split.get('total') or {}
        row['G_S'], row['B_S'] = total.get('G_S'), total.get('B_S')
        spectrum.append(row)
    return spectrum, loss


# ------------------------------------------------------------------------------------------------ main

def parse_codes(args):
    if args.code_sets:
        codes = json.load(open(args.code_sets))
        if not isinstance(codes, list) or not all(isinstance(c, dict) for c in codes):
            raise HeadlessError('--code-sets must be a JSON list of {parameter: value}')
        return codes
    if not args.code_param:
        return [{}]
    values = []
    for part in args.codes.split(','):
        if ':' in part:
            a, b = part.split(':')
            values += list(range(int(a), int(b) + 1))
        elif part.strip():
            values.append(float(part) if '.' in part else int(part))
    names = [x.strip() for x in args.code_param.split(',') if x.strip()]
    # several names (MAIN_CODE,AUX_CODE): every listed parameter takes the same code value per point
    return [{name: v for name in names} for v in values]


def grid(args):
    from .model import number
    a, b, n = number(args.start), number(args.stop), int(args.points)
    if args.sweep == 'log':
        g = [a * (b / a) ** (k / (n - 1)) for k in range(n)]
    else:
        g = [a + (b - a) * k / (n - 1) for k in range(n)]
    ref = number(args.f_ref) if args.f_ref else None
    return ([ref] if ref and ref < a else []) + g, a, b


def _parser():
    p = argparse.ArgumentParser(prog='tank-scan-lab.sh --headless', description=__doc__.split('\n')[0])
    p.add_argument('--headless', action='store_true')
    p.add_argument('--netlist', required=True)
    p.add_argument('--tb', required=True)
    p.add_argument('--subckt', required=True)
    p.add_argument('--port', nargs=2, required=True, metavar=('P', 'N'))
    p.add_argument('--port2', nargs=2, metavar=('P2', 'N2'))
    p.add_argument('--common', nargs='+', metavar='NET', help='extra measurement nets (common nodes, e.g. the '
                   'tail / common-source node of a tail-current core); also "common" in roles.json')
    p.add_argument('--roles', help='roles.json (modules and roles)')
    p.add_argument('--code-param', help='testbench parameter stepped per code; a comma list (MAIN_CODE,AUX_CODE) '
                                        'sets every listed parameter to the same value per point')
    p.add_argument('--codes', default='0', help='e.g. 0:15 or 0,3,7')
    p.add_argument('--code-sets', help='JSON list of {parameter: value} per point (instead of --code-param)')
    p.add_argument('--start', default='1G')
    p.add_argument('--stop', default='10G')
    p.add_argument('--points', default=121, type=points_arg, help='frequency points (>= 2)')
    p.add_argument('--sweep', choices=('log', 'linear'), default='log')
    p.add_argument('--f-ref', default='10M', help='low gm reference frequency (empty to disable)')
    p.add_argument('--no-refine', action='store_true', help='skip the second run around each f0')
    p.add_argument('--f-eval', help='evaluate at this frequency (Hz, e.g. 4.25G) instead of Im Z = 0')
    p.add_argument('--mode', choices=('auto', 'active', 'passive'), default='auto')
    p.add_argument('--out', required=True)
    p.add_argument('--spectre', default='auto', help='Spectre command (default auto: CAPLAB_SPECTRE or PATH)')
    p.add_argument('--env-script', default='auto', help='shell script sourced before Spectre (default auto: '
                   'CAPLAB_SPECTRE_ENV, none when Spectre is on PATH and licensed, else CAPLAB_CADENCE_ENV; none disables)')
    p.add_argument('--lock-prefix', default='auto', help='command prefix for the simulation lock (default auto: '
                   'CAPLAB_LOCK_PREFIX with {resource}=sim:slots, else none; none disables)')
    p.add_argument('--dry-run', action='store_true', help='write the netlists and plan, do not simulate')
    return p


def run(argv=None, log=None, stop=None):
    """In-process entry (Tank Scan Lab UI, --ds-import): parse argv, run, return the exit code.

    log(message) receives the progress lines (default: print); stop (threading.Event) cancels Spectre.
    """
    args = _parser().parse_args(argv)
    for key in ('netlist', 'tb', 'roles', 'code_sets', 'out'):
        if getattr(args, key):
            setattr(args, key, os.path.abspath(getattr(args, key)))
    if args.env_script not in (None, 'auto', 'none', ''):
        args.env_script = os.path.abspath(args.env_script)
    args.stop_event = stop
    args.log = log or (lambda message: print(message, flush=True))
    try:
        return _run(args)
    except HeadlessError as ex:
        args.log('error: %s' % ex)
        if log is None:
            sys.stderr.write('error: %s\n' % ex)
        return 2


def main(argv=None):
    return run(argv)


def _run(args):
    from .model import number
    log = getattr(args, 'log', None) or (lambda message: print(message, flush=True))
    spec = json.load(open(args.roles)) if args.roles else {}
    model = build(args, spec)
    codes = parse_codes(args)
    freqs, start, stop = grid(args)
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    mode = args.mode if args.mode != 'auto' else ('active' if 'gm' in model['roles'].values() else 'passive')
    manifest = {'api_version': tank_scan.API_VERSION, 'netlist': os.path.abspath(args.netlist), 'tb': os.path.abspath(args.tb),
                'subckt': args.subckt, 'ports': model['port_nets'], 'common': model['common'], 'mode': mode, 'roles': model['roles'],
                'modules': model['members'], 'codes': codes, 'grid': {'start': start, 'stop': stop, 'points': len(freqs)},
                'probes': len(model['probes']), 'runs': []}
    run1 = os.path.join(out, 'run1')
    text = tb_text(args, model, freqs, codes)
    if args.dry_run:
        os.makedirs(run1, exist_ok=True)
        open(os.path.join(run1, 'tsl_circuit.scs'), 'w').write(model['circuit'])
        open(os.path.join(run1, 'tsl.scs'), 'w').write(text)
        json.dump(dict(manifest, plan=model['plan']), open(os.path.join(out, 'manifest.json'), 'w'), indent=1)
        log(os.path.join(out, 'manifest.json'))
        return 0
    manifest['environment'] = resolve_environment(args)
    log('Spectre run 1: %d codes x %d excitations x %d frequencies (%s)' % (len(codes), len(model['port_nets']), len(freqs),
                                                                          manifest['environment']))
    manifest['runs'].append({'folder': run1, 'seconds': run_spectre(args, run1, text, model['circuit']), 'points': len(freqs)})
    log('run 1 done in %.1f s' % manifest['runs'][-1]['seconds'])
    data = collect(args, model, run1, len(codes))
    sweep_start = start if (args.f_ref and freqs[0] < start) else None
    f_eval = number(args.f_eval) if args.f_eval else None
    raw = {}

    def analyze_all():
        recs = []
        for ci, code in enumerate(codes):
            ident = dict({'code': ci}, **code)
            spectrum, loss = samples_for(args, data[ci], ident, len(model['common']))
            raw[ci] = (spectrum, loss)
            recs.append(tank_scan.analyze_samples(spectrum, loss, model['plan'], model['roles'], mode, sweep_start,
                                                  f_eval, identity=ident))
        return recs
    records = analyze_all()
    if not args.no_refine and f_eval is None:
        centers = [r['point']['f0_Hz'] for r in records if r['point'].get('f0_Hz')]
        have = set(freqs)
        extra = [f for f in refinement_points(centers, start, stop) if all(abs(f - g) > 1e-9 * f for g in have)]
        if extra:
            run2 = os.path.join(out, 'run2')
            text2 = tb_text(args, model, extra, codes)
            log('Spectre run 2 (refine at each f0): %d frequencies' % len(extra))
            manifest['runs'].append({'folder': run2, 'seconds': run_spectre(args, run2, text2, model['circuit']), 'points': len(extra)})
            log('run 2 done in %.1f s' % manifest['runs'][-1]['seconds'])
            more = collect(args, model, run2, len(codes))
            for ci in more:
                data[ci].update(more[ci])
            records = analyze_all()
    path = tank_scan.write_results(records, out)
    manifest['results'] = path
    # raw samples (spectrum + module currents per code) so the UI can re-analyze with other roles
    manifest['samples'] = write_samples(os.path.join(out, 'tank_scan_samples.json.gz'), raw, model, mode, sweep_start,
                                        args.f_ref if sweep_start else None)
    with open(os.path.join(out, 'manifest.json'), 'w') as stream:
        json.dump(dict(manifest, plan=model['plan']), stream, indent=1, default=str)
    ok = sum(1 for r in records if r['point'].get('available'))
    log('%d/%d points analyzed -> %s' % (ok, len(records), path))
    return 0 if ok else 1


SAMPLES_FORMAT = 'tank-scan-lab.samples/1'


def write_samples(path, raw, model, mode, sweep_start, f_ref):
    """gzip JSON: {'format', 'plan', 'roles', 'mode', 'sweep_start', 'points': [{'code', 'identity', 'spectrum', 'loss'}]}."""
    points = []
    for ci in sorted(raw):
        spectrum, loss = raw[ci]
        ident = {k: v for k, v in spectrum[0].items() if k == 'code' or not (k.startswith(('Y', 'X', 'G_', 'B_')) or k == 'frequency_Hz')} \
            if spectrum else {'code': ci}
        points.append({'code': ci, 'identity': ident, 'spectrum': spectrum, 'loss': loss})
    payload = {'format': SAMPLES_FORMAT, 'api_version': tank_scan.API_VERSION, 'plan': model['plan'], 'roles': model['roles'],
               'members': model['members'], 'mode': mode, 'sweep_start': sweep_start, 'f_ref': f_ref, 'points': points}
    with gzip.open(path, 'wt') as stream:
        json.dump(payload, stream, separators=(',', ':'))
    return path


def read_samples(path):
    with gzip.open(path, 'rt') as stream:
        return json.load(stream)


if __name__ == '__main__':
    sys.exit(main())

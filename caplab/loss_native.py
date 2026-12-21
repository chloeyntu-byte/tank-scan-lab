"""Native AC terminal-power accounting, with explicit completeness checks.

Voltage phasors are referenced to the simulation ground; current phasors are
positive INTO each module terminal. Include *all* electrical terminals,
including supplies, and group mutually coupled elements when individual net
power includes coupling transfer. Phasors must use the same AC excitation and
frequency. This module does not infer terminal currents from C/Q or SP data.
"""
import math


def _complex(value):
    z = complex(value)
    if not math.isfinite(z.real) or not math.isfinite(z.imag):
        raise ValueError('Terminal voltage and current must be finite.')
    return z


def terminal_power(terminals):
    """Average watts for peak AC phasors: 1/2 Re(sum(V * conj(I)))."""
    if not terminals:
        raise ValueError('All module terminal phasors are required.')
    return 0.5 * sum((_complex(t['voltage']) * _complex(t['current']).conjugate()).real
                     for t in terminals)


def loss_percentages(modules, input_power_W, complete=False, rel_tolerance=1e-5):
    """Account measured module powers against input power, or withhold shares.

    `modules` maps unique module/group names to complete terminal lists.
    `complete=True` asserts all dissipative paths and all module terminals are
    included. Active power generation and net transfer from coupled elements are
    not passive dissipative losses; negative module powers invalidate shares.
    """
    result = {'available': False, 'modules': {}, 'reason': ''}
    if not complete or not modules:
        result['reason'] = 'Complete native terminal-current data is unavailable.'
        return result
    power = float(input_power_W)
    if not math.isfinite(power) or power <= 0:
        result['reason'] = 'Input power is not positive and finite.'
        return result
    if not math.isfinite(rel_tolerance) or rel_tolerance < 0:
        raise ValueError('Invalid power balance tolerance.')
    powers = {name: terminal_power(terminals) for name, terminals in modules.items()}
    residual = power - sum(powers.values())
    result.update(input_power_W=power, residual_W=residual,
                  module_power_W=powers)
    if abs(residual) > power * rel_tolerance:
        result['reason'] = 'Terminal power does not balance input power.'
        return result
    if any(p < -power * rel_tolerance for p in powers.values()):
        result['reason'] = 'A module supplies power or transfers power through coupling; group it before assigning loss.'
        return result
    result.update(available=True, modules={name: 100.0 * max(0.0, p) / power for name, p in powers.items()},
                  reason='')
    return result


def _sq(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r') + '"'


def fixture_plan(project, cfg):
    """Plan private per-bit series probes; never modify the source schematic.

    Call `pin_label(plan, instance_id, master_pin_name)` instead of original
    label while placing project instances. Append `fixture_skill(plan)` after
    all modules have been placed. Each probe PLUS is the original net and its
    MINUS is the isolated module pin. Register drivers are not measured as DUT
    modules. Empty-pin coupling primitives are retained in the group metadata.
    """
    from .model import expand_pin
    probes, labels = [], {}
    for inst in project['instances']:
        if not inst.get('enabled', True):
            continue
        for pin in inst['symbol']['pins']:
            isolated = []
            for bit in expand_pin(pin['name']):
                index = len(probes)
                name = 'CAL_LS{}'.format(index)
                node = 'CAL_LN{}'.format(index)
                probes.append(dict(instance=inst['id'], pin=bit, name=name,
                                   node=node, net=cfg['nets'][inst['id'] + '.' + bit]))
                isolated.append(node)
            labels.setdefault(inst['id'], {})[pin['name']] = ','.join(isolated)
    return {'probes': probes, 'labels': labels,
            'instances': [inst for inst in project['instances'] if inst.get('enabled', True)],
            'port_fixture': 'ground_50ohm_each' if cfg.get('decomposition') else 'differential_50ohm',
            'port2': bool(cfg.get('port2') and cfg.get('decomposition'))}


# CAL_LOSS_MODE selects one native AC excitation per Maestro test.  With port 2 the
# four modes are: 0 P->N, 1 into P, 2 P2->N2, 3 into P2 (1 A peak each).  The
# indicator polynomials are exact for m in {0, 1, 2, 3}.
_MODE_GAIN = {0: '(1-CAL_LOSS_MODE)*(2-CAL_LOSS_MODE)*(3-CAL_LOSS_MODE)/6',
              1: 'CAL_LOSS_MODE*(2-CAL_LOSS_MODE)*(3-CAL_LOSS_MODE)/2',
              2: 'CAL_LOSS_MODE*(CAL_LOSS_MODE-1)*(3-CAL_LOSS_MODE)/2',
              3: 'CAL_LOSS_MODE*(CAL_LOSS_MODE-1)*(CAL_LOSS_MODE-2)/6'}
# Injection (into P, N, P2, N2) of each excitation, before the 50-ohm fixture currents.
SOURCES = {0: (1, -1, 0, 0), 1: (1, 0, 0, 0), 2: (0, 0, 1, -1), 3: (0, 0, 1, 0)}
STATE_KEYS = (('input', 'input2', 'pins'), ('cm_input', 'cm_input2', 'cm_pins'),
              ('p2_input', 'p2_input2', 'p2_pins'), ('p2cm_input', 'p2cm_input2', 'p2cm_pins'))


def pin_label(plan, instance_id, pin_name):
    return plan['labels'][instance_id][pin_name]


def fixture_skill(plan):
    """Place 0 V sense sources and a DC-zero 1 A floating AC source.

    Current source MINUS is connected to P, PLUS to N, so 1 A is injected
    into P and extracted from N. The SP analysis ignores its AC stimulus.
    """
    body = []
    for index, p in enumerate(plan['probes']):
        body.append('calSource(cv {} list({} {}) {} {} "0" "0" "0")\n'.format(
            _sq(p['name']), 20 + (index % 8)*2, 5 + (index // 8)*2,
            _sq(p['net']), _sq(p['node'])))
    two = plan.get('port2')
    sources = [('CAL_LOSS_I', 20, _MODE_GAIN[0] if two else '1-CAL_LOSS_MODE', 'CAL_N', 'CAL_P'),
               ('CAL_LOSS_CM', 22, _MODE_GAIN[1] if two else 'CAL_LOSS_MODE', 'CAL_VSS', 'CAL_P')]
    if two:
        sources += [('CAL_LOSS_I2', 24, _MODE_GAIN[2], 'CAL_N2', 'CAL_P2'),
                    ('CAL_LOSS_CM2', 26, _MODE_GAIN[3], 'CAL_VSS', 'CAL_P2')]
    body.append('m=dbOpenCellViewByType("analogLib" "isource" "symbol" "" "r")\nunless(m error("Missing analogLib isource"))\n')
    for name, x, gain, plus, minus in sources:
        body.append('''i=dbCreateInst(cv m {name} list({x} 2) "R0")
dbReplaceProp(i "srcType" "string" "dc")
dbReplaceProp(i "idc" "string" "0")
dbReplaceProp(i "smallSig" "boolean" t)
dbReplaceProp(i "acm" "string" {gain})
dbReplaceProp(i "acp" "string" "0")
calStub(cv i "PLUS" {plus}) calStub(cv i "MINUS" {minus})
'''.format(name=_sq(name), x=x, gain=_sq(gain), plus=_sq(plus), minus=_sq(minus)))
    return ''.join(body)


def setup_skill(plan, test_name, frequencies):
    """Enable simultaneous native AC and save probe currents in the SP test."""
    values = 'list(' + ' '.join(_sq('{:.17g}'.format(f)) for f in frequencies) + ')'
    body = ['unless(maeSetAnalysis({} "ac" ?options list(list("sweep" "Frequency") list("useDiscrete" t) list("values" {})) ?session s) error("Cannot set native loss AC analysis"))\n'.format(_sq(test_name), values)]
    for index, p in enumerate(plan['probes']):
        expression = 'i("/{}/PLUS" ?result "ac")'.format(p['name'])
        body.append('unless(maeAddOutput({} {} ?expr {} ?plot nil ?save t ?session s) error("Cannot save loss probe current"))\n'.format(_sq('CAL_LOSS_SAVE_{}'.format(index)), _sq(test_name), _sq(expression)))
    return ''.join(body)


def reader_skill(plan):
    """Emit LOSS TSV records in the current done test's openResults context.

    Each waveform is checked against the actual input-node frequency grid.
    The caller associates the records with the immediately preceding TEST row.
    """
    body = ['''  calLP=getData("CAL_P" ?result "ac") calLN=getData("CAL_N" ?result "ac")
  unless(calLP && calLN error("Missing native loss excitation voltages"))
  calLX=drGetWaveformXVec(calLP) calLNX=drGetWaveformXVec(calLN) calLPV=drGetWaveformYVec(calLP) calLNV=drGetWaveformYVec(calLN)
  unless(drVectorLength(calLX)==drVectorLength(calLNV) error("Loss voltage grid mismatch"))
  for(calLI 0 drVectorLength(calLX)-1
    unless(drGetElem(calLX calLI)==drGetElem(calLNX calLI) error("Loss input frequencies differ"))
    calLA=drGetElem(calLPV calLI) calLB=drGetElem(calLNV calLI)
    fprintf(o "LOSS_INPUT\\t%.17g\\t%.17g\\t%.17g\\t%.17g\\t%.17g\\n" drGetElem(calLX calLI) real(calLA) imag(calLA) real(calLB) imag(calLB)))
''']
    if plan.get('port2'):
        body.append('''  calLP2=getData("CAL_P2" ?result "ac") calLN2=getData("CAL_N2" ?result "ac")
  unless(calLP2 && calLN2 error("Missing native port-2 voltages"))
  calLP2V=drGetWaveformYVec(calLP2) calLN2V=drGetWaveformYVec(calLN2)
  unless(drVectorLength(calLX)==drVectorLength(calLP2V) && drVectorLength(calLX)==drVectorLength(calLN2V) error("Port-2 voltage grid mismatch"))
  for(calLI 0 drVectorLength(calLX)-1
    calLA=drGetElem(calLP2V calLI) calLB=drGetElem(calLN2V calLI)
    fprintf(o "LOSS_INPUT2\\t%.17g\\t%.17g\\t%.17g\\t%.17g\\t%.17g\\n" drGetElem(calLX calLI) real(calLA) imag(calLA) real(calLB) imag(calLB)))
''')
    for index, p in enumerate(plan['probes']):
        body.append('''  calLV=getData({node} ?result "ac") calLC=getData({current} ?result "ac")
  unless(calLV && calLC error("Missing native loss terminal waveform"))
  calLXV=drGetWaveformXVec(calLV) calLXI=drGetWaveformXVec(calLC)
  calLVV=drGetWaveformYVec(calLV) calLCV=drGetWaveformYVec(calLC)
  unless(drVectorLength(calLX)==drVectorLength(calLVV) && drVectorLength(calLX)==drVectorLength(calLCV) error("Loss terminal grid mismatch"))
  for(calLI 0 drVectorLength(calLX)-1
    unless(drGetElem(calLX calLI)==drGetElem(calLXV calLI) && drGetElem(calLX calLI)==drGetElem(calLXI calLI) error("Loss sample frequencies differ"))
    calLA=drGetElem(calLVV calLI) calLB=drGetElem(calLCV calLI)
    fprintf(o "LOSS_PIN\\t%d\\t%.17g\\t%.17g\\t%.17g\\t%.17g\\t%.17g\\n" {index} drGetElem(calLX calLI) real(calLA) imag(calLA) real(calLB) imag(calLB)))
'''.format(node=_sq(p['node']), current=_sq(p['name'] + ':p'), index=index))
    return ''.join(body)


def parse_records(lines, plan):
    """Parse one completed test's LOSS records into JSON-safe sample dictionaries."""
    samples = {}
    expected = len(plan['probes'])
    for line in lines:
        fields = line.rstrip('\n').split('\t')
        if fields[0] == 'LOSS_INPUT':
            if len(fields) != 6:
                raise ValueError('Malformed loss input record.')
            f, pr, pi, nr, ni = map(float, fields[1:])
            item = samples.setdefault(f, {'frequency_Hz': f, 'pins': {}})
            if 'input' in item:
                raise ValueError('Duplicate loss input sample.')
            item['input'] = [pr, pi, nr, ni]
        elif fields[0] == 'LOSS_INPUT2':
            if len(fields) != 6:
                raise ValueError('Malformed port-2 loss input record.')
            f, pr, pi, nr, ni = map(float, fields[1:])
            item = samples.setdefault(f, {'frequency_Hz': f, 'pins': {}})
            if 'input2' in item:
                raise ValueError('Duplicate port-2 loss input sample.')
            item['input2'] = [pr, pi, nr, ni]
        elif fields[0] == 'LOSS_PIN':
            if len(fields) != 7:
                raise ValueError('Malformed loss pin record.')
            idx = int(fields[1])
            if idx < 0 or idx >= expected:
                raise ValueError('Unknown native loss probe.')
            f, vr, vi, ir, ii = map(float, fields[2:])
            item = samples.setdefault(f, {'frequency_Hz': f, 'pins': {}})
            if str(idx) in item['pins']:
                raise ValueError('Duplicate loss probe sample.')
            item['pins'][str(idx)] = [vr, vi, ir, ii]
    rows = [samples[f] for f in sorted(samples)]
    if not rows or any('input' not in row or len(row['pins']) != expected for row in rows):
        raise ValueError('Incomplete native loss waveforms.')
    if plan.get('port2') and any('input2' not in row for row in rows):
        raise ValueError('Incomplete native port-2 voltages.')
    if any(not math.isfinite(v) for row in rows for v in
           ([row['frequency_Hz']] + row['input'] + row.get('input2', []) + [n for p in row['pins'].values() for n in p])):
        raise ValueError('Non-finite native loss waveform.')
    return rows


def combine_records(differential, common, plan, port2=()):
    """Pair independently simulated excitation waveforms by exact frequency.

    port2: the waveforms of the two port-2 excitations (modes 2 and 3), if any.
    """
    states = [differential, common] + list(port2)
    if any(len(x) != len(differential) for x in states):
        raise ValueError('Loss excitation sweep sizes differ.')
    out = []
    for group in zip(*states):
        a = group[0]
        if any(b['frequency_Hz'] != a['frequency_Hz'] or set(b['pins']) != set(a['pins']) for b in group):
            raise ValueError('Loss excitation identities or frequency grids differ.')
        item = dict(a)
        for keys, b in zip(STATE_KEYS[1:], group[1:]):
            item[keys[0]] = b['input']
            item[keys[2]] = b['pins']
            if 'input2' in b:
                item[keys[1]] = b['input2']
        out.append(item)
    return out


INPUT3_KEYS = ('input3', 'cm_input3', 'p2_input3', 'p2cm_input3')


def extra_nets(plan):
    """Labels of the extra measurement nets ("common nodes", e.g. CAL_X1) of a plan, in order."""
    return list((plan or {}).get('extra_nets') or [])


def net_labels(plan):
    """Measurement nets in matrix order: P, N, [P2, N2], X1..Xk."""
    return ['CAL_P', 'CAL_N'] + (['CAL_P2', 'CAL_N2'] if (plan or {}).get('port2') else []) + extra_nets(plan)


def state_layout(port2, n_extra=0):
    """Excitations in order (the TSL_MODE / CAL_LOSS_MODE index): [(keys, input3 key, source injection), ...].

    keys = (input, input2, pins) as in STATE_KEYS; the input3 key holds the voltages of the extra nets
    [Re VX1, Im VX1, ...].  Sources are over the n measurement nets P, N, [P2, N2], X1..Xk: 0 P->N,
    1 into P, [2 P2->N2, 3 into P2], then one excitation per extra net (1 A into Xk).
    """
    base = 4 if port2 else 2
    n = base + n_extra
    out = []
    for m in ([0, 1, 2, 3] if port2 else [0, 1]):
        out.append((STATE_KEYS[m], INPUT3_KEYS[m], tuple(SOURCES[m][:base]) + (0,) * n_extra))
    for k in range(n_extra):
        p = 'x%d_' % (k + 1)
        src = [0] * n
        src[base + k] = 1
        out.append(((p + 'input', p + 'input2', p + 'pins'), p + 'input3', tuple(src)))
    return out


def port_states(sample, plan=None):
    """Raw excitation states: [(node voltages [P, N, P2, N2, X1..], pins, source injection), ...].

    With a plan, port 2 and the extra nets follow plan['port2'] / plan['extra_nets']; without one they
    are inferred from the sample keys (old data: P/N, or P/N/P2/N2).
    """
    if plan is not None:
        port2, n_extra = bool(plan.get('port2')), len(extra_nets(plan))
    else:
        port2 = 'input2' in sample or 'p2_input' in sample
        n_extra = 0
        while 'x%d_input' % (n_extra + 1) in sample:
            n_extra += 1
    out = []
    for keys, key3, src in state_layout(port2, n_extra):
        if keys[0] not in sample:
            break
        v = [complex(*sample[keys[0]][:2]), complex(*sample[keys[0]][2:4])]
        if port2 and keys[1] in sample:
            v += [complex(*sample[keys[1]][:2]), complex(*sample[keys[1]][2:4])]
        if n_extra:
            x = sample.get(key3) or []
            v += [complex(x[2 * i], x[2 * i + 1]) for i in range(len(x) // 2)]
        out.append((v, sample[keys[2]], src))
    return out


def _reconstruct_port2(sample, f, plan=None):
    """Port 1 floating 1 A drive with port 2 and the extra nets open, from n native excitations.

    Every measurement net (P, N, [P2, N2], X1..Xk) carries a 50-ohm ground port.  The DUT injection
    of state k is J_k = s_k - V_k / 50; the combination c with sum c_k J_k = (1, -1, 0, ..., 0) is the
    requested state, so no fixture current flows into the DUT at port 2 or at an extra net.
    """
    from .linalg import solve
    if plan is None:
        plan = {'port2': True}
    states = port_states(sample, plan)
    n = len(net_labels(plan))
    if len(states) != n or any(len(v) != n for v, pins, src in states):
        return {'available': False, 'reason': 'Missing a native port-2 or common-node excitation.', 'modules': {},
                'frequency_Hz': f, 'estimated': False}
    jmat = [[states[k][2][i] - states[k][0][i] / 50.0 for k in range(n)] for i in range(n)]
    c = solve(jmat, [1, -1] + [0] * (n - 2), rtol=1e-12)
    if c is None:
        return {'available': False, 'reason': 'Port-1 drive with port 2 / common nodes open is not identified by the excitations.',
                'modules': {}, 'frequency_Hz': f, 'estimated': False}
    v = [sum(c[k] * states[k][0][i] for k in range(n)) for i in range(n)]
    pins = {}
    for key in sample['pins']:
        voltage = sum(c[k] * complex(*states[k][1][key][:2]) for k in range(n))
        current = sum(c[k] * complex(*states[k][1][key][2:4]) for k in range(n))
        pins[key] = [voltage.real, voltage.imag, current.real, current.imag]
    source_power = 0.5 * sum((v[i] * sum(c[k] * states[k][2][i] for k in range(n)).conjugate()).real for i in range(n))
    fixture_power = 0.5 * sum(abs(x) ** 2 for x in v) / 50.0
    port2 = bool(plan.get('port2'))
    out = {'available': True, 'vp': v[0], 'vn': v[1], 'v': v, 'vx': v[4 if port2 else 2:], 'sample': dict(sample, pins=pins),
           'power': 0.5 * (v[0] - v[1]).real, 'source_power': source_power, 'fixture_power': fixture_power,
           'coefficients': c,
           'condition': 'floating P/N drive, port 2 open, from four native AC excitations' if n == 4 and port2 else
           'floating P/N drive, {}common nodes open, from {} native AC excitations'.format('port 2 and ' if port2 else '', n)}
    if port2:
        out['v2'] = (v[2], v[3])
    return out


def reconstruct_sample(sample, plan, f=None):
    """Normalize one native sample to a floating 1 A peak DUT drive.

    Returns the P/N voltages, normalized module pin phasors and fixture/source
    powers, or an unavailable result. Shared by loss accounting and tank scan.
    """
    f = sample['frequency_Hz'] if f is None else f
    vp = complex(*sample['input'][:2])
    vn = complex(*sample['input'][2:])
    fixture = plan.get('port_fixture', 'none')
    if fixture == 'ground_50ohm_each' and (plan.get('port2') or extra_nets(plan)):
        rec = _reconstruct_port2(sample, f, plan)
        if rec['available']:
            balance_error = rec['source_power'] - rec['fixture_power'] - rec['power']
            if abs(balance_error) > 1e-9 * max(abs(rec['source_power']), abs(rec['fixture_power']), abs(rec['power']), 1e-300):
                return {'available': False, 'reason': 'Native source and fixture power are inconsistent.',
                        'modules': {}, 'frequency_Hz': f, 'estimated': False}
        return rec
    if extra_nets(plan):
        raise ValueError('Common-node measurement nets need the ground_50ohm_each fixture.')
    if fixture == 'ground_50ohm_each':
        if 'cm_input' not in sample or 'cm_pins' not in sample:
            return {'available': False, 'reason': 'Missing independent common-mode native AC excitation.',
                    'modules': {}, 'frequency_Hz': f, 'estimated': False}
        cp = complex(*sample['cm_input'][:2])
        cn = complex(*sample['cm_input'][2:])
        # Difference and P-to-ground source magnitudes are both 1 A peak.
        # KCL gives DUT total current after removing two measured 50-ohm loads.
        id_sum = -(vp + vn) / 50.0
        ic_sum = 1 - (cp + cn) / 50.0
        common_scale = max(1.0, abs(cp/50.0), abs(cn/50.0))
        diff_scale = max(1.0, abs(vp/50.0), abs(vn/50.0))
        if abs(ic_sum) <= 1e-12 * common_scale:
            if abs(id_sum) > 1e-12 * diff_scale:
                return {'available': False, 'reason': 'Floating common mode is singular or ill-conditioned.',
                        'modules': {}, 'frequency_Hz': f, 'estimated': False}
            coefficient = 0j  # Free common-mode gauge: differential drive already satisfies KCL.
        else:
            coefficient = -id_sum / ic_sum
        vp += coefficient * cp
        vn += coefficient * cn
        dut_current = 1 + coefficient - vp / 50.0
        if abs(dut_current) < 1e-12:
            return {'available': False, 'reason': 'Floating differential current is unresolved.',
                    'modules': {}, 'frequency_Hz': f, 'estimated': False}
        # A consistent 1 A DUT current normalization makes endpoint powers
        # comparable when the 50-ohm fixture draws frequency-dependent current.
        vp /= dut_current
        vn /= dut_current
        pins = {}
        for key, value in sample['pins'].items():
            other = sample['cm_pins'][key]
            voltage = (complex(*value[:2]) + coefficient * complex(*other[:2])) / dut_current
            current = (complex(*value[2:]) + coefficient * complex(*other[2:])) / dut_current
            pins[key] = [voltage.real, voltage.imag, current.real, current.imag]
        sample = dict(sample, pins=pins)
        source_power = 0.5 * (vp * ((1+coefficient)/dut_current).conjugate() - vn * (1/dut_current).conjugate()).real
        fixture_power = 0.5 * (abs(vp)**2 + abs(vn)**2) / 50.0
        condition = 'floating P/N reconstructed from two native AC excitations'
    elif fixture == 'differential_50ohm':
        dut_current = 1 - (vp-vn)/50.0
        if abs(dut_current) < 1e-12:
            return {'available': False, 'reason': 'Floating differential current is unresolved.',
                    'modules': {}, 'frequency_Hz': f, 'estimated': False}
        vp /= dut_current
        vn /= dut_current
        pins = {}
        for key, value in sample['pins'].items():
            voltage = complex(*value[:2]) / dut_current
            current = complex(*value[2:]) / dut_current
            pins[key] = [voltage.real, voltage.imag, current.real, current.imag]
        sample = dict(sample, pins=pins)
        source_power = 0.5 * ((vp-vn) * (1/dut_current).conjugate()).real
        fixture_power = 0.5 * abs(vp-vn)**2 / 50.0
        condition = 'floating P/N AC; differential 50-ohm fixture loss excluded'
    elif fixture == 'none':
        source_power = 0.5 * (vp-vn).real
        fixture_power = 0.0
        condition = 'floating P/N AC'
    else:
        raise ValueError('Unknown port fixture.')
    power = 0.5 * (vp-vn).real  # DUT differential current is normalized to 1 A peak.
    balance_error = source_power-fixture_power-power
    if abs(balance_error) > 1e-10 * max(abs(source_power), abs(fixture_power), abs(power), 1e-300):
        return {'available': False, 'reason': 'Native source and fixture power are inconsistent.',
                'modules': {}, 'frequency_Hz': f, 'estimated': False}
    return {'available': True, 'vp': vp, 'vn': vn, 'sample': sample, 'power': power,
            'source_power': source_power, 'fixture_power': fixture_power, 'condition': condition}


def evaluate_sample(rows, plan, frequency, groups=None, overrides=None):
    """Calculate native sample powers or interpolate independently balanced powers.

    groups maps each coupled instance ID to a common group label. A loss-power
    override may replace a measured net terminal power for a verified device
    model (e.g. series-R inductor); use paired overrides for every member of a
    coupled block, and always check total power balance.
    """
    import bisect
    f = float(frequency)
    if not math.isfinite(f) or f <= 0 or not rows:
        raise ValueError('A positive frequency and native loss samples are required.')
    xs = [row['frequency_Hz'] for row in rows]
    if any(b <= a for a, b in zip(xs, xs[1:])):
        raise ValueError('Loss samples must have unique sorted frequencies.')
    i = bisect.bisect_left(xs, f)
    if i == len(xs) or (i == 0 and f < xs[0]):
        raise ValueError('Frequency is outside the native loss sweep.')
    if xs[i] == f:
        sample = rows[i]
    else:
        # Each endpoint was independently solved and balanced by Spectre.
        # Linear interpolation of those *powers* preserves that balance;
        # interpolating V and I separately does not solve the intermediate
        # circuit and generally violates energy conservation.
        left = evaluate_sample(rows, plan, xs[i-1], groups, overrides)
        right = evaluate_sample(rows, plan, xs[i], groups, overrides)
        if not left['available'] or not right['available']:
            return {'available': False, 'reason': 'Native bracket loss unavailable: ' +
                    (left.get('reason') or right.get('reason') or ''),
                    'modules': {}, 'frequency_Hz': f, 'estimated': True}
        if set(left['module_power_W']) != set(right['module_power_W']):
            raise ValueError('Loss module identities differ between samples.')
        t = (f-xs[i-1])/(xs[i]-xs[i-1])
        power = left['input_power_W'] + t*(right['input_power_W']-left['input_power_W'])
        powers = {name: left['module_power_W'][name] + t*(right['module_power_W'][name]-left['module_power_W'][name])
                  for name in left['module_power_W']}
        return {'available': True, 'reason': '', 'frequency_Hz': f,
                'input_power_W': power, 'module_power_W': powers,
                'modules': {name: 100*max(0.0, value)/power for name, value in powers.items()},
                'residual_W': power-sum(powers.values()), 'estimated': True,
                'bracket_Hz': [xs[i-1], xs[i]],
                'method': 'linear interpolation of native endpoint powers',
                'source_power_W': left.get('source_power_W', power) + t*(right.get('source_power_W', power)-left.get('source_power_W', power)),
                'fixture_power_W': left.get('fixture_power_W', 0) + t*(right.get('fixture_power_W', 0)-left.get('fixture_power_W', 0)),
                'excitation_condition': left.get('excitation_condition', ''), 'modeled_winding_losses': left.get('modeled_winding_losses', []), 'coupled_groups': left.get('coupled_groups', [])}
    rec = reconstruct_sample(sample, plan, f)
    if not rec['available']:
        return rec
    vp, vn, sample, power = rec['vp'], rec['vn'], rec['sample'], rec['power']
    source_power, fixture_power, condition = rec['source_power'], rec['fixture_power'], rec['condition']
    groups = dict(groups or {})
    instances = {node['id']: node for node in plan.get('instances', [])}
    if instances and not isinstance(next(iter(instances.values())), dict):
        raise ValueError('Missing native device metadata.')
    # Build connected components of mutual coupling. If every winding is the
    # verified mode-1 indq model, calculate each winding's resistor heat from
    # its measured actual current. Otherwise keep the entire block together.
    parent = {}
    def root(x):
        parent.setdefault(x, x)
        if parent[x] != x:
            parent[x] = root(parent[x])
        return parent[x]
    mutuals = []
    for node in instances.values():
        if node.get('kind') == 'passive' and node.get('cell') == 'mind':
            a, b = node['props']['ind1'], node['props']['ind2']
            parent[root(a)] = root(b)
            mutuals.append(node['id'])
    components = {}
    for name in parent:
        components.setdefault(root(name), []).append(name)
    resolved = set()
    coupled_groups = []
    for names in components.values():
        supported = all(name in instances and instances[name].get('cell') == 'indq'
                        and str(instances[name]['props'].get('mode')) == '1' for name in names)
        if supported:
            resolved.update(names)
        else:
            group = 'Coupled: ' + ', '.join(sorted(names))
            coupled_groups.append({'name': group, 'members': sorted(names)})
            for name in names:
                groups[name] = group
    terminals = {}
    winding_currents = {}
    for index, probe in enumerate(plan['probes']):
        p = sample['pins'][str(index)]
        name = probe['instance']
        terminals.setdefault(groups.get(name, name), []).append(
            {'voltage': complex(p[0], p[1]), 'current': complex(p[2], p[3])})
        if name in resolved and probe['pin'] == 'PLUS':
            winding_currents[name] = complex(p[2], p[3])
    from .model import number
    for name in resolved:
        if name not in winding_currents:
            raise ValueError('Missing measured coupled-inductor PLUS current.')
        props = instances[name]['props']
        resistance = 2 * math.pi * number(props['fq']) * number(props['l']) / number(props['q'])
        heat = 0.5 * resistance * abs(winding_currents[name])**2
        terminals[name] = [{'voltage': complex(2 * heat), 'current': 1+0j}]
    for name in mutuals:
        # Native ideal mutual coupling transfers energy without dissipating it.
        terminals[name] = [{'voltage': 0j, 'current': 0j}]
    if overrides:
        result = {'available': False, 'reason': 'External loss overrides are not supported.', 'modules': {}}
    else:
        result = loss_percentages(terminals, power, complete=True)
    result.update(source_power_W=source_power, fixture_power_W=fixture_power, excitation_condition=condition)
    result['modeled_winding_losses'] = sorted(resolved)
    result['coupled_groups'] = coupled_groups
    result['frequency_Hz'] = f
    result['estimated'] = f not in xs
    return result

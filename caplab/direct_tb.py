"""Tank Scan Lab: open an existing testbench as a PRIVATE COPY and edit the copy.

"Open existing TB..." / ``--open-tb LIB CELL`` reads the original (read-only), copies its
schematic and Maestro view into a new cell (default ``<CELL>_TSL_YYYYMMDD_HHMMSS``) of a
target library, and applies all edits (UI or edits.json) to that copy only:
schematic edits + Check & Save, Maestro edits + maeSaveSetup.  The original is never
opened for edit.  The Maestro copy has its run history removed and the tests that ran on
the original cell are re-bound to the copy (a config view of the cell is copied too).

No Tk here; the window is caplab/direct_tb_ui.py.  Format: docs/DIRECT_TB.md.
"""
import argparse
import copy
import json
import math
import os
import re
import shutil
import sys
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from .model import ROOT, DEFAULT_WORKSPACE

DUMP_FORMAT = 'caplab-direct-tb-dump/1'
EDITS_FORMAT = 'caplab-direct-tb-edits/1'
RUN_ROOT = ROOT / '.work' / 'direct_tb'
ORIENTS = ('R0', 'R90', 'R180', 'R270', 'MX', 'MY', 'MXR90', 'MYR90')
NAME_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
INST_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_<>:\[\]]*')
NET_RE = re.compile(r'[A-Za-z0-9_!<>:\[\],\-\.\*]+')
VIEW_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_\.]*')


class DirectTBError(Exception):
    """Invalid edits or a failed copy / edit."""


def sq(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r') + '"'


def copy_name(cell, now=None):
    return '{}_TSL_{}'.format(cell, (now or datetime.now()).strftime('%Y%m%d_%H%M%S'))


# --------------------------------------------------------------------------- SKILL literal parsing

_ESC = {'n': '\n', 't': '\t', 'r': '\r', '"': '"', '\\': '\\', 'b': '\b', 'f': '\f', 'a': '\a', 'e': '\x1b'}


class _Symbol(str):
    """A bare SKILL symbol (t / nil are mapped to True / None)."""


def _tokens(text):
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c in '()':
            yield c
            i += 1
        elif c == "'":
            i += 1
        elif c == '"':
            i += 1
            out = []
            while i < n and text[i] != '"':
                if text[i] == '\\' and i + 1 < n:
                    e = text[i + 1]
                    if e in '01234567':
                        j = i + 1
                        while j < n and j < i + 4 and text[j] in '01234567':
                            j += 1
                        out.append(chr(int(text[i + 1:j], 8)))
                        i = j
                        continue
                    out.append(_ESC.get(e, e))
                    i += 2
                else:
                    out.append(text[i])
                    i += 1
            if i >= n:
                raise ValueError('Unterminated SKILL string')
            i += 1
            yield ('str', ''.join(out))
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()"':
                j += 1
            yield ('atom', text[i:j])
            i = j


def _atom(word):
    if word == 'nil':
        return None
    if word == 't':
        return True
    if re.fullmatch(r'[-+]?\d+', word):
        return int(word)
    if re.fullmatch(r'[-+]?(\d+\.\d*|\.\d+|\d+)([eE][-+]?\d+)?', word):
        return float(word)
    return _Symbol(word)


def parse_skill(text):
    """Parse one SKILL value printed with %L (strings, numbers, symbols, t/nil, nested lists)."""
    stack = [[]]
    for tok in _tokens(text):
        if tok == '(':
            stack.append([])
        elif tok == ')':
            if len(stack) < 2:
                raise ValueError('Unbalanced SKILL list')
            done = stack.pop()
            stack[-1].append(done)
        elif tok[0] == 'str':
            stack[-1].append(tok[1])
        else:
            stack[-1].append(_atom(tok[1]))
    if len(stack) != 1:
        raise ValueError('Unbalanced SKILL list')
    if len(stack[0]) != 1:
        raise ValueError('Expected exactly one SKILL value')
    return stack[0][0]


def plain(value):
    """Convert a parsed SKILL value to plain JSON data (symbols become strings)."""
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, _Symbol):
        return str(value)
    return value


def decode_lit(lit):
    """Decode calDtbLit output: ("s" string) or ("l" "%L text")."""
    if not isinstance(lit, list) or len(lit) != 2:
        return plain(lit)
    kind, text = lit
    if kind == 's':
        return text
    try:
        return plain(parse_skill(text))
    except ValueError:
        return {'skill': text}


def skill_value(value):
    """Python/JSON value -> SKILL source text."""
    if value is None or value is False:
        return 'nil'
    if value is True:
        return 't'
    if isinstance(value, (int, float)):
        return sq(format_number(value))
    if isinstance(value, str):
        return sq(value)
    if isinstance(value, (list, tuple)):
        return 'list(' + ' '.join(skill_value(v) for v in value) + ')'
    if isinstance(value, dict) and set(value) == {'skill'}:
        raise DirectTBError('Raw SKILL values cannot be written back: ' + value['skill'][:80])
    raise DirectTBError('Unsupported value: {!r}'.format(value))


def format_number(value):
    if isinstance(value, bool):
        return 't' if value else 'nil'
    if isinstance(value, int):
        return str(value)
    value = float(value)
    return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)


# --------------------------------------------------------------------------- native read

READ_SKILL = r'''
calDtbOut=outfile(%(out)s)
unless(calDtbOut error("Cannot write the dump file"))
procedure(calDtbP(@rest xs) fprintf(calDtbOut "%%L\n" xs))
procedure(calDtbLit(v) if(stringp(v) list("s" v) list("l" sprintf(nil "%%L" v))))
calDtbP("FORMAT" 1)
calDtbLib=ddGetObj(%(lib)s)
unless(calDtbLib error("Library %%s is not defined in this workspace" %(lib)s))
calDtbP("LIBPATH" calDtbLib~>readPath)
calDtbCell=ddGetObj(%(lib)s %(cell)s)
unless(calDtbCell error("Cell %%s/%%s does not exist" %(lib)s %(cell)s))
calDtbP("VIEWS" calDtbCell~>views~>name)
calDtbCv=dbOpenCellViewByType(%(lib)s %(cell)s %(sch)s "" "r")
unless(calDtbCv error("Cannot open %%s/%%s/%%s for reading" %(lib)s %(cell)s %(sch)s))
calDtbP("CVTYPE" calDtbCv~>cellViewType)
foreach(calI calDtbCv~>instances
 calDtbP("INST" calI~>name calI~>libName calI~>cellName calI~>viewName calI~>xy calI~>orient calI~>bBox)
 foreach(calQ calI~>prop calDtbP("PROP" calI~>name calQ~>name calQ~>valueType calDtbLit(calQ~>value)))
 when(calI~>master
  foreach(calMt calI~>master~>terminals
   calDtbP("MTERM" calI~>name calMt~>name)
   errset(let((calF)
    calF=car(car(calMt~>pins)~>figs)
    unless(calF calF=car(calMt~>pins)~>fig)
    when(calF calDtbP("PIN" calI~>name calMt~>name dbTransformPoint(centerBox(calF~>bBox) calI~>transform)))))))
 foreach(calIt calI~>instTerms calDtbP("TERM" calI~>name calIt~>name calIt~>net~>name)))
foreach(calS calDtbCv~>shapes
 when(calS~>objType=="line" && calS~>layerName=="wire" calDtbP("WIRE" calS~>points))
 when(calS~>objType=="label" calDtbP("LABEL" calS~>theLabel calS~>xy calS~>layerName)))
foreach(calT calDtbCv~>terminals calDtbP("TERMINAL" calT~>name calT~>direction calT~>net~>name))
dbClose(calDtbCv)
calDtbS=nil
if(ddGetObj(%(lib)s %(cell)s %(mae)s) then
calDtbM=errset(progn(
 envSetVal("asimenv.startup" "projectDir" 'string %(projdir)s)
 calDtbS=maeOpenSetup(%(lib)s %(cell)s %(mae)s ?mode "r")
 unless(calDtbS error("Cannot open Maestro view %%s" %(mae)s))
 calDtbSdb=axlGetMainSetupDB(calDtbS)
 foreach(calTn maeGetSetup(?typeName "tests" ?session calDtbS)
  calTs=maeGetTestSession(calTn ?session calDtbS)
  calDtbP("TEST" calTn axlGetEnabled(axlGetTest(calDtbSdb calTn))
   car(errset(asiGetDesignLibName(calTs))) car(errset(asiGetDesignCellName(calTs))) car(errset(asiGetDesignViewName(calTs))))
  foreach(calA maeGetEnabledAnalysis(calTn ?session calDtbS)
   calDtbP("ANA" calTn calA)
   foreach(calO maeGetAnalysis(calTn calA ?session calDtbS) calDtbP("OPT" calTn calA car(calO) calDtbLit(cadr(calO)))))
  foreach(calV car(errset(asiGetDesignVarList(calTs))) calDtbP("TVAR" calTn car(calV) calDtbLit(cadr(calV))))
  calOuts=nil
  if(isCallable('maeGetTestOutputs) then calOuts=errset(maeGetTestOutputs(calTn ?session calDtbS))
  else when(isCallable('asiGetOutputList) calOuts=errset(asiGetOutputList(calTs))))
  if(calOuts then
   foreach(calX car(calOuts) errset(calDtbP("OUT" calTn calDtbLit(calX~>name) sprintf(nil "%%L" calX~>expression) sprintf(nil "%%L" calX~>signal))))
  else calDtbP("OUTNA" calTn))
  calDtbP("TJOB" calTn calDtbLit(car(errset(maeGetJobPolicy(?session calDtbS ?testName calTn))))))
 foreach(calV maeGetSetup(?typeName "variables" ?session calDtbS)
  when(listp(calV) calV=car(calV))
  calDtbP("GVAR" calV calDtbLit(maeGetVar(calV ?session calDtbS))))
 foreach(calC cadr(axlGetCorners(calDtbSdb)) calDtbP("CORNER" calC axlGetEnabled(axlGetCorner(calDtbSdb calC))))
 calDtbP("JOB" calDtbLit(car(errset(maeGetJobPolicy(?session calDtbS)))))
 calDtbP("RUNMODE" car(errset(maeGetCurrentRunMode(?session calDtbS))))
 maeCloseSession(?session calDtbS ?forceClose t) calDtbS=nil
) t)
unless(calDtbM calDtbP("MAESTRO_ERROR" sprintf(nil "%%L" errset.errset)))
when(calDtbS errset(maeCloseSession(?session calDtbS ?forceClose t)))
else calDtbP("MAESTRO_ERROR" "Maestro view does not exist"))
calDtbP("END")
close(calDtbOut)
'''




def read_skill(lib, cell, sch_view, mae_view, out, projdir):
    return READ_SKILL % {'lib': sq(lib), 'cell': sq(cell), 'sch': sq(sch_view), 'mae': sq(mae_view),
                         'out': sq(out), 'projdir': sq(projdir)}


def _xy(value):
    return [float(value[0]), float(value[1])] if isinstance(value, list) and len(value) == 2 else None


def _dpl(value):
    """SKILL disembodied property list (nil k v ...) -> dict."""
    if isinstance(value, list) and value and value[0] is None:
        items = value[1:]
        return {str(items[i]): items[i + 1] for i in range(0, len(items) - 1, 2)}
    return value


def parse_dump(text, lib, cell, sch_view='schematic', mae_view='maestro'):
    """Records written by READ_SKILL -> dump dict (see docs/DIRECT_TB.md)."""
    dump = {'format': DUMP_FORMAT, 'library': lib, 'cell': cell, 'schematic_view': sch_view,
            'maestro_view': mae_view, 'library_path': None, 'views': [],
            'schematic': {'instances': {}, 'wires': [], 'labels': [], 'terminals': {}},
            'maestro': {'available': False, 'tests': {}, 'vars': {}, 'corners': {}, 'job_policy': None,
                        'run_mode': None}, 'warnings': []}
    sch, mae = dump['schematic'], dump['maestro']
    insts = sch['instances']
    complete = False
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = parse_skill(line)
        except ValueError as exc:
            dump['warnings'].append('Unreadable dump line {}: {}'.format(number, exc))
            continue
        if not isinstance(rec, list) or not rec:
            continue
        kind, a = rec[0], rec[1:]
        if kind == 'LIBPATH':
            dump['library_path'] = a[0]
        elif kind == 'VIEWS':
            dump['views'] = plain(a[0] or [])
        elif kind == 'INST':
            name = a[0]
            bbox = a[6] if isinstance(a[6], list) else None
            insts[name] = {'lib': a[1], 'cell': a[2], 'view': a[3], 'xy': _xy(a[4]), 'orient': plain(a[5]),
                           'bbox': [_xy(bbox[0]), _xy(bbox[1])] if bbox and len(bbox) == 2 else None,
                           'params': {}, 'terms': {}, 'pins': {}}
        elif kind == 'PROP' and a[0] in insts:
            value = decode_lit(a[3])
            if a[2] == 'boolean':
                value = str(value).upper() in ('TRUE', 'T', '1')
            insts[a[0]]['params'][a[1]] = value
        elif kind == 'MTERM' and a[0] in insts:
            insts[a[0]]['terms'].setdefault(a[1], None)
        elif kind == 'PIN' and a[0] in insts:
            insts[a[0]]['pins'][a[1]] = _xy(a[2])
        elif kind == 'TERM' and a[0] in insts:
            insts[a[0]]['terms'][a[1]] = a[2]
        elif kind == 'WIRE':
            sch['wires'].append([_xy(p) for p in a[0] or []])
        elif kind == 'LABEL':
            sch['labels'].append({'text': a[0], 'xy': _xy(a[1]), 'layer': a[2]})
        elif kind == 'TERMINAL':
            sch['terminals'][a[0]] = {'direction': plain(a[1]), 'net': a[2]}
        elif kind == 'TEST':
            mae['available'] = True
            mae['tests'][a[0]] = {'enabled': bool(a[1]), 'design': [a[2], a[3], a[4]], 'analyses': {},
                                  'vars': {}, 'outputs': [], 'job_policy': None}
        elif kind == 'ANA' and a[0] in mae['tests']:
            mae['tests'][a[0]]['analyses'].setdefault(a[1], {})
        elif kind == 'OPT' and a[0] in mae['tests']:
            mae['tests'][a[0]]['analyses'].setdefault(a[1], {})[a[2]] = decode_lit(a[3])
        elif kind == 'TVAR' and a[0] in mae['tests']:
            mae['tests'][a[0]]['vars'][a[1]] = decode_lit(a[2])
        elif kind == 'OUT' and a[0] in mae['tests']:
            mae['tests'][a[0]]['outputs'].append({'name': decode_lit(a[1]), 'expression': None if a[2] == 'nil' else a[2],
                                                  'signal': None if a[3] == 'nil' else a[3]})
        elif kind == 'OUTNA' and a[0] in mae['tests']:
            mae['tests'][a[0]]['outputs'] = 'not readable'
        elif kind == 'TJOB' and a[0] in mae['tests']:
            mae['tests'][a[0]]['job_policy'] = _dpl(decode_lit(a[1]))
        elif kind == 'GVAR':
            mae['available'] = True
            mae['vars'][a[0]] = decode_lit(a[1])
        elif kind == 'CORNER':
            mae['available'] = True
            mae['corners'][a[0]] = {'enabled': bool(a[1])}
        elif kind == 'JOB':
            mae['available'] = True
            mae['job_policy'] = _dpl(decode_lit(a[0]))
        elif kind == 'RUNMODE':
            mae['available'] = True
            mae['run_mode'] = a[0]
        elif kind == 'MAESTRO_ERROR':
            mae['available'] = False
            mae['error'] = str(a[0])
        elif kind == 'END':
            complete = True
    if not complete:
        raise DirectTBError('Native TB dump is incomplete.')
    if dump['library_path']:
        root = Path(dump['library_path']) / cell
        dump['view_dirs'] = {'schematic': str(root / sch_view), 'maestro': str(root / mae_view)}
    return dump


# --------------------------------------------------------------------------- edits: validation, expected state, diff

def _as_text(value, what):
    if isinstance(value, bool) or value is None:
        raise DirectTBError('{} must be a string or number.'.format(what))
    if isinstance(value, (int, float)):
        return format_number(value)
    if isinstance(value, str):
        return value
    raise DirectTBError('{} must be a string or number.'.format(what))


def _param_value(value, what):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return format_number(value)
    if isinstance(value, str):
        return value
    raise DirectTBError('{} must be a string, number, boolean or null.'.format(what))


def _option_value(value, what):
    if value is None or isinstance(value, bool) or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return format_number(value)
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in value):
        return [format_number(v) if not isinstance(v, str) else v for v in value]
    raise DirectTBError('{} must be a string, number, boolean, null or a list of strings.'.format(what))


def _check(obj, kind, what):
    if not isinstance(obj, kind):
        raise DirectTBError('{} must be a JSON {}.'.format(what, 'object' if kind is dict else 'array'))
    return obj


def normalize_edits(dump, edits, symbols=None):
    """Validate edits.json against a dump. Returns normalized edits; raises DirectTBError listing problems.

    ``symbols`` maps "lib/cell" -> symbol dict (pins) for added instances; when
    given, connections of added instances are checked against the real pins.
    """
    _check(edits, dict, 'edits')
    unknown = set(edits) - {'format', 'schematic', 'maestro', 'comment'}
    problems = ['Unknown top-level key: ' + k for k in sorted(unknown)]
    insts = dump['schematic']['instances']
    norm = {'schematic': {'delete': [], 'params': {}, 'connect': {}, 'add': []},
            'maestro': {'vars': {}, 'test_vars': {}, 'analyses': {}, 'corners': {}}}
    sch = edits.get('schematic') or {}
    try:
        _check(sch, dict, 'schematic')
        bad = set(sch) - {'delete', 'params', 'connect', 'add'}
        problems += ['Unknown schematic key: ' + k for k in sorted(bad)]
        for name in _check(sch.get('delete', []), list, 'schematic.delete'):
            if name not in insts:
                problems.append('delete: no instance named {!r}'.format(name))
            elif name in norm['schematic']['delete']:
                problems.append('delete: {} listed twice'.format(name))
            else:
                norm['schematic']['delete'].append(name)
        deleted = set(norm['schematic']['delete'])
        for name, params in _check(sch.get('params', {}), dict, 'schematic.params').items():
            if name not in insts:
                problems.append('params: no instance named {!r}'.format(name))
                continue
            if name in deleted:
                problems.append('params: {} is also deleted'.format(name))
                continue
            for key, value in _check(params, dict, 'schematic.params.' + name).items():
                if not NAME_RE.fullmatch(str(key)):
                    problems.append('params: invalid parameter name {!r}'.format(key))
                    continue
                try:
                    norm['schematic']['params'].setdefault(name, {})[key] = _param_value(value, 'params {}.{}'.format(name, key))
                except DirectTBError as exc:
                    problems.append(str(exc))
        for name, pins in _check(sch.get('connect', {}), dict, 'schematic.connect').items():
            if name not in insts:
                problems.append('connect: no instance named {!r}'.format(name))
                continue
            if name in deleted:
                problems.append('connect: {} is also deleted'.format(name))
                continue
            for pin, net in _check(pins, dict, 'schematic.connect.' + name).items():
                if pin not in insts[name]['terms']:
                    problems.append('connect: {} has no pin {!r} (pins: {})'.format(name, pin, ', '.join(insts[name]['terms'])))
                elif not isinstance(net, str) or not NET_RE.fullmatch(net):
                    problems.append('connect: invalid net name {!r} for {}.{}'.format(net, name, pin))
                else:
                    norm['schematic']['connect'].setdefault(name, {})[pin] = net
        taken = set(insts) - deleted
        auto = 0
        for index, item in enumerate(_check(sch.get('add', []), list, 'schematic.add')):
            where = 'add[{}]'.format(index)
            if not isinstance(item, dict):
                problems.append(where + ' must be an object')
                continue
            bad = set(item) - {'name', 'lib', 'cell', 'view', 'xy', 'orient', 'params', 'connect'}
            problems += ['{}: unknown key {}'.format(where, k) for k in sorted(bad)]
            name = item.get('name')
            if not name:
                while 'I{}'.format(auto) in taken:
                    auto += 1
                name = 'I{}'.format(auto)
            if not isinstance(name, str) or not INST_RE.fullmatch(name):
                problems.append('{}: invalid instance name {!r}'.format(where, name))
                continue
            if name in taken:
                problems.append('{}: instance name {} already exists'.format(where, name))
                continue
            taken.add(name)
            lib, cell, view = item.get('lib'), item.get('cell'), item.get('view') or 'symbol'
            if not (isinstance(lib, str) and NAME_RE.fullmatch(lib) and isinstance(cell, str) and NAME_RE.fullmatch(cell)):
                problems.append('{}: lib and cell are required names'.format(where))
                continue
            if not VIEW_RE.fullmatch(str(view)):
                problems.append('{}: invalid view {!r}'.format(where, view))
                continue
            orient = item.get('orient') or 'R0'
            if orient not in ORIENTS:
                problems.append('{}: orient must be one of {}'.format(where, ', '.join(ORIENTS)))
                continue
            xy = item.get('xy')
            if xy is not None:
                if not (isinstance(xy, list) and len(xy) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in xy)):
                    problems.append('{}: xy must be [x, y] numbers'.format(where))
                    continue
                xy = [float(xy[0]), float(xy[1])]
            params = {}
            for key, value in _check(item.get('params') or {}, dict, where + '.params').items():
                if not NAME_RE.fullmatch(str(key)):
                    problems.append('{}: invalid parameter name {!r}'.format(where, key))
                    continue
                try:
                    params[key] = _param_value(value, '{}.params.{}'.format(where, key))
                except DirectTBError as exc:
                    problems.append(str(exc))
                if params.get(key, 0) is None:
                    problems.append('{}: parameter {} of a new instance cannot be null'.format(where, key))
            connect = {}
            symbol = (symbols or {}).get(lib + '/' + cell)
            pin_names = [p['name'] for p in symbol['pins']] if symbol else None
            for pin, net in _check(item.get('connect') or {}, dict, where + '.connect').items():
                if pin_names is not None and pin not in pin_names:
                    problems.append('{}: {}/{} has no pin {!r} (pins: {})'.format(where, lib, cell, pin, ', '.join(pin_names)))
                elif not isinstance(net, str) or not NET_RE.fullmatch(net):
                    problems.append('{}: invalid net name {!r}'.format(where, net))
                else:
                    connect[pin] = net
            norm['schematic']['add'].append({'name': name, 'lib': lib, 'cell': cell, 'view': view, 'xy': xy,
                                             'orient': orient, 'params': params, 'connect': connect,
                                             'pins': pin_names})
    except DirectTBError as exc:
        problems.append(str(exc))
    mae = edits.get('maestro') or {}
    try:
        _check(mae, dict, 'maestro')
        bad = set(mae) - {'vars', 'test_vars', 'analyses', 'corners'}
        problems += ['Unknown maestro key: ' + k for k in sorted(bad)]
        has_mae = any(mae.get(k) for k in ('vars', 'test_vars', 'analyses', 'corners'))
        md = dump['maestro']
        if has_mae and not md.get('available'):
            problems.append('Maestro edits given but the Maestro view is not readable: ' + str(md.get('error', 'unavailable')))
        else:
            tests = md.get('tests', {})
            for key, value in _check(mae.get('vars', {}), dict, 'maestro.vars').items():
                if not NAME_RE.fullmatch(str(key)):
                    problems.append('vars: invalid variable name {!r}'.format(key))
                    continue
                try:
                    norm['maestro']['vars'][key] = _as_text(value, 'vars.' + key)
                except DirectTBError as exc:
                    problems.append(str(exc))
            for test, values in _check(mae.get('test_vars', {}), dict, 'maestro.test_vars').items():
                if test not in tests:
                    problems.append('test_vars: no test named {!r}'.format(test))
                    continue
                for key, value in _check(values, dict, 'maestro.test_vars.' + test).items():
                    if not NAME_RE.fullmatch(str(key)):
                        problems.append('test_vars: invalid variable name {!r}'.format(key))
                        continue
                    try:
                        norm['maestro']['test_vars'].setdefault(test, {})[key] = _as_text(value, 'test_vars {}.{}'.format(test, key))
                    except DirectTBError as exc:
                        problems.append(str(exc))
            for test, analyses in _check(mae.get('analyses', {}), dict, 'maestro.analyses').items():
                if test not in tests:
                    problems.append('analyses: no test named {!r}'.format(test))
                    continue
                for ana, options in _check(analyses, dict, 'maestro.analyses.' + test).items():
                    if not NAME_RE.fullmatch(str(ana)):
                        problems.append('analyses: invalid analysis name {!r}'.format(ana))
                        continue
                    _check(options, dict, 'maestro.analyses.{}.{}'.format(test, ana))
                    enabled = options.get('@enabled')
                    if enabled is not None and not isinstance(enabled, bool):
                        problems.append('analyses {}.{}: @enabled must be true or false'.format(test, ana))
                        continue
                    current = ana in tests[test]['analyses']
                    if not current and enabled is not True:
                        problems.append('analyses {}.{}: analysis is not enabled; add "@enabled": true to enable it'.format(test, ana))
                        continue
                    if enabled is False and len(options) > 1:
                        problems.append('analyses {}.{}: cannot change options while disabling'.format(test, ana))
                        continue
                    out = {}
                    for key, value in options.items():
                        if key == '@enabled':
                            out[key] = value
                        elif not NAME_RE.fullmatch(str(key)):
                            problems.append('analyses {}.{}: invalid option name {!r}'.format(test, ana, key))
                        else:
                            try:
                                out[key] = _option_value(value, 'analyses {}.{}.{}'.format(test, ana, key))
                            except DirectTBError as exc:
                                problems.append(str(exc))
                    norm['maestro']['analyses'].setdefault(test, {})[ana] = out
            for corner, spec in _check(mae.get('corners', {}), dict, 'maestro.corners').items():
                if corner not in md.get('corners', {}):
                    problems.append('corners: no corner named {!r} (corners: {})'.format(corner, ', '.join(md.get('corners', {})) or 'none'))
                    continue
                _check(spec, dict, 'maestro.corners.' + corner)
                if set(spec) != {'enabled'} or not isinstance(spec['enabled'], bool):
                    problems.append('corners {}: only {{"enabled": true|false}} is supported'.format(corner))
                    continue
                norm['maestro']['corners'][corner] = {'enabled': spec['enabled']}
    except DirectTBError as exc:
        problems.append(str(exc))
    if problems:
        raise DirectTBError('Invalid edits:\n  ' + '\n  '.join(problems))
    _place_new_instances(dump, norm, symbols)
    return norm


def _place_new_instances(dump, norm, symbols):
    """Default xy for added instances: a column right of the existing schematic, 0.0625 grid."""
    boxes = [i['bbox'] for i in dump['schematic']['instances'].values() if i.get('bbox')]
    x = max([b[1][0] for b in boxes] or [0.0]) + 1.0
    y = max([b[1][1] for b in boxes] or [0.0])
    for item in norm['schematic']['add']:
        if item['xy'] is None:
            item['xy'] = [round(x / 0.0625) * 0.0625, round(y / 0.0625) * 0.0625]
            symbol = (symbols or {}).get(item['lib'] + '/' + item['cell'])
            height = (symbol['bbox'][3] - symbol['bbox'][1]) if symbol and symbol.get('bbox') else 1.0
            y -= max(1.0, height + 0.5)


def has_schematic_edits(norm):
    s = norm['schematic']
    return bool(s['delete'] or s['params'] or s['connect'] or s['add'])


def has_maestro_edits(norm):
    m = norm['maestro']
    return bool(m['vars'] or m['test_vars'] or m['analyses'] or m['corners'])


def expected_dump(dump, norm):
    """The dump that should be read back after applying normalized edits."""
    out = copy.deepcopy(dump)
    insts = out['schematic']['instances']
    s = norm['schematic']
    for name in s['delete']:
        insts.pop(name, None)
    for name, params in s['params'].items():
        for key, value in params.items():
            if value is None:
                insts[name]['params'].pop(key, None)
            else:
                insts[name]['params'][key] = value
    for name, pins in s['connect'].items():
        insts[name]['terms'].update(pins)
    for item in s['add']:
        terms = {p: None for p in (item.get('pins') or [])}
        terms.update(item['connect'])
        insts[item['name']] = {'lib': item['lib'], 'cell': item['cell'], 'view': item['view'], 'xy': item['xy'],
                               'orient': item['orient'], 'bbox': None, 'params': dict(item['params']),
                               'terms': terms, 'pins': {}, 'added': True}
    m, md = norm['maestro'], out['maestro']
    md['vars'].update(m['vars'])
    for test, values in m['test_vars'].items():
        md['tests'][test]['vars'].update(values)
    for test, analyses in m['analyses'].items():
        current = md['tests'][test]['analyses']
        for ana, options in analyses.items():
            if options.get('@enabled') is False:
                current.pop(ana, None)
                continue
            target = current.setdefault(ana, {})
            for key, value in options.items():
                if key != '@enabled':
                    target[key] = value
    for corner, spec in m['corners'].items():
        md['corners'][corner]['enabled'] = spec['enabled']
    return out


def _show(value, limit=60):
    if value is None:
        return '(unset)'
    if isinstance(value, list):
        text = json.dumps(value)
        if len(value) > 6 and limit is not None:
            text = '[{} items: {} ... {}]'.format(len(value), json.dumps(value[0]), json.dumps(value[-1]))
    elif isinstance(value, str):
        text = json.dumps(value)
    else:
        text = json.dumps(value)
    if limit is None:
        return json.dumps(value)
    return text if len(text) <= limit else text[:limit - 3] + '...'


def _net(value):
    return '(unconnected)' if value is None else value


def dump_diff(a, b, full=False):
    """Semantic differences a -> b. Geometry (xy, bbox, pins, wires, labels) is not compared.

    full=True keeps complete values in the text (no abbreviation).
    """
    changes = []

    def show(value, limit=60):
        return _show(value, None if full else limit)

    def add(kind, path, old, new, text):
        changes.append({'kind': kind, 'path': path, 'old': old, 'new': new, 'text': text})

    ia, ib = a['schematic']['instances'], b['schematic']['instances']
    for name in ib:
        if name not in ia:
            n = ib[name]
            conn = ', '.join('{}={}'.format(p, _net(v)) for p, v in n['terms'].items() if v is not None) or 'none'
            params = ', '.join('{}={}'.format(k, show(v, 30)) for k, v in n['params'].items()) or 'none'
            add('instance_added', name, None, {k: n[k] for k in ('lib', 'cell', 'view', 'xy', 'orient', 'params', 'terms')},
                '+ instance {}  {}/{}/{}  at {} {}  params: {}  connect: {}'.format(
                    name, n['lib'], n['cell'], n['view'], n.get('xy'), n.get('orient'), params, conn))
    for name in ia:
        if name not in ib:
            n = ia[name]
            conn = ', '.join('{}={}'.format(p, _net(v)) for p, v in n['terms'].items()) or 'none'
            add('instance_deleted', name, {k: n[k] for k in ('lib', 'cell', 'view', 'params', 'terms')}, None,
                '- instance {}  {}/{}/{}  (was: {})'.format(name, n['lib'], n['cell'], n['view'], conn))
    for name in ia:
        if name not in ib:
            continue
        x, y = ia[name], ib[name]
        if (x['lib'], x['cell'], x['view']) != (y['lib'], y['cell'], y['view']):
            add('master_changed', name, [x['lib'], x['cell'], x['view']], [y['lib'], y['cell'], y['view']],
                '~ instance {} master: {}/{}/{} -> {}/{}/{}'.format(name, x['lib'], x['cell'], x['view'], y['lib'], y['cell'], y['view']))
        for key in list(x['params']) + [k for k in y['params'] if k not in x['params']]:
            old, new = x['params'].get(key), y['params'].get(key)
            if old != new:
                kind = 'param_added' if key not in x['params'] else 'param_removed' if key not in y['params'] else 'param_changed'
                add(kind, name + '.' + key, old, new, '~ param {}.{}: {} -> {}'.format(name, key, show(old), show(new)))
        for pin in list(x['terms']) + [p for p in y['terms'] if p not in x['terms']]:
            old, new = x['terms'].get(pin), y['terms'].get(pin)
            if old != new:
                add('connection_changed', name + '.' + pin, old, new,
                    '~ connection {}.{}: {} -> {}'.format(name, pin, _net(old), _net(new)))
    ma, mb = a['maestro'], b['maestro']
    for key in list(ma.get('vars', {})) + [k for k in mb.get('vars', {}) if k not in ma.get('vars', {})]:
        old, new = ma['vars'].get(key), mb.get('vars', {}).get(key)
        if old != new:
            add('var_changed', key, old, new, '~ global var {}: {} -> {}'.format(key, show(old), show(new)))
    ta, tb = ma.get('tests', {}), mb.get('tests', {})
    for test in list(ta) + [t for t in tb if t not in ta]:
        if test not in tb or test not in ta:
            add('test_added' if test not in ta else 'test_removed', test, test in ta, test in tb,
                '{} test {}'.format('+' if test not in ta else '-', test))
            continue
        x, y = ta[test], tb[test]
        if x['enabled'] != y['enabled']:
            add('test_enabled', test, x['enabled'], y['enabled'], '~ test {} enabled: {} -> {}'.format(test, x['enabled'], y['enabled']))
        if x['design'] != y['design']:
            add('test_design', test, x['design'], y['design'], '~ test {} design: {} -> {}'.format(test, '/'.join(map(str, x['design'])), '/'.join(map(str, y['design']))))
        for key in list(x['vars']) + [k for k in y['vars'] if k not in x['vars']]:
            old, new = x['vars'].get(key), y['vars'].get(key)
            if old != new:
                add('test_var_changed', test + '.' + key, old, new, '~ test var {}.{}: {} -> {}'.format(test, key, show(old), show(new)))
        for ana in list(x['analyses']) + [k for k in y['analyses'] if k not in x['analyses']]:
            if ana not in y['analyses']:
                add('analysis_disabled', test + '.' + ana, True, False, '- analysis {}.{} disabled'.format(test, ana))
                continue
            if ana not in x['analyses']:
                add('analysis_enabled', test + '.' + ana, False, True, '+ analysis {}.{} enabled'.format(test, ana))
            ox, oy = x['analyses'].get(ana, {}), y['analyses'][ana]
            for key in list(ox) + [k for k in oy if k not in ox]:
                old, new = ox.get(key), oy.get(key)
                if old != new:
                    kind = 'option_added' if key not in ox else 'option_removed' if key not in oy else 'option_changed'
                    add(kind, '{}.{}.{}'.format(test, ana, key), old, new,
                        '~ analysis {}.{} option {}: {} -> {}'.format(test, ana, key, show(old), show(new)))
    ca, cb = ma.get('corners', {}), mb.get('corners', {})
    for corner in list(ca) + [c for c in cb if c not in ca]:
        if corner not in cb or corner not in ca:
            add('corner_added' if corner not in ca else 'corner_removed', corner, corner in ca, corner in cb,
                '{} corner {}'.format('+' if corner not in ca else '-', corner))
        elif ca[corner]['enabled'] != cb[corner]['enabled']:
            add('corner_enabled', corner, ca[corner]['enabled'], cb[corner]['enabled'],
                '~ corner {}: {} -> {}'.format(corner, *('enabled' if v else 'disabled' for v in (ca[corner]['enabled'], cb[corner]['enabled']))))
    if ma.get('run_mode') != mb.get('run_mode') and ma.get('available') and mb.get('available'):
        add('run_mode', 'run_mode', ma.get('run_mode'), mb.get('run_mode'), '~ run mode: {} -> {}'.format(ma.get('run_mode'), mb.get('run_mode')))
    if ma.get('available') != mb.get('available'):
        add('maestro_readable', 'maestro', ma.get('available'), mb.get('available'),
            '~ maestro readable: {} -> {}'.format(ma.get('available'), mb.get('available')))
    if ma.get('job_policy') != mb.get('job_policy'):
        add('job_policy', 'job_policy', ma.get('job_policy'), mb.get('job_policy'),
            '~ global job policy: {} -> {}'.format(show(ma.get('job_policy')), show(mb.get('job_policy'))))
    for test in ta:
        if test not in tb:
            continue
        x, y = ta[test], tb[test]
        if x.get('outputs') != y.get('outputs'):
            add('outputs', test, x.get('outputs'), y.get('outputs'),
                '~ test {} outputs: {} -> {}'.format(test, show(x.get('outputs')), show(y.get('outputs'))))
        if x.get('job_policy') != y.get('job_policy'):
            add('test_job_policy', test, x.get('job_policy'), y.get('job_policy'),
                '~ test {} job policy: {} -> {}'.format(test, show(x.get('job_policy')), show(y.get('job_policy'))))
    xa, xb = a['schematic'].get('terminals', {}), b['schematic'].get('terminals', {})
    for term in list(xa) + [t for t in xb if t not in xa]:
        if xa.get(term) != xb.get(term):
            add('terminal', term, xa.get(term), xb.get(term),
                '~ schematic terminal {}: {} -> {}'.format(term, show(xa.get(term)), show(xb.get(term))))
    return changes


def prune_noops(dump, norm):
    """Remove requests that already hold from the EXECUTION plan. Returns (pruned, skipped texts)."""
    norm = copy.deepcopy(norm)
    insts, md = dump['schematic']['instances'], dump['maestro']
    skipped = []
    for name in list(norm['schematic']['params']):
        for key, value in list(norm['schematic']['params'][name].items()):
            cur = insts[name]['params']
            if (value is None and key not in cur) or (value is not None and cur.get(key) == value):
                skipped.append('param {}.{} already {}'.format(name, key, _show(value, None)))
                del norm['schematic']['params'][name][key]
        if not norm['schematic']['params'][name]:
            del norm['schematic']['params'][name]
    for name in list(norm['schematic']['connect']):
        for pin, net in list(norm['schematic']['connect'][name].items()):
            if insts[name]['terms'].get(pin) == net:
                skipped.append('connection {}.{} already {}'.format(name, pin, net))
                del norm['schematic']['connect'][name][pin]
        if not norm['schematic']['connect'][name]:
            del norm['schematic']['connect'][name]
    for key, value in list(norm['maestro']['vars'].items()):
        if md.get('vars', {}).get(key) == value:
            skipped.append('global var {} already {}'.format(key, _show(value, None)))
            del norm['maestro']['vars'][key]
    for test in list(norm['maestro']['test_vars']):
        for key, value in list(norm['maestro']['test_vars'][test].items()):
            if md['tests'][test]['vars'].get(key) == value:
                skipped.append('test var {}.{} already {}'.format(test, key, _show(value, None)))
                del norm['maestro']['test_vars'][test][key]
        if not norm['maestro']['test_vars'][test]:
            del norm['maestro']['test_vars'][test]
    for test in list(norm['maestro']['analyses']):
        for ana in list(norm['maestro']['analyses'][test]):
            opts = norm['maestro']['analyses'][test][ana]
            current = md['tests'][test]['analyses'].get(ana)
            if opts.get('@enabled') is True and current is not None:
                skipped.append('analysis {}.{} already enabled'.format(test, ana))
                del opts['@enabled']
            if current is not None:
                for key in [k for k in opts if k != '@enabled' and current.get(k) == opts[k]]:
                    skipped.append('analysis {}.{} option {} already {}'.format(test, ana, key, _show(opts[key], None)))
                    del opts[key]
            if not opts:
                del norm['maestro']['analyses'][test][ana]
        if not norm['maestro']['analyses'][test]:
            del norm['maestro']['analyses'][test]
    for corner in list(norm['maestro']['corners']):
        if md['corners'][corner]['enabled'] == norm['maestro']['corners'][corner]['enabled']:
            skipped.append('corner {} already {}'.format(corner, 'enabled' if md['corners'][corner]['enabled'] else 'disabled'))
            del norm['maestro']['corners'][corner]
    return norm, skipped


def plan_edits(dump, edits, symbols=None):
    """Validated edits (requests that already hold removed) + expected state + change summary."""
    norm, noop = prune_noops(dump, normalize_edits(dump, edits, symbols))
    expected = expected_dump(dump, norm)
    return {'edits': norm, 'expected': expected, 'diff': dump_diff(dump, expected),
            'diff_full': dump_diff(dump, expected, full=True), 'unchanged': noop}


def diff_text(plan, full=False):
    lines = [c['text'] for c in plan['diff_full' if full else 'diff']] or ['(no changes)']
    if plan.get('unchanged'):
        lines += ['', 'Already at the requested value (skipped):'] + ['  ' + x for x in plan['unchanged']]
    return '\n'.join(lines)


# --------------------------------------------------------------------------- native apply (on the copy)

APPLY_HELPERS = r'''
procedure(calDtbPinPoint(inst termName)
 let((term fig)
  term=dbFindTermByName(inst~>master termName)
  unless(term error("Instance %s has no terminal %s" inst~>name termName))
  fig=car(car(term~>pins)~>figs)
  unless(fig fig=car(term~>pins)~>fig)
  unless(fig error("Terminal %s of %s has no pin figure" termName inst~>name))
  dbTransformPoint(centerBox(fig~>bBox) inst~>transform)))
procedure(calDtbNear(a b) abs(xCoord(a)-xCoord(b))<0.002 && abs(yCoord(a)-yCoord(b))<0.002)
procedure(calDtbOnSeg(p a b)
 let((dx dy len2 cross dot tol)
  dx=xCoord(b)-xCoord(a) dy=yCoord(b)-yCoord(a) len2=dx*dx+dy*dy tol=0.002
  if(len2<1e-12 then calDtbNear(p a) else
   cross=(xCoord(p)-xCoord(a))*dy-(yCoord(p)-yCoord(a))*dx
   dot=(xCoord(p)-xCoord(a))*dx+(yCoord(p)-yCoord(a))*dy
   abs(cross)/sqrt(len2)<tol && dot>=-tol*sqrt(len2) && dot<=len2+tol*sqrt(len2))))
procedure(calDtbOnWire(p w)
 let((pts hit) pts=w~>points
  while(cdr(pts) && !hit when(calDtbOnSeg(p car(pts) cadr(pts)) hit=t) pts=cdr(pts))
  hit))
procedure(calDtbIsWire(s) s~>objType=="line" && s~>layerName=="wire")
procedure(calDtbPinPoints(cv)
 let((pts)
  foreach(i cv~>instances when(i~>master foreach(mt i~>master~>terminals
   errset(pts=cons(list(i mt~>name calDtbPinPoint(i mt~>name)) pts)))))
  pts))
; Bounding boxes of every other connection figure: top-level terminal pin figures and
; any non-wire, non-label shape (pin shapes, dots, ...).  Anything touching counts as shared.
procedure(calDtbFigBoxes(cv)
 let((boxes)
  foreach(term cv~>terminals foreach(pin term~>pins
   foreach(fig append(pin~>figs if(pin~>fig list(pin~>fig) nil)) when(fig && fig~>bBox boxes=cons(fig~>bBox boxes)))))
  foreach(s cv~>shapes
   unless(calDtbIsWire(s) || s~>objType=="label" when(s~>bBox boxes=cons(s~>bBox boxes))))
  boxes))
procedure(calDtbInBox(p b)
 xCoord(p)>=xCoord(car(b))-0.002 && xCoord(p)<=xCoord(cadr(b))+0.002 &&
 yCoord(p)>=yCoord(car(b))-0.002 && yCoord(p)<=yCoord(cadr(b))+0.002)
procedure(calDtbWireTouchesBox(w b)
 let((hit)
  foreach(pt w~>points when(calDtbInBox(pt b) hit=t))
  when(calDtbOnWire(centerBox(b) w) hit=t)
  hit))
; Remove the wire stub(s) of one pin: a wire with one end on the pin and touching
; nothing else (other wires, other instance pins, top-level terminals/pin figures,
; any other connection shape).  Labels lying on a removed stub go too.
; strict: anything shared is an error (cannot reroute safely); otherwise it is kept.
procedure(calDtbRemoveStubs(cv inst termName strict)
 let((p pins boxes wires busy q removed)
  p=calDtbPinPoint(inst termName)
  pins=calDtbPinPoints(cv)
  boxes=calDtbFigBoxes(cv)
  foreach(e pins
   when(!(car(e)==inst && cadr(e)==termName) && calDtbNear(caddr(e) p) && strict
    error("Pin %s.%s touches pin %s.%s directly; reconnecting it is not supported" inst~>name termName car(e)~>name cadr(e))))
  foreach(b boxes
   when(calDtbInBox(p b) && strict
    error("Pin %s.%s touches a schematic terminal or other connection figure; reconnecting it is not supported" inst~>name termName)))
  foreach(w cv~>shapes
   when(calDtbIsWire(w)
    if(calDtbNear(car(w~>points) p) || calDtbNear(car(last(w~>points)) p) then wires=cons(w wires)
    else when(calDtbOnWire(p w) && strict
     error("Pin %s.%s sits on a wire that continues to other objects; reconnecting it is not supported" inst~>name termName)))))
  foreach(w wires
   q=if(calDtbNear(car(w~>points) p) car(last(w~>points)) car(w~>points))
   busy=nil
   foreach(w2 cv~>shapes
    when(calDtbIsWire(w2) && w2!=w &&
         (calDtbOnWire(car(w2~>points) w) || calDtbOnWire(car(last(w2~>points)) w) || calDtbOnWire(q w2))
     busy=t))
   foreach(e pins
    when(!(car(e)==inst && cadr(e)==termName) && calDtbOnWire(caddr(e) w) busy=t))
   foreach(b boxes when(calDtbWireTouchesBox(w b) busy=t))
   if(busy then
    when(strict error("Pin %s.%s is wired to other objects (wire, pin or terminal); reconnecting it is not supported" inst~>name termName))
   else
    foreach(s cv~>shapes
     when(s~>objType=="label" && s~>xy && calDtbOnWire(s~>xy w) dbDeleteObject(s)))
    dbDeleteObject(w)
    removed=cons(termName removed)))
  removed))
; Store the value as an instance property (like Edit Properties without running CDF
; callbacks).  Type: existing property type, else the CDF parameter type, else string/boolean.
procedure(calDtbSetParam(inst name val)
 let((prop cdf par vtype)
  prop=dbFindProp(inst name)
  cdf=cdfGetInstCDF(inst)
  par=when(cdf cdfFindParamByName(cdf name))
  vtype=cond(
   (prop prop~>valueType)
   (par && par~>paramType=="boolean" "boolean")
   (par && par~>paramType=="int" "int")
   (par && par~>paramType=="float" "float")
   (stringp(val) "string")
   (t "boolean"))
  case(vtype
   ("boolean" dbReplaceProp(inst name "boolean" if(stringp(val) member(lowerCase(val) '("t" "true" "yes" "1")) val)))
   ("int" dbReplaceProp(inst name "int" if(stringp(val) atoi(val) val)))
   ("float" dbReplaceProp(inst name "float" if(stringp(val) atof(val) val)))
   (t dbReplaceProp(inst name vtype val)))
  unless(dbFindProp(inst name) error("Cannot set parameter %s on %s" name inst~>name))))
procedure(calDtbDelParam(inst name)
 when(dbFindProp(inst name) dbDeletePropByName(inst name)))
'''


def _err(message):
    """SKILL error() with the message fully escaped (names may contain any character)."""
    return 'error({})'.format(sq(message))


def apply_skill(dump, plan, result_path, projdir):
    """SKILL body applying the plan to the (copied) cellviews in one Cadence session."""
    from .backend import NATIVE_HELPERS
    norm = plan['edits']
    lib, cell = dump['library'], dump['cell']
    sch_view, mae_view = dump['schematic_view'], dump['maestro_view']
    body = ['calDtbOut=outfile({})'.format(sq(result_path)),
            'unless(calDtbOut error("Cannot write the apply report"))',
            'procedure(calDtbP(@rest xs) fprintf(calDtbOut "%L\\n" xs) drain(calDtbOut))',
            'procedure(calDtbLit(v) if(stringp(v) list("s" v) list("l" sprintf(nil "%L" v))))',
            NATIVE_HELPERS, APPLY_HELPERS]
    lines = []
    s = norm['schematic']
    if has_schematic_edits(norm):
        lines += ['calDtbCv=dbOpenCellViewByType({} {} {} "" "a")'.format(sq(lib), sq(cell), sq(sch_view)),
                  'unless(calDtbCv && calDtbCv~>mode=="a" {})'.format(_err('Schematic {}/{}/{} cannot be opened for edit'.format(lib, cell, sch_view))),
                  'calDtbBefore=schCheck(calDtbCv)',
                  'calDtbP("SCHCHECK_BEFORE" car(calDtbBefore) cadr(calDtbBefore))']
        for name in s['delete']:
            lines += ['calDtbI=dbFindAnyInstByName(calDtbCv {})'.format(sq(name)),
                      'unless(calDtbI {})'.format(_err('Instance {} not found'.format(name))),
                      'when(calDtbI~>master foreach(calMt calDtbI~>master~>terminals calDtbRemoveStubs(calDtbCv calDtbI calMt~>name nil)))',
                      'dbDeleteObject(calDtbI)']
        for name, params in s['params'].items():
            lines += ['calDtbI=dbFindAnyInstByName(calDtbCv {})'.format(sq(name)),
                      'unless(calDtbI {})'.format(_err('Instance {} not found'.format(name)))]
            for key, value in params.items():
                lines.append('calDtbDelParam(calDtbI {})'.format(sq(key)) if value is None else
                             'calDtbSetParam(calDtbI {} {})'.format(sq(key), skill_value(value)))
        for name, pins in s['connect'].items():
            lines += ['calDtbI=dbFindAnyInstByName(calDtbCv {})'.format(sq(name)),
                      'unless(calDtbI {})'.format(_err('Instance {} not found'.format(name)))]
            for pin, net in pins.items():
                lines += ['calDtbRemoveStubs(calDtbCv calDtbI {} t)'.format(sq(pin)),
                          'calStub(calDtbCv calDtbI {} {})'.format(sq(pin), sq(net))]
        for item in s['add']:
            lines += ['calDtbM=dbOpenCellViewByType({} {} {} "" "r")'.format(sq(item['lib']), sq(item['cell']), sq(item['view'])),
                      'unless(calDtbM {})'.format(_err('Cannot open master {}/{}/{}'.format(item['lib'], item['cell'], item['view']))),
                      'calDtbI=dbCreateInst(calDtbCv calDtbM {} list({} {}) {})'.format(
                          sq(item['name']), repr(float(item['xy'][0])), repr(float(item['xy'][1])), sq(item['orient'])),
                      'unless(calDtbI {})'.format(_err('Cannot place {}'.format(item['name'])))]
            lines += ['calDtbSetParam(calDtbI {} {})'.format(sq(k), skill_value(v)) for k, v in item['params'].items()]
            lines += ['calStub(calDtbCv calDtbI {} {})'.format(sq(p), sq(n)) for p, n in item['connect'].items()]
        lines += ['calDtbAfter=schCheck(calDtbCv)',
                  'calDtbP("SCHCHECK_AFTER" car(calDtbAfter) cadr(calDtbAfter))',
                  'when(car(calDtbAfter)>car(calDtbBefore) error("Schematic check found %d new error(s); not saved" car(calDtbAfter)-car(calDtbBefore)))',
                  'unless(dbSave(calDtbCv) error("dbSave failed for the schematic"))',
                  'calDtbP("SAVED" "schematic")',
                  'dbClose(calDtbCv) calDtbCv=nil']
    m = norm['maestro']
    if has_maestro_edits(norm):
        lines += ['envSetVal("asimenv.startup" "projectDir" \'string {})'.format(sq(projdir)),
                  'calDtbS=maeOpenSetup({} {} {} ?mode "a")'.format(sq(lib), sq(cell), sq(mae_view)),
                  'unless(calDtbS {})'.format(_err('Maestro {}/{}/{} cannot be opened'.format(lib, cell, mae_view))),
                  'calDtbSdb=axlGetMainSetupDB(calDtbS)']
        lines += ['maeSetVar({} {} ?session calDtbS)'.format(sq(k), sq(v)) for k, v in m['vars'].items()]
        for test, values in m['test_vars'].items():
            lines += ['maeSetVar({} {} ?typeName "test" ?typeValue list({}) ?session calDtbS)'.format(sq(k), sq(v), sq(test))
                      for k, v in values.items()]
        for test, analyses in m['analyses'].items():
            for ana, options in analyses.items():
                opts = [(k, v) for k, v in options.items() if k != '@enabled']
                call = 'maeSetAnalysis({} {} ?enable {}'.format(sq(test), sq(ana), 't' if options.get('@enabled', True) else 'nil')
                if opts:
                    call += ' ?options list({})'.format(' '.join('list({} {})'.format(sq(k), skill_value(v)) for k, v in opts))
                lines.append(call + ' ?session calDtbS)')
        for corner, spec in m['corners'].items():
            lines += ['calDtbC=axlGetCorner(calDtbSdb {})'.format(sq(corner)),
                      'unless(calDtbC {})'.format(_err('Corner {} not found'.format(corner))),
                      'axlSetEnabled(calDtbC {})'.format('t' if spec['enabled'] else 'nil')]
        lines += ['maeSaveSetup(?session calDtbS)', 'calDtbP("SAVED" "maestro")',
                  'maeCloseSession(?session calDtbS ?forceClose t) calDtbS=nil']
    body += ['calDtbCv=nil calDtbS=nil', 'unwindProtect(progn(', *lines, 'calDtbP("DONE")', ') progn(',
             'when(calDtbCv errset(dbClose(calDtbCv)))',
             'when(calDtbS errset(maeCloseSession(?session calDtbS ?forceClose t)))',
             'close(calDtbOut)))']
    return '\n'.join(body) + '\n'


def parse_apply_report(path):
    report = {'saved': [], 'schcheck_before': None, 'schcheck_after': None, 'done': False}
    if not os.path.isfile(path):
        return report
    for line in Path(path).read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            rec = parse_skill(line)
        except ValueError:
            continue
        kind, a = rec[0], rec[1:]
        if kind == 'SAVED':
            report['saved'].append(a[0])
        elif kind in ('SCHCHECK_BEFORE', 'SCHCHECK_AFTER'):
            report[kind.lower()] = {'errors': a[0], 'warnings': a[1]}
        elif kind == 'DONE':
            report['done'] = True
    return report


# --------------------------------------------------------------------------- private copy

COPY_SKILL = r'''
calDtbOut=outfile(%(out)s)
procedure(calDtbP(@rest xs) fprintf(calDtbOut "%%L\n" xs) drain(calDtbOut))
unless(ddGetObj(%(to_lib)s) error("Target library %%s is not defined in this workspace" %(to_lib)s))
when(ddGetObj(%(to_lib)s %(new)s) error("Cell %%s/%%s already exists" %(to_lib)s %(new)s))
calDtbSrc=dbOpenCellViewByType(%(lib)s %(cell)s %(sch)s "" "r")
unless(calDtbSrc error("Cannot open %%s/%%s/%%s" %(lib)s %(cell)s %(sch)s))
calDtbDst=dbCopyCellView(calDtbSrc %(to_lib)s %(new)s %(sch)s)
unless(calDtbDst error("Copying the schematic failed"))
dbClose(calDtbDst) dbClose(calDtbSrc)
calDtbP("SRC" ddGetObj(%(lib)s)~>readPath)
calDtbP("DST" ddGetObj(%(to_lib)s)~>readPath)
calDtbP("END")
close(calDtbOut)
'''


def _ignore_copy(directory, names):
    return {n for n in names if n.endswith(('.cdslck', '.lck', '~')) or '.cdslck.' in n}


def _state_tests(setup_dir, src_lib, src_cell):
    """{test: view} of the tests in active.state whose design is src_lib/src_cell."""
    out = {}
    tree = ET.parse(os.path.join(setup_dir, 'active.state'))
    for test in tree.iter('Test'):
        for field in test.iter('field'):
            if field.get('Name') != 'designInfo' or not field.text:
                continue
            try:
                info = parse_skill(field.text)
            except ValueError:
                continue
            if isinstance(info, list) and len(info) >= 3 and info[0] == src_lib and info[1] == src_cell:
                out[test.get('Name')] = str(info[2])
    return out


def setup_views(setup_dir, src_lib, src_cell):
    """Design views used by the tests that run on src_lib/src_cell (active.state and maestro.sdb)."""
    views = set(_state_tests(setup_dir, src_lib, src_cell).values())
    tree = ET.parse(os.path.join(setup_dir, 'maestro.sdb'))
    for opts in tree.iter('tooloptions'):
        values = {}
        for option in opts.findall('option'):
            value = option.find('value')
            if value is not None and (option.text or '').strip() in ('lib', 'cell', 'view'):
                values[(option.text or '').strip()] = value
        if 'lib' in values and 'cell' in values and values['lib'].text == src_lib and values['cell'].text == src_cell:
            if 'view' in values and values['view'].text:
                views.add(values['view'].text)
    return sorted(views)


def rebind_setup(setup_dir, src_lib, src_cell, dst_lib, dst_cell, views=None):
    """Point tests that ran on src_lib/src_cell at the copy. Returns the design views of the retargeted tests.

    views: only tests whose design view is in this set are retargeted (views that exist in the copy);
    the other tests keep pointing at the original.  None retargets every test."""
    allowed = None if views is None else set(views)
    state_view = _state_tests(setup_dir, src_lib, src_cell)
    done = set()
    state = os.path.join(setup_dir, 'active.state')
    tree = ET.parse(state)
    changed = False
    for field in tree.iter('field'):
        if field.get('Name') != 'designInfo' or not field.text:
            continue
        try:
            info = parse_skill(field.text)
        except ValueError:
            continue
        if isinstance(info, list) and len(info) >= 3 and info[0] == src_lib and info[1] == src_cell:
            if allowed is not None and str(info[2]) not in allowed:
                continue
            done.add(str(info[2]))
            info = [dst_lib, dst_cell] + [str(x) for x in info[2:]]
            field.text = '(' + ' '.join(sq(x) for x in info) + ')'
            changed = True
    if changed:
        tree.write(state, encoding='utf-8', xml_declaration=True)
    sdb = os.path.join(setup_dir, 'maestro.sdb')
    tree = ET.parse(sdb)
    changed = False
    owner = {}
    for test in tree.iter('test'):
        for opts in test.iter('tooloptions'):
            owner[opts] = (test.text or '').strip()
    for opts in tree.iter('tooloptions'):
        values = {}
        for option in opts.findall('option'):
            value = option.find('value')
            if value is not None and (option.text or '').strip() in ('lib', 'cell', 'view'):
                values[(option.text or '').strip()] = value
        if not ('lib' in values and 'cell' in values and values['lib'].text == src_lib and values['cell'].text == src_cell):
            continue
        view = values['view'].text if 'view' in values and values['view'].text else state_view.get(owner.get(opts))
        if allowed is not None and view is not None and view not in allowed:
            continue
        values['lib'].text, values['cell'].text = dst_lib, dst_cell
        if view:
            done.add(view)
        changed = True
    if changed:
        tree.write(sdb, encoding='utf-8', xml_declaration=True)
    return sorted(done)


def copy_config(src_dir, dst_dir, src_lib, src_cell, dst_lib, dst_cell):
    """Copy a config view and point its top design (and instance bindings) at the copy."""
    shutil.copytree(src_dir, dst_dir, ignore=_ignore_copy)
    for name in os.listdir(dst_dir):
        path = os.path.join(dst_dir, name)
        if name.endswith('.cfg') and os.path.isfile(path):
            text = Path(path).read_text(encoding='utf-8')
            text = text.replace('{}.{}:'.format(src_lib, src_cell), '{}.{}:'.format(dst_lib, dst_cell))
            text = re.sub(r'(?m)^config\s+{}\s*;'.format(re.escape(src_cell)), 'config {};'.format(dst_cell), text)
            Path(path).write_text(text, encoding='utf-8')


# --------------------------------------------------------------------------- orchestration

class DirectTB:
    """An existing TB (read-only) and its private copy (edited)."""

    def __init__(self, backend, context, lib, cell, schematic_view='schematic', maestro_view='maestro', log=None):
        for value, what in ((lib, 'library'), (cell, 'cell')):
            if not NAME_RE.fullmatch(str(value)):
                raise DirectTBError('Invalid {} name: {!r}'.format(what, value))
        for value in (schematic_view, maestro_view):
            if not VIEW_RE.fullmatch(str(value)):
                raise DirectTBError('Invalid view name: {!r}'.format(value))
        self.backend, self.context = backend, context
        self.lib, self.cell, self.sch_view, self.mae_view = lib, cell, schematic_view, maestro_view
        self.copy_lib = self.copy_cell = None
        self.log = log or (lambda message: None)
        self.dump = None
        self.symbols = {}

    def folder(self, purpose):
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        path = RUN_ROOT / '{}_{}_{}_{}_{}'.format(self.lib, self.cell, purpose, stamp, uuid.uuid4().hex[:4])
        path.mkdir(parents=True, exist_ok=True)
        return path

    def read(self, lib=None, cell=None, folder=None):
        """Read-only native dump of lib/cell (default: the copy if made, else the original)."""
        lib = lib or self.copy_lib or self.lib
        cell = cell or self.copy_cell or self.cell
        folder = Path(folder or self.folder('read'))
        out = folder / ('dump_' + uuid.uuid4().hex[:6] + '.txt')
        self.log('Reading {}/{} ...'.format(lib, cell))
        self.backend.native(self.context, read_skill(lib, cell, self.sch_view, self.mae_view, str(out), str(folder / 'sim')),
                            folder, timeout=600)
        self.dump = parse_dump(out.read_text(encoding='utf-8', errors='replace'), lib, cell, self.sch_view, self.mae_view)
        return self.dump

    def make_copy(self, to_lib=None, name=None):
        """Copy schematic + Maestro (+ the config view the tests use) into to_lib/name."""
        to_lib, name = to_lib or self.lib, name or copy_name(self.cell)
        for value in (to_lib, name):
            if not NAME_RE.fullmatch(str(value)):
                raise DirectTBError('Invalid name: {!r}'.format(value))
        if (to_lib, name) == (self.lib, self.cell):
            raise DirectTBError('The copy must be a different cell.')
        folder = self.folder('copy')
        out = folder / 'copy.txt'
        self.log('Copying {}/{} to {}/{} ...'.format(self.lib, self.cell, to_lib, name))
        self.backend.native(self.context, COPY_SKILL % {
            'out': sq(out), 'lib': sq(self.lib), 'cell': sq(self.cell), 'sch': sq(self.sch_view),
            'to_lib': sq(to_lib), 'new': sq(name)}, folder, timeout=600)
        paths = {rec[0]: rec[1] for rec in (parse_skill(l) for l in out.read_text(encoding='utf-8').splitlines() if l.strip())
                 if isinstance(rec, list) and len(rec) == 2}
        src, dst = Path(paths['SRC']) / self.cell, Path(paths['DST']) / name
        info = {'library': to_lib, 'cell': name, 'path': str(dst), 'copied': [self.sch_view], 'warnings': []}
        try:
            if (src / self.mae_view).is_dir():
                from .maestro_runtime import clone_setup_without_history
                info['history_entries_removed'] = clone_setup_without_history(str(src / self.mae_view), str(dst / self.mae_view))
                info['copied'].append(self.mae_view)
                # copy the design views first; only tests whose view exists in the copy are retargeted,
                # the others keep running on the original (docs/DIRECT_TB.md, Limits)
                present = []
                for view in setup_views(str(dst / self.mae_view), self.lib, self.cell):
                    if view == self.sch_view or (dst / view).exists():
                        present.append(view)
                    elif (src / view / 'expand.cfg').is_file():
                        copy_config(str(src / view), str(dst / view), self.lib, self.cell, to_lib, name)
                        info['copied'].append(view)
                        present.append(view)
                    else:
                        info['warnings'].append('tests use view {} of the original, which was not copied; they keep '
                                                'pointing at the original'.format(view))
                info['retargeted_views'] = rebind_setup(str(dst / self.mae_view), self.lib, self.cell, to_lib, name, present)
            else:
                info['warnings'].append('no {} view: only the schematic was copied'.format(self.mae_view))
        except Exception:
            shutil.rmtree(str(dst), ignore_errors=True)   # the half-made copy is ours
            raise
        (folder / 'copy.json').write_text(json.dumps(info, indent=1), encoding='utf-8')
        self.copy_lib, self.copy_cell = to_lib, name
        self.dump = None
        return info

    def fetch_symbols(self, edits):
        for item in ((edits.get('schematic') or {}).get('add') or []) if isinstance(edits, dict) else []:
            if isinstance(item, dict) and isinstance(item.get('lib'), str) and isinstance(item.get('cell'), str):
                key = item['lib'] + '/' + item['cell']
                if key not in self.symbols:
                    self.symbols[key] = self.backend.symbol(self.context, item['lib'], item['cell'])
        return self.symbols

    def apply(self, edits):
        """Apply edits to the private copy (make_copy first). Returns a result dict."""
        if not self.copy_cell:
            raise DirectTBError('Make the private copy first; the original is never edited.')
        dump = self.dump if self.dump and (self.dump['library'], self.dump['cell']) == (self.copy_lib, self.copy_cell) else self.read()
        self.fetch_symbols(edits)
        plan = plan_edits(dump, edits, self.symbols)
        folder = self.folder('apply')
        result = {'library': self.copy_lib, 'cell': self.copy_cell, 'folder': str(folder),
                  'changes': [c['text'] for c in plan['diff_full']], 'unchanged': plan['unchanged']}
        if not plan['diff']:
            result['status'] = 'nothing_to_do'
            return result
        report_path = folder / 'apply_report.txt'
        self.log('Editing the copy {}/{} ...'.format(self.copy_lib, self.copy_cell))
        self.backend.native(self.context, apply_skill(dump, plan, str(report_path), str(folder / 'sim')), folder, timeout=900)
        result['report'] = parse_apply_report(str(report_path))
        if not result['report']['done']:
            raise DirectTBError('Editing the copy did not complete; see ' + str(folder))
        result['status'] = 'applied'
        self.dump = None
        (folder / 'result.json').write_text(json.dumps(result, indent=1, default=str), encoding='utf-8')
        return result


def summarize(dump):
    """Human-readable overview of a dump (CLI)."""
    s, m = dump['schematic'], dump['maestro']
    lines = ['{}/{}  schematic view {!r}, maestro view {!r}'.format(dump['library'], dump['cell'], dump['schematic_view'], dump['maestro_view']),
             'instances: {}'.format(len(s['instances']))]
    for name, inst in s['instances'].items():
        conn = ' '.join('{}={}'.format(p, _net(n)) for p, n in inst['terms'].items())
        lines.append('  {:<12} {}/{}  {}'.format(name, inst['lib'], inst['cell'], conn))
    if not m.get('available'):
        lines.append('maestro: not readable ({})'.format(m.get('error')))
    else:
        for test, t in m['tests'].items():
            lines.append('test {} ({}) design {}'.format(test, 'enabled' if t['enabled'] else 'disabled', '/'.join(map(str, t['design']))))
            lines.append('  analyses: ' + (', '.join(t['analyses']) or 'none'))
            lines.append('  vars: ' + ', '.join('{}={}'.format(k, _show(v, 40)) for k, v in t['vars'].items()))
            outs = t['outputs']
            lines.append('  outputs: ' + (outs if isinstance(outs, str) else '{} readable'.format(len(outs))))
        lines.append('global vars: ' + (', '.join('{}={}'.format(k, _show(v, 40)) for k, v in m['vars'].items()) or 'none'))
        lines.append('corners: ' + (', '.join('{}({})'.format(c, 'on' if v['enabled'] else 'off') for c, v in m['corners'].items()) or 'none'))
        lines.append('run mode: {}'.format(m.get('run_mode')))
        jp = m.get('job_policy')
        lines.append('job policy: {}'.format(jp.get('name') if isinstance(jp, dict) else jp))
    return '\n'.join(lines)


# --------------------------------------------------------------------------- CLI

def _parser():
    p = argparse.ArgumentParser(prog='tank-scan-lab.sh --open-tb',
                                description='Open an existing TB as a private copy and edit the copy (the original is not modified).')
    p.add_argument('--open-tb', nargs=2, metavar=('LIB', 'CELL'), required=True)
    p.add_argument('--maestro', default='maestro', metavar='VIEW', help='Maestro view (default: maestro)')
    p.add_argument('--schematic-view', default='schematic', metavar='VIEW', help='schematic view (default: schematic)')
    p.add_argument('--dump', metavar='OUT_JSON', help='read-only dump of LIB/CELL (no copy)')
    p.add_argument('--apply', metavar='EDITS_JSON', help='copy LIB/CELL, then apply edits.json to the copy')
    p.add_argument('--dry-run', action='store_true', help='with --apply: print the change summary only (no copy)')
    p.add_argument('--to-lib', metavar='LIB', help='library of the copy (default: the source library)')
    p.add_argument('--copy-name', metavar='CELL', help='cell name of the copy (default: <CELL>_TSL_YYYYMMDD_HHMMSS)')
    p.add_argument('--workspace', default=DEFAULT_WORKSPACE, help='Virtuoso workspace with cds.lib (default: %(default)s)')
    p.add_argument('--lib', action='append', default=[], metavar='NAME=PATH', help='extra OA library (repeatable)')
    p.add_argument('--tank', action='store_true', help=argparse.SUPPRESS)
    return p


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if bool(args.apply) == bool(args.dump):
        parser.error('give exactly one of --apply EDITS_JSON or --dump OUT_JSON')
    from .backend import Backend
    extra = {}
    for item in args.lib:
        name, sep, path = item.partition('=')
        if not sep:
            parser.error('--lib expects NAME=PATH')
        extra[name] = os.path.abspath(path)

    def log(message):
        print('[open-tb] ' + message, file=sys.stderr, flush=True)

    def progress(event):
        message = event.get('message', '')
        if event.get('kind') == 'log' and event.get('level') == 'error':
            log(message)

    lib, cell = args.open_tb
    try:
        tb = DirectTB(Backend(progress), Backend.context({'workspace': os.path.abspath(args.workspace), 'extra_libraries': extra}),
                      lib, cell, args.schematic_view, args.maestro, log)
        if args.dump:
            dump = tb.read()
            Path(args.dump).write_text(json.dumps(dump, indent=1, default=str), encoding='utf-8')
            print(summarize(dump) + '\n\ndump written to ' + args.dump)
            return 0
        edits = json.loads(Path(args.apply).read_text(encoding='utf-8'))
        if args.dry_run:
            print(diff_text(plan_edits(tb.read(), edits, tb.fetch_symbols(edits)), full=True))
            print('\n(dry run: no copy made, nothing written)')
            return 0
        normalize_edits(tb.read(), edits, tb.fetch_symbols(edits))   # fail on invalid edits before copying
        info = tb.make_copy(args.to_lib, args.copy_name)
        print('private copy: {}/{} ({})'.format(info['library'], info['cell'], ', '.join(info['copied'])))
        for warning in info['warnings']:
            print('WARNING: ' + warning)
        result = tb.apply(edits)
        print('\n'.join(result['changes']) or '(no changes)')
        rep = result.get('report') or {}
        if rep.get('schcheck_after'):
            print('schCheck: {errors} error(s), {warnings} warning(s)'.format(**rep['schcheck_after']))
        print('edited copy: {}/{}  (evidence: {})'.format(tb.copy_lib, tb.copy_cell, result['folder']))
        return 0
    except (DirectTBError, OSError, ValueError, RuntimeError) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

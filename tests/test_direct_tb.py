"""Existing TB as a private copy: pure-Python parts (no Cadence, no Tk)."""
import copy
import json
import os
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from caplab import direct_tb as D

RECORDS = r'''("FORMAT" 1)
("LIBPATH" "/LIBROOT")
("VIEWS" ("schematic" "maestro" "config"))
("CVTYPE" "schematic")
("INST" "I0" "analogLib" "indq" "symbol" (100.0 -0.9) "R0" ((99.14375 -1.55) (100.5875 -0.875)))
("PROP" "I0" "q" "string" ("s" "15"))
("PROP" "I0" "l" "string" ("s" "0.6n"))
("MTERM" "I0" "PLUS")
("PIN" "I0" "PLUS" (100.0 -0.9))
("MTERM" "I0" "MINUS")
("PIN" "I0" "MINUS" (100.0 -1.525))
("TERM" "I0" "MINUS" "N1")
("TERM" "I0" "PLUS" "P")
("INST" "V0" "analogLib" "vsource" "symbol" (-5.0 4.0) "R0" ((-5.73 3.6) (-4.41 4.02)))
("PROP" "V0" "smallSig" "boolean" ("s" "TRUE"))
("PROP" "V0" "vdc" "string" ("s" "VDD"))
("MTERM" "V0" "PLUS")
("MTERM" "V0" "MINUS")
("TERM" "V0" "PLUS" "VDD")
("TERM" "V0" "MINUS" "gnd!")
("INST" "A2" "HH" "arr" "symbol" (103.0 -1.0) "R0" ((103.0 -1.6) (105.0 -0.7)))
("MTERM" "A2" "SW<3:0>")
("MTERM" "A2" "VSS")
("TERM" "A2" "SW<3:0>" "B3,B2,B1,B0")
("WIRE" ((100.0 -0.9) (100.0 -0.55)))
("LABEL" "P" (100.0 -0.55) "wire")
("TEST" "T1" t "Lib" "Cell" "config")
("ANA" "T1" "ac")
("OPT" "T1" "ac" "anaName" ("s" "ac"))
("OPT" "T1" "ac" "useDiscrete" ("l" "t"))
("OPT" "T1" "ac" "values" ("l" "(\"1e6\" \"2e6\")"))
("OPT" "T1" "ac" "start" ("s" "1G"))
("OPT" "T1" "ac" "weird" ("l" "VAR(\"x\")"))
("TVAR" "T1" "VDD" ("s" "1.0"))
("OUT" "T1" ("s" "CODE") "VAR(\"CAL_POINT\")" "nil")
("TJOB" "T1" ("l" "(nil name \"Maestro Default\" maxjobs \"1\")"))
("TEST" "T2" nil "Lib" "Cell" "schematic")
("OUTNA" "T2")
("TJOB" "T2" ("l" "nil"))
("GVAR" "TEMP" ("s" "27"))
("CORNER" "C_TT" t)
("CORNER" "C_FF" nil)
("JOB" ("l" "(nil name \"Maestro Default\" maxjobs \"1\")"))
("RUNMODE" "Single Run, Sweeps and Corners")
("END")
'''


def sample_dump():
    return D.parse_dump(RECORDS, 'Lib', 'Cell')


RES = {'library': 'analogLib', 'cell': 'res', 'bbox': [-0.2, -0.4, 0.2, 0.4],
       'pins': [{'name': 'PLUS', 'xy': [0, 0.4]}, {'name': 'MINUS', 'xy': [0, -0.4]}]}


class SkillParsing(unittest.TestCase):
    def test_literals(self):
        self.assertEqual(D.parse_skill(r'("str" "a\tb\nc\"d" 1.5 3 t nil sym (1 "x"))'),
                         ['str', 'a\tb\nc"d', 1.5, 3, True, None, 'sym', [1, 'x']])
        self.assertEqual(D.parse_skill('-1.25e-3'), -0.00125)
        self.assertEqual(D.parse_skill('stdobj@0x2e7a2950'), 'stdobj@0x2e7a2950')
        self.assertEqual(D.parse_skill(r'"oct\101"'), 'octA')
        for bad in ('("a"', '"open', '(a))', 'a b'):
            with self.assertRaises(ValueError):
                D.parse_skill(bad)

    def test_decode_lit(self):
        self.assertEqual(D.decode_lit(['s', 'x']), 'x')
        self.assertEqual(D.decode_lit(['l', 't']), True)
        self.assertEqual(D.decode_lit(['l', '("a" "b")']), ['a', 'b'])
        self.assertEqual(D.decode_lit(['l', 'VAR("x")']), {'skill': 'VAR("x")'})

    def test_skill_value(self):
        self.assertEqual(D.skill_value('a"b'), r'"a\"b"')
        self.assertEqual(D.skill_value(True), 't')
        self.assertEqual(D.skill_value(None), 'nil')
        self.assertEqual(D.skill_value(2.0), '"2"')
        self.assertEqual(D.skill_value(['1', 2]), 'list("1" "2")')
        with self.assertRaises(D.DirectTBError):
            D.skill_value({'skill': 'VAR("x")'})


class DumpParsing(unittest.TestCase):
    def test_parse_dump(self):
        d = sample_dump()
        self.assertEqual(d['format'], D.DUMP_FORMAT)
        self.assertEqual(d['view_dirs'], {'schematic': '/LIBROOT/Cell/schematic', 'maestro': '/LIBROOT/Cell/maestro'})
        i0 = d['schematic']['instances']['I0']
        self.assertEqual(i0['params'], {'q': '15', 'l': '0.6n'})
        self.assertEqual(i0['terms'], {'PLUS': 'P', 'MINUS': 'N1'})
        self.assertEqual(i0['pins']['MINUS'], [100.0, -1.525])
        self.assertEqual(i0['bbox'], [[99.14375, -1.55], [100.5875, -0.875]])
        self.assertIs(d['schematic']['instances']['V0']['params']['smallSig'], True)
        self.assertEqual(d['schematic']['instances']['A2']['terms'], {'SW<3:0>': 'B3,B2,B1,B0', 'VSS': None})
        self.assertEqual(d['schematic']['wires'], [[[100.0, -0.9], [100.0, -0.55]]])
        m = d['maestro']
        self.assertTrue(m['available'])
        t1 = m['tests']['T1']
        self.assertEqual(t1['design'], ['Lib', 'Cell', 'config'])
        self.assertEqual(t1['analyses']['ac']['values'], ['1e6', '2e6'])
        self.assertIs(t1['analyses']['ac']['useDiscrete'], True)
        self.assertEqual(t1['analyses']['ac']['weird'], {'skill': 'VAR("x")'})
        self.assertEqual(t1['outputs'], [{'name': 'CODE', 'expression': 'VAR("CAL_POINT")', 'signal': None}])
        self.assertEqual(t1['job_policy'], {'name': 'Maestro Default', 'maxjobs': '1'})
        self.assertFalse(m['tests']['T2']['enabled'])
        self.assertEqual(m['tests']['T2']['outputs'], 'not readable')
        self.assertEqual(m['vars'], {'TEMP': '27'})
        self.assertEqual(m['corners'], {'C_TT': {'enabled': True}, 'C_FF': {'enabled': False}})
        self.assertEqual(m['run_mode'], 'Single Run, Sweeps and Corners')
        self.assertIn('I0', D.summarize(d))

    def test_incomplete_and_maestro_error(self):
        with self.assertRaises(D.DirectTBError):
            D.parse_dump(RECORDS.replace('("END")', ''), 'Lib', 'Cell')
        text = RECORDS.split('("TEST" "T1"')[0] + '("MAESTRO_ERROR" "Maestro view does not exist")\n("END")\n'
        d = D.parse_dump(text, 'Lib', 'Cell')
        self.assertFalse(d['maestro']['available'])
        with self.assertRaises(D.DirectTBError) as ctx:
            D.normalize_edits(d, {'maestro': {'vars': {'X': '1'}}})
        self.assertIn('not readable', str(ctx.exception))

    def test_bad_line_is_a_warning(self):
        d = D.parse_dump(RECORDS.replace('("CVTYPE" "schematic")', '("CVTYPE" "sch'), 'Lib', 'Cell')
        self.assertTrue(d['warnings'])


class EditsAndDiff(unittest.TestCase):
    EDITS = {'schematic': {'add': [{'name': 'R9', 'lib': 'analogLib', 'cell': 'res', 'params': {'r': 1000},
                                    'connect': {'PLUS': 'P', 'MINUS': 'gnd!'}}],
                           'delete': ['V0'], 'params': {'I0': {'q': '18', 'l': None}},
                           'connect': {'A2': {'VSS': 'gnd!'}}},
             'maestro': {'vars': {'TEMP': 50}, 'test_vars': {'T1': {'VDD': '1.1'}},
                         'analyses': {'T1': {'ac': {'start': '2G'}, 'dc': {'@enabled': True, 'saveOppoint': True}}},
                         'corners': {'C_FF': {'enabled': True}}}}

    def test_plan_and_diff(self):
        d = sample_dump()
        plan = D.plan_edits(d, self.EDITS, {'analogLib/res': RES})
        texts = [c['text'] for c in plan['diff']]
        self.assertTrue(any(t.startswith('+ instance R9  analogLib/res/symbol') and 'r="1000"' in t for t in texts), texts)
        self.assertIn('- instance V0  analogLib/vsource/symbol  (was: PLUS=VDD, MINUS=gnd!)', texts)
        self.assertIn('~ param I0.q: "15" -> "18"', texts)
        self.assertIn('~ param I0.l: "0.6n" -> (unset)', texts)
        self.assertIn('~ connection A2.VSS: (unconnected) -> gnd!', texts)
        self.assertIn('~ global var TEMP: "27" -> "50"', texts)
        self.assertIn('~ test var T1.VDD: "1.0" -> "1.1"', texts)
        self.assertIn('~ analysis T1.ac option start: "1G" -> "2G"', texts)
        self.assertIn('+ analysis T1.dc enabled', texts)
        self.assertIn('~ corner C_FF: disabled -> enabled', texts)
        added = plan['expected']['schematic']['instances']['R9']
        self.assertEqual(added['terms'], {'PLUS': 'P', 'MINUS': 'gnd!'})
        # default placement right of the existing instances, on the 1/16 grid
        self.assertGreater(added['xy'][0], 105.0)
        self.assertEqual(added['xy'][0] % 0.0625, 0)
        self.assertNotIn('(no changes)', D.diff_text(plan))

    def test_noop_reported(self):
        plan = D.plan_edits(sample_dump(), {'schematic': {'params': {'I0': {'q': '15'}}}, 'maestro': {'vars': {'TEMP': '27'}}})
        self.assertEqual(plan['diff'], [])
        self.assertIn('already', D.diff_text(plan))
        # no-ops are dropped from the executed plan too, not only from the summary
        plan = D.plan_edits(sample_dump(), {'schematic': {'params': {'I0': {'q': '18'}}, 'connect': {'I0': {'PLUS': 'P'}}}})
        self.assertEqual(plan['edits']['schematic']['connect'], {})
        body = D.apply_skill(sample_dump(), plan, '/r', '/s')
        self.assertNotIn('calDtbRemoveStubs(calDtbCv calDtbI "PLUS" t)', body)
        self.assertIn('calDtbSetParam(calDtbI "q" "18")', body)

    def test_validation_errors(self):
        d = sample_dump()
        bad = {'bogus': 1,
               'schematic': {'delete': ['NOPE', 'I0'], 'params': {'I0': {'q': '1'}, 'V0': {'bad name': '1', 'x': [1]}},
                             'connect': {'V0': {'NOPIN': 'a', 'PLUS': 'bad net'}},
                             'add': [{'name': 'A2', 'lib': 'a', 'cell': 'b'}, {'lib': 'analogLib', 'cell': 'res', 'connect': {'X': 'n'}},
                                     {'name': 'Z', 'lib': 'a', 'cell': 'b', 'orient': 'R45'}, {'name': 'Y', 'lib': 'a', 'cell': 'b', 'xy': [1]}]},
               'maestro': {'test_vars': {'NOTEST': {'a': '1'}}, 'analyses': {'T1': {'noise': {'x': '1'}, 'ac': {'@enabled': 'yes'}}},
                           'corners': {'C_XX': {'enabled': False}, 'C_TT': {'enabled': 'no'}}, 'vars': {'V': None}}}
        with self.assertRaises(D.DirectTBError) as ctx:
            D.normalize_edits(d, bad, {'analogLib/res': RES})
        msg = str(ctx.exception)
        for needle in ('Unknown top-level key: bogus', "no instance named 'NOPE'", 'params: I0 is also deleted',
                       "invalid parameter name 'bad name'", 'must be a string, number, boolean or null', "has no pin 'NOPIN'",
                       "invalid net name 'bad net'", 'instance name A2 already exists', "analogLib/res has no pin 'X'",
                       'orient must be one of', 'xy must be [x, y]', "no test named 'NOTEST'", 'analysis is not enabled',
                       '@enabled must be true or false', "no corner named 'C_XX'", 'only {"enabled": true|false}',
                       'vars.V must be a string or number'):
            self.assertIn(needle, msg)

    def test_auto_name_and_disable(self):
        d = sample_dump()
        norm = D.normalize_edits(d, {'schematic': {'add': [{'lib': 'analogLib', 'cell': 'res'}, {'lib': 'analogLib', 'cell': 'res'}]},
                                     'maestro': {'analyses': {'T1': {'ac': {'@enabled': False}}}}})
        self.assertEqual([a['name'] for a in norm['schematic']['add']], ['I1', 'I2'])
        exp = D.expected_dump(d, norm)
        self.assertNotIn('ac', exp['maestro']['tests']['T1']['analyses'])
        with self.assertRaises(D.DirectTBError):
            D.normalize_edits(d, {'maestro': {'analyses': {'T1': {'ac': {'@enabled': False, 'start': '1'}}}}})

    def test_full_values_in_summary(self):
        p1 = D.plan_edits(sample_dump(), {'schematic': {'params': {'I0': {'q': 'X' * 100 + 'A'}}}})
        self.assertIn('X' * 100 + 'A', D.diff_text(p1, full=True))
        self.assertNotIn('X' * 100, D.diff_text(p1))

    def test_apply_skill_text(self):
        d = sample_dump()
        plan = D.plan_edits(d, self.EDITS, {'analogLib/res': RES})
        body = D.apply_skill(d, plan, '/r.txt', '/sim')
        for needle in ('dbOpenCellViewByType("Lib" "Cell" "schematic" "" "a")', 'calDtbRemoveStubs(calDtbCv calDtbI "VSS" t)',
                       'calStub(calDtbCv calDtbI "VSS" "gnd!")', 'calDtbDelParam(calDtbI "l")', 'calDtbSetParam(calDtbI "q" "18")',
                       'dbDeleteObject(calDtbI)', 'maeOpenSetup("Lib" "Cell" "maestro" ?mode "a")', 'maeSetVar("TEMP" "50" ?session calDtbS)',
                       '?typeName "test" ?typeValue list("T1")',
                       'maeSetAnalysis("T1" "ac" ?enable t ?options list(list("start" "2G")) ?session calDtbS)',
                       'maeSetAnalysis("T1" "dc" ?enable t ?options list(list("saveOppoint" t)) ?session calDtbS)',
                       'axlSetEnabled(calDtbC t)', 'maeSaveSetup(?session calDtbS)', 'schCheck(calDtbCv)', 'dbSave(calDtbCv)',
                       'unwindProtect', 'procedure(calStub', 'calDtbFigBoxes(cv)', 'cv~>terminals'):
            self.assertIn(needle, body)
        self.assertEqual(body.count('('), body.count(')'))
        for word in ('cdslck', 'backup', 'Guard'):
            self.assertNotIn(word, body)
        only_mae = D.plan_edits(d, {'maestro': {'vars': {'TEMP': '1'}}})
        self.assertNotIn('dbOpenCellViewByType("Lib"', D.apply_skill(d, only_mae, '/r', '/s'))

    def test_names_are_escaped(self):
        d = sample_dump()
        d['maestro']['tests']['T"q'] = d['maestro']['tests'].pop('T1')
        d['schematic']['instances']['I"0'] = d['schematic']['instances'].pop('I0')
        plan = D.plan_edits(d, {'maestro': {'test_vars': {'T"q': {'VDD': '1.1'}}}, 'schematic': {'params': {'I"0': {'q': '1'}}}})
        body = D.apply_skill(d, plan, '/r', '/s')
        self.assertIn(r'list("T\"q")', body)
        self.assertIn(r'error("Instance I\"0 not found")', body)
        self.assertNotIn('I"0 not', body)

    def test_apply_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'r.txt')
            Path(path).write_text('("SCHCHECK_BEFORE" 0 1)\n("SCHCHECK_AFTER" 0 3)\n("SAVED" "schematic")\n("SAVED" "maestro")\n("DONE")\n')
            r = D.parse_apply_report(path)
        self.assertTrue(r['done'])
        self.assertEqual(r['saved'], ['schematic', 'maestro'])
        self.assertEqual(r['schcheck_after'], {'errors': 0, 'warnings': 3})


ACTIVE_STATE = """<?xml version="1.0"?>
<statedb version="5">active
\t<Test Name="T1">
\t\t<component Name="adeInfo" Type="skillTable">adeinfo
\t\t\t<field Name="designInfo" Type="list">("Lib" "Cell" "config" "spectre")</field>
\t\t</component>
\t</Test>
\t<Test Name="T2">
\t\t<component Name="adeInfo" Type="skillTable">adeinfo
\t\t\t<field Name="designInfo" Type="list">("Other" "DUT" "schematic" "spectre")</field>
\t\t</component>
\t</Test>
</statedb>
"""
SDB = """<?xml version="1.0"?>
<setupdb version="6">maestro
\t<active>Active Setup
\t\t<tests>
\t\t\t<test>T1
\t\t\t\t<tooloptions>
\t\t\t\t\t<option>cell<value>Cell</value></option>
\t\t\t\t\t<option>lib<value>Lib</value></option>
\t\t\t\t\t<option>view<value>config</value></option>
\t\t\t\t</tooloptions>
\t\t\t</test>
\t\t\t<test>T2
\t\t\t\t<tooloptions>
\t\t\t\t\t<option>cell<value>DUT</value></option>
\t\t\t\t\t<option>lib<value>Other</value></option>
\t\t\t\t</tooloptions>
\t\t\t</test>
\t\t</tests>
\t</active>
\t<history>History
\t\t<historyentry>Interactive.0<resultsname>/x</resultsname></historyentry>
\t</history>
</setupdb>
"""


def make_source(root):
    cell = Path(root) / 'Lib' / 'Cell'
    (cell / 'schematic').mkdir(parents=True)
    (cell / 'schematic' / 'sch.oa').write_bytes(b'\x00OA')
    mae = cell / 'maestro'
    (mae / 'results' / 'maestro').mkdir(parents=True)
    (mae / 'results' / 'maestro' / 'Interactive.0.rdb').write_text('history')
    (mae / 'master.tag').write_text('-- Master.tag File, Rev:1.0\nmaestro.sdb\n')
    (mae / 'maestro.sdb').write_text(SDB)
    (mae / 'active.state').write_text(ACTIVE_STATE)
    (mae / 'maestro.sdb.cdslck').write_text('someone')
    (cell / 'config').mkdir()
    (cell / 'config' / 'expand.cfg').write_text('config Cell;\ndesign Lib.Cell:schematic;\ninst (Lib.Cell:schematic).I0 binding :spectre;\nendconfig\n')
    (cell / 'config' / 'master.tag').write_text('expand.cfg\n')
    return cell


def tree_hash(path):
    out = {}
    for root, dirs, files in os.walk(str(path)):
        for name in files:
            full = os.path.join(root, name)
            out[os.path.relpath(full, str(path))] = Path(full).read_bytes()
    return out


class FakeBackend:
    """Emulates the Cadence worker: dbCopyCellView = directory copy, read = canned records."""

    def __init__(self, libroot):
        self.libroot = libroot
        self.calls = []

    def native(self, context, body, folder, timeout=None):
        out = re.search(r'outfile\("([^"]+)"\)', body).group(1)
        Path(folder).mkdir(parents=True, exist_ok=True)
        if 'dbCopyCellView' in body:
            self.calls.append('copy')
            new = re.search(r'dbCopyCellView\(calDtbSrc "([^"]+)" "([^"]+)"', body).groups()
            import shutil
            shutil.copytree(os.path.join(self.libroot, 'Lib', 'Cell', 'schematic'), os.path.join(self.libroot, new[0], new[1], 'schematic'))
            Path(out).write_text('("SRC" "{0}/Lib")\n("DST" "{0}/{1}")\n("END")\n'.format(self.libroot, new[0]))
        elif '("FORMAT" 1)' in body:
            self.calls.append('read:' + re.search(r'ddGetObj\("[^"]+" "([^"]+)"\)', body).group(1))
            Path(out).write_text(RECORDS)
        else:
            self.calls.append('apply')
            self.applied = body
            Path(out).write_text('("SCHCHECK_BEFORE" 0 0)\n("SCHCHECK_AFTER" 0 0)\n("SAVED" "schematic")\n("DONE")\n')

    def symbol(self, context, lib, cell):
        return RES


class PrivateCopy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.src = make_source(self.root)
        patcher = mock.patch.object(D, 'RUN_ROOT', Path(self.root) / 'runs')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_copy_rebinds_and_leaves_original_alone(self):
        before = tree_hash(self.src)
        backend = FakeBackend(self.root)
        tb = D.DirectTB(backend, '/ctx', 'Lib', 'Cell')
        with self.assertRaises(D.DirectTBError):
            tb.apply({'schematic': {'params': {'I0': {'q': '18'}}}})   # never the original
        info = tb.make_copy('Lib', 'Cell_TSL_1')
        dst = Path(self.root) / 'Lib' / 'Cell_TSL_1'
        self.assertEqual(info['copied'], ['schematic', 'maestro', 'config'])
        self.assertEqual(info['history_entries_removed'], 1)
        self.assertFalse((dst / 'maestro' / 'results').exists())
        self.assertFalse((dst / 'maestro' / 'maestro.sdb.cdslck').exists())
        state = (dst / 'maestro' / 'active.state').read_text()
        self.assertIn('("Lib" "Cell_TSL_1" "config" "spectre")', state)
        self.assertIn('("Other" "DUT" "schematic" "spectre")', state)   # foreign design untouched
        sdb = (dst / 'maestro' / 'maestro.sdb').read_text()
        self.assertIn('<value>Cell_TSL_1</value>', sdb)
        self.assertIn('<value>DUT</value>', sdb)
        self.assertNotIn('historyentry', sdb)
        cfg = (dst / 'config' / 'expand.cfg').read_text()
        self.assertIn('config Cell_TSL_1;', cfg)
        self.assertIn('design Lib.Cell_TSL_1:schematic;', cfg)
        self.assertIn('inst (Lib.Cell_TSL_1:schematic).I0', cfg)
        result = tb.apply({'schematic': {'params': {'I0': {'q': '18'}}}})
        self.assertEqual(result['status'], 'applied')
        self.assertEqual(result['changes'], ['~ param I0.q: "15" -> "18"'])
        self.assertIn('dbOpenCellViewByType("Lib" "Cell_TSL_1" "schematic" "" "a")', backend.applied)
        self.assertNotIn('"Cell" "schematic" "" "a"', backend.applied)
        self.assertEqual(backend.calls, ['copy', 'read:Cell_TSL_1', 'apply'])
        self.assertEqual(tree_hash(self.src), before)

    def test_copy_name_and_refusals(self):
        self.assertRegex(D.copy_name('TB'), r'^TB_TSL_\d{8}_\d{6}$')
        tb = D.DirectTB(FakeBackend(self.root), '/ctx', 'Lib', 'Cell')
        with self.assertRaises(D.DirectTBError):
            tb.make_copy('Lib', 'Cell')
        with self.assertRaises(D.DirectTBError):
            tb.make_copy('Lib', 'bad name')

    def test_no_change_is_nothing_to_do(self):
        tb = D.DirectTB(FakeBackend(self.root), '/ctx', 'Lib', 'Cell')
        tb.make_copy('Lib', 'Cell_TSL_2')
        self.assertEqual(tb.apply({'schematic': {'params': {'I0': {'q': '15'}}}})['status'], 'nothing_to_do')

    def test_test_on_uncopied_view_keeps_the_original(self):
        """docs/DIRECT_TB.md: a test whose design view is neither the schematic nor a config is not
        retargeted; it keeps pointing at the original (active.state and maestro.sdb)."""
        mae = self.src / 'maestro'
        state = mae / 'active.state'
        state.write_text(state.read_text().replace('</statedb>', (
            '\t<Test Name="T3">\n\t\t<component Name="adeInfo" Type="skillTable">adeinfo\n'
            '\t\t\t<field Name="designInfo" Type="list">("Lib" "Cell" "layout_x" "spectre")</field>\n'
            '\t\t</component>\n\t</Test>\n</statedb>')))
        sdb = mae / 'maestro.sdb'
        sdb.write_text(sdb.read_text().replace('\t\t</tests>', (
            '\t\t\t<test>T3\n\t\t\t\t<tooloptions>\n'
            '\t\t\t\t\t<option>cell<value>Cell</value></option>\n'
            '\t\t\t\t\t<option>lib<value>Lib</value></option>\n'
            '\t\t\t\t</tooloptions>\n\t\t\t</test>\n'
            '\t\t\t<test>T4\n\t\t\t\t<tooloptions>\n'
            '\t\t\t\t\t<option>cell<value>Cell</value></option>\n'
            '\t\t\t\t\t<option>lib<value>Lib</value></option>\n'
            '\t\t\t\t\t<option>view<value>extracted</value></option>\n'
            '\t\t\t\t</tooloptions>\n\t\t\t</test>\n\t\t</tests>')))
        before = tree_hash(self.src)
        tb = D.DirectTB(FakeBackend(self.root), '/ctx', 'Lib', 'Cell')
        info = tb.make_copy('Lib', 'Cell_TSL_3')
        dst = Path(self.root) / 'Lib' / 'Cell_TSL_3'
        self.assertEqual(info['copied'], ['schematic', 'maestro', 'config'])
        self.assertEqual(info['retargeted_views'], ['config'])
        self.assertEqual(len(info['warnings']), 2)
        self.assertTrue(all('keep pointing at the original' in w for w in info['warnings']))
        state = (dst / 'maestro' / 'active.state').read_text()
        self.assertIn('("Lib" "Cell_TSL_3" "config" "spectre")', state)
        self.assertIn('("Lib" "Cell" "layout_x" "spectre")', state)          # T3 untouched
        root = ET.fromstring((dst / 'maestro' / 'maestro.sdb').read_text())
        cells = {}
        for test in root.iter('test'):
            opts = {o.text.strip(): o.find('value').text for o in test.iter('option')}
            cells[test.text.strip()] = (opts['lib'], opts['cell'])
        self.assertEqual(cells, {'T1': ('Lib', 'Cell_TSL_3'), 'T2': ('Other', 'DUT'),
                                 'T3': ('Lib', 'Cell'), 'T4': ('Lib', 'Cell')})
        self.assertFalse((dst / 'layout_x').exists() or (dst / 'extracted').exists())
        self.assertEqual(tree_hash(self.src), before)


class CommandLine(unittest.TestCase):
    def test_parser(self):
        a = D._parser().parse_args(['--tank', '--open-tb', 'L', 'C', '--apply', 'e.json', '--to-lib', 'T', '--copy-name', 'X'])
        self.assertEqual((a.open_tb, a.maestro, a.to_lib, a.copy_name), (['L', 'C'], 'maestro', 'T', 'X'))
        with mock.patch('sys.stderr'):
            for argv in (['--open-tb', 'L', 'C'], ['--open-tb', 'L', 'C', '--dump', 'a', '--apply', 'b'],
                         ['--open-tb', 'L', 'C', '--apply', 'b', '--yes'], ['--restore-backup', 'x']):
                with self.assertRaises(SystemExit):
                    D.main(argv)


if __name__ == '__main__':
    unittest.main()

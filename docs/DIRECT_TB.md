# Open an existing TB as a private copy

An explicitly selected mode next to the normal measurement flow. It opens an existing
testbench (schematic + Maestro), **copies it into a new private cell** and applies all edits to
that copy. The original is only read; it is never opened for edit. Default behaviour, pages and
saved workbooks are unchanged.

Code: `caplab/direct_tb.py` (read/dump, copy, edits, apply; no Tk), `caplab/direct_tb_ui.py`
(window). Tests: `tests/test_direct_tb.py`.

## The copy

- New cell `<CELL>_TSL_YYYYMMDD_HHMMSS` (name can be changed) in the target library: in the UI the
  page's library (changeable in the dialog), on the CLI `--to-lib` (default: the source library).
- Schematic: `dbCopyCellView`. Maestro: the view directory is copied with its run history and
  `results/` removed (`clone_setup_without_history`), and every test that ran on the original cell
  is re-bound to the copy (`designInfo` / tool options). A `config` view used by those tests is
  copied too, with its top design and bindings pointed at the copy.

## UI

Top bar **Open existing TB...** → library, cell, views, copy library, copy name. The window
(banner "PRIVATE COPY of LIB/CELL → copy") shows the copy: canvas with instances, pins and net
names, an Instance tab (parameters, connections), a **Maestro setup** tab (tests with design
binding, enabled analyses and options, test variables, outputs, job policy; global variables;
corners; run mode) and a Pending edits tab with the change summary and edits.json.
**Apply to copy** writes the pending edits to the copy (schCheck + save, maeSaveSetup) and
re-reads it. Load / Save edits exchange the same edits.json as the CLI. No measurement Run here.

## CLI

```
tank-scan-lab.sh --open-tb LIB CELL [--maestro VIEW] [--schematic-view VIEW] --dump out.json
tank-scan-lab.sh --open-tb LIB CELL [--maestro VIEW] --apply edits.json [--to-lib LIB] [--copy-name CELL] [--dry-run]
   common: [--workspace DIR (default: $CAPLAB_WORKSPACE, else the current directory)] [--lib NAME=PATH ...]
```

`--dump` reads LIB/CELL (no copy). `--apply` copies, then applies edits.json to the copy and prints
the changes; `--dry-run` only prints the change summary (no copy). Exit code 0 / 1.

## edits.json

```json
{
 "format": "caplab-direct-tb-edits/1",
 "schematic": {
  "add": [{"name": "R9", "lib": "analogLib", "cell": "res", "view": "symbol", "xy": [12.5, 3.0], "orient": "R0",
           "params": {"r": "1k"}, "connect": {"PLUS": "VOUT", "MINUS": "gnd!"}}],
  "delete": ["I3"],
  "params": {"I1": {"w": "2u", "m": null}},
  "connect": {"I1": {"G": "net5"}}
 },
 "maestro": {
  "vars": {"VDD": "1.1"},
  "test_vars": {"TEST": {"x": "1"}},
  "analyses": {"TEST": {"ac": {"start": "1G"}, "dc": {"@enabled": true}}},
  "corners": {"C0": {"enabled": false}}
 }
}
```

- `add`: `lib`, `cell` required; `view` (symbol), `name` (next free `I<n>`), `xy` (default right of
  the schematic), `orient`, `params`, `connect` {pin: net} (short wire stub + net label per pin).
- `delete`: instances; their own wire stubs and labels go too, shared wires stay.
- `params`: string/number/boolean; `null` removes the property. Written as instance properties
  (CDF callbacks are not run).
- `connect`: replaces the pin's own stub with a new labelled stub; a pin on a shared wire, a
  schematic terminal or another pin is refused (no rerouting).
- `vars` (global, new names allowed), `test_vars`, `analyses` (`"@enabled": true/false`; options
  of enabled analyses), `corners` (`enabled`).
- Unknown instances/pins/tests/corners are rejected before anything is copied; requests that
  already hold are listed as "already" and not executed.

Dump (`--dump`): `caplab-direct-tb-dump/1` with `schematic.instances` (master, xy, bbox, params,
terms, pins), wires, labels, terminals and `maestro` (tests, analyses, vars, outputs or
"not readable", job policy, corners, run mode). `maeGetTestOutputs` does not exist on IC6.1.8;
outputs come from `asiGetOutputList`; global variables from `maeGetSetup(?typeName "variables")`.

## Limits

No CDF callbacks; no routing; tests cannot be added/removed; outputs, job policy and run mode
are read-only; list values (e.g. `values`) are edited through edits.json; only the top schematic
is edited. A test design view other than the schematic or a config is not copied (warning; that
test keeps pointing at the original).

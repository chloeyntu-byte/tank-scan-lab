# Changelog

## v1.3.0

- **Import DS design...** (top bar) and `--ds-import <netlist | results folder | LIB CELL>`: tank scan of a VCO Design Studio / VCO TB Generator testbench without the canvas (`caplab/ds_import.py`, `caplab/ds_import_ui.py`). A testbench that includes its DUT file is merged; a results folder uses its newest `input.scs`; LIB CELL uses the newest netlist recorded by Maestro, else netlists read-only through a Virtuoso batch job (`--renetlist` forces it). Detected, all overridable: DUT, instance tree, containers of a split hierarchy inlined into a generated wrapper subckt, zero-volt shorts merged, roles with confidence and reason, primitive inductor networks and gm pairs grouped, ports, port 2 of transformer-coupled gates, common nodes, code parameters (decimal registers or bit sources; default sweep = main code over its range) and the frequency range. Original subckts, models and parameters are copied verbatim; moved includes are found nearby or mapped with `--path-map` / `CAPLAB_PATH_MAP`; a register without its Verilog-A source becomes an ideal bit driver (warning). CLI options `--select/--expand/--keep/--group/--port/--port2/--common/--sweep/--fix/--track/--start/--stop/--points/--no-refine/--f-ref/--f-eval/--dut/--workspace/--fresh/--json/--dry-run`; `--import-ds SOURCE` opens the window. Choices are remembered per design in `.work/ds_import/choices/`.
- **Netlist-level headless run** `--headless` (`caplab/headless.py`): probes, fixture and excitations added to a Spectre netlist, codes by `alter` in one process, nutascii reading, a refine pass around every f0, JSON/CSV output and raw samples (`tank_scan_samples.json.gz`, `tank-scan-lab.samples/1`) that the UI re-analyzes. Spectre from `CAPLAB_SPECTRE` or PATH; an environment script only when given (`--env-script`, `CAPLAB_SPECTRE_ENV`, else `CAPLAB_CADENCE_ENV` when Spectre is not on PATH); an optional user lock wrapper `--lock-prefix` / `CAPLAB_LOCK_PREFIX` (`{resource}` placeholder), none by default. In-process entry `headless.run(argv, log, stop)`.
- **Public analysis API 1.1** (`caplab.tank_scan.API_VERSION`): `analyze_samples`, `result_record`, `module_records`, `write_results`, result schema `tank-scan-lab.result/1` and module schema `tank-scan-lab.module/1`; `analyze_point(..., f_eval=None)` evaluates at a given frequency; per module `Q_in_circuit`, `C_F` / `L_H` and `Q_single_port1/2`. Common nodes (e.g. the tail node of a tail-current core): plan `extra_nets`, one excitation per node, `input3` / `x<k>_*` sample keys, `Y_full` / `Y_full_nets` rows; `loss_native.state_layout`, `net_labels`, `port_states(sample, plan=None)`; `twoport.drive` accepts extra nets. Existing keys and numbers for plain and port-2 cores are unchanged.
- **Open existing TB...** (top bar) and `--open-tb LIB CELL` (`--dump`, `--apply edits.json`, `--to-lib`, `--copy-name`, `--dry-run`): the schematic and Maestro view are copied into a private cell `<CELL>_TSL_<time>` and every edit goes to the copy (`caplab/direct_tb.py`, `caplab/direct_tb_ui.py`, docs/DIRECT_TB.md).
- `decomposition` no longer shows the common-node rows as register columns; `Backend.command_prefix` (optional lock wrapper for Virtuoso jobs).
- Hardening before release: the DS import wrapper keeps the DUT subckt parameters (defaults in `TSL_DUT`, testbench overrides on its instance) and inlined containers substitute their own parameters (instance overrides from the parent scope, never a `key=`); only registers whose Verilog-A source is missing are replaced; default output / netlist folders are built from sanitized names and must stay inside their base folder; the Spectre command is shell-quoted; `--points` must be at least 2; Open existing TB retargets only the tests whose design view exists in the copy.
- New tests `test_headless`, `test_tank_tail`, `test_ds_import`, `test_ds_import_ui`, `test_direct_tb` and `tests/data/` (synthetic tanks and anonymised DS netlists with ideal device stand-ins); new single-port Q, `f_eval` and public API cases in `test_tank_port2`. Docs: API, headless run, common nodes and DS import in docs/TANK_SCAN.md.

## v1.2.0

- Merge the Resonance and Tank scan measurement modes into **Resonance / tank**; pages saved in either old mode open in it. A **Module loss split** toggle selects the full module-current analysis or a fast resonance-only run.
- Optional **port 2** (pin roles P2 / N2): four-port SP with four native excitations, Z21, transformer-coupled gm cores with their gates on port 2 and loop gain gm·Z21; multi-resonance tanks use the mode with the larger startup margin. New `caplab/linalg.py` and `caplab/twoport.py`.
- **Plot manager** in the tank view: any number of tabs, each with a quantity and an x axis (per-code values, |Z11| / phase / Re / Im and |Z21| vs frequency, loop gain |T|, loss share by module); curves and table rows select each other; hover readout.
- Results layout: plots left, results table and loss table right (draggable); KPI tiles; the first row fills the tiles, only a user pick highlights curves.
- **Refine sweep at each f0**: a 0.1 % step band around every code's f0, overlapping windows merged; **Clear f0 refinement**.
- Capacitance mode **Show → C step / INL / DNL** (endpoint fit, per observation frequency) via `caplab/linearity.py`.
- Rendering: new `caplab/render.py` (Pillow anti-aliasing and neon glow, automatic plain-canvas fallback without Pillow or on RealVNC-based X servers, `CAPLAB_ANTIALIAS=0/1`); rewritten C/Q and frequency plots.
- Tank Scan Lab **Dark / Light** theme switch for the window, canvas and plots. Dark is the shared RF-FIELDWORK palette; Light is derived in the product (`product_theme.py`), the shared kit is unchanged.
- Synthetic 8-bit thermometer example generator `python -m caplab.thermo_example` (`examples/thermo8_cq.json`; the 8-bit tank workbook is generated on demand with `--tank`). The tank example opens in the merged mode; **Load example** in Tank Scan Lab opens it.
- New tests for port 2, linearity, refinement and the tank window; CI also runs the suite with the plain-canvas renderer and regenerates the thermometer example. New screenshots.

## v1.1.0

- Rename the product to Tank Scan Lab; the C/Q workbench, resonance view and Z11 Studio are unchanged.
- Add the Tank scan mode: N-port + capacitor array + cross-coupled gm startup analysis (f0, Rp(LC), Rp(LC+loading), terminal gm/gds, G_neg, startup margin, gm·Rp, Q, per-module loss shares). Canvas-content selection switches between the passive and active analysis.
- Add `tank-scan-lab.sh`, `--tank`, an optional low gm reference frequency, and a synthetic tank example (`examples/ideal_tank.json`, `python -m caplab.tank_example`).
- Tank view: KPI tiles, resizable plot / table / loss areas, collapsible roles and auto-hidden side panels on the results tab.
- Factor the floating-drive reconstruction in `loss_native` into a reusable function (behaviour unchanged).

## v1.0.0

- Prepare a clean MIT-licensed source release with bilingual documentation.
- Apply the RF-FIELDWORK cap theme, shared headers, primary actions, status chips, progress bars and dark plots.
- Bundle Z11 Studio and preserve the original numerical, workbook and native integration contracts.
- Replace site-specific defaults with user environment configuration.
- Add a reproducible synthetic eight-code capacitor/LC workbook and two-port Touchstone example.
- Add offline replay, compatibility, numerical and UI smoke checks.

# Resonance / tank mode

Start with `bash tank-scan-lab.sh` (or `python3 app.py --tank`). The same mode is available in the regular workbench as **Measurement results → Measurement mode → Resonance / tank**. It replaces the former separate *Resonance* and *Tank scan* modes; saved pages in either old mode open in it.

On the results tab the library and settings panels hide automatically (**Show setup panels** keeps them visible). Roles and the gm reference frequency are under **Roles & options**. KPI tiles summarize the selected point. Plots are on the left, the results table and the loss table on the right; all dividers can be dragged. The first row fills the tiles when results arrive, but curves are highlighted only after you pick a row or a curve.

## Workflow

1. Place the tank on the canvas: an N-port inductor (**RF devices / SNP**) or ideal inductors, the capacitor-array cell driven by a register, and optionally a cross-coupled gm cell (drains on P/N). Bias it as in normal operation, for example VDD through the inductor centre tap.
2. Under **Canvas contains**, tick *Inductor / N-port*, *Cap array* and/or *gm core*. With *gm core* ticked the active analysis runs. Without it the passive analysis runs: with **Module loss split** ticked (default) native module currents are captured for Rp(LC) and loss shares; unticked it is a fast resonance-only run (SP only: f0, Z11, Rp = Re Z at f0). A gm core always captures module currents.
3. Check the roles under **Roles & options**. They are auto-detected (N-port or inductor → inductor, register-driven cell → cap array, any other cell → gm core) and can be changed. Changing roles or ticks re-analyzes saved data only; it never reruns a simulation.
4. **Run** (tank toolbar) or **Run resonance / tank scan** (settings panel). With a gm core, a low reference frequency (**gm reference freq.**, default 10 MHz) is added below the sweep.
5. For bracket-level accuracy click **Refine sweep at each f0** and run again. The base sweep is kept and points are added within ±0.6 % of every code's own f0 with a 0.1 % relative step; overlapping windows of neighbouring codes are merged into one band, so 256 codes cost a few hundred extra points rather than 256 clusters. **Clear f0 refinement** (Roles & options) removes them. The status column warns when an f0 bracket is wider than 1 %.

## Optional port 2 (P2 / N2) and transformer-coupled cores

Port 1 is always the differential P/N port: the tank and the core's drains. Port 2 is optional: give two canvas pins the roles **P2** and **N2** (pin role list, or nets named P2 / N2). Typical uses are the gates of a transformer-coupled core (drains on the primary, gates on the secondary) or an output. Net names P2 / N2 are reserved for port 2.

- SP then has four DC-blocked ground ports (P, N, P2, N2). Maestro's own per-frequency C/Q outputs are not created in this mode (the 2×2 corner of the four-port Y would be port 2 shorted); every one-port value comes from the saved four-port matrix. One-port results (C/Q, f0, Z11, Rp, loss shares) are port 1 with **port 2 open**, so they mean the same as without port 2. With the module split (or a gm core), two more native excitations are run at port 2 (four in total).
- The gm core's admittance is identified on whichever of P, N, P2, N2 its pins touch:
  - gates tied to the opposite drains (inside the cell or on the canvas): loop gain **gm·Z11 = gm·Rp**;
  - gates exposed and connected to P2/N2: detected automatically (*gm gates: on port 2*); loop gain **gm·Z21**.
- gm is cancelled the same way in both cases (real cross terms at the low reference frequency), so G_neg, G_loss, Rp(LC+loading) and margin are read at port 1 with port 2 open. Everything the gate side absorbs (secondary winding, gate-side capacitors, gate input loss) is part of G_loss and appears in the loss shares.
- **Loop gain gm·Z21** = gm(f_ref) × Re Z21 of the gm-cancelled tank at f0 (drain current to gate voltage), from the saved four-port Y. With both kinds of core on the canvas each core adds its own path (gm·Re Z11 for gates on P/N, gm·Re Z21 for gates on port 2). A wrong gate polarity gives a negative gain. *V_gate / V_drain* = Re Z21 / Re Z11 (gm off).
- Transformer tanks can have two parallel resonances. With a gm core, f0 is the one with the larger startup margin and the status lists both.

## Plots

**+ Add plot** opens a new tab; each tab has a **Quantity** and an **X axis**, and **Remove plot** closes it. Tabs are saved with the page. Only quantities that the current canvas selection can produce are offered (gm, margin and loop gain need *gm core*; Rp(LC), Q, C_eff and loss shares need the module split; Z21 needs port 2).

| Kind | Quantities | X axis |
|---|---|---|
| One value per point | f0, f0 LC only, Rp(LC), Rp(LC+loading), margin, loop gain gm·Z, gm·Rp, gm, gds, G_neg, core loading, G_loss, Q LC, Q loaded, C_eff, L_eff | register value / scan point, or f0 |
| Curve per point | \|Z11\|, phase, Re, Im of Z11; \|Z21\| and phase (port 2); loop gain \|T\| and phase | frequency (sweep range only; the gm reference point is left out) |
| Per module | Loss share of G_loss at f0 | register value / scan point |

Curves versus frequency get one colour per scan point, with a dot and the code value at each point's f0. Clicking a curve selects that point in the table; selecting a table row highlights its curve (and marks it on the loss-share plot). Hovering a point shows its x / y. **Selected point only** hides the other curves.

Loop gain: `T(f) = G_neg(f) / Y_loss(f)`, with `Y_loss = Y_d + G_neg` the tank admittance with the core's negative conductance removed. At f0 the phase of T is zero and |T| equals the startup margin; the |T| peak can sit slightly off f0 because Re Y_loss varies with frequency, so startup is read at f0.

## Themes and rendering

**Theme** in the top bar switches the whole window, the circuit canvas and every plot between **Dark** (the shared RF-FIELDWORK palette; curves glow in the scope trace colours) and **Light** (grey chassis, white plots). The choice is stored in the workbook appearance.

Plots are drawn with Pillow when it is available: 2× supersampled anti-aliasing and, in Dark, a neon glow. Without Pillow, or on an X server whose Tk photo images are unreliable (for example a RealVNC-based server such as Cadence's cdsXvnc), the plots fall back to plain Tk canvas items with the same layout and interaction. `CAPLAB_ANTIALIAS=0` forces the plain canvas; `CAPLAB_ANTIALIAS=1` forces Pillow rendering. Pillow is optional.

## What is computed (per register point)

Every enabled instance is measured through 0 V probes on all of its terminals. Two independent AC excitations (P/N differential and P-to-ground) are combined into a floating 1 A P-N drive. By Tellegen's theorem the module admittances `Y_k = 2·conj(S_k)/|V_d|²` add up to the port admittance; the **module sum check** reports that residual (about 1e-13 on native runs).

The gm core's own 2×2 admittance on the P/N nets is identified from the excitations: `gm = Re(Y12+Y21)/2` and `gds = Re(Y11+Y22)/2`, per side, at the core terminals. The negative conductance follows the usual gm-cancellation tank scan: the low-frequency terminal gm is cancelled under the actual voltages at f0 (`G_neg = gm/2` for a symmetric pair). Everything else the core absorbs, including the RF roll-off of gm, counts as core loading. The alternative split with the cross terms evaluated at f0 is reported in separate columns; both give the same net Re(Y).

| Quantity | Definition |
|---|---|
| f0 | Im(Z11)=0 of the complete circuit including the core, port 2 open (startup frequency): the first crossing for a passive tank; with a gm core the parallel-resonance crossing with the largest startup margin (all crossings are listed) |
| f0 LC only | Zero of the inductor + array susceptance (estimate, core capacitance removed) |
| Rp(LC) | 1 / (G_inductor + G_array) at f0 |
| Rp(LC+loading) | 1 / G_loss, G_loss = G_LC + other loads + core loading |
| G_neg | Conductance supplied by the core's transconductance (low-frequency gm cancelled at the f0 voltages) |
| Core loading | Everything else the core absorbs at f0: gds, gate-input loss, RF roll-off of gm |
| Startup margin | G_neg / G_loss; > 1 starts (≈ gm·Rp/2 for a symmetric pair) |
| Loop gain gm·Z | gm(f_ref) × Rp(LC+loading) (= gm·Z11) for gates on P/N; gm(f_ref) × Re Z21 (gm off) for gates on port 2 |
| gm·Rp | gm(f_ref) × Rp(LC+loading) |
| gm, gds @f_ref / gm, g_load @f0 | Per side, at the core terminals, from the core's admittance on the nets it touches (P/N, plus P2/N2 with port 2): gates on P/N gm = Re(Y12+Y21)/2; gates on port 2 gm = the P2/N2→P/N transconductance; gds/g_load from the drain self terms |
| Q LC, Q loaded, C_eff, L_eff | From the susceptance slope at resonance, C_eff = ½·dB/dω |

Selecting a row lists each module (or coupled-winding group) with its loss conductance and share of G_loss at f0.

## Public analysis API (API_VERSION 1.1)

Scripts and other tools (for example VCO Design Studio) may rely on the entry points and data formats below. They are kept backward compatible: additions keep `API_VERSION`; a change of meaning or a removal bumps it and is announced in advance and noted in the changelog. Everything else in `caplab` is internal.

### Entry points

| Function | Purpose |
|---|---|
| `caplab.tank_scan.analyze_samples(spectrum, loss, plan, roles, mode, sweep_start=None, f_eval=None, identity=None) -> dict` | Packaged entry: returns `{'api_version', 'schema', 'point', 'modules', 'result'}` for one register point. |
| `caplab.tank_scan.analyze_point(spectrum, loss, plan, roles, mode, sweep_start=None, f_eval=None) -> dict` | The analysis itself; `result` above. |
| `caplab.tank_scan.result_record(res, identity=None)`, `module_records(res, identity=None)` | Flat rows of the result schema. |
| `caplab.tank_scan.write_results(records, out_dir, stem='tank_scan')` | `<stem>.json`, `<stem>_points.csv`, `<stem>_modules.csv` from a list of `analyze_samples` outputs. |
| `caplab.loss_native.reconstruct_sample(sample, plan, f=None)` | Floating 1 A P→N drive (port 2 and common nodes open) rebuilt from the raw excitations. |
| `caplab.loss_native.state_layout(port2, n_extra=0)`, `port_states(sample, plan=None)`, `net_labels(plan)` | (1.1) Excitation order, keys and source vectors over the n measurement nets; raw states of a sample. |
| `caplab.twoport.row_fields(matrix4)` | Spectrum fields (X keys + port-1 Y keys with port 2 open) from a 4×4 ground-referenced Y. |
| `caplab.linalg.solve(a, b, rtol=1e-12)` | Dense complex solve (rank-deficient but consistent systems allowed). |
| `caplab.resonance.find_resonances(samples, first_only=False)` | Every bracketed Im(Z11)=0 crossing. |

Arguments:

- `mode`: `'active'` (gm split; a module with role `gm` is required) or `'passive'`.
- `roles`: `{instance id: 'inductor' | 'array' | 'gm' | 'load' | 'ignore'}`; mutually coupled windings form one group.
- `sweep_start` (Hz): start of the requested sweep when a low gm reference sample (e.g. 10 MHz) sits below it; that sample is used only for gm/gds(f_ref).
- `f_eval` (Hz): evaluate at this frequency instead of at Im(Z11)=0 (e.g. a steady-state HB frequency). `evaluated_at` is then `'given frequency'`; the net check uses Re(1/Z).

### Data formats

**Spectrum sample** (one per frequency, one register point): `frequency_Hz`, `Y11_G_S, Y11_B_S, Y12_G_S, …, Y22_B_S` (port 1 = P, N, ground-referenced; with port 2 and/or common nodes these are port 1 with port 2 and the common nodes OPEN, i.e. Kron-reduced), optional `X11_G_S … X44_B_S` (4×4 ground-referenced Y, order P, N, P2, N2; common nodes open), and identity keys (`code` or `point` + register names). With common nodes (1.1): `Y_full` = the full n×n ground-referenced Y as `[[Re, Im], …]` row-major and `Y_full_nets` = its net order (`['CAL_P', 'CAL_N', ('CAL_P2', 'CAL_N2',) 'CAL_X1', …]`). `Y_full` is required for the loop gain of a port-2 core when common nodes are present (the core's cross terms are cancelled on the full matrix before the other nets are left open).

**Module-current sample** (one per frequency; same grid as the spectrum, plus the reference sample):

| Key | Content |
|---|---|
| `input`, `cm_input` | `[Re VP, Im VP, Re VN, Im VN]` of excitation 0 (1 A into P, out of N) and 1 (1 A into P) |
| `input2`, `cm_input2` | `[Re VP2, Im VP2, Re VN2, Im VN2]` of the same excitations (port 2 only) |
| `p2_input`, `p2_input2`, `p2cm_input`, `p2cm_input2` | the same for excitation 2 (1 A into P2, out of N2) and 3 (1 A into P2) |
| `pins`, `cm_pins`, `p2_pins`, `p2cm_pins` | `{probe index (str): [Re V, Im V, Re I, Im I]}` per excitation; V of the module terminal, I INTO the terminal |
| `input3`, `cm_input3`, `p2_input3`, `p2cm_input3` | (1.1, common nodes only) voltages of the extra nets X1..Xk in that excitation, `[Re VX1, Im VX1, Re VX2, …]` |
| `x<k>_input`, `x<k>_input2`, `x<k>_input3`, `x<k>_pins` | (1.1) the same four entries for the excitation 1 A into common node X<k> (`x1_…`, `x2_…`); `x<k>_input2` only with port 2 |

**Plan**: `{'probes': [{'instance', 'pin', 'net'}], 'port_fixture': 'ground_50ohm_each', 'port2': bool, 'extra_nets': ['CAL_X1', …] (optional, 1.1), 'instances': [{'id', 'kind', 'cell', 'props'}]}`. `net` is `CAL_P`, `CAL_N`, `CAL_P2`, `CAL_N2` or an `extra_nets` label for the measurement nets; every measurement net carries a 50 Ω port to ground, and the excitations are ideal 1 A current sources. Excitations in order: 0 P→N, 1 into P, (port 2 only) 2 P2→N2, 3 into P2, then one per common node (1 A into X<k>). Indices 2/3 are treated as port 2 only when `port2` is true.

**Common nodes** (1.1). A cross-coupled core whose sources sit on a node that is not at AC ground (tail-current VCO: sources on S, S → tail inductor → bias device + tail capacitor array) needs that node measured. With only P/N measured the identified 2×2 sees I_P = gds·V_P + gm·(V_N − V_S) with V_S ≈ (V_P+V_N)/2 in the common-mode excitation, so the cross term reads about gm/2, the other half lands on the diagonal, and G_neg / G_loss / margin are wrong. With S as a common node the core's admittance is identified on all n nets; the gm split cancels the core's real cross terms at the reference frequency on all its measured nets (the stamp gm·(V_g − V_S) is on [d][g] and [d][S]); the reported gm uses the drain/gate block only. The reconstruction targets (1, −1, 0, …, 0) with the fixture currents removed, so the common nodes are open (the circuit is unchanged). Plain pairs (sources at AC ground) and port-2 cores give the same numbers as before. Under an unbalanced differential state (V_S ≠ 0) the off-diagonal rule also cancels the core's gds/gmb cross terms to S; the analytic check with an asymmetric tank still agrees with a device-level cancellation to 1e-4.

### Result schema `tank-scan-lab.result/1` (one row per register point)

`available, reason, warning, mode, evaluated_at, f0_Hz, f0_LC_Hz, Rp_LC_ohm, Rp_loaded_ohm, G_loss_S, G_neg_S, G_core_load_S, G_LC_S, G_other_S, margin, margin_f0, Rp_loaded_f0_ohm, gm_ref_S, gds_ref_S, f_ref_Hz, gm_f0_S, gload_f0_S, gmRp, gain, gain_kind, core_gates, gate_ratio, Z11_off_re_ohm, Z11_off_im_ohm, Z21_off_re_ohm, Z21_off_im_ohm, Q_LC, Q_loaded, C_eff_F, L_eff_H, module_sum_error, net_check_S, bracket_rel, bracket_lo_Hz, bracket_hi_Hz, Z_real_ohm, Z_imag_ohm`, plus identity keys and `modes` (JSON only). `gain` is the loop gain (`gain_kind` `gm*Z11`, `gm*Z21` or both summed).

### Module schema `tank-scan-lab.module/1` (one row per module or coupled group, at the evaluation frequency)

`module, role, G_S, B_S, share_pct, Q_in_circuit (= |B|/G), C_F (B > 0) or L_H (B < 0), G_neg_S, gm_S, gload_S (gm cores), Q_single_port1, Q_single_port2`.

`Q_single_port1/2` is an additional diagnostic, not part of the share definition: the module's own differential port impedance at port 1 (P/N) or port 2 (P2/N2) with the other side OPEN, Q = |Im Z| / Re Z; e.g. each side of a transformer. It is available when all of the module's terminals that are not on measurement nets are at AC ground (centre taps on supplies); a module with a terminal on an internal net reports none.

## Netlist-level headless run (no Virtuoso, no display)

```bash
./tank-scan-lab.sh --headless --netlist circuit.scs --tb tb.scs --subckt TOP \
    --port P N [--port2 P2 N2] [--common S ...] --roles roles.json --code-param MAIN_CODE[,AUX_CODE] --codes 0:15 \
    --start 1G --stop 10G --points 121 --sweep log --out DIR \
    [--spectre auto] [--env-script auto] [--lock-prefix auto] [--f-eval 4.25G] [--dry-run]
```

- The DUT is subckt `TOP` of `--netlist`; `--tb` supplies models, bias, codes and one instance of `TOP`. Its analyses, `save`, `ic` and `nodeset` lines are dropped; its include of the netlist is replaced by the probed copy.
- `--port` / `--port2` are nets inside `TOP`. Every top-level element of `TOP` is a module; `mutual_inductor` clusters are merged automatically. `roles.json`: `{"modules": {"XFMR": ["L*", "RS*", "RP*", "K*"], "CORE": ["MP", "MN"]}, "roles": {"XFMR": "inductor", "CORE": "gm", "ICTS": "array"}}` (shell wildcards; unlisted elements are their own module; default role `inductor` for inductors, otherwise `load`).
- A 0 V probe is inserted on every net a module shares with another module, a port or a subckt pin; nets at AC ground (ground, or a pin tied to an ideal source without AC magnitude in the testbench) are skipped. Port nets get an ideal `dcblock` + 50 Ω to ground and the 1 A excitations of the native flow (2 without, 4 with port 2). Codes come from `--code-param` + `--codes` (`0:15`, `0,3,7`) or `--code-sets` (a JSON list of `{parameter: value}`); all run in one Spectre process with `alter`.
- `--code-param MAIN_CODE,AUX_CODE` sets every listed parameter to the same code value per point (designs whose aux register tracks the main one). Include every tracking register in the list: a register left out keeps its testbench value at every point. Independent registers need `--code-sets`.
- `--common NET [NET …]` (or `"common": [...]` in roles.json): extra measurement nets ("common nodes", labels `CAL_X1`, `CAL_X2`, …), e.g. the tail / common-source node `S` of a tail-current core. Each gets the same `dcblock` + 50 Ω fixture and one more excitation (1 A into the net); `TSL_MODE` then selects among n = 2 (+2 with port 2) + k excitations with Lagrange indicator polynomials (exact for 0..n−1). The net must be inside `TOP` and must not be at AC ground or a port net.
- Environment (defaults `auto`): Spectre is `CAPLAB_SPECTRE` or `spectre` on PATH. An environment script is sourced only when given with `--env-script`, set in `CAPLAB_SPECTRE_ENV`, or, when Spectre is not usable from PATH, taken from `CAPLAB_CADENCE_ENV` (the same script the Virtuoso launcher uses). A lock wrapper is used only when you give one: `--lock-prefix "CMD {resource} --"` or `CAPLAB_LOCK_PREFIX` (for example a site queue or semaphore command); `{resource}` becomes `sim:slots`. `none` disables an item. No host or user path is built in.
- Results are read from a `nutascii` raw file (full double precision; psfascii keeps six digits, too few where large tank currents cancel). The port Y matrix is solved from the same excitations, so no SP analysis is run. A second process adds Refine-sweep points around every f0 unless `--no-refine` or `--f-eval` is given.
- Output in `DIR`: `tank_scan.json`, `tank_scan_points.csv`, `tank_scan_modules.csv` (schemas above), `manifest.json` (plan, modules, roles, grid, run times), `tank_scan_samples.json.gz` (`tank-scan-lab.samples/1`: plan, roles, members, mode, sweep start and per code the spectrum and module-current samples of the formats above; the UI re-analyzes from it) and `run1/`, `run2/` with the netlists and Spectre logs. Exit code 0 when at least one point was analyzed, 2 on a setup error.
- Tail-current core (`--common`): analytic network in the native format (`tests/test_tank_tail.py`): gm = device gm, G_loss, G_neg, margin and gm·Rp within 1e-6 of a device-level cancellation (1e-4 with an asymmetric tank); without the common node gm reads about 0.47·gm and G_loss turns negative. `tests/data/headless_tail.scs` through Spectre: gm 15.600 mS, G_neg = gm/2, module sum 1e-14. On a tail-current core with the developer's own device models (not part of this repository), `--common S` gave gm 15.63 mS vs a terminal gm of 15.62 mS and margin 3.007 vs 3.012 from a device-level cancellation; without it gm read 7.05 mS and there was no usable margin.
- Checks: synthetic tank with ideal VCCS cross-coupling (`tests/data/headless_*.scs`): G_neg = gm/2 exactly, G_loss and margin within 6e-7 of the analytic values, module sum 4e-14. Transformer-coupled core (four coupled windings, PMOS/NMOS core, gates on port 2, two codes): module sum 0, f0 bracket 0.09 %, gm·Z21 and both single-port transformer Q reported.

## Importing DS designs

A testbench generated by [VCO Design Studio](https://github.com/chloeyntu-byte/vco-design-studio) (DS) and [VCO TB Generator](https://github.com/chloeyntu-byte/vco-testbench-generator) can be scanned directly: no canvas, no hand-written roles. The import builds the headless run above from the testbench netlist, so every number has the same definition as a canvas or headless scan.

### UI

1. Top bar **Import DS design...**.
2. Choose the testbench: **Library** / **Cell** (the library list of the workspace; cells ending in `TB` first) - or **Netlist / results folder** (**File...** for an `input.scs`, **Folder...** for a Maestro results or simulation folder). Detection starts by itself (**Detect** repeats it).
3. Check the detected design (all prefilled):
   * **Design hierarchy**: the DUT tree. `+` rows are inlined containers, `= n zero-volt shorts` are merged split-net shorts, every other row is a module with its role, confidence, module name, nets and the reason. Select a row (or type a **Path** relative to the DUT, e.g. `Active_TOP/CT_MAIN/IB0`) and set **Role**, **Module** (rows with the same module name form one module) or **Inline** (its children become modules), then **Apply**. **Auto (reset all)** goes back to the detection.
   * **Ports and nodes**: P / N (default: the gm drains), P2 / N2 (only for gates on a transformer secondary), **Common nodes** (default: gm source nets that are not at AC ground, e.g. the tail node).
   * **Code parameters**: range (from the register width), testbench value, sweep or fixed. Default: the main code swept over its full range, the others fixed at the testbench value. **Step swept codes together** for tracking registers.
   * **Simulation**: start / stop (default: the testbench's hb `fundfreqs` / 3 .. x 3), points (201, log), refine at each f0.
4. **Run tank scan**. Spectre runs in the background (log below, **Stop** cancels); the results open in a Tank Scan view window (plots, KPI tiles, results table, module loss table; roles can be changed there and re-analyze the saved data). **Write netlists only** writes the inputs; **Open results...** reopens an output folder.

The typical case is: choose the testbench -> **Run tank scan**. The choices are remembered per design (`.work/ds_import/choices/`) and prefilled next time. Output goes to `.work/ds_import/runs/<DUT>_<time>/` (editable).

### CLI

```bash
./tank-scan-lab.sh --ds-import <input.scs | results-folder | LIB CELL> [--workspace DIR] \
    [--select ROLE=PATH ...] [--expand PATH ...] [--keep PATH ...] [--group NAME=PATH,PATH] \
    [--port P N] [--port2 P2 N2 | none] [--common NET ... | none] \
    [--sweep MAIN_CODE[=0:15] ...] [--fix AUX_CODE=3 ...] [--track] \
    [--start 2G --stop 12G --points 201 --no-refine --f-ref 10M --f-eval 4.2G] \
    [--path-map OLD=NEW] [--renetlist] [--no-generate] [--fresh] [--json] [--out DIR] [--dry-run]
./tank-scan-lab.sh --import-ds <source>      # opens the UI window on a source
```

It prints the detected plan (tree, roles with confidence and reason, ports, codes, sweep), writes `ds_circuit.scs` (all original subckts verbatim + the wrapper `TSL_DUT`), `ds_tb.scs`, `ds_roles.json`, `ds_codes.json`, `ds_plan.json` and runs the headless scan (`--dry-run`: netlists only). PATH is relative to the DUT instance (`Active_TOP/GM`); selecting a deeper path inlines its parents. `--fresh` ignores remembered choices; explicit options are merged over them.

### What is detected

| Item | Rule (generic: no PDK, model or structure names) |
|---|---|
| Source | file: as given (a testbench that includes its DUT file is merged); folder: newest `input.scs` below it (temporary ADE copies only as fallback); LIB CELL: the Maestro view's recorded result folders and `<projectDir>/LIB/CELL/maestro/results`, else Virtuoso batch netlisting (`asiCreateNetlist` of the Maestro test, read-only, private projectDir/TMPDIR, under `CAPLAB_LOCK_PREFIX` with `{resource}` = `lib:<LIB>` when set; config/schematic via Ocean without a Maestro view) |
| DUT | the top-level subckt instance whose contents hold an inductor and a transistor pair (`--dut`) |
| Flattening | a container is inlined when it holds zero-volt shorts or more than one kind of tank part (gm, inductor, array); instances with `m` != 1 or non-instance statements are never inlined; subckt parameters are substituted |
| Shorts | `iprobe`, 0 V dc `vsource` without AC, `resistor r=0`: the nets are merged (a DUT pin keeps its name) |
| Device classes | built-in primitives, else name hints + terminal count + parameters (`l/w`, `lr/wr`, `nf/nr` = MOS; `cap/mim/mom/varactor/vpp` = capacitor; `res/poly` = resistor; `ind` = inductor) |
| Roles | cross-coupled pair (d1 = g2, d2 = g1) or a GM-named differential pair -> gm; inductor / n-port / mutual windings without transistors -> inductor; capacitors driven by register bits or CT/array names -> array; fixed capacitors, tail / bias networks -> load (as in VCO Design Studio); every terminal at AC ground -> ignore. Primitive L + series R + centre-tap R + mutual couplings in the DUT form one inductor module; same-subckt array halves and several gm cores form one module |
| Ports | P/N = the gm drains (names ending in P/N ordered); port 2 = the gates of a differential pair whose gates are not on P/N (P2 = gate of the device whose drain is N); common nodes = gm sources not at AC ground |
| Codes | instances with `DEC_CODE=<param>` (width from `WIDTH`, `_w<N>` or the output count) or `vsource` bit drivers `floor(<param>/2^k)`; other `*_CODE` parameters are listed without a range |
| Frequency | hb/pss `fundfreqs` (parameters evaluated) / 3 .. x 3, else the ideal L/C estimate, else 1-30 GHz |

Testbench rewrite: analyses, `save`, `ic`/`nodeset`, `save=allpub` options and ic-only stimulus includes are dropped; model includes are taken as they are. A missing include is searched with the same tail below the netlist's ancestors (moved run trees) or mapped with `--path-map` / `CAPLAB_PATH_MAP`; a register whose Verilog-A source is missing is replaced by an ideal `vcvs` bit driver (MSB first, bit = V(vdd)), with a warning.

### Validation

Unit tests (`tests/test_ds_import.py`, `tests/test_ds_import_ui.py`) use anonymised, trimmed DS netlists with ideal device stand-ins (`tests/data/ds_*.scs`): parsing, continuations, escaped bus names, device classes, flattening, short merging, roles, codes, sources, path mapping, remembered choices and environment. The flat and split versions of the same circuit give the same wrapper, modules, probes and roles; with `CAPLAB_TEST_SPECTRE=1` and Spectre available they also give the same results through Spectre (relative 1e-9).

During development the import was checked on DS designs built with the developer's own device models (not part of this repository), with native Spectre:

| Design | Codes | Against | Tank-scan values | f0 vs HB | Module sum |
|---|---|---|---|---|---|
| Class-B NMOS, flat, EM n-port inductor | 16 | headless run on a hand-split netlist | identical | -0.47 % (code 7) | <= 2e-13 |
| Same, ideal inductor, netlisted with Virtuoso (`--renetlist`) | 16 | import of the Maestro netlist | identical; margin 0.977 at code 7, where HB found no oscillation | +1.1 % (non-oscillating HB solution) | <= 6e-13 |
| Murphy-type NMOS, split hierarchy (20 iprobe shorts), common node | 16 (main = aux) | headless run on the flat netlist | <= 3.6e-6 | 0.00 .. -0.36 % | <= 2e-13 |
| Class-B with tail device, common node, 5-bit | 32 | headless run on a hand-split netlist | <= 6e-10 | -0.01 % (code 10) | <= 1.2e-11 |

### Limits

* Roles and flattening are heuristics with a confidence; check rows below about 80 %. Unusual cores (e.g. a gm cell with the pair split across two subckts, or a Colpitts) need `--select`.
* Port 2 is detected only for a differential pair whose gates sit on separate nets; check its polarity (a negative gm*Z21 means swapped P2/N2).
* Virtuoso netlisting uses the Maestro test's own variables and model files; without a Maestro view the netlist has no variable values (warning). IC 6.1.8 has no `maeCreateNetlistForCorner`; `asiCreateNetlist` is used.
* The frequency guess is the testbench's hb start value; when the codes span more than about 3x around it, give `--start/--stop`.

## Validation

- `tests/test_tank_scan.py` checks an analytic network: f0, G_neg = gm/2, core loading = gds/2, both Rp values, margin, gm·Rp, LC-only f0 and loss shares agree to 1e-5. A second network with frequency-dependent gm checks the cancellation definition. The bundled example is analyzed in the same test.
- `tests/test_tank_port2.py` checks an analytic transformer with a gates-on-port-2 core against the gm-cancelled four-port algebra (G_loss, G_neg, margin, Re Z21, gm·Z21), checks that one-port results use port 2 open, and that a packaged core with its gates on the drains reproduces the one-port gm·Z11 result.
- `tests/test_tank_scan.py` also covers the refinement grid (base sweep kept, merged clusters, a refined f0 bracket of about 0.1 %).
- `tests/test_tank_tail.py` checks a tail-current pair with and without the common node, an asymmetric tank and a transformer-coupled core plus a common node; `tests/test_headless.py` covers the netlist rewrite, indicator polynomials, three-net samples and multi-parameter codes.
- During development the analysis was compared on native SP runs (the developer's own device models, not part of this repository) against an independent netlist-level gm-cancellation simulation (AC-only controlled sources, pure floating 1 A drive, port 2 open). Numbers are listed in [VALIDATION.md](VALIDATION.md).

## Limitations

- Values are small-signal at the DC operating point, i.e. the startup condition. Steady-state frequency, swing and gain compression need large-signal (HB / transient) simulation; self-biased cores whose DC current differs from steady state especially so.
- Values at f0 are linear interpolations between the two bracketing samples; use **Refine sweep at each f0** for bracket-level accuracy.
- An N-port whose data start above DC is extrapolated by the simulator for the DC bias and the low reference point.

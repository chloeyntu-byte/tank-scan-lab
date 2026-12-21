#!/usr/bin/env python3
import argparse
import sys

if '--headless' in sys.argv[1:]:
    # Netlist-level headless tank scan: no Tk, no display (caplab/headless.py).
    from caplab.headless import main as headless_main
    sys.exit(headless_main(sys.argv[1:]))

if '--ds-import' in sys.argv[1:]:
    # VCO Design Studio design (netlist / Maestro results / LIB CELL) -> headless tank scan: no Tk (caplab/ds_import.py).
    from caplab.ds_import import main as ds_import_main
    sys.exit(ds_import_main(sys.argv[1:]))

if '--open-tb' in sys.argv[1:]:
    # Existing TB as a private copy (schematic + Maestro copied, edits on the copy): no Tk (caplab/direct_tb.py).
    from caplab.direct_tb import main as direct_tb_main
    sys.exit(direct_tb_main(sys.argv[1:]))

from caplab.model import ROOT
from caplab.ui import App

if __name__ == '__main__':
    parser=argparse.ArgumentParser(description='Cap Array Lab')
    parser.add_argument('--project', help='Open a saved project')
    parser.add_argument('--context', help='Private invoking Maestro context')
    parser.add_argument('--tank', action='store_true', help='Open as Tank Scan Lab (N-port + cap array + gm startup analysis)')
    parser.add_argument('--import-ds', nargs='+', metavar='SOURCE', help='Open the Import DS design window for a netlist, results folder or LIB CELL')
    args=parser.parse_args()
    context = None
    if args.context:
        from caplab.launch_context import load_context
        context = load_context(args.context)
        import json, os
        os.environ["CAPLAB_NATIVE_ENV_JSON"] = json.dumps(context["native_environment"])
        os.environ["CAPLAB_NATIVE_VIRTUOSO"] = os.path.join(os.path.dirname(context["source"]["ocean"]), "virtuoso")
    previous=ROOT/'.work'/('last_session_tank.json' if args.tank else 'last_session.json')
    path=args.project or (str(previous) if not context and previous.is_file() else None)
    app=App(launch_context=context,tank=args.tank) if context else App(tank=args.tank)
    if path:app.after_idle(lambda:app.load_workbook_path(path,session=not bool(args.project)))
    if args.import_ds:app.after(300,lambda:app.open_ds_import(args.import_ds))
    app.mainloop()

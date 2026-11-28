"""Command-line tools. Run as the service user, for example:

    sudo -u qdvc-tileserver env PYTHONPATH=/opt/qdvc-tileserver \
        python3 -m qdvc_tileserver reset-password
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict

from .auth import new_setup_code
from .config import load_config
from .pmtiles import PMTilesError, inspect
from .state import StateStore


def cmd_reset_password(args: argparse.Namespace) -> int:
    config = load_config(args.home)
    store = StateStore(config.state_dir)
    code = new_setup_code()

    def apply(state: Dict[str, Any]) -> None:
        state.pop("admin", None)
        state["setup_code"] = code

    store.update(apply)
    print("Admin account removed; existing sessions are signed out.")
    print("Open https://<server>:8450/admin/setup and enter this one-time setup code:")
    print()
    print("    " + code)
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    try:
        print(json.dumps(inspect(args.file), indent=2))
    except (OSError, PMTilesError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args.home)
    state = StateStore(config.state_dir).read()
    print("home:       %s" % config.home)
    print("current:    %s" % (state.get("current") or "none"))
    print("previous:   %s" % (state.get("previous") or "none"))
    print("activated:  %s" % (state.get("activated_at") or "—"))
    print("admin:      %s" % ("configured" if state.get("admin") else "not set up (setup code: %s)"
                              % state.get("setup_code", "start the service to create one")))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m qdvc_tileserver")
    parser.add_argument("--home", help="service home folder (default: $QDVC_TILESERVER_HOME "
                                       "or /home/qdvc-tileserver)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("reset-password", help="remove the admin account and print a new setup code")
    p = sub.add_parser("inspect", help="print a summary of a .pmtiles file")
    p.add_argument("file")
    sub.add_parser("status", help="show the current dataset and admin status")
    args = parser.parse_args(argv)
    commands = {"reset-password": cmd_reset_password, "inspect": cmd_inspect, "status": cmd_status}
    if args.command not in commands:
        parser.print_help()
        return 2
    return commands[args.command](args)


if __name__ == "__main__":
    sys.exit(main())

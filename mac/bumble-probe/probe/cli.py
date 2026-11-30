"""Command line: preflight, stage-a, stage-b, pair, call."""
import argparse
import sys

from probe.util import DANGER_FLAG, ProbeError, clear_from, ensure_state_dir, say, setup_logging


def _capped(limit):
    def parse(text):
        value = float(text)
        if not 0 < value <= limit:
            raise argparse.ArgumentTypeError(f"must be above 0 and at most {limit:g}")
        return value

    return parse


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m probe", description="Staged Bumble hands-free probe")
    parser.add_argument("--state-dir", default=None, help="default ~/.local/state/sparephone-bumble (never inside a git checkout)")
    common = argparse.ArgumentParser(add_help=False)  # lets --state-dir go before or after the stage name
    common.add_argument("--state-dir", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="stage", required=True)
    sub.add_parser("preflight", parents=[common], help="read-only checks; opens no USB device")
    for name in ("stage-a", "stage-b", "pair", "call"):
        p = sub.add_parser(name, parents=[common])
        p.add_argument(DANGER_FLAG, dest="danger", action="store_true", help="required: this stage opens USB")
        p.add_argument("--usb-moniker", default=None, help="override, index or bus-port form only (usb:0, usb:20-1)")
        if name == "call":
            p.add_argument("--codec", choices=("msbc", "cvsd"), default="msbc", help="cvsd forces CVSD only")
            p.add_argument("--sco-alt", type=int, choices=range(1, 7), default=None,
                           help="opt-in: USB alternate setting for SCO links (Bumble picks 6, else 1); unverified")
            p.add_argument("--wait", type=_capped(180.0), default=180.0, help="seconds to wait for the incoming call")
            p.add_argument("--max-call", type=_capped(60.0), default=60.0, help="seconds before hanging up")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.stage == "preflight":
        try:
            state = ensure_state_dir(args.state_dir)
            setup_logging(state / "preflight.log")
            from probe.preflight import run_preflight

            clear_from(state, "preflight")
            return run_preflight(state, args)
        except ProbeError as error:
            say(f"REFUSED: {error}")
            return 1
    from probe.stages import run_usb_stage

    run_usb_stage(args.stage, args)  # never returns
    return 1


if __name__ == "__main__":
    sys.exit(main())

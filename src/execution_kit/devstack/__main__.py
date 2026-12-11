"""Run the devstack until Ctrl-C.

    execution-kit-devstack [--state DIR] [--clean] [--ebservice-port N] [--ebuffer-port N]
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
from pathlib import Path

from . import ACCOUNTS, DevStack


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A HAPS on this machine, serving `echo`.")
    parser.add_argument("--state", default=".devstack", help="state directory")
    parser.add_argument("--clean", action="store_true", help="start from nothing")
    parser.add_argument("--ebservice-port", type=int, default=8200)
    parser.add_argument("--ebuffer-port", type=int, default=8201)
    parser.add_argument("--no-runtime", action="store_true", help="services only")
    args = parser.parse_args(argv)

    stack = DevStack(Path(args.state), ebservice_port=args.ebservice_port,
                     ebuffer_port=args.ebuffer_port, runtime=not args.no_runtime)
    if args.clean:
        stack.clean()
    stopping = False

    def _stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)
    try:
        stack.start()
        print(f"ebservice  {stack.ebservice_url}\nebuffer    {stack.ebuffer_url}")
        print("accounts   " + ", ".join(f"{u}/{p}" for u, p in ACCOUNTS.items()))
        print(f"state      {stack.state}\nCtrl-C to stop.")
        while not stopping:
            problem = stack.check()
            if problem:
                print("error:", problem)
                return 1
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    except RuntimeError as exc:
        print("error:", exc)
        return 1
    finally:
        stack.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

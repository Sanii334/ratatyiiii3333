"""Run offline tests with a traceback watchdog and a process deadline."""
import argparse
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=120, help="Maximum runtime in seconds")
    args = parser.parse_args()
    if args.timeout < 2:
        parser.error("--timeout must be at least 2 seconds")
    root = Path(__file__).resolve().parents[1]
    watchdog = min(30, args.timeout // 2)
    bootstrap = (
        "import faulthandler, sys, unittest; "
        f"faulthandler.dump_traceback_later({watchdog}); "
        "unittest.main(module=None)"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-u", "-c", bootstrap, "discover", "-s", "tests", "-v"],
            cwd=root, timeout=args.timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"Offline tests exceeded {args.timeout} seconds", file=sys.stderr)
        return 124
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())

"""Freeze the one-time campaign cohort in an already verified database."""

import argparse
import asyncio
from pathlib import Path
from time import time

from ops.verify_restore import verify
from trial_campaign import freeze_cohort, freeze_restart_audience


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--restart-audience", action="store_true", help="Freeze all known Telegram recipients")
    args = parser.parse_args()
    verify(args.database)
    if args.restart_audience:
        print("Restart recipients:", asyncio.run(freeze_restart_audience(args.database)))
    else:
        print("Campaign members:", asyncio.run(freeze_cohort(args.database, now=int(time()))))


if __name__ == "__main__":
    main()

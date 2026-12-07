"""Freeze the one-time campaign cohort in an already verified database."""

import argparse
import asyncio
from pathlib import Path
from time import time

from ops.verify_restore import verify
from trial_campaign import freeze_cohort


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    verify(args.database)
    print("Campaign members:", asyncio.run(freeze_cohort(args.database, now=int(time()))))


if __name__ == "__main__":
    main()

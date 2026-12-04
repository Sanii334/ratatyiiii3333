"""Check an HTTP health endpoint and age of the last verified backup."""
import argparse
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--health-url")
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--max-backup-age-hours", type=float, default=26)
    options = parser.parse_args()
    if not (options.health_url or options.backup_dir):
        parser.error("Specify at least one check")
    failures = []
    if options.health_url:
        try:
            with urlopen(options.health_url, timeout=10) as response:
                if response.status != 200:
                    failures.append(f"Health endpoint returned HTTP {response.status}")
        except HTTPError as error:
            failures.append(f"Health endpoint returned HTTP {error.code}")
        except (URLError, TimeoutError, ValueError):
            failures.append("Health endpoint could not be reached")
    if options.backup_dir:
        try:
            latest = max((path.stat().st_mtime for path in options.backup_dir.glob("*.db")), default=0)
            if time.time() - latest > options.max_backup_age_hours * 3600:
                failures.append("No recent SQLite backup")
        except OSError:
            failures.append("Could not inspect SQLite backups")
    for failure in failures:
        print(f"ERROR: {failure}", flush=True)
    if not failures:
        print("All configured checks passed")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())

"""Check an HTTP health endpoint and age of the last verified backup."""
import argparse
import time
from pathlib import Path
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit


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
            target = urlsplit(options.health_url)
            if target.scheme != "https" or not target.hostname or target.username or target.fragment:
                raise ValueError("Health endpoint must use HTTPS")
            connection = HTTPSConnection(target.hostname, target.port, timeout=10)
            try:
                path = target.path or "/"
                connection.request("GET", path + (f"?{target.query}" if target.query else ""))
                status = connection.getresponse().status
                if status != 200:
                    failures.append(f"Health endpoint returned HTTP {status}")
            finally:
                connection.close()
        except (OSError, HTTPException, ValueError):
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

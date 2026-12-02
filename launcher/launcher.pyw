"""Command-line environment diagnostics for the Windows package."""
import json
import sys

import checks


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    rows, status = checks.run_all()
    print(json.dumps({"checks": [vars(row) for row in rows], "model": status}, ensure_ascii=False, indent=2))
    sys.exit(2 if any(row.blocking for row in rows) else 0)

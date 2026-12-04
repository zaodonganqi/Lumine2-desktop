"""Command-line environment diagnostics for the Windows package."""
import json
import sys

import checks
from common import DATA
from localization import json_message, read_locale


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    rows, status = checks.run_all()
    locale = read_locale(DATA)
    print(json.dumps({"checks": [vars(row) for row in rows], "model": status}, ensure_ascii=False, indent=2,
                     default=lambda value: json_message(value, locale)))
    sys.exit(2 if any(row.blocking for row in rows) else 0)

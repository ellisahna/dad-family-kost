"""Standalone cron / scheduler script to trigger H-3 payment reminders."""

import json
import sys

from db import init_db
from notifier import run_h3_reminder_check


def main() -> int:
    init_db()
    result = run_h3_reminder_check()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

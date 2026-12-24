#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import sys
from datetime import datetime, timezone


def _stamp_failure():
    """launchd 嘅 stderr log（data/django-*.err）冇時間戳：出事嗰陣補一行，睇得返係幾時。

    喺 terminal 人手行就唔使（stderr 係 tty）。
    """
    if sys.stderr.isatty():
        return
    stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    sys.stderr.write(f'[{stamp}] manage.py {" ".join(sys.argv[1:2])} 失敗\n')


def main():
    """Run administrative tasks."""
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'planehistory.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    try:
        execute_from_command_line(sys.argv)
    except SystemExit as e:
        # CommandError：Django 印完訊息就 sys.exit(非 0)
        if e.code not in (0, None):
            _stamp_failure()
        raise
    except BaseException:
        # 其他 exception：呢行會喺 traceback 前面
        _stamp_failure()
        raise


if __name__ == '__main__':
    main()

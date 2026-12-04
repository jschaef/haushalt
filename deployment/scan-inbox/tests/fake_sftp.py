#!/usr/bin/env python3
"""Stand-in for OpenSSH sftp in batch mode, working on $FAKE_SFTP_ROOT.

Understands the few commands scan_inbox.py sends. Exits 1 on the first failing
command like ``sftp -b`` does (a leading "-" ignores the failure), and fails
the whole call when $FAKE_SFTP_DOWN is set (NAS unreachable).
"""

import os
import shlex
import shutil
import sys
from pathlib import Path

root = Path(os.environ["FAKE_SFTP_ROOT"])
if os.environ.get("FAKE_SFTP_DOWN"):
    print("ssh: connect to host nas port 22: Connection refused", file=sys.stderr)
    sys.exit(255)
if "-b" not in sys.argv or "BatchMode=yes" not in sys.argv:
    print("fake sftp: expected batch mode", file=sys.stderr)
    sys.exit(2)
log = os.environ.get("FAKE_SFTP_LOG")


def local(remote: str) -> Path:
    return root / remote.lstrip("/")


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    ignore = line.startswith("-")
    words = shlex.split(line.lstrip("-"))
    print(f"sftp> {line}")
    try:
        command, args = words[0], words[1:]
        if command == "mkdir":
            local(args[0]).mkdir()
        elif command == "ls":
            for entry in sorted(local(args[-1]).iterdir()):
                kind = "d" if entry.is_dir() else "-"
                print(f"{kind}rw-r--r--    1 1026     100      {entry.stat().st_size:>8} Dec  4 10:00 {args[-1]}/{entry.name}")
        elif command == "get":
            shutil.copyfile(local(args[0]), args[1])
        elif command == "rename":
            if local(args[1]).exists():
                raise FileExistsError(args[1])
            local(args[0]).rename(local(args[1]))
        elif command == "rm":
            local(args[0]).unlink()
        else:
            raise ValueError(f"unknown command {command}")
    except Exception as exc:  # noqa: BLE001 - report like sftp and stop
        print(f"fake sftp: {line}: {exc}", file=sys.stderr)
        if not ignore:
            sys.exit(1)

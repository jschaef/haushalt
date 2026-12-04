#!/usr/bin/env python3
"""Fetch scanned receipts from an SFTP inbox and upload them to haushalt.

A network scanner drops one JPEG per receipt into <inbox>/eingang on a NAS.
This script runs every five minutes (systemd timer) and, for every file whose
size did not change since the previous run:

  1. downloads it over SFTP (OpenSSH ``sftp`` in batch mode),
  2. uploads it with an API token to ``POST /api/v1/receipts``,
  3. moves it to ``erledigt/`` (accepted) or ``fehler/`` (rejected, or read
     with an error), prefixed with the time it was handled.

Files in ``erledigt/`` are deleted after ``keep_days``; ``fehler/`` is never
cleaned up. Only the Python standard library is used.

Exit status (for ``OnFailure=`` notifications):
  0  everything fine, or a transient outage that is not worth a message yet
  1  something to report: a file went to ``fehler/``, the outage has lasted
     ``alert_after_minutes``, or the inbox works again after a reported outage
  2  bad configuration
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

INBOX, DONE, FAILED = "eingang", "erledigt", "fehler"
SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf"}
# the time prefix of handled files, also used to find old ones
STAMP_FORMAT = "%Y%m%d-%H%M%S"
STAMP = re.compile(r"^(\d{8}-\d{6})_")
# names are written into sftp batch commands inside double quotes
UNSAFE_NAME = re.compile(r'["\\\x00-\x1f]')


class TransientError(Exception):
    """The inbox or the app is unreachable right now; try again next run."""


class Rejected(Exception):
    """The app refused this file for good (type, size); it goes to fehler/."""


# --- configuration -------------------------------------------------------------


@dataclass
class Config:
    host: str
    user: str
    base_dir: str
    api_url: str
    token_file: Path
    state_file: Path
    port: int = 22
    identity_file: Path | None = None
    known_hosts: Path | None = None
    ca_file: Path | None = None
    keep_days: int = 90
    alert_after_minutes: int = 15
    sftp: str = "sftp"
    timeout: int = 120


def load_config(path: Path) -> Config:
    parser = configparser.ConfigParser()
    try:
        if not parser.read(path, encoding="utf-8"):
            raise SystemExit(f"config file not found: {path}")
    except configparser.Error as exc:
        raise SystemExit(f"config {path}: {exc}") from exc
    sftp = parser["sftp"] if parser.has_section("sftp") else {}
    api = parser["api"] if parser.has_section("api") else {}
    general = parser["inbox"] if parser.has_section("inbox") else {}

    def opt_path(section, key):
        value = section.get(key, "").strip()
        return Path(value).expanduser() if value else None

    try:
        return _checked(Config(
            host=sftp["host"],
            user=sftp["user"],
            port=int(sftp.get("port", 22)),
            identity_file=opt_path(sftp, "identity_file"),
            known_hosts=opt_path(sftp, "known_hosts"),
            base_dir=sftp.get("base_dir", "/Kassenbons").rstrip("/") or "/",
            api_url=api["url"].rstrip("/"),
            token_file=Path(api["token_file"]).expanduser(),
            ca_file=opt_path(api, "ca_file"),
            state_file=Path(general.get("state_file", "~/.local/state/haushalt-scan-inbox/state.json")).expanduser(),
            keep_days=int(general.get("keep_days", 90)),
            alert_after_minutes=int(general.get("alert_after_minutes", 15)),
            sftp=sftp.get("command", "sftp"),
        ), path)
    except KeyError as exc:
        raise SystemExit(f"config {path}: missing setting {exc}") from exc


def _checked(cfg: Config, path: Path) -> Config:
    if UNSAFE_NAME.search(cfg.base_dir) or not cfg.base_dir.startswith("/"):
        raise SystemExit(f"config {path}: base_dir must be an absolute path without quotes,"
                         " backslashes or control characters")
    return cfg


# --- the NAS -------------------------------------------------------------------


@dataclass
class RemoteFile:
    name: str
    size: int


class SftpRemote:
    """The inbox on the NAS, through OpenSSH sftp in batch mode."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _command(self) -> list[str]:
        cfg = self.cfg
        cmd = [cfg.sftp, "-q", "-b", "-", "-P", str(cfg.port),
               "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15"]
        if cfg.identity_file:
            cmd += ["-o", "IdentitiesOnly=yes", "-i", str(cfg.identity_file)]
        if cfg.known_hosts:
            cmd += ["-o", f"UserKnownHostsFile={cfg.known_hosts}"]
        return cmd + [f"{cfg.user}@{cfg.host}"]

    def run(self, commands: list[str]) -> str:
        script = "\n".join(commands) + "\n"
        try:
            done = subprocess.run(self._command(), input=script, capture_output=True,
                                  text=True, timeout=self.cfg.timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransientError(f"sftp: {exc}") from exc
        if done.returncode != 0:
            message = (done.stderr or done.stdout).strip().splitlines()
            raise TransientError(f"sftp failed: {message[-1] if message else done.returncode}")
        return done.stdout

    def path(self, *parts: str) -> str:
        return quote("/".join([self.cfg.base_dir.rstrip("/"), *parts]))

    def prepare(self) -> None:
        # a leading "-" lets the batch go on when the folder exists already
        self.run([f"-mkdir {self.path(d)}" for d in (DONE, FAILED)])

    def list(self, folder: str) -> list[RemoteFile]:
        return parse_listing(self.run([f"ls -ln {self.path(folder)}"]))

    def fetch(self, name: str, target: Path) -> None:
        self.run([f"get {self.path(INBOX, name)} {quote(str(target))}"])

    def move(self, name: str, folder: str, new_name: str) -> None:
        self.run([f"rename {self.path(INBOX, name)} {self.path(folder, new_name)}"])

    def remove(self, folder: str, name: str) -> None:
        self.run([f"rm {self.path(folder, name)}"])


def quote(value: str) -> str:
    """A path for an sftp batch command. sftp has no escape for '"' and a
    newline would start a new command, so such values are refused."""
    if UNSAFE_NAME.search(value):
        raise ValueError(f"unusable characters in path {value!r}")
    return '"' + value + '"'


def parse_listing(output: str) -> list[RemoteFile]:
    """Regular files from ``ls -ln`` (sftp prints the command first)."""
    files = []
    for line in output.splitlines():
        parts = line.split(None, 8)
        if len(parts) < 9 or not line.startswith("-"):
            continue  # the echoed command, directories, links
        try:
            size = int(parts[4])
        except ValueError:
            continue
        files.append(RemoteFile(name=Path(parts[8]).name, size=size))
    return files


# --- the app -------------------------------------------------------------------


@dataclass
class Outcome:
    receipt_id: int | None
    error: str = ""
    already_present: bool = False


class Api:
    def __init__(self, cfg: Config):
        self.url = f"{cfg.api_url}/api/v1/receipts"
        try:
            self.token = cfg.token_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SystemExit(f"token file not readable: {cfg.token_file} ({exc})") from exc
        if not self.token:
            raise SystemExit(f"token file is empty: {cfg.token_file}")
        self.context = ssl.create_default_context(cafile=str(cfg.ca_file) if cfg.ca_file else None)

    def upload(self, name: str, data: bytes) -> Outcome:
        boundary = uuid.uuid4().hex
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="files"; filename="{safe}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Authorization": f"Bearer {self.token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        })
        try:
            with urllib.request.urlopen(request, timeout=300, context=self.context) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = _detail(exc)
            if exc.code in (413, 415, 422):
                raise Rejected(f"HTTP {exc.code}: {detail}") from exc
            # 401/403 (token revoked, password change pending), 429, 5xx
            raise TransientError(f"app answered HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise TransientError(f"app not reachable: {exc}") from exc
        receipt = answer[0] if isinstance(answer, list) and answer else {}
        return Outcome(receipt_id=receipt.get("id"), error=receipt.get("error") or "",
                       already_present=bool(receipt.get("already_present")))


def _detail(exc: urllib.error.HTTPError) -> str:
    try:
        detail = json.loads(exc.read() or b"{}").get("detail", "")
    except (ValueError, AttributeError, OSError):
        detail = ""
    finally:
        exc.close()
    return detail if isinstance(detail, str) else json.dumps(detail)


# --- state between runs --------------------------------------------------------


@dataclass
class State:
    # size of every inbox file at the previous run: unchanged = complete
    seen: dict[str, int] = field(default_factory=dict)
    failing_since: float | None = None
    outage_reported: bool = False

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls(seen={str(k): int(v) for k, v in raw.get("seen", {}).items()},
                   failing_since=raw.get("failing_since"),
                   outage_reported=bool(raw.get("outage_reported")))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__, indent=1), encoding="utf-8")
        tmp.replace(path)


# --- one run -------------------------------------------------------------------


def log(message: str) -> None:
    print(message, flush=True)


def handled_name(name: str, now: datetime) -> str:
    return f"{now.strftime(STAMP_FORMAT)}_{name}"


def process(remote, api, state: State, keep_days: int, now: datetime, workdir: Path) -> list[str]:
    """One pass over the inbox. Returns the problems worth a message; raises
    TransientError when the NAS or the app cannot be reached."""
    problems: list[str] = []
    remote.prepare()
    current = {f.name: f.size for f in remote.list(INBOX)}
    previous, state.seen = state.seen, dict(current)
    for name, size in sorted(current.items()):
        if UNSAFE_NAME.search(name):
            log(f"skipped {name!r}: unusable characters in the name")
            continue
        if Path(name).suffix.lower() not in SUFFIXES or size == 0:
            if previous.get(name) == size:  # stays like this: not a receipt
                remote.move(name, FAILED, handled_name(name, now))
                state.seen.pop(name, None)
                problems.append(f"{name}: not a picture or PDF, moved to {FAILED}/")
            continue
        if previous.get(name) != size:
            continue  # new or still being written: wait one more run
        local = workdir / f"{uuid.uuid4().hex}{Path(name).suffix.lower()}"
        try:
            remote.fetch(name, local)
            data = local.read_bytes()
        finally:
            local.unlink(missing_ok=True)
        try:
            outcome = api.upload(name, data)
        except Rejected as exc:
            remote.move(name, FAILED, handled_name(name, now))
            state.seen.pop(name, None)
            problems.append(f"{name}: rejected by the app ({exc}), moved to {FAILED}/")
            continue
        state.seen.pop(name, None)
        if outcome.error:
            remote.move(name, FAILED, handled_name(name, now))
            problems.append(f"{name}: receipt {outcome.receipt_id} could not be read ({outcome.error}),"
                            f" moved to {FAILED}/ - check the draft in the app")
        else:
            remote.move(name, DONE, handled_name(name, now))
            what = "already known as" if outcome.already_present else "uploaded as"
            log(f"{name}: {what} receipt {outcome.receipt_id}")
    expire(remote, keep_days, now)
    return problems


def expire(remote, keep_days: int, now: datetime) -> None:
    if keep_days <= 0:
        return
    limit = now - timedelta(days=keep_days)
    for item in remote.list(DONE):
        match = STAMP.match(item.name)
        if not match:
            continue
        try:
            handled = datetime.strptime(match.group(1), STAMP_FORMAT)
        except ValueError:
            continue
        if handled < limit:
            remote.remove(DONE, item.name)
            log(f"deleted {DONE}/{item.name} (older than {keep_days} days)")


def run_once(cfg: Config, remote=None, api=None, clock=time.time) -> int:
    state = State.load(cfg.state_file)
    remote = remote or SftpRemote(cfg)
    api = api or Api(cfg)
    now_ts = clock()
    status = 0
    try:
        # downloads stay next to the state, not in /tmp
        cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="work-", dir=cfg.state_file.parent) as workdir:
            problems = process(remote, api, state, cfg.keep_days, datetime.fromtimestamp(now_ts), Path(workdir))
    except TransientError as exc:
        log(f"inbox not processed: {exc}")
        if state.failing_since is None:
            state.failing_since = now_ts
        down = (now_ts - state.failing_since) / 60
        if not state.outage_reported and down >= cfg.alert_after_minutes:
            log(f"ALERT: scanned receipts are not fetched since {down:.0f} minutes")
            state.outage_reported = True
            status = 1
    else:
        if state.outage_reported:
            log("RECOVERED: scanned receipts are fetched again")
            status = 1
        state.failing_since, state.outage_reported = None, False
        for problem in problems:
            log(f"PROBLEM: {problem}")
        if problems:
            status = 1
    state.save(cfg.state_file)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path,
                        default=Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
                        / "haushalt-scan-inbox" / "config.ini")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
        return run_once(cfg)
    except SystemExit as exc:
        if isinstance(exc.code, str):
            log(f"CONFIG: {exc.code}")
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())

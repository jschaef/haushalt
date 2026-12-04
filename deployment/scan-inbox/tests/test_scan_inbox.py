"""Tests for scan_inbox.py: the real SftpRemote against a fake sftp binary and
the real Api against a local HTTP server. Run with
``python -m unittest discover -s deployment/scan-inbox/tests``."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import scan_inbox  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"receipt" * 10


class FakeApp(BaseHTTPRequestHandler):
    """POST /api/v1/receipts; the answer follows the file content."""

    uploads: list[dict] = []
    token = "hh_test"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeApp.uploads.append({"auth": self.headers.get("Authorization"), "body": body})
        if self.path != "/api/v1/receipts":
            return self._answer(404, {"detail": "Not Found"})
        if self.headers.get("Authorization") != f"Bearer {FakeApp.token}":
            return self._answer(401, {"detail": "Not authenticated"})
        if b"server-error" in body:
            return self._answer(502, {"detail": "Bad gateway"})
        if b"\xff\xd8\xff" not in body:
            return self._answer(415, {"detail": "Unsupported file type: x"})
        error = "not_a_receipt" if b"blank" in body else ""
        present = b"again" in body
        self._answer(201, [{"id": len(FakeApp.uploads), "error": error, "already_present": present}])

    def _answer(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ScanInboxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeApp)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeApp.uploads = []
        FakeApp.token = "hh_test"
        self.tmp = Path(tempfile.mkdtemp(prefix="scan-inbox-test-"))
        self.nas = self.tmp / "nas"
        self.inbox = self.nas / "Kassenbons" / scan_inbox.INBOX
        self.inbox.mkdir(parents=True)
        sftp = self.tmp / "sftp"
        sftp.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_sftp.py'} \"$@\"\n")
        sftp.chmod(sftp.stat().st_mode | stat.S_IXUSR)
        token = self.tmp / "token"
        token.write_text("hh_test\n")
        os.environ["FAKE_SFTP_ROOT"] = str(self.nas)
        os.environ["FAKE_SFTP_LOG"] = str(self.tmp / "sftp.log")
        os.environ.pop("FAKE_SFTP_DOWN", None)
        self.cfg = scan_inbox.Config(
            host="nas", user="kassen-bon", base_dir="/Kassenbons",
            api_url=f"http://127.0.0.1:{self.server.server_port}",
            token_file=token, state_file=self.tmp / "state" / "state.json",
            sftp=str(sftp), alert_after_minutes=15,
        )
        self.now = datetime(2026, 12, 4, 10, 0, 0).timestamp()

    def tearDown(self):
        for key in ("FAKE_SFTP_ROOT", "FAKE_SFTP_LOG", "FAKE_SFTP_DOWN"):
            os.environ.pop(key, None)
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_once(self, minutes=0.0):
        return scan_inbox.run_once(self.cfg, clock=lambda: self.now + minutes * 60)

    def folder(self, name):
        path = self.nas / "Kassenbons" / name
        return sorted(p.name for p in path.iterdir()) if path.exists() else []

    # -- the normal way ------------------------------------------------------

    def test_waits_one_run_then_uploads_and_moves_to_done(self):
        (self.inbox / "img001.jpg").write_bytes(JPEG)
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(FakeApp.uploads, [], "a new file waits for the next run")
        self.assertEqual(self.run_once(1), 0)
        self.assertEqual(len(FakeApp.uploads), 1)
        self.assertEqual(FakeApp.uploads[0]["auth"], "Bearer hh_test")
        self.assertIn(JPEG, FakeApp.uploads[0]["body"])
        self.assertIn(b'filename="img001.jpg"', FakeApp.uploads[0]["body"])
        self.assertEqual(self.folder(scan_inbox.INBOX), [])
        self.assertEqual(self.folder(scan_inbox.DONE), ["20261204-100100_img001.jpg"])
        self.assertEqual(self.folder(scan_inbox.FAILED), [])

    def test_file_still_growing_is_not_taken(self):
        (self.inbox / "img002.jpg").write_bytes(JPEG)
        self.run_once()
        (self.inbox / "img002.jpg").write_bytes(JPEG + b"more")
        self.run_once(1)
        self.assertEqual(FakeApp.uploads, [])
        self.run_once(2)
        self.assertEqual(len(FakeApp.uploads), 1)

    def test_already_present_counts_as_done(self):
        (self.inbox / "img003.jpg").write_bytes(JPEG + b"again")
        self.run_once()
        self.assertEqual(self.run_once(1), 0)
        self.assertEqual(len(self.folder(scan_inbox.DONE)), 1)

    def test_names_with_spaces_work(self):
        (self.inbox / "Scan 4. Dez.jpg").write_bytes(JPEG)
        self.run_once()
        self.assertEqual(self.run_once(1), 0)
        self.assertEqual(self.folder(scan_inbox.DONE), ["20261204-100100_Scan 4. Dez.jpg"])
        self.assertIn(b'filename="Scan_4._Dez.jpg"', FakeApp.uploads[0]["body"])

    def test_sftp_runs_in_batch_mode_with_strict_host_keys(self):
        cmd = scan_inbox.SftpRemote(self.cfg)._command()
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertEqual(cmd[-1], "kassen-bon@nas")

    # -- problems worth a message -------------------------------------------

    def test_rejected_file_goes_to_failed_and_is_reported(self):
        (self.inbox / "img004.jpg").write_bytes(b"no picture at all")
        self.run_once()
        self.assertEqual(self.run_once(1), 1)
        self.assertEqual(self.folder(scan_inbox.FAILED), ["20261204-100100_img004.jpg"])
        self.assertEqual(self.run_once(2), 0, "reported once")

    def test_unreadable_receipt_goes_to_failed(self):
        (self.inbox / "img005.jpg").write_bytes(JPEG + b"blank")
        self.run_once()
        self.assertEqual(self.run_once(1), 1)
        self.assertEqual(self.folder(scan_inbox.FAILED), ["20261204-100100_img005.jpg"])

    def test_other_file_types_go_to_failed_after_a_run(self):
        (self.inbox / "notes.txt").write_bytes(b"hello")
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.run_once(1), 1)
        self.assertEqual(self.folder(scan_inbox.FAILED), ["20261204-100100_notes.txt"])
        self.assertEqual(FakeApp.uploads, [])

    def test_outage_is_reported_once_after_the_limit_then_recovery(self):
        (self.inbox / "img006.jpg").write_bytes(JPEG)
        os.environ["FAKE_SFTP_DOWN"] = "1"
        self.assertEqual(self.run_once(0), 0)
        self.assertEqual(self.run_once(10), 0, "short outages stay quiet")
        self.assertEqual(self.run_once(15), 1, "alert after 15 minutes")
        self.assertEqual(self.run_once(16), 0, "only once")
        os.environ.pop("FAKE_SFTP_DOWN")
        self.assertEqual(self.run_once(17), 1, "recovery is reported")
        self.assertEqual(self.run_once(18), 0)
        self.assertEqual(len(FakeApp.uploads), 1)

    def test_short_outage_without_alert_ends_quietly(self):
        os.environ["FAKE_SFTP_DOWN"] = "1"
        self.run_once(0)
        os.environ.pop("FAKE_SFTP_DOWN")
        self.assertEqual(self.run_once(5), 0)

    def test_app_down_or_token_revoked_leaves_the_file_in_the_inbox(self):
        (self.inbox / "img007.jpg").write_bytes(JPEG)
        self.run_once()
        FakeApp.token = "hh_other"
        self.assertEqual(self.run_once(1), 0)
        self.assertEqual(self.folder(scan_inbox.INBOX), ["img007.jpg"])
        self.assertEqual(self.run_once(16), 1)
        FakeApp.token = "hh_test"
        self.assertEqual(self.run_once(17), 1, "recovered")
        self.assertEqual(self.folder(scan_inbox.INBOX), [])
        self.assertEqual(len(self.folder(scan_inbox.DONE)), 1)

    def test_server_error_is_transient(self):
        (self.inbox / "img008.jpg").write_bytes(JPEG + b"server-error")
        self.run_once()
        self.assertEqual(self.run_once(1), 0)
        self.assertEqual(self.folder(scan_inbox.INBOX), ["img008.jpg"])

    # -- clean-up -----------------------------------------------------------

    def test_done_files_are_deleted_after_keep_days(self):
        done = self.nas / "Kassenbons" / scan_inbox.DONE
        done.mkdir()
        (done / "20260901-080000_old.jpg").write_bytes(JPEG)  # 94 days
        (done / "20260910-080000_young.jpg").write_bytes(JPEG)  # 85 days
        (done / "by-hand.jpg").write_bytes(JPEG)
        failed = self.nas / "Kassenbons" / scan_inbox.FAILED
        failed.mkdir()
        (failed / "20250101-080000_bad.jpg").write_bytes(JPEG)
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.folder(scan_inbox.DONE), ["20260910-080000_young.jpg", "by-hand.jpg"])
        self.assertEqual(self.folder(scan_inbox.FAILED), ["20250101-080000_bad.jpg"])

    # -- pieces -------------------------------------------------------------

    def test_parse_listing_keeps_files_only(self):
        output = (
            'sftp> ls -ln "/Kassenbons/eingang"\n'
            "-rw-rw-rw-    1 1031     100        123456 Dec  4 10:00 /Kassenbons/eingang/img 1.jpg\n"
            "drwxrwxrwx    2 1031     100             0 Dec  4 10:00 /Kassenbons/eingang/sub\n"
        )
        files = scan_inbox.parse_listing(output)
        self.assertEqual([(f.name, f.size) for f in files], [("img 1.jpg", 123456)])

    def test_load_config(self):
        path = self.tmp / "config.ini"
        path.write_text(
            "[sftp]\nhost = nas.local\nuser = kassen-bon\nidentity_file = ~/.config/x/id\n"
            "[api]\nurl = https://192.0.2.10:8443/\ntoken_file = ~/.config/x/token\nca_file = ~/ca.crt\n"
            "[inbox]\nkeep_days = 30\n"
        )
        cfg = scan_inbox.load_config(path)
        self.assertEqual(cfg.base_dir, "/Kassenbons")
        self.assertEqual(cfg.api_url, "https://192.0.2.10:8443")
        self.assertEqual(cfg.keep_days, 30)
        self.assertEqual(cfg.alert_after_minutes, 15)
        self.assertTrue(str(cfg.identity_file).endswith(".config/x/id"))

    def test_paths_that_would_break_the_sftp_batch_are_refused(self):
        for bad in ('/Kassen"bons', "/Kassen\\bons", "/Kassen\nrm x", "/Kassen\n  rm x", "relative"):
            path = self.tmp / "config.ini"
            path.write_text(f"[sftp]\nhost = nas\nuser = u\nbase_dir = {bad}\n"
                            "[api]\nurl = https://x\ntoken_file = t\n")
            with self.assertRaises(SystemExit, msg=bad):
                scan_inbox.load_config(path)
        with self.assertRaises(ValueError):
            scan_inbox.quote('a"b')
        with self.assertRaises(ValueError):
            scan_inbox.quote("a\nrm b")

    def test_missing_config_value_exits_with_2(self):
        path = self.tmp / "config.ini"
        path.write_text("[sftp]\nhost = nas\n")
        self.assertEqual(scan_inbox.main(["--config", str(path)]), 2)


if __name__ == "__main__":
    unittest.main()

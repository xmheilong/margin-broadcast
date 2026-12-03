#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""crx_download_test 本地测试：不联网、不需要凭据。"""
import os
import subprocess
import sys
import unittest
from unittest import mock

import crx_download_test as C

CRX_URL = "https://clients2.googleusercontent.com/crx/blobs/abc/ABCD_5_5_1_0.crx"
CHROME_ID = "dhdgffkkebhmkfjojejmpbldmpobfkfo"


class BuildJobTest(unittest.TestCase):
    def test_version_from_filename(self):
        job = C.build_job(CHROME_ID, CRX_URL, "ABCD_5_5_1_0.crx", "/apps/t")
        self.assertEqual(job["version"], "ABCD_5_5_1_0")
        self.assertEqual(job["filename"], "ABCD_5_5_1_0.crx")
        self.assertEqual(job["url"], CRX_URL)
        self.assertTrue(job["key"].startswith("crx_test_"))

    def test_no_crx_suffix(self):
        job = C.build_job(CHROME_ID, CRX_URL, "ABCD", "/apps/t")
        self.assertEqual(job["version"], "ABCD")


class RunTest(unittest.TestCase):
    def test_given_url_dry_run_no_resolve(self):
        with mock.patch("crx_resolver.resolve_chrome_id") as resolve:
            r = C.run("baidu", CHROME_ID, CRX_URL, "ABCD_5_5_1_0.crx", dry=True)
        resolve.assert_not_called()
        self.assertTrue(r["ok"])
        self.assertEqual(r["stage"], "download")
        self.assertEqual(r["result"]["status"], "dry_run")

    def test_resolve_failure_short_circuits(self):
        with mock.patch("crx_resolver.resolve_chrome_id",
                        return_value={"ok": False, "error": "no location"}):
            r = C.run("xunlei", CHROME_ID)
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "resolve")

    def test_unknown_driver(self):
        r = C.run("unknown", CHROME_ID, CRX_URL, "x.crx")
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "driver")


class CliTest(unittest.TestCase):
    def test_cli_dry_run(self):
        script = os.path.join(os.path.dirname(__file__), "crx_download_test.py")
        r = subprocess.run(
            [sys.executable, script, "--driver", "baidu", "--crx-url", CRX_URL,
             "--filename", "ABCD_5_5_1_0.crx", "--dry-run"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        import json
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["result"]["status"], "dry_run")


if __name__ == "__main__":
    unittest.main(verbosity=2)

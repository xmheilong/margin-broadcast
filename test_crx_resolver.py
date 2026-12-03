#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""crx_resolver 本地测试：不联网，用本地 HTTP 服务模拟 302。

本机不可达 google，真实 302 只能 GitHub Actions Runner 验证；
这里只验证 URL 构造与 NoRedirect 解析逻辑本身。
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

import crx_resolver


class RedirectHandler(http.server.BaseHTTPRequestHandler):
    target = "https://clients2.googleusercontent.com/crxblobs/x.crx"

    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", self.target)
        self.end_headers()

    def log_message(self, *args):
        pass


class BuildUrlTest(unittest.TestCase):
    def test_x_param_encoding(self):
        url = crx_resolver.build_crx_url("abcdefghijklmnop")
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q["x"], ["id=abcdefghijklmnop&uc"])
        self.assertEqual(q["response"], ["redirect"])
        self.assertIn("crx2,crx3", q["acceptformat"][0])

    def test_empty_id(self):
        with self.assertRaises(ValueError):
            crx_resolver.build_crx_url("")


class Resolve302Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:{}".format(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_resolve_302(self):
        loc, err = crx_resolver.resolve_crx_url(self.base + "/go")
        self.assertEqual(err, "")
        self.assertEqual(loc, RedirectHandler.target)

    def test_cli_url(self):
        r = subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(__file__), "crx_resolver.py"),
             "--url", self.base + "/go"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["crx_url"], RedirectHandler.target)


if __name__ == "__main__":
    unittest.main(verbosity=2)

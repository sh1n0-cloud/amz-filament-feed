#!/usr/bin/env python3
"""fetch() の堅牢化テスト。ローカルの偽 HTTP サーバーに対して実行する（Amazon へは送らない）。

実行: python3 -m unittest test_fetch -v
"""

import gzip
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import generate

OK_HTML = '<html><div data-component-type="s-search-result" data-asin="B000000000">x</div></html>'


class Handler(BaseHTTPRequestHandler):
    # クラス変数のシナリオ: リクエスト順に (status, body_bytes, headers) を返す
    script = []
    hits = 0

    def do_GET(self):
        cls = type(self)
        status, body, headers = cls.script[min(cls.hits, len(cls.script) - 1)]
        cls.hits += 1
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        generate.SLEEP = self.sleeps.append  # 実際には待たない
        Handler.hits = 0
        self.srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/s"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def run_script(self, script):
        Handler.script = script
        return generate.fetch(self.url)

    def test_503_then_200_retries_and_succeeds(self):
        out = self.run_script([(503, b"busy", {}), (200, OK_HTML.encode(), {})])
        self.assertIn("s-search-result", out)
        self.assertEqual(Handler.hits, 2)
        self.assertEqual(len(self.sleeps), 1)

    def test_persistent_503_gives_up_after_max_attempts_and_is_throttled(self):
        with self.assertRaises(generate.FetchError) as cm:
            self.run_script([(503, b"busy", {})])
        self.assertEqual(Handler.hits, generate.MAX_ATTEMPTS)
        self.assertTrue(cm.exception.throttled)
        self.assertIn("HTTP 503", str(cm.exception))

    def test_gzip_with_content_encoding_is_decoded(self):
        body = gzip.compress(OK_HTML.encode())
        out = self.run_script([(200, body, {"Content-Encoding": "gzip"})])
        self.assertIn("s-search-result", out)

    def test_gzip_without_content_encoding_is_decoded(self):
        # 11-28 の事象（gzip バイナリが素のまま届く）の再現
        out = self.run_script([(200, gzip.compress(OK_HTML.encode()), {})])
        self.assertIn("s-search-result", out)

    def test_captcha_page_fails_without_retry(self):
        page = b"<html>Enter the characters you see. captcha</html>"
        with self.assertRaises(generate.FetchError) as cm:
            self.run_script([(200, page, {})])
        self.assertEqual(Handler.hits, 1)
        self.assertTrue(cm.exception.throttled)

    def test_layout_change_fails_without_retry(self):
        with self.assertRaises(generate.FetchError) as cm:
            self.run_script([(200, b"<html>nothing</html>", {})])
        self.assertEqual(Handler.hits, 1)
        self.assertFalse(cm.exception.throttled)

    def test_404_fails_without_retry(self):
        with self.assertRaises(generate.FetchError):
            self.run_script([(404, b"nf", {})])
        self.assertEqual(Handler.hits, 1)

    def test_non_utf8_binary_gives_clear_error(self):
        with self.assertRaises(generate.FetchError) as cm:
            self.run_script([(200, b"\x80\x81\x82binary", {})])
        self.assertIn("not utf-8", str(cm.exception))


if __name__ == "__main__":
    unittest.main()

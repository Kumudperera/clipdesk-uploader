"""Offline tests: a fake TikTok server on this computer. Run: python -m unittest"""
import contextlib
import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import upload


class FakeTikTok(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, code=200):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def ok(self, data):
        self.reply({"data": data, "error": {"code": "ok", "message": ""}})

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self):
        self.ok({"user": {"open_id": "id1", "display_name": "Me"}})

    def do_POST(self):
        s, raw = self.server, self.body()
        if self.path == "/oauth/token/":
            s.token_forms.append({k: v[0] for k, v in parse_qs(raw.decode()).items()})
            return self.reply({"open_id": "id1", "scope": "user.info.basic,video.upload,video.publish",
                               "access_token": "new", "expires_in": 7200,
                               "refresh_token": "r2", "refresh_expires_in": 9999999})
        if "creator_info" in self.path:
            return self.ok({"creator_username": "me", "creator_nickname": "Me", "duet_disabled": True,
                            "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
                            "max_video_post_duration_sec": 600})
        if self.path.endswith("/init/"):
            s.inits.append((self.path, json.loads(raw)))
            if s.init_error:
                return self.reply({"error": {"code": s.init_error, "message": "no"}}, 403)
            return self.ok({"publish_id": "p1", "upload_url": s.url + "/put"})
        self.ok(s.final)

    def do_PUT(self):
        s, data = self.server, self.body()
        s.puts += 1
        if s.puts == s.fail_put:
            return self.reply({}, 500)
        first, rest = self.headers["Content-Range"].removeprefix("bytes ").split("-")
        last, total = map(int, rest.split("/"))
        assert int(first) == len(s.received) and last - int(first) + 1 == len(data)
        s.received += data
        self.reply({}, 201 if last + 1 == total else 206)


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        s = self.server = HTTPServer(("127.0.0.1", 0), FakeTikTok)
        s.url = f"http://127.0.0.1:{s.server_port}"
        s.token_forms, s.inits, s.received = [], [], bytearray()
        s.puts, s.fail_put, s.init_error = 0, None, None
        s.final = {"status": "SEND_TO_USER_INBOX"}
        threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        for name, value in (("API", s.url), ("APP_PATH", self.dir / "app.json"), ("CHUNK", 1000)):
            p = mock.patch.object(upload, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(upload.time, "sleep")
        p.start()
        self.addCleanup(p.stop)
        self.token = self.dir / "token.json"
        self.video = self.dir / "a.mp4"
        self.video.write_bytes(bytes(range(256)) * 10 + b"xyz")  # 2563 bytes: 2 parts

    def save_login(self, expires=7200, scope="video.upload,video.publish"):
        upload.write_json(upload.APP_PATH, {"client_key": "k", "client_secret": "s"})
        upload.write_json(self.token, {
            "open_id": "id1", "scope": scope, "access_token": "old", "expires_at": time.time() + expires,
            "refresh_token": "r1", "refresh_expires_at": time.time() + 99999})

    def run_cli(self, *args, answer=None):
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
        code = 0
        with mock.patch("sys.argv", ["upload.py", *map(str, args), "--token", str(self.token)]), \
                mock.patch("builtins.input", return_value=answer), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                upload.main()
            except SystemExit as e:
                code = e.code or 0
                if isinstance(code, str):
                    print(code)
                    code = 1
        return code, out.buffer.getvalue().decode()

    def write_job(self, **fields):
        path = self.dir / "job.json"
        path.write_text(json.dumps({"file": "a.mp4", **fields}), encoding="utf-8")
        return path

    def test_chunk_plan(self):
        with mock.patch.object(upload, "CHUNK", 10_000_000):
            size, chunks = upload.chunk_plan(50_000_123)  # the example in TikTok's guide
            self.assertEqual((size, len(chunks), chunks[-1]), (10_000_000, 5, (40_000_000, 50_000_122)))
            self.assertEqual(upload.chunk_plan(4_194_304), (4_194_304, [(0, 4_194_303)]))

    def test_draft_survives_a_failed_part(self):
        self.save_login()
        self.server.fail_put = 2
        code, out = self.run_cli(self.write_job(caption=["Hi 🎉", "#x"]))
        self.assertEqual(code, 0, out)
        self.assertEqual(bytes(self.server.received), self.video.read_bytes())
        path, body = self.server.inits[0]
        self.assertIn("/inbox/", path)
        self.assertEqual(body, {"source_info": {"source": "FILE_UPLOAD", "video_size": 2563,
                                                "chunk_size": 1000, "total_chunk_count": 2}})
        self.assertIn("Hi 🎉", out)

    def test_direct(self):
        self.save_login()
        self.server.final = {"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [42]}
        job = self.write_job(caption="c", mode="direct", privacy="private", allow_comments=True, allow_duet=True)
        code, out = self.run_cli(job, answer="n")
        self.assertEqual((code, self.server.inits), (0, []), out)
        code, out = self.run_cli(job, answer="y")
        self.assertEqual(code, 0, out)
        info = self.server.inits[0][1]["post_info"]
        self.assertEqual((info["privacy_level"], info["disable_comment"], info["disable_duet"], info["disable_stitch"]),
                         ("SELF_ONLY", False, True, True))
        self.assertIn("https://www.tiktok.com/@me/video/42", out)

    def test_dry_run_uploads_nothing(self):
        self.save_login()
        code, out = self.run_cli(self.write_job(mode="direct", privacy="private"), "--dry-run")
        self.assertEqual((code, self.server.inits), (0, []), out)
        code, out = self.run_cli(self.write_job(mode="direct", privacy="followers"), "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("isn't available", out)

    def test_wrong_account_and_missing_permission_stop(self):
        self.save_login(scope="video.upload")
        self.assertEqual(self.run_cli(self.video, "--account", "Other")[0], 1)
        self.assertEqual(self.run_cli(self.write_job(mode="direct", privacy="private"))[0], 1)
        self.assertEqual(self.server.inits, [])

    def test_refresh_saves_new_token(self):
        self.save_login(expires=0)
        code, out = self.run_cli("--whoami")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.token_forms[0]["refresh_token"], "r1")
        self.assertEqual(upload.read_json(self.token)["refresh_token"], "r2")

    def test_errors_are_explained_and_not_retried(self):
        self.save_login()
        self.server.init_error = "spam_risk_too_many_pending_share"
        code, out = self.run_cli(self.video)
        self.assertEqual((code, len(self.server.inits)), (1, 1))
        self.assertIn("5 unposted drafts", out)

    def test_bad_json_lists_every_problem(self):
        job = self.write_job(mode="direct", schedule="x", caption="🎉" * 1101, allow_duet="yes")
        code, out = self.run_cli(job, "--check")
        self.assertEqual(code, 1)
        for text in ("schedule", "2202", "allow_duet", "need a 'privacy'"):
            self.assertIn(text, out)

    def test_setup(self):
        upload.write_json(upload.APP_PATH, {"client_key": "k", "client_secret": "s"})
        seen = {}

        def browser(url):
            q = seen["q"] = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}

            def visit():
                with contextlib.suppress(urllib.error.HTTPError):  # a forged answer is ignored
                    urllib.request.urlopen(q["redirect_uri"] + "?code=evil&state=wrong").read()
                urllib.request.urlopen(q["redirect_uri"] + f"?code=good%2A1&state={q['state']}").read()
            threading.Thread(target=visit, daemon=True).start()

        with mock.patch.object(upload.webbrowser, "open", browser):
            code, out = self.run_cli("--setup", "--direct")
        self.assertEqual(code, 0, out)
        form = self.server.token_forms[0]
        self.assertEqual(form["code"], "good*1")
        self.assertEqual(seen["q"]["code_challenge"], hashlib.sha256(form["code_verifier"].encode()).hexdigest())
        self.assertIn("video.publish", seen["q"]["scope"])
        self.assertEqual(upload.read_json(self.token)["name"], "Me")


if __name__ == "__main__":
    unittest.main()

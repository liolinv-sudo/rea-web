"""Tester för server/app.py. Använder en låtsas-rea-video, så varken ffmpeg eller rea-video behövs.

Kör:  python3 -m unittest discover -s tests -v
"""
import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import app  # noqa: E402

FAKE = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
a = sys.argv[1:]
out = Path(a[a.index("-o") + 1]); out.mkdir(parents=True)
if Path(a[a.index("decompose") + 1]).read_bytes().startswith(b"FAIL"):
    sys.exit(3)
(out / "report.html").write_text("<html><body><img src='storyboard.jpg'>rapport</body></html>")
(out / "storyboard.jpg").write_bytes(b"\\xff\\xd8fake")
(out / "secret.txt").write_text("x")
(out / "breakdown.json").write_text(json.dumps({"summary": {"verdict": "live action 90%", "shots": 4, "duration": 12.5}}))
print(json.dumps({"verdict": "live action 90%", "shots": 4}))
"""


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        fake = tmp / "fake-rea"
        fake.write_text(FAKE)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        os.environ.update(REA_VIDEO_CMD=str(fake), REA_WEB_DATA=str(tmp / "data"), REA_WEB_PORT="0",
                          REA_MAX_UPLOAD_MB="1", REA_WEB_TOKEN="")
        cls.srv = app.make_server(app.Config())
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        return r.status, dict(r.getheaders()), data

    def wait(self, jid, want=("done", "error")):
        for _ in range(100):
            _, _, d = self.req("GET", f"/api/jobs/{jid}")
            job = json.loads(d)
            if job["status"] in want:
                return job
            time.sleep(0.1)
        self.fail("jobbet blev aldrig klart")

    def test_index_served(self):
        s, h, d = self.req("GET", "/")
        self.assertEqual(s, 200)
        self.assertIn(b"rea-web", d)

    def test_upload_to_report(self):
        s, _, d = self.req("POST", "/api/jobs?lang=en&filename=clip.mp4", b"x" * 1000)
        self.assertEqual(s, 202)
        job = self.wait(json.loads(d)["id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["verdict"], "live action 90%")
        self.assertEqual(job["duration"], 12.5)
        s, h, d = self.req("GET", job["report"])
        self.assertEqual(s, 200)
        self.assertIn("script-src 'none'", h["Content-Security-Policy"])
        s, _, d = self.req("GET", job["report"].replace("report.html", "storyboard.jpg"))
        self.assertEqual(s, 200)
        self.assertIn(b"fake", d)

    def test_failed_job_reports_error(self):
        s, _, d = self.req("POST", "/api/jobs?lang=en&filename=bad.mp4", b"FAIL" + b"x" * 100)
        job = self.wait(json.loads(d)["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("kod 3", job["error"])

    def test_rejects_bad_input(self):
        self.assertEqual(self.req("POST", "/api/jobs?lang=en&filename=a.exe", b"x")[0], 400)
        self.assertEqual(self.req("POST", "/api/jobs?lang=sv&filename=a.mp4", b"x")[0], 400)
        self.assertEqual(self.req("POST", "/api/jobs?lang=en&filename=a.mp4", b"x" * (1024 * 1024 + 1))[0], 413)
        self.assertIn(self.req("POST", "/api/jobs/url", json.dumps({"url": "file:///etc/passwd", "lang": "en"}))[0],
                      (400, 501))

    def test_no_path_traversal(self):
        s, _, d = self.req("POST", "/api/jobs?lang=en&filename=../../evil.mp4", b"x" * 10)
        self.assertEqual(s, 202)
        jid = json.loads(d)["id"]
        self.wait(jid)
        for p in (f"/jobs/{jid}/report/../job.json", f"/jobs/{jid}/report/%2e%2e/job.json",
                  f"/jobs/{jid}/report/../../../../etc/passwd"):
            self.assertEqual(self.req("GET", p)[0], 404, p)
        self.assertFalse((Path(self.tmp.name) / "evil.mp4").exists())

    def test_filename_sanitised(self):
        self.assertEqual(app.safe_filename("../../a b.MP4"), "a b.mp4")
        self.assertIsNone(app.safe_filename("x.sh"))
        self.assertEqual(app.safe_filename("åäö<>.mov"), "åäö__.mov")

    def test_delete(self):
        s, _, d = self.req("POST", "/api/jobs?lang=en&filename=del.mp4", b"x" * 10)
        jid = json.loads(d)["id"]
        self.wait(jid)
        self.assertEqual(self.req("DELETE", f"/api/jobs/{jid}")[0], 200)
        self.assertEqual(self.req("GET", f"/api/jobs/{jid}")[0], 404)


class AuthTest(unittest.TestCase):
    def test_token_required(self):
        with tempfile.TemporaryDirectory() as t:
            os.environ.update(REA_WEB_DATA=t, REA_WEB_PORT="0", REA_WEB_TOKEN="hemlig")
            srv = app.make_server(app.Config())
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            port = srv.server_address[1]

            def req(method, path, body=None, headers=None):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request(method, path, body=body, headers=headers or {})
                r = c.getresponse()
                r.read()
                return r.status, dict(r.getheaders())

            self.assertEqual(req("GET", "/api/jobs")[0], 401)
            self.assertEqual(req("POST", "/api/jobs?filename=a.mp4", b"x")[0], 401)
            self.assertEqual(req("POST", "/api/login", json.dumps({"token": "fel"}))[0], 401)
            self.assertEqual(req("GET", "/api/jobs", headers={"Authorization": "Bearer hemlig"})[0], 200)
            body = json.dumps({"token": "hemlig"})
            s, h = req("POST", "/api/login", body)
            self.assertEqual(s, 200)
            cookie = h["Set-Cookie"].split(";")[0]
            self.assertEqual(req("GET", "/api/jobs", headers={"Cookie": cookie})[0], 200)
            srv.shutdown()
            os.environ["REA_WEB_TOKEN"] = ""


if __name__ == "__main__":
    unittest.main()

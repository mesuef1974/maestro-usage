import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import server_guard  # noqa: E402

NS = """  TCP    127.0.0.1:8790         0.0.0.0:0              LISTENING       4242
  TCP    127.0.0.1:8790         127.0.0.1:50000        ESTABLISHED     4242
  TCP    0.0.0.0:8791           0.0.0.0:0              LISTENING       77
"""


class TestServerGuard(unittest.TestCase):
    def test_listener_pid(self):
        self.assertEqual(server_guard.listener_pid(8790, NS), 4242)
        self.assertEqual(server_guard.listener_pid(8791, NS), 77)
        self.assertIsNone(server_guard.listener_pid(9999, NS))

    def test_stale_when_missing_or_different(self):
        fp = server_guard.fingerprint()
        self.assertTrue(server_guard.is_stale({}, fp))
        self.assertTrue(server_guard.is_stale({"fp": "x"}, fp))
        self.assertFalse(server_guard.is_stale({"fp": fp}, fp))

    def test_fingerprint_stable(self):
        self.assertEqual(server_guard.fingerprint(), server_guard.fingerprint())


class TestDecide(unittest.TestCase):
    """قرار الحارس لخادم حيّ: البصمة، ثم قفل الدورة بيده، ثم إخفاقات الفحص المتتالية."""

    def setUp(self):
        self.fp = "fp1"
        self.state = {"pid": 4242, "port": 8790, "fp": self.fp}
        self.hung = server_guard.LOCK_HUNG_SECONDS + 1

    def decide(self, lock=None, probe="ok", fails=0, state=None):
        return server_guard.decide(state or self.state, self.fp, lock, probe, fails)

    def test_healthy_server_stays(self):
        self.assertEqual(self.decide(), (None, 0))

    def test_stale_code_restarts_first(self):
        self.assertEqual(self.decide(state={"pid": 4242, "fp": "old"}, lock=(4242, self.hung)), ("code", 0))

    def test_lock_held_by_server_too_long_restarts(self):
        self.assertEqual(self.decide(lock=(4242, self.hung)), ("lock", 0))

    def test_young_lock_or_other_owner_does_not_restart(self):
        self.assertEqual(self.decide(lock=(4242, 30)), (None, 0))
        # دورة مجدولة (عملية أخرى) تحمل القفل: ليست الخادم، فلا يُقتل الخادم بسببها
        self.assertEqual(self.decide(lock=(777, self.hung)), (None, 0))

    def test_unresponsive_needs_consecutive_failures(self):
        fails = 0
        for _ in range(server_guard.PROBE_FAILS - 1):
            reason, fails = self.decide(probe="timeout", fails=fails)
            self.assertIsNone(reason)
        self.assertEqual(self.decide(probe="timeout", fails=fails), ("unresponsive", 0))

    def test_success_or_refused_resets_failures(self):
        self.assertEqual(self.decide(probe="ok", fails=2), (None, 0))
        self.assertEqual(self.decide(probe="refused", fails=2), (None, 0))


class TestLockInfo(unittest.TestCase):
    def test_reads_pid_and_age(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cycle.lock")
            with open(p, "w") as f:
                f.write("4242")
            pid, age = server_guard.lock_info(p, now=os.path.getmtime(p) + 700)
            self.assertEqual(pid, 4242)
            self.assertAlmostEqual(age, 700, delta=1)

    def test_missing_or_garbage_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cycle.lock")
            self.assertIsNone(server_guard.lock_info(p))
            with open(p, "w") as f:
                f.write("x")
            self.assertIsNone(server_guard.lock_info(p))


class _Handler(BaseHTTPRequestHandler):
    delay = 0.0

    def do_GET(self):  # noqa: N802
        time.sleep(self.delay)
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestProbe(unittest.TestCase):
    def serve(self, delay):
        handler = type("H", (_Handler,), {"delay": delay})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_ok(self):
        self.assertEqual(server_guard.probe(self.serve(0), timeout=2), "ok")

    def test_timeout_when_listener_hangs(self):
        self.assertEqual(server_guard.probe(self.serve(1.5), timeout=0.3), "timeout")

    def test_refused_when_nothing_listens(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        # ويندوز يعيد محاولة الاتصال بمنفذ مغلق نحو ثانيتين قبل الرفض، فالمهلة هنا أطول منهما
        self.assertEqual(server_guard.probe(port, timeout=5), "refused")


@unittest.skipUnless(os.name == "nt", "ويندوز فقط")
class TestProcessImage(unittest.TestCase):
    def test_own_process_is_python(self):
        self.assertTrue(server_guard.process_image(os.getpid()).startswith("python"))

    def test_dead_or_empty_pid_is_none(self):
        self.assertIsNone(server_guard.process_image(0))
        self.assertIsNone(server_guard.process_image(None))
        self.assertIsNone(server_guard.process_image(0xFFFFFFF0))  # رقم لا يُعطى لعملية


if __name__ == "__main__":
    unittest.main()

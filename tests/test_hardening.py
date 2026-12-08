import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hindsight.cli import main
from hindsight.demo import build_demo_repo
from hindsight.drill import (ProxyThread, UnsafeTarget, check_safe, is_local_host, merge_metrics,
                            run_drill)
from hindsight.report import build_report
from hindsight.runner import ConfigError, drill_service, load_config, save_drill, staleness
from hindsight.samples import start_dependency, start_service


def fake_drill(commit=None, days_old=0):
    at = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat(timespec="seconds")
    return {"target": "http://127.0.0.1:1/", "score": 50, "grade": "D", "repeats": 1, "warnings": [],
            "scenarios": [], "at": at, "commit": commit}


class SafetyTests(unittest.TestCase):
    def test_is_local_host(self):
        for h in ("localhost", "127.0.0.1", "127.5.4.3", "::1", "[::1]", "api.localhost"):
            self.assertTrue(is_local_host(h), h)
        for h in ("example.com", "10.0.0.5", "192.168.1.2", "0.0.0.0", "orders", ""):
            self.assertFalse(is_local_host(h), h)

    def test_check_safe(self):
        check_safe("http://localhost:8080/x", "127.0.0.1:9000")
        with self.assertRaises(UnsafeTarget) as cm:
            check_safe("http://prod.example.com/x", "127.0.0.1:9000")
        self.assertIn("target", str(cm.exception))
        with self.assertRaises(UnsafeTarget) as cm:
            check_safe("http://localhost/x", "db.internal:5432")
        self.assertIn("upstream", str(cm.exception))
        with self.assertRaises(UnsafeTarget):
            check_safe("http://localhost/x", "127.0.0.1:9000", listen_host="0.0.0.0")
        check_safe("http://prod.example.com/x", "db.internal:5432", "0.0.0.0", allow_remote=True)

    def test_drill_service_refuses_remote_before_any_network(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {"target": "http://prod.example.com/x", "upstream": "127.0.0.1:9", "listen": 0}
            with self.assertRaises(UnsafeTarget):
                drill_service(d, "svc", cfg)

    def test_cli_refuses_remote(self):
        rc = main(["drill", "--target", "http://prod.example.com/", "--upstream", "127.0.0.1:9", "--listen", "0"])
        self.assertEqual(rc, 2)

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            base = {"target": "http://localhost/x", "upstream": "localhost:1"}
            for extra in ({"allow_remote": "yes"}, {"repeats": 0}, {"repeats": True}, {"repeats": "3"}):
                p.write_text(json.dumps({"services": {"s": {**base, **extra}}}))
                with self.assertRaises(ConfigError, msg=str(extra)):
                    load_config(d, p)
            p.write_text(json.dumps({"services": {"s": {**base, "allow_remote": True, "repeats": 3}}}))
            self.assertEqual(load_config(d, p)["s"]["repeats"], 3)


class StalenessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.repo = build_demo_repo(Path(cls.tmp.name) / "demo")
        shas = subprocess.run(["git", "-C", str(cls.repo), "log", "--format=%H"], capture_output=True,
                              text=True, check=True).stdout.split()
        cls.head, cls.first = shas[0], shas[-1]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_fresh_at_head(self):
        self.assertEqual(staleness(self.repo, "orders-service", fake_drill(self.head)), [])

    def test_stale_when_service_changed_since(self):
        r = staleness(self.repo, "orders-service", fake_drill(self.first))
        self.assertTrue(any("commits touched this service" in x for x in r), r)

    def test_other_service_untouched_is_fresh(self):
        # notifications-service has a commit after `first`; payments-service's last change is older than HEAD~3
        r = staleness(self.repo, "payments-service", fake_drill(self.head))
        self.assertEqual(r, [])

    def test_old_drill_is_stale(self):
        r = staleness(self.repo, "orders-service", fake_drill(self.head, days_old=45))
        self.assertTrue(any("45 days old" in x for x in r), r)

    def test_malicious_or_unknown_commit_is_not_passed_to_git(self):
        r = staleness(self.repo, "orders-service", fake_drill("--output=/tmp/pwned"))
        self.assertEqual(r, ["drill record has an invalid commit id"])
        r = staleness(self.repo, "orders-service", fake_drill("deadbeefdeadbeef"))
        self.assertEqual(r, ["drilled commit is no longer in history"])

    def test_report_marks_stale(self):
        save_drill(self.repo, "orders-service", fake_drill(self.first))
        try:
            rep = build_report(self.repo)
            o = next(s for s in rep["services"] if s["name"] == "orders-service")
            self.assertTrue(o["drill"]["stale"])
        finally:
            (self.repo / ".hindsight" / "drills.json").unlink()


class RepeatTests(unittest.TestCase):
    def test_merge_metrics(self):
        a = {"requests": 10, "ok": 10, "errors_5xx": 0, "timeouts": 0, "conn_errors": 0, "p95_secs": 0.1, "dep_hits": 10}
        b = {"requests": 10, "ok": 5, "errors_5xx": 5, "timeouts": 1, "conn_errors": 0, "p95_secs": 0.4, "dep_hits": 20}
        m = merge_metrics([a, b])
        self.assertEqual((m["requests"], m["ok_rate"], m["timeouts"], m["p95_secs"], m["hits_per_req"]),
                         (20, 0.75, 1, 0.4, 1.5))

    def test_repeats_and_warnings(self):
        dep = start_dependency()
        px = ProxyThread("127.0.0.1", dep.server_address[1]).start()
        svc = start_service(px.port, "resilient", open_for=0.3)
        try:
            url = f"http://127.0.0.1:{svc.server_address[1]}/"
            rep = run_drill(url, px, requests=4, concurrency=4, timeout=2.0, settle=0.4, repeats=2)
            self.assertEqual(rep["repeats"], 2)
            self.assertEqual(rep["scenarios"][0]["metrics"]["requests"], 8)
            self.assertTrue(all(len(r["runs"]) == 2 for r in rep["scenarios"]))
            self.assertEqual(len(rep["warnings"]), 1)  # 4 x 2 = 8 probes < 20
        finally:
            svc.shutdown(); svc.server_close(); px.stop(); dep.shutdown(); dep.server_close()


if __name__ == "__main__":
    unittest.main()

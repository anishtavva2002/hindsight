import json
import tempfile
import threading
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from hindsight.actuator import ActuatorClient, diff
from hindsight.drill import ProxyThread, UnsafeTarget, check_safe, evaluate, run_drill
from hindsight.runner import ConfigError, load_config
from hindsight.samples import start_dependency, start_service


def snap(states=None, events=()):
    c = Counter()
    for e in events:
        c[e] += 1
    return {"states": states or {}, "events": c}


def transition(name="inv", t="CLOSED_TO_OPEN", at="t1"):
    return (name, "STATE_TRANSITION", at, t)


def not_permitted(name="inv", at="t"):
    return (name, "NOT_PERMITTED", at, "")


class DiffTests(unittest.TestCase):
    def test_opened_via_event_and_short_circuits(self):
        b = snap({"inv": "CLOSED"})
        a = snap({"inv": "CLOSED"}, [transition(), not_permitted(at="a"), not_permitted(at="b")])
        d = diff(b, a)
        self.assertEqual((d["registered"], d["opened"], d["short_circuited"]), (1, ["inv"], 2))

    def test_opened_via_state_only(self):
        d = diff(snap({"inv": "CLOSED"}), snap({"inv": "OPEN"}))
        self.assertEqual(d["opened"], ["inv"])

    def test_old_events_do_not_count_and_buffer_rollover_is_tolerated(self):
        old = [transition(at="old"), not_permitted(at="old")]
        d = diff(snap({"inv": "CLOSED"}, old), snap({"inv": "CLOSED"}, old[1:]))  # one fell off the buffer
        self.assertEqual((d["opened"], d["short_circuited"]), ([], 0))

    def test_same_timestamp_events_are_counted_individually(self):
        d = diff(snap({"inv": "CLOSED"}), snap({"inv": "CLOSED"}, [not_permitted(at="x")] * 3))
        self.assertEqual(d["short_circuited"], 3)

    def test_half_open_back_to_open_counts(self):
        d = diff(snap({"inv": "HALF_OPEN"}), snap({"inv": "HALF_OPEN"}, [transition(t="HALF_OPEN_TO_OPEN")]))
        self.assertEqual(d["opened"], ["inv"])

    def test_no_breakers(self):
        self.assertEqual(diff(snap(), snap())["registered"], 0)


class EvaluateTests(unittest.TestCase):
    M = {"requests": 20, "ok_rate": 1.0, "ok": 20, "errors_5xx": 0, "timeouts": 0, "conn_errors": 0,
         "p95_secs": 1.0, "dep_hits": 80, "hits_per_req": 4.0}  # looks like a retry storm by hits alone

    def breaker(self, **kw):
        return {"registered": 1, "opened": [], "short_circuited": 0, "states": {}, **kw}

    def test_confirmed_breaker_removes_storm_penalty(self):
        pts, verdict, note = evaluate("outage (reset)", self.M, self.breaker(opened=["inv"], short_circuited=60))
        self.assertEqual((pts, verdict), (1.0, "PASS"))
        self.assertIn("breaker inv opened, 60 calls short-circuited", note)

    def test_without_actuator_storm_is_penalised(self):
        pts, verdict, note = evaluate("outage (reset)", self.M)
        self.assertEqual((pts, verdict), (0.75, "PARTIAL"))
        self.assertIn("retry storm", note)

    def test_registered_but_never_opened_keeps_penalty_and_explains(self):
        pts, verdict, note = evaluate("outage (503)", self.M, self.breaker())
        self.assertEqual((pts, verdict), (0.75, "PARTIAL"))
        self.assertIn("never opened", note)
        self.assertIn("minimum-number-of-calls", note)

    def test_no_registered_breakers_is_ignored(self):
        self.assertEqual(evaluate("outage (reset)", self.M, self.breaker(registered=0)), evaluate("outage (reset)", self.M))

    def test_other_scenarios_unaffected(self):
        self.assertEqual(evaluate("flaky 30%", self.M, self.breaker(opened=["inv"])), evaluate("flaky 30%", self.M))


class ClientTests(unittest.TestCase):
    def serve(self, routes):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path in routes:
                    body = json.dumps(routes[self.path]).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return f"http://127.0.0.1:{srv.server_address[1]}/actuator"

    def test_snapshot_parses_resilience4j_shapes(self):
        base = self.serve({
            "/actuator/circuitbreakers": {"circuitBreakers": {"a": {"state": "OPEN", "failureRate": "80.0%"}}},
            "/actuator/circuitbreakerevents": {"circuitBreakerEvents": [
                {"circuitBreakerName": "a", "type": "STATE_TRANSITION", "creationTime": "t",
                 "stateTransition": "CLOSED_TO_OPEN"},
                {"circuitBreakerName": "a", "type": "NOT_PERMITTED", "creationTime": "t2"}]}})
        s = ActuatorClient(base).snapshot()
        self.assertEqual(s["states"], {"a": "OPEN"})
        self.assertEqual(sum(s["events"].values()), 2)

    def test_events_only_still_works(self):
        base = self.serve({"/actuator/circuitbreakerevents": {"circuitBreakerEvents": [
            {"circuitBreakerName": "a", "type": "NOT_PERMITTED", "creationTime": "t"}]}})
        s = ActuatorClient(base).snapshot()
        self.assertEqual(s["states"], {})
        self.assertEqual(diff(snap(), s)["registered"], 1)

    def test_unreachable_or_garbage_returns_none(self):
        self.assertIsNone(ActuatorClient("http://127.0.0.1:1/actuator", timeout=0.5).snapshot())
        base = self.serve({"/actuator/circuitbreakers": ["not", "a", "dict"]})
        self.assertIsNone(ActuatorClient(base).snapshot())


class SafetyAndConfigTests(unittest.TestCase):
    def test_remote_actuator_is_refused(self):
        check_safe("http://localhost/x", "127.0.0.1:9", actuator="http://localhost:8080/actuator")
        with self.assertRaises(UnsafeTarget) as cm:
            check_safe("http://localhost/x", "127.0.0.1:9", actuator="http://prod.example.com/actuator")
        self.assertIn("actuator", str(cm.exception))
        check_safe("http://localhost/x", "127.0.0.1:9", actuator="http://prod.example.com/actuator", allow_remote=True)

    def test_config_validates_actuator(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            base = {"target": "http://localhost/x", "upstream": "localhost:1"}
            for bad in (123, "localhost:8080/actuator", ""):
                p.write_text(json.dumps({"services": {"s": {**base, "actuator": bad}}}))
                with self.assertRaises(ConfigError, msg=str(bad)):
                    load_config(d, p)
            p.write_text(json.dumps({"services": {"s": {**base, "actuator": "http://localhost:8080/actuator"}}}))
            self.assertIn("s", load_config(d, p))


class LiveDrillTests(unittest.TestCase):
    def drill(self, mode, with_actuator=True):
        dep = start_dependency()
        px = ProxyThread("127.0.0.1", dep.server_address[1]).start()
        svc = start_service(px.port, mode, open_for=0.4)
        url = f"http://127.0.0.1:{svc.server_address[1]}/"
        try:
            act = ActuatorClient(url + "actuator") if with_actuator else None
            return run_drill(url, px, requests=8, concurrency=8, timeout=2.0, settle=0.5, actuator=act)
        finally:
            svc.shutdown(); svc.server_close(); px.stop(); dep.shutdown(); dep.server_close()

    def test_resilient_service_breaker_is_confirmed(self):
        rep = self.drill("resilient")
        outage = {r["scenario"]: r for r in rep["scenarios"]}["outage (reset)"]
        self.assertIn("breaker inventory opened", outage["note"])
        self.assertEqual(outage["verdict"], "PASS")
        self.assertTrue(outage["actuator"]["opened"])
        self.assertFalse(any("actuator" in w for w in rep["warnings"]), rep["warnings"])

    def test_naive_service_without_actuator_endpoints_warns(self):
        rep = self.drill("naive")  # serves 404 for /actuator
        self.assertTrue(any("gave no circuit breaker data" in w for w in rep["warnings"]), rep["warnings"])
        outage = {r["scenario"]: r for r in rep["scenarios"]}["outage (reset)"]
        self.assertIsNone(outage["actuator"])


if __name__ == "__main__":
    unittest.main()

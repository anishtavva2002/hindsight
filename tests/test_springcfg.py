import tempfile
import unittest
from pathlib import Path

from hindsight.scanner import scan_service
from hindsight.springcfg import analyze, parse_properties, parse_yaml, to_ms

FEIGN_JAVA = """package demo;
@FeignClient(name = "inventory", url = "http://inventory")
public interface InventoryApi { @GetMapping("/stock") Stock stock(); }
"""
REST_JAVA = """package demo;
class C { void f() { restTemplate.getForObject("http://x", String.class); } }
"""


class ParseTests(unittest.TestCase):
    def test_yaml_nested_and_relaxed_keys(self):
        s = parse_yaml(
            "spring:\n  cloud:\n    openfeign:\n      client:\n        config:\n"
            "          default:\n            connect-timeout: 2000  # ms\n            readTimeout: 5s\n"
        )
        self.assertEqual([x.key for x in s], [
            "spring.cloud.openfeign.client.config.default.connecttimeout",
            "spring.cloud.openfeign.client.config.default.readtimeout"])
        self.assertEqual([x.value for x in s], ["2000", "5s"])
        self.assertEqual(s[0].line, 7)

    def test_yaml_multidoc_lists_and_placeholders(self):
        s = parse_yaml(
            "a:\n  list:\n    - x: 1\n      y: 2\n  after: 3\n---\nb:\n  t: ${T:7s}\n  u: ${NOPE}\n"
        )
        got = {x.raw: x.value for x in s}
        self.assertEqual(got, {"a.after": "3", "b.t": "7s"})

    def test_properties(self):
        s = parse_properties("# c\nfeign.client.config.default.readTimeout=0\nother : 1\n")
        self.assertEqual({x.key: x.value for x in s},
                         {"feign.client.config.default.readtimeout": "0", "other": "1"})

    def test_durations(self):
        self.assertEqual(to_ms("5000"), 5000)
        self.assertEqual(to_ms("5s"), 5000)
        self.assertEqual(to_ms("500ms"), 500)
        self.assertEqual(to_ms("2m"), 120000)
        self.assertEqual(to_ms("PT1M30S"), 90000)
        self.assertIsNone(to_ms("soon"))


class AnalyzeTests(unittest.TestCase):
    def kinds(self, text):
        return {f[0] for f in analyze(parse_yaml(text))["findings"]}

    def test_infinite_and_long(self):
        self.assertIn("infinite-timeout", self.kinds(
            "feign:\n  client:\n    config:\n      default:\n        readTimeout: 0\n"))
        self.assertIn("long-timeout", self.kinds(
            "spring:\n  http:\n    client:\n      read-timeout: 2m\n"))

    def test_sane_timeout_is_clean(self):
        r = analyze(parse_yaml("spring:\n  http:\n    client:\n      read-timeout: 3s\n"))
        self.assertEqual(r["findings"], [])
        self.assertTrue(r["general_timeout"])
        self.assertFalse(r["feign_timeout"])

    def test_retry_without_backoff(self):
        y = "resilience4j:\n  retry:\n    instances:\n      inv:\n        max-attempts: 5\n"
        self.assertIn("retry-no-backoff", self.kinds(y))
        self.assertNotIn("retry-no-backoff", self.kinds(y + "        enable-exponential-backoff: true\n"))
        self.assertTrue(analyze(parse_yaml(y))["retry"])

    def test_breaker_flags(self):
        self.assertTrue(analyze(parse_yaml(
            "resilience4j:\n  circuitbreaker:\n    instances:\n      inv:\n        failure-rate-threshold: 50\n"))["breaker"])
        self.assertTrue(analyze(parse_yaml(
            "spring:\n  cloud:\n    openfeign:\n      circuitbreaker:\n        enabled: true\n"))["breaker"])


class ScanTests(unittest.TestCase):
    def scan(self, files):
        with tempfile.TemporaryDirectory() as d:
            for rel, text in files.items():
                p = Path(d) / "svc" / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
            return scan_service(Path(d), "svc")

    def kinds(self, s):
        return {f.kind for f in s.findings}

    def test_feign_default_timeout_is_medium_not_high(self):
        s = self.scan({"src/Api.java": FEIGN_JAVA})
        f = [x for x in s.findings if x.kind == "default-timeout"]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].severity, "MEDIUM")
        self.assertNotIn("missing-timeout", self.kinds(s))
        self.assertTrue(s.timeout_ok)

    def test_feign_config_covers_feign(self):
        s = self.scan({"src/Api.java": FEIGN_JAVA, "src/main/resources/application.yml":
                       "feign:\n  client:\n    config:\n      default:\n        connectTimeout: 1000\n        readTimeout: 2000\n"})
        self.assertNotIn("default-timeout", self.kinds(s))
        self.assertEqual(len(s.config), 2)

    def test_feign_config_does_not_cover_resttemplate(self):
        s = self.scan({"src/C.java": REST_JAVA, "src/main/resources/application.yml":
                       "feign:\n  client:\n    config:\n      default:\n        readTimeout: 2000\n"})
        self.assertIn("missing-timeout", self.kinds(s))

    def test_boot_http_client_timeout_covers_resttemplate(self):
        s = self.scan({"src/C.java": REST_JAVA, "src/main/resources/application.yml":
                       "spring:\n  http:\n    client:\n      read-timeout: 3s\n"})
        self.assertNotIn("missing-timeout", self.kinds(s))

    def test_infinite_timeout_fails_timeout_check_with_location(self):
        s = self.scan({"src/C.java": REST_JAVA, "src/main/resources/application.properties":
                       "spring.http.client.read-timeout=0\n"})
        f = [x for x in s.findings if x.kind == "infinite-timeout"]
        self.assertEqual(len(f), 1)
        self.assertEqual((f[0].severity, f[0].line), ("HIGH", 1))
        self.assertTrue(f[0].file.endswith("application.properties"))
        self.assertFalse(s.timeout_ok)

    def test_resilience4j_config_sets_flags(self):
        s = self.scan({"src/C.java": REST_JAVA, "src/main/resources/application.yml":
                       "spring:\n  http:\n    client:\n      read-timeout: 3s\n"
                       "resilience4j:\n  retry:\n    instances:\n      a:\n        max-attempts: 3\n"
                       "  circuitbreaker:\n    instances:\n      a:\n        sliding-window-size: 10\n"})
        self.assertTrue(s.has_retry and s.has_breaker)
        self.assertNotIn("no-retry", self.kinds(s))
        self.assertNotIn("no-circuit-breaker", self.kinds(s))

    def test_profile_file_is_read(self):
        s = self.scan({"src/C.java": REST_JAVA, "src/main/resources/application-prod.yml":
                       "spring:\n  http:\n    client:\n      read-timeout: 90s\n"})
        self.assertIn("long-timeout", self.kinds(s))


if __name__ == "__main__":
    unittest.main()

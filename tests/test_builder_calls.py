import unittest

from hindsight.scanner import _java_sites


class BuilderCallTests(unittest.TestCase):
    def test_builder_chain_and_prefixed_names_are_found(self):
        for code in (
            "webClientBuilder.build().get()",
            "webClientBuilder.build()\n    .get()",
            "loadBalancedRestClient\n    .post()",
            "okHttpClient.newCall(request)",
        ):
            with self.subTest(code=code):
                self.assertEqual(len(_java_sites(code)), 1)

    def test_building_a_client_is_not_a_call(self):
        self.assertEqual(_java_sites("restClientBuilder.build();"), [])


if __name__ == "__main__":
    unittest.main()

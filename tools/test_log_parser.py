from pathlib import Path
import json
import tempfile
import unittest

from log_parser import collect


class VerifiedScoringTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {
            "f2p_node_ids": ["feature"],
            "p2p_node_ids": ["regression "],
            "grade": {"reports": ["/logs/verifier/base.json", "/logs/verifier/new.json"]},
        }
        self.write("config.json", self.config)
        self.qualify()

    def write(self, path, obj):
        (self.root / path).write_text(json.dumps(obj))

    def qualify(self, additional=()):
        self.write("qualification.json", {
            "fail_to_pass": self.config["f2p_node_ids"],
            "pass_to_pass": self.config["p2p_node_ids"],
            "required_additions": list(additional),
        })

    def report(self, path, tests):
        self.write(path, {
            "results": {"tests": [{"name": n, "status": s} for n, s in tests]}
        })

    def score(self):
        return collect(self.root, self.root)["reward-details.json"]

    def test_trims_qualification_and_keeps_unscored_failures_as_diagnostics(self):
        self.report("base.json", [("regression", "passed"), ("optional", "failed")])
        self.report("new.json", [("feature", "passed")])
        result = self.score()
        self.assertEqual(result["verdict"], "passed")
        self.assertEqual(result["upstream_whitelist_reward"], 1)
        self.assertEqual(result["unscored_failures"][0]["name"], "optional")

    def test_failing_feature_is_distinct_from_missing_new_test(self):
        self.report("base.json", [("regression", "passed")])
        self.report("new.json", [("feature", "failed")])
        self.assertEqual(self.score()["verdict"], "candidate_failed")
        self.qualify(("new-assertion",))
        self.report("new.json", [("feature", "passed")])
        result = self.score()
        self.assertEqual(result["verdict"], "evaluation_error")
        self.assertEqual(result["missing_required_cases"], ["new-assertion"])

    def test_exit_without_failures_does_not_certify_reported_passes(self):
        self.report("base.json", [("regression", "passed")])
        self.report("new.json", [("feature", "passed")])
        self.write("integrity.json", {"required_phases": ["new"]})
        (self.root / "execution.tsv").write_text("new\t1\tnew.xml\n")
        (self.root / "new.xml").write_text(
            '<testsuite><testcase name="feature" /></testsuite>'
        )
        result = self.score()
        self.assertEqual(result["upstream_whitelist_reward"], 1)
        self.assertEqual(result["verdict"], "evaluation_error")

    def test_missing_report_is_an_error_even_if_required_test_names_exist(self):
        self.report("base.json", [("regression", "passed"), ("feature", "passed")])
        result = self.score()
        self.assertEqual(result["missing_required_cases"], [])
        self.assertEqual(result["missing_reports"], ["/logs/verifier/new.json"])
        self.assertEqual(result["verdict"], "evaluation_error")

    def test_feature_test_requires_its_designated_report(self):
        self.write("integrity.json", {"feature_reports": ["new.json"]})
        self.report("base.json", [("regression", "passed"), ("feature", "passed")])
        self.report("new.json", [("optional", "passed")])
        result = self.score()
        self.assertEqual(result["upstream_whitelist_reward"], 1)
        self.assertEqual(result["missing_required_cases"], ["feature"])
        self.assertEqual(result["verdict"], "evaluation_error")


if __name__ == "__main__":
    unittest.main()

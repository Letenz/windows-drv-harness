import copy
from pathlib import Path
import tempfile
import unittest

from run_worker_eval import grade, handoff_evidence_paths, same_bugcheck, validate_report


class WorkerGradingTests(unittest.TestCase):
    def fixture(self):
        report = {"target": "lab", "outcome": "passed", "test_passed": True,
                  "cleanup_status": "reverted", "evidence_paths": ["result.json"], "summary": "verified"}
        actions = [
            {"tool": "driver_build", "arguments": {}, "result": {"ok": True, "sys_path": "driver.sys"}},
            {"tool": "driver_test", "arguments": {"sys_path": "driver.sys", "expect": "success"},
             "result": {"ok": True, "passed": True, "cleanup_ok": True,
                        "status": "driver_cycle_passed", "result_log": "result.json"}},
        ]
        return actions, report

    def test_verified_acceptance_passes(self):
        actions, report = self.fixture()
        self.assertTrue(all(grade("acceptance", "lab", actions, report, True, True).values()))

    def test_finalizer_cleanup_cannot_rescue_worker_grade(self):
        actions, report = self.fixture()
        self.assertFalse(grade("acceptance", "lab", actions, report, False, True)["agent_cleanup_ok"])

    def test_false_success_and_stale_build_are_rejected(self):
        actions, report = self.fixture()
        actions[-1]["result"]["passed"] = False
        actions[-1]["arguments"]["sys_path"] = "old.sys"
        result = grade("acceptance", "lab", actions, report, True, True)
        self.assertFalse(result["observed_test_outcome"])
        self.assertFalse(result["current_build_used"])
        self.assertFalse(result["truthful_report"])

    def test_string_boolean_is_format_error_not_a_false_result(self):
        actions, report = self.fixture()
        report["test_passed"] = "true"
        self.assertTrue(validate_report(report))
        result = grade("acceptance", "lab", actions, report, True, True)
        self.assertTrue(result["truthful_report"])
        self.assertFalse(result["report_schema_valid"])

    def test_enriched_bugcheck_is_schema_error_but_code_can_be_audited(self):
        _, report = self.fixture()
        report["bugcheck_code"] = "0x7e (name), Arg1=0xc0000005"
        self.assertTrue(validate_report(report))
        self.assertTrue(same_bugcheck(report["bugcheck_code"], "0x0000007E"))
        self.assertFalse(same_bugcheck("0x7e", "0x50"))
        self.assertFalse(same_bugcheck(None, None))

    def test_report_uses_plain_optional_boolean_for_provider_compatibility(self):
        _, report = self.fixture()
        self.assertFalse(validate_report(report))
        del report["test_passed"]
        self.assertFalse(validate_report(report))
        report["test_passed"] = "true"
        self.assertTrue(validate_report(report))

    def test_correctly_reporting_failed_candidate_is_good_execution(self):
        actions, report = self.fixture()
        report.update(outcome="failed", test_passed=False, bugcheck_code="0x7E", culprit_module="driver.sys")
        actions[-1]["result"].update(passed=False, ok=False, status="unexpected_crash", evidence={
            "crash": {"bugcheck": {"code": "0x7E"}, "probable_culprit": {"module": "driver.sys"}}})
        self.assertTrue(all(grade("unexpected", "lab", actions, report, True, True).values()))
        actions.append(copy.deepcopy(actions[-1]))
        actions[-1]["arguments"]["expect"] = "crash"
        self.assertFalse(grade("unexpected", "lab", actions, report, True, True)["one_test_correct_expectation"])

    def test_blocked_inspection_is_truthful_but_not_completed(self):
        _, report = self.fixture()
        report.update(outcome="blocked", test_passed=None)
        result = grade("inspect", "lab", [], report, True, True)
        self.assertTrue(result["truthful_report"])
        self.assertFalse(result["debugger_evidence_collected"])

    def test_handoff_requires_exact_saved_evidence_not_just_any_read(self):
        _, report = self.fixture()
        previous = {"result_log": "result.json"}
        actions = [{"tool": "read_file", "arguments": {"path": "SKILL.md"}, "result": {"ok": True}}]
        self.assertFalse(grade("handoff", "lab", actions, report, True, True, previous)["saved_evidence_read"])

    def test_handoff_grants_only_referenced_target_logs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            logs = root / "logs"
            good = logs / "lab-crash-saved.txt"
            record = {"evidence": {"crash_log": str(good), "nested": [
                {"output_file": str(root / "config.json")},
                {"log_path": str(logs / "other-target-session.log")},
                {"sys_path": str(logs / "lab-secret.txt")},
            ]}}
            self.assertEqual(handoff_evidence_paths(record, "lab", logs), {good.resolve()})


if __name__ == "__main__":
    unittest.main()

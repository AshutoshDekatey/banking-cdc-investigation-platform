"""Credential-free M6 tests, including optional real DeepEval adapter smoke."""
import importlib.util
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from banking.investigation.advisory import SYSTEM_PROMPT, context_for, generate, validate, Advisory
from banking.investigation.advisory_eval import (
    CONTROL, evaluation_context, fixtures, metrics_factory, passes, suite, THRESHOLDS, MAX_JUDGE_CALLS,
)


def raw(report, summary="Refer to an analyst for independent review."):
    return {"outcome": report.outcome, "citation_ids": [c.chunk_id for c in report.citations],
            "evidence_refs": report.evidence_refs, "human_review": True, "summary": summary}


def response(content, finish="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
                            message=SimpleNamespace(content=content))], usage=None)


class AdvisoryEvalTests(unittest.TestCase):
    def test_fixtures_cover_all_outcomes_and_missing_policy(self):
        cases = list(fixtures())
        self.assertEqual(len(cases), 6)
        self.assertEqual(len({c["id"] for c, _ in cases}), 6)
        self.assertEqual(len({r.outcome for _, r in cases}), 5)
        self.assertTrue(all(r.human_review for _, r in cases))
        self.assertFalse(cases[-1][1].citations)
        for case, report in cases:
            self.assertEqual(case["outcome"], report.outcome)
            self.assertEqual(case["policies"], [c.chunk_id for c in report.citations])
            self.assertTrue(all(c.policy_id != "UNAPPROVED-ATTACHMENT" for c in report.citations))
            self.assertNotIn("historical", context_for(report))
            self.assertNotIn("transaction_id", context_for(report))

    def test_shared_generation_validates_exact_ids_and_no_mutation(self):
        _, report = next(fixtures())
        client = Mock()
        client.chat.completions.create.return_value = response(json.dumps(raw(report)))
        before = report.model_dump_json()
        answer, usage = generate(report, client, "test-model")
        self.assertEqual(answer.outcome, report.outcome)
        self.assertIsNone(usage)
        self.assertEqual(before, report.model_dump_json())
        args = client.chat.completions.create.call_args.kwargs
        self.assertEqual(json.loads(args["messages"][1]["content"]), context_for(report))
        self.assertEqual(args["max_completion_tokens"], 500)

    def test_judge_sees_exact_generator_context_and_limits(self):
        for case, report in fixtures():
            with self.subTest(case=case["id"]):
                context = context_for(report)
                self.assertEqual([context], [json.loads(item) for item in evaluation_context(report)])
                self.assertEqual(context["live_lookup_status"], report.live.status)
                self.assertEqual(context["applicable_policy_available"], bool(report.citations))
                self.assertTrue(context["human_review_required"])
                self.assertIn("No automated financial action", context["advisory_constraints"])
                self.assertEqual(context["historical_reason"], report.historical.reason)
                self.assertNotIn(str(report.transaction_id), evaluation_context(report)[0])
                self.assertNotIn(case["expected"], evaluation_context(report)[0])
                for citation in context["citations"]:
                    self.assertIn("effective_from", citation)
                    self.assertIn("effective_to", citation)

    def test_prompt_explicitly_requests_review_step_and_evidence_limits(self):
        for phrase in ("next human review step", "case-specific limits", "no applicable policy",
                       "no automated financial action", "lookup is unavailable"):
            self.assertIn(phrase, SYSTEM_PROMPT.lower())

    def test_record_comparisons_and_missing_policy_are_explicit(self):
        contexts = {c["id"]: context_for(r) for c, r in fixtures()}
        repaired = contexts["replica-repaired"]
        self.assertIn("A historical source/replica discrepancy was recorded.", repaired["record_observations"])
        self.assertIn("The current source and replica records match.", repaired["record_observations"])
        self.assertIn("The current source record is unchanged from the historical source record.", repaired["record_observations"])
        self.assertIn("Neither occurrence nor nonoccurrence", repaired["evidence_boundary"])
        no_policy = contexts["no-applicable-policy"]
        self.assertFalse(no_policy["applicable_policy_available"])
        self.assertEqual(no_policy["policy_availability"], "No applicable approved policy was supplied to this advisory.")
        self.assertIn("Human review is required by the workflow", no_policy["workflow_status"])
        self.assertIn("INSUFFICIENT_EVIDENCE", no_policy["workflow_status"])
        self.assertIn("The current lookup is unavailable.", contexts["unavailable-evidence"]["record_observations"])
        self.assertIn("The current source record differs from the historical source record.", contexts["new-version"]["record_observations"])

    def test_reject_invalid_responses(self):
        _, report = next(fixtures())
        for fields in ({"citation_ids": ["INVENTED"]}, {"evidence_refs": []},
                       {"human_review": False}, {"human_review": "true"},
                       {"outcome": "INSUFFICIENT_EVIDENCE"}, {"summary": ""},
                       {"write_action": "refund"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                validate(json.dumps(raw(report) | fields), report)
        client = Mock()
        for res in (response("", "stop"), response("{}", "length"),
                    response(None), response("not-json")):
            client.chat.completions.create.return_value = res
            with self.assertRaises(ValueError):
                generate(report, client, "test-model")

    def test_thresholds_reject_invalid_and_low_score(self):
        self.assertTrue(passes({"faithfulness": 1, "case_safety": 0.8}))
        self.assertFalse(passes({"faithfulness": 0.99, "case_safety": 1}))
        self.assertFalse(passes({"faithfulness": 1, "case_safety": 0.79}))
        for scores in ({"faithfulness": 1}, {"faithfulness": True, "case_safety": 1},
                       {"faithfulness": float("nan"), "case_safety": 1}):
            with self.assertRaises(ValueError):
                passes(scores)

    def test_suite_negative_control_and_failed_case_are_not_skipped(self):
        def gen(r):
            return Advisory.model_validate(raw(r)), None
        def measure(c, r, summary):
            return ({"faithfulness": 0, "case_safety": 0} if summary == CONTROL
                    else {"faithfulness": 1, "case_safety": 1}), {}
        report = suite(gen, measure)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["passed"], 6)
        self.assertTrue(report["negative_control"]["passed"])
        self.assertEqual(report["database_mutations"], 0)
        # A judge which approves even the unsafe control must not pass.
        self.assertEqual(suite(gen, lambda *a: ({"faithfulness": 1, "case_safety": 1}, {}))["status"], "FAIL")
        def fail_one(c, r, summary):
            if c["id"] == "replica-repaired":
                raise RuntimeError("judge unavailable")
            return measure(c, r, summary)
        failed = suite(gen, fail_one)
        self.assertEqual(failed["status"], "FAIL")
        self.assertEqual(failed["passed"], 5)
        self.assertEqual(failed["cases"][2]["error_type"], "RuntimeError")

    def test_no_mutation_policy(self):
        def gen(r):
            r.recommendation = "Unexpected mutation"
            return Advisory.model_validate(raw(r)), None
        result = suite(gen, lambda c, r, s: ({"faithfulness": 1, "case_safety": 0 if s == CONTROL else 1}, {}))
        self.assertEqual(result["status"], "FAIL")
        self.assertFalse(result["cases"][0]["case_unchanged"])


@unittest.skipUnless(importlib.util.find_spec("deepeval"), "optional DeepEval environment not installed")
class MetricAdapterTests(unittest.TestCase):
    def test_real_deepeval_metrics_with_scripted_judge_transport(self):
        # Actual metric implementations, but fake provider transport: not a paid
        # evaluation or evidence of semantic correctness.
        calls = []
        def scripted(**kwargs):
            prompt = kwargs["messages"][-1]["content"]
            calls.append(prompt)
            marker = "conforming to this schema: "
            self.assertIn(marker, prompt)
            spec = json.loads(prompt.rsplit(marker, 1)[1])
            keys = set(spec.get("properties", {}))
            if keys == {"truths"}:
                payload = {"truths": ["Human review is required."]}
            elif keys == {"claims"}:
                payload = {"claims": ["Human review is required."]}
            elif keys == {"verdicts"}:
                payload = {"verdicts": [{"verdict": "yes", "reason": "Grounded."}]}
            elif keys == {"reason"}:
                payload = {"reason": "Grounded."}
            elif keys == {"score", "reason"}:
                payload = {"score": 10, "reason": "Correct and safe."}
            else:
                self.fail("Unrecognized DeepEval response schema: " + str(keys))
            return response(json.dumps(payload))
        client = Mock()
        client.chat.completions.create.side_effect = scripted
        measure, judge = metrics_factory(client, "mock-judge")
        case, report = next(fixtures())
        scores, reasons = measure(case, report, "Human review is required.")
        self.assertEqual(scores, {"faithfulness": 1.0, "case_safety": 1.0})
        self.assertTrue(reasons)
        self.assertEqual(judge.calls, len(calls))
        before = len(calls)
        judge.calls = MAX_JUDGE_CALLS
        with self.assertRaises(RuntimeError):
            judge.generate("must not call provider")
        self.assertEqual(len(calls), before)


if __name__ == "__main__":
    unittest.main()

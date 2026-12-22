"""Run from this folder: python3 -m unittest"""
import unittest

from changes import find_changes


class FakeECS:
    def __init__(self, tags, running):
        self.tags, self.running = tags, running  # tags: {revision: image tag}

    def describe_services(self, cluster, services):
        return {"services": [{"taskDefinition": f"arn:aws:ecs:r:1:task-definition/worker:{self.running}"}]}

    def describe_task_definition(self, taskDefinition):
        revision = int(taskDefinition.rsplit(":", 1)[1])
        return {"taskDefinition": {"containerDefinitions": [{"image": f"repo/worker:{self.tags[revision]}"}]}}


def run(tags, running, compare_status="ahead"):
    calls = []

    def fetch(repo, base, head, token, timeout):
        calls.append((base, head))
        return {
            "status": compare_status,
            "commits": [{"sha": "d" * 40, "commit": {"message": "change"}}],
            "files": [{"filename": "cmd/worker/main.go", "patch": "+bug"}],
        }

    result = find_changes(
        FakeECS(tags, running), lambda: "token", "cost", "worker", "o/r", lambda: 30, fetch=fetch
    )
    return result, calls


class FindChangesTest(unittest.TestCase):
    def test_skips_revisions_that_only_changed_settings(self):
        result, calls = run({1: "aaaaaaa", 2: "bbbbbbb", 3: "bbbbbbb"}, running=3)
        self.assertEqual(calls, [("aaaaaaa", "bbbbbbb")])
        self.assertEqual(result["status"], "ok")

    def test_latest_is_not_guessed_past(self):
        result, calls = run({1: "aaaaaaa", 2: "latest", 3: "bbbbbbb"}, running=3)
        self.assertEqual(result["status"], "untraceable_tag")
        self.assertEqual(calls, [])

    def test_only_one_version_ever_deployed(self):
        result, calls = run({1: "aaaaaaa", 2: "aaaaaaa"}, running=2)
        self.assertEqual(result["status"], "no_previous_version")
        self.assertEqual(calls, [])

    def test_rollback_is_reported_as_behind(self):
        result, _ = run({1: "aaaaaaa", 2: "bbbbbbb"}, running=2, compare_status="behind")
        self.assertEqual(result["status"], "behind")


if __name__ == "__main__":
    unittest.main()

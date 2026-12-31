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


def run(tags, running, statuses=None, broken=()):
    calls = []

    def fetch(repo, base, head, token, timeout):
        calls.append((base, head))
        if base in broken:
            raise TimeoutError
        return {
            "status": (statuses or {}).get(base, "ahead"),
            "commits": [{"sha": "d" * 40, "commit": {"message": "change"}}],
            "files": [{"filename": "cmd/worker/main.go", "patch": "+bug"}],
        }

    result = find_changes(
        FakeECS(tags, running), lambda: "token", "cost", "worker", "o/r", lambda: 60, fetch=fetch
    )
    return result, calls


HISTORY = {1: "1111111", 2: "aaaaaaa", 3: "bbbbbbb", 4: "ccccccc", 5: "ddddddd"}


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
        result, _ = run({1: "aaaaaaa", 2: "bbbbbbb"}, running=2, statuses={"aaaaaaa": "behind"})
        self.assertEqual(result["status"], "behind")

    def test_looks_back_three_deploys_newest_first(self):
        result, calls = run(HISTORY, running=5)
        self.assertEqual(calls, [("ccccccc", "ddddddd"), ("bbbbbbb", "ccccccc"), ("aaaaaaa", "bbbbbbb")])
        self.assertEqual([d["current"] for d in result["deploys"]], ["ddddddd", "ccccccc", "bbbbbbb"])

    def test_history_stops_at_an_earlier_rollback(self):
        result, _ = run(HISTORY, running=5, statuses={"bbbbbbb": "behind"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["deploys"]), 1)

    def test_failure_on_an_older_deploy_keeps_the_newer_ones(self):
        result, _ = run(HISTORY, running=5, broken={"bbbbbbb"})
        self.assertEqual((result["status"], len(result["deploys"])), ("ok", 1))

    def test_failure_on_the_newest_deploy_is_not_hidden(self):
        with self.assertRaises(TimeoutError):
            run(HISTORY, running=5, broken={"ccccccc"})

    def test_large_docs_and_tests_do_not_crowd_out_the_running_code(self):
        files = [  # GitHub's order: alphabetical
            {"filename": "README.md", "patch": "r" * 13_000},
            {"filename": "cmd/broker/broker_test.go", "patch": "t" * 8_000},
            {"filename": "cmd/broker/main.go", "patch": "m" * 10_000},
            {"filename": "go.mod", "patch": "g" * 100},
            {"filename": "internal/db/schema.sql", "patch": "s" * 100},
        ]

        def fetch(*args):
            return {"status": "ahead", "commits": [], "files": files}

        ecs = FakeECS({1: "aaaaaaa", 2: "bbbbbbb"}, running=2)
        result = find_changes(ecs, lambda: "token", "cost", "worker", "o/r", lambda: 60, fetch=fetch)

        shown = result["deploys"][0]["files"]
        self.assertEqual(
            [f["filename"] for f in shown],
            ["cmd/broker/main.go", "internal/db/schema.sql", "go.mod",
             "README.md", "cmd/broker/broker_test.go"],
        )
        self.assertEqual([f["complete"] for f in shown], [True, True, True, False, False])


if __name__ == "__main__":
    unittest.main()

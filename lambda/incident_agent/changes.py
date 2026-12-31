"""Works out what changed in the last few deploys of the running code.

The running image tag (a commit SHA) comes from ECS, not from "latest commit on main".
Task definition responses also hold AUTH_TOKEN and DB_DSN in plain text, so only the
image field is ever read out of them, and responses are never logged.
"""
import json
import os
import re
import urllib.request

SHA_TAG = re.compile(r"[0-9a-f]{7,40}")
MAX_REVISIONS_BACK = 20
# A bug can stay quiet until load rises, so look further back than the last deploy.
MAX_DEPLOYS = 3
MAX_PATCH_CHARS = 20_000  # bounds what will later be sent to the model


def priority(filename):
    """Order for spending the patch budget, lowest first.

    0 runs in the broker or worker, 2 never does, 1 is anything else, so a file
    nobody thought about isn't buried behind the docs.
    """
    never_runs = (
        filename.endswith(("_test.go", ".md"))
        or filename.startswith(("docs/", "lambda/", "scripts/", "internal/testutil/"))
        or filename == "docker-compose.yml"  # local runs only
    )
    if never_runs:  # checked first: cmd/broker/broker_test.go is also under cmd/
        return 2
    return 0 if filename.startswith(("cmd/", "internal/")) else 1


def image_tag(ecs, task_definition):
    response = ecs.describe_task_definition(taskDefinition=task_definition)
    image = response["taskDefinition"]["containerDefinitions"][0]["image"]
    return image.rpartition(":")[2]


def deployed_tags(ecs, cluster, service):
    """Return the image tags an ECS service has run, newest first, repeats collapsed."""
    found = ecs.describe_services(cluster=cluster, services=[service])["services"]
    if not found:
        raise LookupError("service not found")

    arn = found[0]["taskDefinition"]  # .../task-definition/<family>:<revision>
    family, revision = arn.rsplit("/", 1)[-1].rsplit(":", 1)
    tags = [image_tag(ecs, arn)]

    # A new revision can change only memory or env vars, so a deploy is counted only
    # when the image tag differs. A tag that isn't a SHA ends the walk: skipping past
    # it would compare across code we know nothing about.
    oldest = max(1, int(revision) - MAX_REVISIONS_BACK)
    for number in range(int(revision) - 1, oldest - 1, -1):
        tag = image_tag(ecs, f"{family}:{number}")
        if tag != tags[-1]:
            tags.append(tag)
            if len(tags) > MAX_DEPLOYS or not SHA_TAG.fullmatch(tag):
                break
    return tags


def fetch_compare(repo, base, head, token, timeout):
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/compare/{base}...{head}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "incident-agent",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def find_changes(ecs, get_token, cluster, service, repo, remaining_seconds, fetch=fetch_compare):
    tags = deployed_tags(ecs, cluster, service)
    current, previous = tags[0], tags[1] if len(tags) > 1 else None
    result = {"current": current, "previous": previous, "deploys": []}  # newest first

    if previous is None:
        return result | {"status": "no_previous_version"}
    if not (SHA_TAG.fullmatch(current) and SHA_TAG.fullmatch(previous)):
        return result | {"status": "untraceable_tag"}

    token = get_token()
    budget = MAX_PATCH_CHARS
    for head, base in zip(tags, tags[1:]):
        if not SHA_TAG.fullmatch(base):
            break
        # Older deploys are a bonus: don't spend the model's time on them.
        if result["deploys"] and remaining_seconds() < 40:
            break
        # Leave a few seconds of the Lambda's budget for whatever happens after this.
        timeout = max(1, min(10, remaining_seconds() - 5))
        try:
            compare = fetch(repo, base, head, token, timeout)
        except Exception as error:
            if not result["deploys"]:
                raise
            print(f"event=history_cut, at={base}..{head} error={type(error).__name__}")
            break

        # "ahead" is a normal deploy. "behind" means that step was a rollback (GitHub
        # lists no files for that direction), so the history before it isn't useful.
        if compare["status"] != "ahead":
            if not result["deploys"]:
                return result | {"status": compare["status"]}
            break

        files = []
        for item in sorted(compare.get("files", []), key=lambda f: priority(f["filename"])):
            full = item.get("patch", "")
            patch = full[:budget]
            budget -= len(patch)
            files.append({"filename": item["filename"], "patch": patch, "complete": patch == full})
        commits = [
            {"sha": c["sha"][:7], "message": c["commit"]["message"]}
            for c in compare.get("commits", [])
        ]
        result["deploys"].append(
            {"previous": base, "current": head, "commits": commits, "files": files}
        )
    return result | {"status": "ok"}


def gather(context):
    """Wire find_changes to the real AWS clients, using the function's env vars."""
    import boto3  # provided by the Lambda runtime; imported here so tests don't need it
    from botocore.config import Config

    config = Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 2})
    ecs = boto3.client("ecs", config=config)
    ssm = boto3.client("ssm", config=config)

    def get_token():
        parameter = ssm.get_parameter(Name=os.environ["GITHUB_TOKEN_PARAM"], WithDecryption=True)
        return parameter["Parameter"]["Value"].strip()

    return find_changes(
        ecs,
        get_token,
        cluster=os.environ["CLUSTER_NAME"],
        service=os.environ["SERVICE_NAME"],
        repo=os.environ["GITHUB_REPO"],
        remaining_seconds=lambda: context.get_remaining_time_in_millis() / 1000,
    )

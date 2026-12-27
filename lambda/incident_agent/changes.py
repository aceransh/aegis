"""Works out what changed between the code that is running and the code before it.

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
MAX_PATCH_CHARS = 20_000  # bounds what will later be sent to the model


def image_tag(ecs, task_definition):
    response = ecs.describe_task_definition(taskDefinition=task_definition)
    image = response["taskDefinition"]["containerDefinitions"][0]["image"]
    return image.rpartition(":")[2]


def deployed_tags(ecs, cluster, service):
    """Return (current tag, previous different tag or None) for an ECS service."""
    found = ecs.describe_services(cluster=cluster, services=[service])["services"]
    if not found:
        raise LookupError("service not found")

    arn = found[0]["taskDefinition"]  # .../task-definition/<family>:<revision>
    family, revision = arn.rsplit("/", 1)[-1].rsplit(":", 1)
    current = image_tag(ecs, arn)

    # A new revision can change only memory or env vars, so walk back until the
    # image tag differs. Stop at the first different one, even if it isn't a SHA:
    # skipping past it would compare across code we know nothing about.
    oldest = max(1, int(revision) - MAX_REVISIONS_BACK)
    for number in range(int(revision) - 1, oldest - 1, -1):
        tag = image_tag(ecs, f"{family}:{number}")
        if tag != current:
            return current, tag
    return current, None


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
    current, previous = deployed_tags(ecs, cluster, service)
    result = {"current": current, "previous": previous, "commits": [], "files": []}

    if previous is None:
        return result | {"status": "no_previous_version"}
    if not (SHA_TAG.fullmatch(current) and SHA_TAG.fullmatch(previous)):
        return result | {"status": "untraceable_tag"}

    token = get_token()
    # Leave a few seconds of the Lambda's budget for whatever happens after this.
    timeout = max(1, min(10, remaining_seconds() - 5))
    compare = fetch(repo, previous, current, token, timeout)

    budget = MAX_PATCH_CHARS
    for item in compare.get("files", []):
        full = item.get("patch", "")
        patch = full[:budget]
        budget -= len(patch)
        result["files"].append(
            {"filename": item["filename"], "patch": patch, "complete": patch == full}
        )
    result["commits"] = [
        {"sha": c["sha"][:7], "message": c["commit"]["message"]} for c in compare.get("commits", [])
    ]
    # "ahead" is a normal deploy. "behind" means the running code is older than the
    # previous one (a rollback), and GitHub lists no files for that direction.
    return result | {"status": "ok" if compare["status"] == "ahead" else compare["status"]}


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

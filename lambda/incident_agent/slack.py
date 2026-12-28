"""Turns what the agent found into the Slack message, and posts it.

build_message makes no network calls, so every case can be tested without Slack or AWS.
The webhook URL is a secret: never log it.
"""
import json
import os
import urllib.request


MAX_QUOTE_CHARS = 200
MAX_WHY_CHARS = 500
MAX_COMMITS_LISTED = 10


def clean(text, limit=200):
    """Make text we didn't write (model reply, commit message) safe to show in Slack.

    One line and no backticks, so it can't pose as a command block. Escaping < > &
    stops it from creating links or @channel pings.
    """
    text = " ".join(str(text).split()).replace("`", "'")
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def rollback_command(environment, tag):
    """The only command the message ever contains. `tag` comes from ECS, not the model."""
    return (
        f"AWS_PROFILE=aegis-admin terraform -chdir=infra/environments/{environment} apply "
        f"-var image_tag={tag} "
        "-target=module.compute.aws_ecs_service.worker "
        "-target=module.compute.aws_ecs_service.broker"
    )


def headline(changes, report):
    """One line saying how sure we are and what to do about it."""
    if report is None:
        if changes is None:
            return "Not analyzed: couldn't look up what changed. Check the Lambda logs."
        if changes["status"] == "no_previous_version":
            return "Not analyzed: there's no earlier version to compare with."
        if changes["status"] != "ok":
            return f"Not analyzed: can't compare versions ({changes['status']})."
        return "Not analyzed: the model call failed. Check the Lambda logs."

    if report["verdict"] == "likely_cause":
        return f"Likely cause: commit {report['suspect']}. Rollback command below."
    if report["verdict"] == "possible_cause":
        return f"Possible cause: commit {report['suspect']}. Not sure enough to suggest a rollback."
    if report["verdict"] == "no_related_change":
        return "Recent code changes don't explain this. Check load, the database and config."
    return "No verdict I can trust. Check the recent deploys yourself."


def build_message(alarm_name, symptom, environment, changes, report):
    """`changes` is None if the lookup failed; `report` is None if nothing was analyzed."""
    lines = [
        f":rotating_light: *{clean(alarm_name or 'unknown alarm')}*: {clean(symptom)}",
        f"*{headline(changes, report)}*",
    ]
    if changes:
        before = f", before that {changes['previous']}" if changes["previous"] else ""
        lines.append(f"Running {changes['current']}{before}.")

    if report:
        # A quote or reasoning that failed the check is left out, not shown as evidence.
        if report["suspect"]:
            lines += [
                "",
                f"File: {clean(report['file'].strip('` '))}",
                f"Line: {clean(report['quote'].strip('` '), MAX_QUOTE_CHARS)}",
            ]
        if report["rejected"]:
            lines.append(f"The model's answer failed a check: {report['rejected']}.")
        elif report["why"]:
            lines.append(f"Model's reasoning: {clean(report['why'], MAX_WHY_CHARS)}")
        if any(not f["complete"] for d in changes["deploys"] for f in d["files"]):
            lines.append("Note: part of the diff was too big to show the model.")

    if report and report["rollback_to"]:
        undone = report["rollback_undoes"]
        lines += [
            "",
            f"*Roll back to {report['rollback_to']}* (from the repo root, read before running):",
            f"```{rollback_command(environment, report['rollback_to'])}```",
            "This removes these commits from what's running:",
            *[f"• {clean(commit, 100)}" for commit in undone[:MAX_COMMITS_LISTED]],
        ]
        if len(undone) > MAX_COMMITS_LISTED:
            lines.append(f"• and {len(undone) - MAX_COMMITS_LISTED} more")
        lines.append("Then revert the bad commit in git, or the next deploy brings it back.")

    return "\n".join(lines)


def send(webhook_url, text, timeout=3):
    """POST one message to a Slack incoming webhook. Raises if Slack doesn't accept it."""
    request = urllib.request.Request(
        webhook_url,
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout):
        pass


def post(text):
    """Wire send to the webhook URL stored in SSM."""
    import boto3  # provided by the Lambda runtime; imported here so tests don't need it
    from botocore.config import Config

    # Short and one attempt: this runs last, with little of the function's time left,
    # and retrying a post that may have arrived would send it twice.
    config = Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 1})
    ssm = boto3.client("ssm", config=config)
    parameter = ssm.get_parameter(Name=os.environ["SLACK_WEBHOOK_PARAM"], WithDecryption=True)
    send(parameter["Parameter"]["Value"].strip(), text)

"""Entry point for the incident agent: invoked by the cost/prod error-rate alarm.

It finds what changed between deployed versions (changes.py) and asks a model on
Bedrock whether that change explains the alarm (analyze.py). The Slack post comes next.

CloudWatch invokes this asynchronously, so the return value is ignored. Raising an
exception makes Lambda retry the invocation, which later would repeat the Bedrock and
Slack calls, so the handler must never raise on an unexpected event shape.
"""
import json
import os

from analyze import run_analysis
from changes import gather


def handler(event, context):
    if not isinstance(event, dict):
        event = {}

    # Raw payload first: the most useful thing to have when debugging in AWS.
    print(json.dumps(event, default=str))

    # `or {}` (not just .get(key, {})) also covers a key that is present but null.
    alarm = event.get("alarmData") or {}
    state = alarm.get("state") or {}
    previous = alarm.get("previousState") or {}

    # Same "event=<name>, k=v ..." style as the broker. `reason` goes last because it
    # contains spaces, so it would break any parser that splits on spaces.
    print(
        f"event=alarm_received, alarm_name={alarm.get('alarmName')} "
        f"new_state={state.get('value')} previous_state={previous.get('value')} "
        f"reason={state.get('reason')}"
    )

    try:
        changes = gather(context)
    except Exception as error:
        # Never raise (see above). Log only the type and HTTP code: some error
        # messages echo request headers, which would put the token in the log.
        print(f"event=changes_failed, error={type(error).__name__} code={getattr(error, 'code', None)}")
        return

    files = sorted({f["filename"] for d in changes["deploys"] for f in d["files"]})
    print(
        f"event=changes_found, status={changes['status']} current={changes['current']} "
        f"previous={changes['previous']} deploys={len(changes['deploys'])} "
        f"files={json.dumps(files)}"
    )

    if changes["status"] != "ok":
        print(f"event=analysis_skipped, reason={changes['status']}")
        return

    configuration = alarm.get("configuration") or {}
    symptom = configuration.get("description") or "Job error rate is too high"
    try:
        model_id = os.environ["BEDROCK_MODEL_ID"]
        analysis = run_analysis(context, model_id, symptom, changes)
    except Exception as error:
        # Unlike the GitHub path, no secret of ours goes into this request, and AWS's
        # message is what says how to fix it.
        detail = (getattr(error, "response", None) or {}).get("Error", {})
        print(
            f"event=analysis_failed, error={type(error).__name__} code={detail.get('Code')} "
            f"message={json.dumps(detail.get('Message'))}"
        )
        return

    # json.dumps keeps the multi-line answer on one log line. The verdict and rollback
    # fields are the checked ones; `answer` is what the model actually said.
    report = analysis["report"]
    print(
        f"event=analysis_done, verdict={report['verdict']} suspect={report['suspect']} "
        f"rollback_to={report['rollback_to']} undoes={json.dumps(report['rollback_undoes'])} "
        f"rejected={report['rejected']} model={model_id} stop_reason={analysis['stop_reason']} "
        f"input_tokens={analysis['input_tokens']} output_tokens={analysis['output_tokens']} "
        f"answer={json.dumps(analysis['text'])}"
    )

"""Entry point for the incident agent: invoked by the cost/prod error-rate alarm.

Day 13 scaffold: receives the alarm event and logs it. Later days add the GitHub
diff, the Bedrock root-cause analysis and the Slack post.

CloudWatch invokes this asynchronously, so the return value is ignored. Raising an
exception makes Lambda retry the invocation, which later would repeat the Bedrock and
Slack calls, so the handler must never raise on an unexpected event shape.
"""
import json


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

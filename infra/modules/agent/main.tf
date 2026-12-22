# The role the incident-agent Lambda runs as. The trust policy says who may wear it
# (the Lambda service only); attached policies say what the wearer may do.
# Who may *invoke* the function is a separate thing (aws_lambda_permission).
resource "aws_iam_role" "incident_agent" {
  # IAM role names are account-wide unique, so cost and prod need distinct names.
  name = "${var.cluster_name}-incident-agent-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      },
    ]
  })
}

# CloudWatch Logs write access only, so the handler's print() output is kept.
resource "aws_iam_role_policy_attachment" "incident_agent_logs" {
  role       = aws_iam_role.incident_agent.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# Zips just the handler (sample_event.json is for local testing, not for shipping).
# Switch to source_dir once the agent grows beyond one file.
# Written under the environment's .terraform/ folder, which is already gitignored.
data "archive_file" "incident_agent" {
  type        = "zip"
  source_file = "${path.module}/../../../lambda/incident_agent/handler.py"
  output_path = "${path.root}/.terraform/incident_agent.zip"
}

locals {
  function_name = "${var.cluster_name}-incident-agent"
}

# Lambda writes to /aws/lambda/<function name> and creates that group itself (with
# no expiry, and outside Terraform's state) if it doesn't exist. Declaring it here,
# from the same local as the function, and making the function depend on it, means
# Terraform always owns the group, applies its retention, and removes it on destroy.
resource "aws_cloudwatch_log_group" "incident_agent" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = 7
}

resource "aws_lambda_function" "incident_agent" {
  function_name = local.function_name
  role          = aws_iam_role.incident_agent.arn
  runtime       = "python3.13"
  handler       = "handler.handler" # <file name without .py>.<function name>

  filename         = data.archive_file.incident_agent.output_path
  source_code_hash = data.archive_file.incident_agent.output_base64sha256

  # Neither the attachment nor the log group is referenced by an argument above, so
  # without this the function could exist (and be invoked) before it is allowed to
  # write logs, or before its log group exists for Lambda to auto-create instead.
  depends_on = [
    aws_iam_role_policy_attachment.incident_agent_logs,
    aws_cloudwatch_log_group.incident_agent,
  ]
}

data "aws_caller_identity" "current" {}

# Who may call the function (the function side of the handshake; the alarm side is
# alarm_actions in the compute module). The principal is shared by every AWS customer's
# alarms, so source_arn and source_account pin it to this one alarm in this account.
resource "aws_lambda_permission" "allow_alarm" {
  statement_id  = "AllowCloudWatchAlarmInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.incident_agent.function_name
  principal     = "lambda.alarms.cloudwatch.amazonaws.com"

  source_arn     = var.alarm_arn
  source_account = data.aws_caller_identity.current.account_id
}

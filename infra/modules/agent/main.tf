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

data "aws_region" "current" {}

locals {
  account_region = "${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}"
  # Created by hand (aws ssm put-parameter) so the token never enters Terraform state.
  github_token_param  = "/aegis/${var.cluster_name}/github-token"
  slack_webhook_param = "/aegis/${var.cluster_name}/slack-webhook"
}

# Read-only access to exactly what changes.py looks up. Decrypting the parameter needs
# no KMS statement because it uses the AWS-managed SSM key.
resource "aws_iam_role_policy" "incident_agent_read" {
  name = "read-deploy-info"
  role = aws_iam_role.incident_agent.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${local.account_region}:parameter${local.github_token_param}"
      },
      {
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${local.account_region}:parameter${local.slack_webhook_param}"
      },
      {
        Effect   = "Allow"
        Action   = "ecs:DescribeServices"
        Resource = "arn:aws:ecs:${local.account_region}:service/${var.cluster_name}/${var.watched_service}"
      },
      {
        # This action can't be scoped to one resource, so it can read every task
        # definition, including plaintext env vars. Known limitation.
        Effect   = "Allow"
        Action   = "ecs:DescribeTaskDefinition"
        Resource = "*"
      },
    ]
  })
}

locals {
  # A "us." inference profile may run the request in any of these regions, so access is
  # needed to the profile and to the underlying model in each of them.
  bedrock_regions    = ["us-east-1", "us-east-2", "us-west-2"]
  bedrock_base_model = replace(var.bedrock_model_id, "/^us\\./", "")
}

resource "aws_iam_role_policy" "incident_agent_bedrock" {
  name = "invoke-model"
  role = aws_iam_role.incident_agent.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = "bedrock:InvokeModel" # also what the Converse API requires
        Resource = concat(
          ["arn:aws:bedrock:${local.account_region}:inference-profile/${var.bedrock_model_id}"],
          [for r in local.bedrock_regions : "arn:aws:bedrock:${r}::foundation-model/${local.bedrock_base_model}"],
        )
      },
    ]
  })
}

# Zips the agent's code, leaving out local-only files.
# Written under the environment's .terraform/ folder, which is already gitignored.
data "archive_file" "incident_agent" {
  type        = "zip"
  source_dir  = "${path.module}/../../../lambda/incident_agent"
  excludes    = ["sample_event.json", "test_changes.py", "test_analyze.py", "test_slack.py", "test_handler.py", "__pycache__"]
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
  timeout       = 60                # covers the AWS lookups, GitHub and the model call
  memory_size   = 512               # CPU scales with memory; the lookups took ~8s at 128

  environment {
    variables = {
      CLUSTER_NAME        = var.cluster_name
      SERVICE_NAME        = var.watched_service
      GITHUB_REPO         = var.github_repo
      GITHUB_TOKEN_PARAM  = local.github_token_param
      SLACK_WEBHOOK_PARAM = local.slack_webhook_param
      BEDROCK_MODEL_ID    = var.bedrock_model_id
    }
  }

  filename         = data.archive_file.incident_agent.output_path
  source_code_hash = data.archive_file.incident_agent.output_base64sha256

  # Neither the attachment nor the log group is referenced by an argument above, so
  # without this the function could exist (and be invoked) before it is allowed to
  # write logs, or before its log group exists for Lambda to auto-create instead.
  depends_on = [
    aws_iam_role_policy_attachment.incident_agent_logs,
    aws_iam_role_policy.incident_agent_read,
    aws_iam_role_policy.incident_agent_bedrock,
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

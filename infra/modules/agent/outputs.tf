output "function_arn" {
  description = "ARN of the incident-agent function, for use as an alarm action"
  value       = aws_lambda_function.incident_agent.arn
}

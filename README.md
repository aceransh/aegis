# Aegis 🛡️

> A fault-tolerant task queue in **Go** and **PostgreSQL**, deployed to AWS with **Terraform**, with an
> incident agent that reads the recent code changes when the error rate alarm fires.

This is a learning project. It is built to understand *why* distributed systems are designed the way
they are; `docs/LEARNINGS.md` is the development log.

## Status

| Piece | State |
| --- | --- |
| Task queue (broker, worker, Postgres) | Working, with integration tests |
| AWS cost tier (ECS Fargate + RDS) | Deployed and verified, then torn down between sessions |
| AWS production tier | Written, passes `validate` and `plan`, never applied |
| Alarm, incident agent and Slack post | Verified in AWS |
| End-to-end fire drill | Passed on 2026-12-31 (below) |
| CI (GitHub Actions) | Tests and Terraform checks, then builds images on `main`; no deploys |

## The queue

- **Leases.** A worker borrows a job for 30 seconds. If it dies, a sweeper puts the job back and
  counts it as an attempt, so a job that keeps crashing its worker ends up `DEAD`.
- **Fencing tokens.** Every lease gets a new `lease_id`; `/ack` and `/fail` with an old one get `409`.
- **Row locks.** `/poll` and the sweeper use `FOR UPDATE SKIP LOCKED`, so workers never wait on each
  other's rows or receive the same job.
- **Idempotent enqueue.** An `Idempotency-Key` header makes a retried request return the first job. A
  duplicate sent while the first is still running gets `409`; a failed request frees its key.
- **Retries and dead letters.** `/fail` backs off exponentially with full jitter, then marks the job `DEAD`.
- **Long polling.** `/poll` waits up to 30 seconds for work, wakes when a job arrives or a retry comes
  due, and gives up if the client disconnects or the broker is shutting down.

| Endpoint | Purpose |
| --- | --- |
| `POST /enqueue`, `/poll`, `/ack`, `/fail` | Job lifecycle (bearer token) |
| `GET /jobs`, `/dead` | Inspection (bearer token) |
| `GET /health`, `/metrics` | Health check and Prometheus metrics (open) |

A job moves through these states:

```mermaid
stateDiagram-v2
    [*] --> QUEUED: /enqueue
    QUEUED --> LEASED: /poll (new lease_id)
    LEASED --> DONE: /ack
    LEASED --> QUEUED: /fail (backoff) or lease expired
    LEASED --> DEAD: /fail or expiry on the last attempt
```

## The incident agent

```mermaid
graph TD
    BROKER[Broker logs] --> FILTER[CloudWatch metric filters]
    FILTER --> ALARM[Alarm: more than 5% of attempts failed or expired]
    ALARM --> LAMBDA[Lambda]
    LAMBDA -->|which image tags ran?| ECS[ECS task definitions]
    LAMBDA -->|diff of up to 3 deploys| GH[GitHub]
    LAMBDA -->|does this explain it?| LLM[Claude Sonnet 4.6 on Bedrock]
    LLM --> CHECK[Code checks the answer]
    CHECK --> SLACK[Slack]
    SLACK -->|a person decides| HUMAN((You))
```

The model is not trusted on its own:

- Blame is accepted only if the answer quotes a line that was really added or removed in the diff.
- A rollback is suggested only for a `likely_cause` verdict, and the **code** picks the version.
- "No related change" is an accepted answer, because many incidents are not caused by a deploy.
- Nothing rolls back automatically. A person runs the command.
- The diff sent to the model is capped, so files that run in the broker or worker go first and
  docs and tests go last.
- A message is posted even when the lookup or the model call fails. Only the code can write the
  command block; model and commit text is stripped of formatting that could fake one.
- The webhook URL is read from SSM at run time and is never logged. A failed post is logged and not
  retried, so the same message cannot arrive twice.

In a small comparison (3 runs each, from a laptop), Claude Haiku 4.5 found a planted bug but also
suspected a harmless diff every time; Sonnet 4.6 was correct on both, 6 out of 6.

## The fire drill

Both runs used the deployed cost tier.

| Scenario | What was done | What the agent said |
| --- | --- | --- |
| Not the code | Healthy deploy; local fake workers failing and hanging jobs | Recent code changes don't explain this. No rollback command |
| Bad deploy | One-line change, job timeout 10s to 1s, committed as "tidy job settings" | Named the commit, file and line, explained that 3s of work cannot fit in 1s, and gave a rollback command |

Running that command restored successful jobs with the workers still scaled up.

Timings of the bad deploy, from the worker and agent logs, the alarm history and the task
definitions (US Eastern time, one run):

| Time | Event | Since the line above |
| --- | --- | --- |
| 18:55:41 | First job times out | |
| 18:57:57 | Alarm fires | 2 min 16 s |
| 18:58:02 | Slack message posted | 5 s |
| 18:59:48 | Rollback registered in ECS, after a person read the message and ran the command | 1 min 46 s |
| 19:00:35 | First job succeeds again | 47 s |
| 19:01:37 | Last job fails, as the old tasks finish draining | 1 min 2 s |
| 19:04:57 | Alarm returns to OK | 3 min 20 s |

Jobs were failing for just under 6 minutes. The longest waits were the alarm's evaluation window
and the human, not the model.

The first run also found a bug in the agent: a README and a test file had used the whole diff budget,
so the model gave its answer without seeing the broker or worker code. Files are now ordered by
whether they run in the service.

The repository's own worker tests fail on the planted bug. Nothing ran them automatically at the time,
which is what let it ship. CI now runs them on every push.

### What it can and can't catch

The agent is not limited to these two cases: it can blame any change in the last three deploys, as long
as the failures are fast enough to trip the alarm. It cannot:

- notice slow jobs or a dead broker, because the alarm never fires
- find a cause outside the code, such as the database or an environment variable; it can only say the
  code doesn't explain it
- see a bug introduced more than three deploys ago, or in a part of the diff that didn't fit

One planted bug in one drill shows that the pipeline works, not how often the model is right.

## Deployment

Two Terraform environments share the modules in `infra/modules/`.

**Cost tier** (`infra/environments/cost/`, applied): Fargate tasks in a public subnet with no load
balancer or NAT gateway, RDS in private subnets reachable only from the tasks' security group, and
ECS Service Connect between worker and broker. Applied for a session, then destroyed.

```mermaid
graph LR
    CLIENT[Client] -->|8080, bearer token| BROKER
    subgraph public[Public subnet]
        BROKER[Broker task]
        WORKER[Worker tasks]
    end
    subgraph private[Private subnets]
        RDS[(Postgres on RDS)]
    end
    WORKER -->|Service Connect| BROKER
    BROKER -->|5432| RDS
    BROKER -->|logs| CW[CloudWatch]
```

**Production tier** (`infra/environments/prod/`, plan only): tasks in private subnets with no route to
the internet, reaching AWS through VPC endpoints; an ALB in front of the broker; Multi-AZ RDS that is
encrypted, backed up for 7 days and protected from deletion; the same alarm and agent.

```mermaid
graph LR
    CLIENT[Client] -->|80| ALB
    subgraph public[Public subnets, 2 AZs]
        ALB[Load balancer]
    end
    subgraph app[Private app subnets, 2 AZs]
        BROKER[Broker task]
        WORKER[3 worker tasks]
        ENDPOINTS[VPC endpoints: ECR, logs, ECS agent]
    end
    subgraph data[Private data subnets, 2 AZs]
        RDS[(Postgres, primary and standby)]
    end
    ALB -->|8080| BROKER
    WORKER -->|Service Connect| BROKER
    BROKER -->|5432| RDS
    app -.-> ENDPOINTS
```

The listener is plain HTTP because TLS needs a domain. Because it has never been applied, `plan` is
the only check it has had, and `plan` cannot show that two tasks are able to reach each other.

Images are tagged with the commit SHA in an immutable ECR repository, so the running tag always
identifies the running code. CI builds and pushes them: on `main`, only after the Go, Python and
Terraform jobs all pass. GitHub holds no AWS key. The job gets a short-lived role that can only push to
those two repositories, and AWS grants it only to jobs from `main` of this repository.

Setting that up takes one apply and one repository variable (`AWS_ROLE_ARN`, set to the
`ci_role_arn` output). Until the variable exists, CI skips the image job.

```bash
terraform apply -target=aws_iam_role_policy.ci -var image_tag=unused   # in environments/cost
```

`scripts/push_images.sh` still builds from a laptop. It skips the tests, so it is the manual override,
used in the fire drill to ship the planted bug. It refuses uncommitted or unpushed code.

Then set `image_tag` in the environment's `terraform.tfvars` and apply. `-var image_tag=<sha>` deploys
another build for one apply without changing the file.

Workers start at 0 in the cost tier and are scaled outside Terraform with `aws ecs update-service`.
After a session, `terraform destroy -target=module.database` removes the database and broker, which are
what cost money; scale the workers to 0 first.

## Running locally

```bash
docker compose up -d postgres
export AUTH_TOKEN=local-dev-token
DB_DSN="postgres://aegis_user:aegis_password@localhost:5432/aegisDB?sslmode=disable" go run ./cmd/broker
```

In a second terminal:

```bash
export AUTH_TOKEN=local-dev-token
go run ./cmd/worker
```

Or run the whole stack, including Prometheus and Grafana, with `docker compose up --build`
(`AUTH_TOKEN` defaults to `local-dev-token`).

Tests:

```bash
go test ./... -count=1
```

```bash
cd lambda/incident_agent && python3 -m unittest
```

## Known limitations

- Wake-ups and retry timers live in one broker's memory. A second broker would not be woken and would
  notice new work only when a poll times out.
- The alarm ignores periods with fewer than 20 attempts, so a dead broker or very slow jobs look healthy.
- The agent looks back at most 3 deploys, and its prompt hardcodes the 30-second lease.
- Database password and API token are plain environment variables in the ECS task definitions.
- If the Slack post fails, the only trace is the Lambda log. Nothing alerts on that.
- Anyone who gets the webhook URL can post a look-alike alert, so read a command before running it.
- The rollback command must be run from the machine that holds the Terraform state. It does not change
  git or `terraform.tfvars`, so a later `apply` can bring the bad version back.
- One image tag covers broker and worker, so rolling back a worker bug also restarts the broker.
- The message lists every commit between the two tags, including ones that only changed code outside
  the images.
- The "part of the diff was too big" note also appears when only docs or tests were cut.
- CI does not deploy. A person still runs `terraform apply`, and someone with AWS access can bypass the
  tests with `push_images.sh`.

## Repository structure

```text
aegis/
├── cmd/broker, cmd/worker   # the two Go binaries
├── internal/                # database, schema, models, test helpers
├── lambda/incident_agent/   # Python incident agent and its tests
├── infra/modules/           # networking, compute, database, agent
├── infra/environments/      # cost (applied), prod (plan only)
├── scripts/                 # image build, load and failure harness
└── docs/                    # development log, diagrams
```

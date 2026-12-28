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
| AWS production tier | Written and `plan`ned, never applied |
| Error-rate alarm from broker logs | Metrics verified with real traffic; alarm-to-Lambda wiring verified by forcing the alarm |
| Incident agent: diff and verdict | Verified in AWS |
| Incident agent: Slack post | Verified in AWS with a test event; the rollback command is only unit-tested |
| End-to-end fire drill with a real bad deploy | **Not done yet** |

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
- A message is posted even when the lookup or the model call fails. Only the code can write the
  command block; model and commit text is stripped of formatting that could fake one.
- The webhook URL is read from SSM at run time and is never logged. A failed post is logged and not
  retried, so the same message cannot arrive twice.

In a small comparison (3 runs each, from a laptop), Claude Haiku 4.5 found a planted bug but also
suspected a harmless diff every time; Sonnet 4.6 was correct on both, 6 out of 6.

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

**Production tier** (`infra/environments/prod/`, plan only): private subnets, ALB, VPC endpoints and
Multi-AZ RDS.

![Aegis production design](docs/aegis-prod.png)

Images are tagged with the commit SHA in an immutable ECR repository, so the running tag always
identifies the running code:

```bash
./scripts/push_images.sh   # refuses uncommitted or unpushed code
```

Then set `image_tag` in the environment's `terraform.tfvars` and apply.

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
- The rollback command has not been run against a real bad deploy. It must be run from the machine
  that holds the Terraform state, and it does not change git or `terraform.tfvars`, so a later
  `apply` can bring the bad version back.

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

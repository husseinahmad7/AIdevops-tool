# AIdevops

Deploy a local Docker Compose project to your own Linux server over SSH. Build
once with Podman, review the host's plan, and check what is actually serving
traffic. Your app can live in a folder without a Git remote. The server makes
the approval decision even when an AI agent submits the plan.

[Interactive walkthrough](https://husseinahmad7.github.io/AIdevops-tool/) ·
[Deployment guide](docs/runner/README.md) ·
[Agent setup](docs/runner/MCP.md) ·
[Validation and limits](docs/runner/VALIDATION.md) ·
[Separate-server recovery](docs/runner/DISASTER-LAB.md)

## Try the example without a server

With Python 3.11+ and [uv](https://docs.astral.sh/uv/), run the following from
the repository root. You can also [download the source](https://github.com/husseinahmad7/AIdevops-tool/archive/refs/heads/main.zip).

```bash
uv sync --locked --extra mcp
uv run aidevops check examples/full-stack
```

The [example](examples/full-stack) has an API, web frontend, worker, scheduler
and PostgreSQL. Expect four placeholder-secret warnings and a combined 192 MiB
limit for the candidate HTTP containers. The check runs offline after setup.
It never builds images, connects to a target or prints environment values.
Use `--strict` to fail CI on warnings.

## Deploy from a local project

| Step | What you can check |
| --- | --- |
| `check` | Roles, dependency rules, memory limits, secret placeholders and health checks |
| `package` | A sealed release with immutable images. Identical build recipes share one build per invocation. |
| `plan` | Upload over SSH and review service changes, capacity, downtime and recovery |
| `approve` → `apply` | Authorize that plan on the host and submit it to the durable runner |
| `status` → `verify` | Read the recorded outcome, then check the current containers, routes and application responses |

The [runner](src/aidevops) stages blue/green HTTP releases, fences workers,
checks background health during rollout and rotates Docker logs. Application
rollback keeps current data. You can [rehearse a PostgreSQL restore](docs/runner/OPERATIONS.md#rehearse-a-snapshot)
from an encrypted backup while the live database keeps serving. Replacing live
storage requires a separate plan and approval.

Packaging requires Podman. Deployment requires an enrolled Linux server with
systemd, Docker Engine and CLI 28+, Compose v2, and SSH. Start on a disposable
host. Check [provider-specific limits](docs/runner/VALIDATION.md) before using
a production application.

See the [deployment lessons](docs/runner/DEPLOYMENT-LESSONS.md) and
[free-service review](docs/runner/FREE-SERVICES.md) for design decisions and
provider tradeoffs.

<details>
<summary>Optional legacy FastAPI demonstration</summary>

The services below are separate from the supported CLI and host runner.
Their unconnected deployment provider reports unavailable.

## Project Structure

```
├── api-gateway/            # API Gateway Service
├── user-management/        # User Management Service
├── infrastructure-monitor/ # Infrastructure Monitoring Service
├── ai-prediction/          # AI Prediction Service
├── log-analysis/           # Log Analysis Service
├── cicd-optimization/      # CI/CD Optimization Service
├── resource-optimization/  # Resource Optimization Service
├── natural-language/       # Natural Language Interface Service
├── notification/           # Notification Service
├── reporting/              # Reporting Service
└── shared/                 # Shared libraries and utilities
```

## Getting Started

### Prerequisites

- Python 3.11+
- Docker and Docker Compose
- Pipenv
- Postgres, Redis, RabbitMQ, Elasticsearch, Chroma, Prometheus, Grafana images

### Setup

1. Put your API keys in api-key.env (example):

```
HUGGINGFACE_API_KEY=hf_...
OPENROUTER_API_KEY=sk-or-...
```

2. Build and start:

```
docker compose --profile legacy up -d --build
```

3. Access:
- API Gateway: http://localhost:8080
- API Docs: http://localhost/docs (via gateway)
- Prometheus: http://localhost:80/prometheus
- Grafana: http://localhost:80/grafana

## Normalized API Paths

- Log Analysis mounted at /api/v1/logs (paths: /ingest, /search, /statistics, /anomalies)
- Natural Language mounted at /api/v1/nlp (paths: /query, /generate-iac, /explain/{concept}, /documents, /documents/load, /documents/search)

## Prometheus Targets

- Infrastructure Monitor: /api/v1/monitoring/prometheus-metrics
- Natural Language: port 8088 target fixed

## Testing

- Local unit tests per service using pytest (see service/tests)
- CI pipeline runs linting and tests for each service

Run locally for a service:

```
cd api-gateway
pipenv install --dev --system --deploy || pipenv install --system
pytest -q
```

## Pre-commit

Install hooks:

```
pip install pre-commit
pre-commit install
```

## Next Enhancements

- Kafka, MinIO, MongoDB, MLflow integration for AI Prediction
- Helm charts / K8s manifests per service
- Security hardening and e2e tests

</details>

## License

MIT

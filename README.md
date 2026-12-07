# ResolveLab

ResolveLab helps support operators at a fictional retailer answer tracking questions and review cancellation requests. Each case records the routing decision, supporting policy and action history. A cancellation requires a human approver.

[Open the workbench](https://resolvelab-blush.vercel.app) · [Deployment and access](docs/PRODUCTION.md) · [Model results](docs/MODEL_CARD.md) · [Recovery drill](docs/CLOUD-RECOVERY-2026-11-23.md)

![Operator workbench](artifacts/recheck-2026-11-23/live/browser/03-proposal.png)

The hosted workbench requires an enrolled account. The local demo below includes fixture accounts for each role. On a held-out set of 160 synthetic cases, the v4 model completed 139 workflows as expected. The evaluation report includes all 21 failures. [Inspect the case results](artifacts/v4/blind-final/workflow-evaluation.html).

## Run on Windows

Prerequisites: Python 3.12, PostgreSQL 17 command-line tools, and uv. The verified environment used Python 3.12.14, PostgreSQL 17.12 and uv 0.11.25. The lockfile fixes library versions. Setup downloads pinned public source files; the running fixture demo needs no paid provider or external merchant account.

```powershell
.\scripts\local.ps1 setup
uv sync --frozen --group dev
.venv\Scripts\python.exe scripts/populate_demo.py
.\scripts\local.ps1 run
```

Open **http://127.0.0.1:8000**. Start `.\scripts\local.ps1 worker` in another terminal for queued evaluations. The bootstrap creates its own loopback-only cluster at `.runtime/postgres`, port 55439, with separate serving, test and evaluation databases. It generates ignored local secrets; no existing user database is used.

If PostgreSQL is installed elsewhere, set `PG_BIN` to its `bin` directory. API reference is at `/docs`; readiness is `/health/ready`. The fixture clock is fixed to **2026-11-23 12:00 UTC** so cancellation deadlines remain reproducible.

## Inspect the main workflow

1. Select **Alpha · Operator**. Open the pending cancellation example, inspect Policy evidence and Execution trace. Or create a case with “Please cancel my order.” and order reference `A-100`.
2. The result stops at **Awaiting approval**. Switch to **Alpha · Approver**, inspect the same proposal and approve it. One approval, one order version change and one action receipt commit together.
3. Ask “Where is my order?” for `A-101` to inspect an authorized tracking answer. Ask for a refund or a human agent to inspect escalation. The preloaded failed case demonstrates a preserved provider-timeout trace and retry.
4. Switch to **Beta · Operator** to inspect the separate organization. Alpha's objects are unavailable through direct API reads as well as the inbox.
5. Select **Alpha · Evaluator** to queue the same fixture set for retained releases. The worker runs in a different database and preserves the inbox.

For a case awaiting information, attach an order reference to the same case, then explicitly resolve again. The customer and release stay pinned; the new reference does not establish ownership. An approver can decline a pending proposal with a fixed reason, producing an escalation and immutable decision trace without executing the cancellation. Both paths require the expected case version and idempotency key. See [v0.2 hardening](docs/HARDENING.md).

These signed local fixture identities are disabled outside `APP_ENV=local`. The hosted app uses Neon Auth and registered server-side memberships. See [production setup](docs/PRODUCTION.md).

## Investigate the A-100 cancellation

In the seeded local workbench, select **Alpha · Operator** and open the pending A-100 cancellation. Select **Order investigation**, then **Can this order be cancelled?** and **Which policy clause applies?** At the fixture clock, version 1 is pending and inside the cancellation window. The follow-up shows the published policy text. The case still needs an approver to execute the cancellation.

The default **Local reference** mode reads the case, order and release-pinned policy from PostgreSQL. It works without a Snowflake account. The two questions use a signed continuation tied to the operator, case and order revision. Start a new investigation if the evidence changes.

The portfolio demo runs entirely on local PostgreSQL and continues working after a Snowflake trial expires. A separate identity check can authenticate the dedicated Snowflake reader without selecting a warehouse. The repository also contains an optional managed Cortex design for a funded account. See the [Snowflake connection guide](infra/snowflake/README.md).

With the seeded local API running and Google Chrome installed, run these from the repository root:

```powershell
npm ci
npm run test:investigation -- --live
.venv\Scripts\python.exe infra/snowflake/stage.py check
.venv\Scripts\python.exe infra/snowflake/replay.py
```

The browser check opens the real case and sends both questions. The replay checks the two staging loads against the original PostgreSQL fixture. Run both before approving A-100 in that database.

## Reproduce checks and model results

```powershell
.\scripts\local.ps1 test
.\scripts\local.ps1 evaluate
.venv\Scripts\python.exe scripts/evaluate.py --dataset v4-blind-v1 --mode live_model --release-id 84f8a907-04de-5257-af61-98f317392d01 --output artifacts/v4/blind-final
.venv\Scripts\python.exe scripts/evaluate_retrieval_v2.py
.\scripts\local.ps1 backup-check
```

The independent workflow evaluation exits nonzero when any expected outcome fails; its current conservative routing failures are retained in the report. Deterministic invariants and trained-model quality are scored separately. Unknown provider cost and human citation-support review remain unavailable.

The trained artifacts and pinned MiniLM weights are included. Validate them with `python scripts/train_all.py`. `python scripts/train_all.py --rebuild` reproduces all training stages using grouped Bitext splits and the frozen domain-development families; it does not fit final evaluation cases. New bytes never overwrite an immutable named artifact. See [dataset provenance and leakage boundaries](docs/DATASET_CARD.md).

To record the browser journey, provision a new disposable fixture database with pending `A-100`, point the API and worker at it, and run:

```powershell
npm ci
npm run test:browser
npm run test:oidc
npm run test:ui-races
npm run test:features
npm run test:auth-callback
node scripts/operator-followup-check.mjs
npm run test:accessibility
```

Keep both the API and worker running for this check. The browser suite uses installed Google Chrome in an isolated headless session and writes screenshots, a WebM recording and JSON results under `artifacts/browser`. It checks tracking, evidence, trace, proposal, approval, handoff, release/evaluation screens, tenant switching and mobile overflow. It changes its disposable fixture order. Preserve any existing workspace database and use a fresh fixture database when repeating the cancellation journey.

## Docker

```text
python scripts/docker_env.py
docker compose --env-file .env.docker up --build -d
```

Compose includes API, worker, private PostgreSQL, one-shot migrations and durable named volumes. Only the API is published, on loopback. Generated `.env.docker` secrets are ignored. The earlier private Linux Docker startup smoke remains historical evidence in `artifacts/checks/linux-docker-smoke.json`; it is distinct from the current managed Vercel/Neon deployment. The public repository now runs free [GitHub Actions](https://github.com/nirajmohabey/resolvelab/actions), including Linux backend and container/browser jobs. An application test result does not audit the container or host operating system.

## Critical paths

| Area | Implementation / evidence |
|---|---|
| Atomic proposal approval and idempotency | `src/resolvelab/service.py`; `tests/test_security_and_transactions.py` |
| Neon Auth/OIDC, server-side membership and RLS | `neon_auth.py`, `auth.py`, `config.py`, `db.py`, security migrations |
| Immutable release pinning | `load_pinned_router`, `tests/test_pinned_artifacts.py`, `scripts/rollback.py` |
| Training and leakage checks | `scripts/train*.py`, `artifacts/*manifest*.json`, split membership |
| Release-pinned filtered retrieval | `src/resolvelab/retrieval.py`, `artifacts/retrieval-v2/report.json` |
| Evaluation and recoverable jobs | `queue_jobs.py`, `queue_worker.py`, `evaluate.py`, `worker.py`, serverless jobs migration |
| Recovery and operations | [Runbook](docs/RUNBOOK.md), `scripts/backup_check.py` |

[Architecture and decisions](docs/ARCHITECTURE.md) · [Data dictionary](docs/DATA_DICTIONARY.md) · [Model card](docs/MODEL_CARD.md) · [Dataset card](docs/DATASET_CARD.md) · [Third-party attribution](NOTICE.md)

[Release checks and limits](docs/CHECKS.md) · [Two-minute walkthrough](docs/DEMO.md) · [Case study](docs/CASE_STUDY.md)

For optional hidden background processes on Windows, use `scripts/background.ps1 start` and `scripts/background.ps1 stop`. PostgreSQL is managed separately. The model rollback verification command is `python scripts/verify_rollback.py`; it restores the original active pointer when finished. A full training rebuild may produce different serialized bytes despite identical metrics; promote those bytes under a new model version or use a disposable fixture reset rather than replacing an existing release.

The optional OpenAI Responses adapter is implemented and mock-tested, but has not been measured with a paid provider. It is deliberately restricted to the canonical supported answer; noncanonical drafts fail closed. Hosted authentication is real; retailer operations remain synthetic and do not execute real merchant orders, refunds or payments. Free-plan quotas, cold starts and provider availability remain operating limits. No uptime SLA, production capacity result or zero-vulnerability guarantee is claimed. MIT covers application source; dataset and model assets retain their original licenses.

[Simulated customer acceptance and handoff](docs/CUSTOMER_DELIVERY.md) · [Production deployment](docs/PRODUCTION.md) · [Dependency audit](artifacts/security/README.md)

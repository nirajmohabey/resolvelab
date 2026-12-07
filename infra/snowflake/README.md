# ResolveLab on Snowflake

The staging agent answers two questions about the synthetic cancellation case AI-E02. At 12:00 UTC on 23 November 2026, order A-100 was pending at version 1 and its deadline was 12:20 UTC. The customer could request a proposal. An approver still had to approve that exact proposal against the current order version.

ResolveLab keeps its case, tenant access checks, approval and action history in PostgreSQL. The staged agent reads a frozen projection of that one order and the eligibility and approval clauses in `alpha-cancel-v1`. The source projection excludes customer identifiers, other orders, other tenants and adversarial evaluation material. It is loaded manually. A change to the projected fixture requires review of its SHA-256 digest in `stage.py`.

## Run without a Snowflake account

From the repository root, with the project virtual environment active:

```sh
python infra/snowflake/stage.py check
python -m unittest discover -s infra/snowflake -p "test_*.py"
```

After the local PostgreSQL application is seeded, run the reconciliation:

```sh
python infra/snowflake/replay.py
```

The replay reads A-100 and the support-visible, published PostgreSQL passages under Alpha's tenant context. It runs the same two SQL `MERGE` statements twice against temporary PostgreSQL tables, checks the stored values and row counts, then rolls back. The expected result is one order revision and two matching passages. A locally modified or already-cancelled order fails this comparison. Use a freshly seeded demo database for this check.

The unit tests exercise the release check against synthetic provider responses, including a wrong deadline, missing tool calls, a mismatched thread and an answer unsupported by retrieved text. Snowflake must execute the semantic view, Search service and managed agent before a hosted run can be claimed.

## Verify a reader connection without warehouse compute

Keep `RESOLVELAB_INVESTIGATION_MODE=reference` for the local portfolio. The browser and CI exercise both case turns without calling Snowflake. A separate connection check signs in as `RESOLVELAB_A100_APP` and verifies its default role `RESOLVELAB_A100_READER`, organization and account using Snowflake context functions. It sends no warehouse name and reads no tables. A reader configured for this purpose needs no warehouse grant or default warehouse.

For key-pair authentication, register the RSA public key on the service user. Set `RESOLVELAB_SNOWFLAKE_ACCOUNT` to the organization-account identifier, `RESOLVELAB_SNOWFLAKE_HOST` to its matching bare hostname, `RESOLVELAB_SNOWFLAKE_USER` to the dedicated username, and `RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_FILE` to the private PEM path. Keep the private key in a user-restricted directory outside source control. An encrypted key can use `RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`. Run `python scripts/check_snowflake_identity.py` in the project environment. The printed statement ID can be verified in Snowsight Query History.

The optional manual GitHub workflow **Snowflake reader identity** can run the same check using an existing reader PAT in the `snowflake-staging` environment. The local demo and ordinary acceptance checks require no GitHub or Snowflake credentials.

## Optional billable staging deployment

This design is outside the card-free portfolio setup. It creates billable resources in a dedicated account where Cortex Agents, Cortex Analyst and Cortex Search are enabled. Self-service trials disable AI by default and expire when the time or credit limit is reached. [Trial account terms and limitations](https://docs.snowflake.com/en/user-guide/admin-trial-account) · [Cortex Agents setup](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-setup)

1. An account administrator prepares the dedicated objects below once. Use fresh names as written. `RESOLVELAB_STAGE.A100` must be unused. Create a separate deployment identity and a service user whose only assigned role and default role are `RESOLVELAB_A100_READER`. Check the service user's effective privileges, including inherited `PUBLIC` and future grants. Scope its PAT to the reader role and follow the account's network and token policies. The application and CI receive only the reader credential.

```sql
-- Execute these administrative grants manually in the staging account.
USE ROLE SECURITYADMIN;
CREATE ROLE RESOLVELAB_A100_OWNER;
CREATE ROLE RESOLVELAB_A100_READER;

USE ROLE SYSADMIN;
CREATE DATABASE RESOLVELAB_STAGE;
CREATE WAREHOUSE RESOLVELAB_STAGE_WH
  WAREHOUSE_SIZE = XSMALL AUTO_SUSPEND = 60 AUTO_RESUME = TRUE
  INITIALLY_SUSPENDED = TRUE STATEMENT_TIMEOUT_IN_SECONDS = 120;
GRANT USAGE, CREATE SCHEMA ON DATABASE RESOLVELAB_STAGE TO ROLE RESOLVELAB_A100_OWNER;
GRANT USAGE ON DATABASE RESOLVELAB_STAGE TO ROLE RESOLVELAB_A100_READER;
GRANT USAGE ON WAREHOUSE RESOLVELAB_STAGE_WH TO ROLE RESOLVELAB_A100_OWNER;
GRANT USAGE ON WAREHOUSE RESOLVELAB_STAGE_WH TO ROLE RESOLVELAB_A100_READER;

USE ROLE ACCOUNTADMIN;
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_EMBED_USER TO ROLE RESOLVELAB_A100_OWNER;
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_AGENT_USER TO ROLE RESOLVELAB_A100_OWNER;
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_AGENT_USER TO ROLE RESOLVELAB_A100_READER;
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_ANALYST_USER TO ROLE RESOLVELAB_A100_READER;
```

2. Assign the owner role to the deployment identity and the reader role to the service user. Configure separate Snowflake CLI connections named `resolvelab_owner` and `resolvelab_reader`. For PAT authentication, set `account`, `user`, `authenticator = "PROGRAMMATIC_ACCESS_TOKEN"` and `token_file_path` in the reader profile. Store the token file outside the checkout and restrict it to the service user. [Snowflake CLI connection configuration](https://docs.snowflake.com/en/developer-guide/snowflake-cli/connecting/configure-connections)

3. Render and inspect the SQL before running it. The examples write to the system temporary directory on Linux. On Windows, supply your own temporary file path.

```sh
python infra/snowflake/stage.py render setup --out /tmp/resolvelab-setup.sql
snow sql --connection resolvelab_owner -f /tmp/resolvelab-setup.sql
```

The setup creates tables, the latest-version `ORDER_FACTS` view, the `ORDER_SEMANTICS` semantic view, a Search service that indexes the two clauses, and the `CANCELLATION_INVESTIGATOR` agent. The agent has one Cortex Analyst tool and one Cortex Search tool. The reader receives explicit usage and select grants on these objects. Search runs with owner privileges, so the source query itself restricts the indexed passage IDs. [Cortex Search access](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-search/query-cortex-search-service), [CREATE AGENT](https://docs.snowflake.com/en/sql-reference/sql/create-agent)

Snowflake DDL commits each object separately. If setup stops, inspect the existing objects and continue from the failing statement as the owner. After setup, replay the insert-only seed serially when needed. One operator at a time avoids concurrent inserts into Snowflake standard tables, whose primary keys are informational.

```sh
python infra/snowflake/stage.py render seed --out /tmp/resolvelab-seed.sql
snow sql --connection resolvelab_owner -f /tmp/resolvelab-seed.sql
snow sql --connection resolvelab_reader -f infra/snowflake/reference.sql
python infra/snowflake/stage.py live --connection resolvelab_reader
```

The live check reads the reference row first. It sends the two prompts using Snowflake's SQL agent API, linking the follow-up to the first assistant message. It requires successful tool results, exact order facts, affirmative proposal eligibility, human approval and both policy quotes and passage IDs in the second answer and its retrieval evidence. A missing result, warning or mismatch yields a nonzero exit. Successful JSON includes both run IDs, tool names and elapsed time. The separate case API uses the REST agent endpoint with the same restricted reader and a case-specific continuation. [Snowflake SQL agent interface](https://docs.snowflake.com/en/sql-reference/functions/data_agent_run-snowflake-cortex)

The managed SQL and REST tests are standalone commands for separately funded deployments. The manual GitHub workflow runs the identity check only. Its optional environment uses variables `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_HOST` and the reader-scoped secret `SNOWFLAKE_PAT`.

To use the managed agent from the case screen, set `RESOLVELAB_INVESTIGATION_MODE=snowflake` on the API. Give that process the bare account hostname in `RESOLVELAB_SNOWFLAKE_HOST`, the reader token in `RESOLVELAB_SNOWFLAKE_PAT`, and an independently generated random secret of at least 32 characters in `RESOLVELAB_INVESTIGATION_SIGNING_KEY`. The Compose environment file is shared by other services. Use an API-specific secret or environment override. Run the demo with the seeded A-100 and its fixture clock. A real-time order beyond its deadline will be ineligible for this snapshot comparison.

## Stop spending after the check

The warehouse auto-suspends after 60 idle seconds. The agent budget is 60 seconds and 8,000 tokens per turn, and Analyst queries have a 30-second timeout. Search serving auto-suspends after 30 idle minutes. Indexing is a separate source of cost. After the demonstration, have the Search owner suspend both layers immediately:

```sql
USE ROLE RESOLVELAB_A100_OWNER;
ALTER CORTEX SEARCH SERVICE RESOLVELAB_STAGE.A100.POLICY_SEARCH SUSPEND;
```

The warehouse owner can run `ALTER WAREHOUSE RESOLVELAB_STAGE_WH SUSPEND` if it is running. To use staging again, the Search owner runs `ALTER CORTEX SEARCH SERVICE RESOLVELAB_STAGE.A100.POLICY_SEARCH RESUME`. Apply a resource monitor to the dedicated warehouse if required and track Cortex usage separately. Check the account's agent, Search and warehouse metering when measuring a demonstration. [Search suspend and resume](https://docs.snowflake.com/en/sql-reference/sql/alter-cortex-search), [agent usage history](https://docs.snowflake.com/en/sql-reference/account-usage/cortex_agent_usage_history)

To retire the sandbox, revoke its reader PAT and disable its service identity. Check the inventory and ownership of the named staging schema and warehouse before removing them. Removing the stage discards its indexed policy and stored fixture. Handle conversation and account-usage retention under the account's own policies.

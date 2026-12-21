"""Short-lived reservations across all serving instances, without case content."""
from alembic import op

revision = "0008_provider_capacity"
down_revision = "0007_serverless_jobs"


def upgrade():
    op.execute("""
        CREATE TABLE resolvelab.provider_calls (
            call_id uuid PRIMARY KEY,
            provider text NOT NULL CHECK(provider IN ('openai','snowflake')),
            tenant_id uuid NOT NULL,
            actor_id uuid NOT NULL,
            operation_hash text NOT NULL CHECK(length(operation_hash)=64),
            reserve_cents integer NOT NULL CHECK(reserve_cents>0),
            reserve_tokens integer NOT NULL CHECK(reserve_tokens>0),
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            succeeded boolean
        );
        REVOKE ALL ON resolvelab.provider_calls FROM PUBLIC;

        CREATE FUNCTION resolvelab.reserve_turn(
            id uuid, adapter text, operation text, cents integer, tokens integer,
            max_cents integer, max_tokens integer
        ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,resolvelab,pg_temp AS $$
        DECLARE tenant uuid := resolvelab.current_tenant();
                actor uuid := current_setting('app.actor_id')::uuid;
                recent timestamptz;
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended('provider-intake',0));
            recent := clock_timestamp() - interval '5 minutes';
            DELETE FROM resolvelab.provider_calls WHERE started_at < clock_timestamp() - interval '24 hours';
            -- Each reservation is charged at the full per-turn ceiling, even on
            -- timeout. A worker that dies stops occupying a slot after 5 min.
            IF EXISTS (
                SELECT 1 FROM resolvelab.provider_calls
                WHERE provider=adapter AND started_at>=recent AND operation_hash=operation
                  AND (succeeded IS NULL OR adapter='openai')
            ) OR (SELECT count(*) FROM resolvelab.provider_calls
                  WHERE provider=adapter AND started_at>=recent AND succeeded IS NULL) >= 2
              OR (SELECT count(*) FROM resolvelab.provider_calls
                  WHERE provider=adapter AND started_at>=recent AND succeeded IS FALSE) >= 3
              OR EXISTS (
                SELECT 1 FROM resolvelab.provider_calls
                GROUP BY GROUPING SETS ((), (tenant_id), (tenant_id,actor_id))
                HAVING (grouping(tenant_id)=1 OR tenant_id=tenant)
                   AND (grouping(actor_id)=1 OR actor_id=actor)
                   AND (count(*) >= CASE WHEN grouping(tenant_id)=1 THEN 100
                                          WHEN grouping(actor_id)=1 THEN 50 ELSE 20 END
                        OR coalesce(sum(reserve_cents),0)+cents >
                           CASE WHEN grouping(tenant_id)=1 THEN max_cents
                                WHEN grouping(actor_id)=1 THEN greatest(cents,max_cents/2)
                                ELSE greatest(cents,max_cents/5) END
                        OR coalesce(sum(reserve_tokens),0)+tokens >
                           CASE WHEN grouping(tenant_id)=1 THEN max_tokens
                                WHEN grouping(actor_id)=1 THEN greatest(tokens,max_tokens/2)
                                ELSE greatest(tokens,max_tokens/5) END)
            ) THEN RETURN false; END IF;
            INSERT INTO resolvelab.provider_calls
                (call_id,provider,tenant_id,actor_id,operation_hash,reserve_cents,reserve_tokens)
                VALUES(id,adapter,tenant,actor,operation,cents,tokens);
            RETURN true;
        END $$;
        CREATE FUNCTION resolvelab.finish_turn(id uuid, success boolean)
        RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,resolvelab,pg_temp AS $$
            UPDATE resolvelab.provider_calls SET succeeded=success
            WHERE call_id=id AND succeeded IS NULL AND tenant_id=resolvelab.current_tenant()
              AND actor_id=current_setting('app.actor_id')::uuid
        $$;
        REVOKE ALL ON FUNCTION resolvelab.reserve_turn(uuid,text,text,integer,integer,integer,integer) FROM PUBLIC;
        REVOKE ALL ON FUNCTION resolvelab.finish_turn(uuid,boolean) FROM PUBLIC;
    """)


def downgrade():
    raise RuntimeError("Keep in-flight reservations during a rollback. Retire them after the budget window.")

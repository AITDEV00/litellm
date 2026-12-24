SET LOCAL lock_timeout = '10s';

-- CreateIndex
CREATE INDEX IF NOT EXISTS "LiteLLM_SpendUpdateLedger_committed_at_idx"
    ON "LiteLLM_SpendUpdateLedger" ("committed_at");

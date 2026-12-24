SET LOCAL lock_timeout = '10s';

-- CreateTable
CREATE TABLE IF NOT EXISTS "LiteLLM_SpendUpdateLedger" (
    "batch_id" TEXT NOT NULL,
    "category" TEXT NOT NULL,
    "committed_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "LiteLLM_SpendUpdateLedger_pkey" PRIMARY KEY ("batch_id", "category")
);

-- Nokker — fichiers à télécharger proposés par l'agent (docs/FILE-OFFER.md, outil `file_offer`). Additive, idempotente.
-- Table de contenu de locataire : tenant_id par défaut = app.tenant_id, RLS activée ET forcée, politique `tenant_isolation`. L'effacement du
-- compte (`nokker erase`) la couvre par tenant_id (découverte par information_schema). Contenu en `bytea` : une seule source de vérité, 2 Mo au plus.
CREATE TABLE IF NOT EXISTS nokker_offered_files (
    id          TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL DEFAULT current_setting('app.tenant_id'),
    account_id  TEXT NOT NULL,
    thread_id   TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL,
    media_type  TEXT NOT NULL,
    size        INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    content     BYTEA NOT NULL,
    created_at  DOUBLE PRECISION NOT NULL,
    expires_at  DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS nokker_offered_files_account_idx ON nokker_offered_files (tenant_id, account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS nokker_offered_files_expiry_idx ON nokker_offered_files (tenant_id, expires_at);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = 'nokker_offered_files' AND relrowsecurity AND relforcerowsecurity) THEN
        ALTER TABLE nokker_offered_files ENABLE ROW LEVEL SECURITY;
        ALTER TABLE nokker_offered_files FORCE ROW LEVEL SECURITY;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'nokker_offered_files' AND policyname = 'tenant_isolation') THEN
        CREATE POLICY tenant_isolation ON nokker_offered_files USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
    END IF;
END $$;

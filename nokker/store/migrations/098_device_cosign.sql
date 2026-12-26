-- Nokker — appareil fort ajouté par co-signature ou par récupération différée (docs/APPROVALS.md §3.1ter). Additive,
-- idempotente. Tables d'AUTHENTIFICATION : hors RLS comme `devices` (lues avant de connaître le locataire), isolées par `"user"`.
--
-- `device_events` : journal du compte pour les appareils (cosigned, cosign_refused, recovery_*), essais REFUSÉS compris, avec
-- l'IP. Jamais de signature ni de code.
CREATE TABLE IF NOT EXISTS device_events (
    id         BIGSERIAL PRIMARY KEY,
    "user"     TEXT NOT NULL,
    device_id  TEXT NOT NULL DEFAULT '',
    event      TEXT NOT NULL,
    ip         TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    at         DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_device_events_user ON device_events ("user", at);

-- `device_recoveries` : récupération différée de 24 h (compte sans appareil fort). `state` : pending | cancelled | done.
CREATE TABLE IF NOT EXISTS device_recoveries (
    id             TEXT PRIMARY KEY,
    device_id      TEXT NOT NULL,
    "user"         TEXT NOT NULL,
    created_at     DOUBLE PRECISION NOT NULL,
    effective_at   DOUBLE PRECISION NOT NULL,
    state          TEXT NOT NULL DEFAULT 'pending',
    ip             TEXT NOT NULL DEFAULT '',
    cancel_sha256  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_device_recoveries_user ON device_recoveries ("user", state);

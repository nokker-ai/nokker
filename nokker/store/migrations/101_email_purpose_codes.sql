-- Nokker — codes e-mail à USAGE précis (récupération d'un appareil fort, docs/APPROVALS.md §3.1ter). Additive, idempotente. Le code de
-- connexion vit dans `auth_email_codes` (une ligne par compte, clé étrangère vers accounts) ; la clé « recovery:<compte> » n'y tenait pas
-- (ForeignKeyViolation en prod, 06.12 : le mail de récupération ne partait pas). Table dédiée : (compte, usage). Hors RLS comme sa
-- voisine (lue avant de connaître le locataire, seulement par nokker/onboarding/emailcode.py). 10 minutes, usage unique, 5 essais.
CREATE TABLE IF NOT EXISTS auth_email_purpose_codes (
    account_id   TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    purpose      TEXT NOT NULL,
    code_sha256  TEXT NOT NULL,
    expires_at   TIMESTAMPTZ NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, purpose)
);

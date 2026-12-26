-- Nokker — pierre tombale de la mémoire (nokker/memory/tombstones.py, docs/MEMORY-TENANCY.md §10.5) : une note effacée
-- par la personne ne revient jamais, même après un redémarrage du noyau. Additive et idempotente, rejouée à chaque
-- démarrage ; chaque étape vérifie l'état avant d'agir.
--
-- Une ligne par effacement, PAR COMPTE ET PAR LOCATAIRE : l'empreinte HMAC (clé propre au locataire) du nom et du
-- contenu NORMALISÉS de la note effacée ; ni nom ni contenu en clair. Les deux à NULL et `general` : effacement général
-- du compte (suppression approuvée, `nokker erase`). Une écriture explicite de la personne lève l'enterrement d'un nom
-- ou d'un contenu (colonne remise à NULL) ; la date et la génération restent.
--
-- RLS activée ET forcée, politique `tenant_isolation` sur le locataire (les lignes ne portent que des empreintes ; le
-- noyau relit les effacements d'un locataire entier, `nokker/core/erasures.py`). La table part avec le locataire :
-- `nokker erase` la vide par `tenant_id`, et `ON DELETE CASCADE` sur `tenants` emporte ce qui resterait — le compte a
-- alors cessé d'exister, plus rien ne s'écrit pour lui.

CREATE TABLE IF NOT EXISTS nokker_memory_tombstones (
    id            bigserial PRIMARY KEY,
    tenant_id     text NOT NULL DEFAULT current_setting('app.tenant_id') REFERENCES tenants (id) ON DELETE CASCADE,
    account_id    text NOT NULL,
    name_hmac     text,                       -- HMAC du nom normalisé ; NULL : général ou enterrement levé
    content_hmac  text,                       -- HMAC du contenu normalisé ; idem
    general       boolean NOT NULL DEFAULT false,
    erased_at     double precision NOT NULL,  -- date de l'effacement (secondes)
    generation    bigint NOT NULL             -- génération d'effacement (nanosecondes, nokker/core/erasures.py)
);
CREATE INDEX IF NOT EXISTS nokker_memory_tombstones_name
    ON nokker_memory_tombstones (tenant_id, account_id, name_hmac) WHERE name_hmac IS NOT NULL;
CREATE INDEX IF NOT EXISTS nokker_memory_tombstones_content
    ON nokker_memory_tombstones (tenant_id, account_id, content_hmac) WHERE content_hmac IS NOT NULL;
CREATE INDEX IF NOT EXISTS nokker_memory_tombstones_gen ON nokker_memory_tombstones (tenant_id, account_id, generation);

DO $$
BEGIN
    IF NOT (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
            WHERE oid = 'nokker_memory_tombstones'::regclass) THEN
        ALTER TABLE nokker_memory_tombstones ENABLE ROW LEVEL SECURITY;
        ALTER TABLE nokker_memory_tombstones FORCE ROW LEVEL SECURITY;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = current_schema()
                   AND tablename = 'nokker_memory_tombstones' AND policyname = 'tenant_isolation') THEN
        CREATE POLICY tenant_isolation ON nokker_memory_tombstones
            USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
    END IF;
END
$$;

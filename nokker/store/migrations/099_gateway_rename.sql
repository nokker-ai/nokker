-- Nokker — nom de passerelle choisi et renommable (docs/GATEWAY.md §4.1). Additive, idempotente. `lokkal_machines` reste sous sa
-- politique de clé (058) : le journal des renommages est une colonne de la machine, pas une table de plus.
--
-- `renames` : [{at, old, new, ip}] (les plus récents en dernier) ; limite de 5 par jour et par compte, et `name_is_default` (aucun
-- renommage = nom donné au lien). Unicité de l'HÔTE : un renommage concurrent ne peut pas prendre un nom déjà pris. Cet index partiel (non révoquées) est
-- REDONDANT : la contrainte pleine `host UNIQUE` de 014 reste, et c'est voulu (décision du 06.12 : un nom révoqué n'est jamais réattribué). Créé seulement s'il n'y a aucun doublon vivant (un doublon ne casse pas le démarrage).
ALTER TABLE lokkal_machines ADD COLUMN IF NOT EXISTS renames JSONB NOT NULL DEFAULT '[]'::jsonb;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM (SELECT host FROM lokkal_machines WHERE revoked_at IS NULL GROUP BY host HAVING count(*) > 1) d) THEN
        CREATE UNIQUE INDEX IF NOT EXISTS lokkal_machines_host_live ON lokkal_machines (host) WHERE revoked_at IS NULL;
    END IF;
END $$;

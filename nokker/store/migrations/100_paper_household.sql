-- Nokker — papiers partagés au foyer (docs/HOUSEHOLD-PAPER.md §10). Additive, idempotente.
-- Un papier PERSONNEL reste dans le locataire de son auteur ; `audience = 'household'` + `household_id` disent qu'il est partagé au foyer.
-- Aucune politique de lecture croisée : la salle lit tour par tour, locataire par locataire, sous la RLS de l'AUTEUR (la politique
-- `tenant_isolation` de 055 reste la seule). Effacer le compte de l'auteur efface ses lignes (tenant_id) : plus rien de lisible pour le foyer.
ALTER TABLE paper_documents ADD COLUMN IF NOT EXISTS audience TEXT NOT NULL DEFAULT 'private';
ALTER TABLE paper_documents ADD COLUMN IF NOT EXISTS household_id TEXT;
CREATE INDEX IF NOT EXISTS paper_documents_household_idx ON paper_documents (tenant_id, household_id) WHERE audience = 'household';

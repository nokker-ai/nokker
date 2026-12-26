-- Nokker — retour d'OAuth vers l'écran qui l'a lancé (docs/GUIDE.md §10, « Premiers pas »). Additive, idempotente.
-- `return_to` : code d'écran d'une liste fermée (`connectors/oauth.py::RETURNS`), vide par défaut = comportement d'avant.
ALTER TABLE oauth_flows ADD COLUMN IF NOT EXISTS return_to TEXT NOT NULL DEFAULT '';

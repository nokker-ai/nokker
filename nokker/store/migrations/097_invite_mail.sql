-- Nokker — mail d'invitation au foyer (QA 06.12 : l'invitation ne prévenait personne). Additive et idempotente.
-- `team_invites.mail_state` : "" (aucun envoi tenté) | sent | failed ; `mail_at` : dernier essai ; `mail_error` : code court ;
-- `mail_count` : essais, renvois compris (plafond côté service). Le payeur voit l'état et peut renvoyer.
ALTER TABLE team_invites ADD COLUMN IF NOT EXISTS mail_state TEXT NOT NULL DEFAULT '';
ALTER TABLE team_invites ADD COLUMN IF NOT EXISTS mail_at DOUBLE PRECISION;
ALTER TABLE team_invites ADD COLUMN IF NOT EXISTS mail_error TEXT NOT NULL DEFAULT '';
ALTER TABLE team_invites ADD COLUMN IF NOT EXISTS mail_count INTEGER NOT NULL DEFAULT 0;

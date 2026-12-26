-- `accounts.notify_turn_done` : interrupteur « notifications de fin de session : oui/non » de la personne
-- (`GET|PUT /v1/me/notifications`, docs/NOTIFY-RULES.md). Défaut vrai : un compte existant continue de les recevoir.
-- Ne touche ni awaiting_approval ni agent_failed, jamais coupés par ce réglage. Idempotente.
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS notify_turn_done BOOLEAN NOT NULL DEFAULT TRUE;

-- Nokker — compteurs de comptes DISTINCTS par jour (nokker/tenancy/usage_stats.py) : combien de comptes ont été refusés par
-- chaque règle de plafond, combien ont passé 80 % d'un plafond. NOMBRES seulement : la colonne `who` est une empreinte HMAC
-- salée et tronquée du compte (jamais l'identifiant), gardée le temps de compter « distinct » ; les lignes de plus de 2 jours
-- sont purgées. Additive et idempotente, rejouée à chaque démarrage. Hors RLS (exception DÉCLARÉE, docs/TENANCY.md §4) : aucune colonne de locataire, écrit seulement par le noyau, lu seulement en agrégat ;
-- droits restreints en bas. `who` relie pourtant à un compte (HMAC dont le sel est dans la même base) : l'effacement du compte supprime ses lignes
-- (nokker/admin/erase.py).

CREATE TABLE IF NOT EXISTS usage_distinct (
    day    DATE NOT NULL,
    event  TEXT NOT NULL,
    who    TEXT NOT NULL,
    PRIMARY KEY (day, event, who)
);

-- Sel de l'empreinte `who` : CRÉÉ ici (32 octets aléatoires, une seule ligne, jamais remplacé au rejeu), lu au démarrage par le noyau,
-- jamais affiché ni journalisé. La base porte déjà les comptes en clair ailleurs : le sel gardé avec elle ne fait rien perdre. Table à part,
-- hors RLS. `NOKKER_USAGE_SALT` reste une surcharge facultative.
CREATE TABLE IF NOT EXISTS usage_salt (
    id   INTEGER PRIMARY KEY CHECK (id = 1),
    salt BYTEA NOT NULL
);
INSERT INTO usage_salt (id, salt)
    VALUES (1, decode(replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', ''), 'hex'))
    ON CONFLICT (id) DO NOTHING;

-- Droits restreints du rôle applicatif (le GRANT global de roles.sql lui donne tout sur les tables futures) : il écrit et lit l'agrégat
-- (INSERT, SELECT, purge DELETE), jamais d'UPDATE ; le sel : lecture seule.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nokker_app') THEN
        REVOKE ALL ON usage_distinct, usage_salt FROM nokker_app;
        GRANT SELECT, INSERT, DELETE ON usage_distinct TO nokker_app;
        GRANT SELECT ON usage_salt TO nokker_app;
    END IF;
END
$$;

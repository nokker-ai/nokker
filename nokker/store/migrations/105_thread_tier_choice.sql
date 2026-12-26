-- Nokker — palier choisi par fil : Auto / Ship / Deep (docs/THREAD-TIER.md). Additive, idempotente, rejouée à chaque démarrage.
-- `nokker_threads.tier_choice` : NULL = Auto (routage habituel, tous les fils d'avant), 'ship' ou 'deep' = palier imposé au fil.
-- La table est créée par `nokker/threads/migrations/0001_threads.sql`, parfois APRÈS ce fichier (base neuve : les migrations des
-- piliers passent d'abord, mais `PgThreads` rejoue aussi ce fichier) : la colonne n'est posée que si la table existe.
DO $$
BEGIN
    IF to_regclass('nokker_threads') IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'nokker_threads'::regclass
                       AND attname = 'tier_choice' AND NOT attisdropped) THEN
        ALTER TABLE nokker_threads ADD COLUMN tier_choice TEXT;
    END IF;
END
$$;

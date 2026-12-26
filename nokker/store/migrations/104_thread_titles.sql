-- Titres automatiques de fil et épinglage (docs/CLIENT-API.md §Fils). Additive, idempotente, sans verrou une fois posée.
-- `title_auto` : le fil est né sans nom ou « à la volée » (48 premiers caractères) ; faux dès qu'une personne le nomme ou le
-- renomme. `pinned` : fil épinglé par son propriétaire. Les fils existants restent à faux. Appliquée par apply_migrations
-- (après les piliers) ET par `nokker/threads/pg.py` : la table `nokker_threads` peut ne pas encore exister au premier passage.
DO $$
BEGIN
    IF to_regclass('nokker_threads') IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'nokker_threads'::regclass
                       AND attname = 'title_auto' AND NOT attisdropped) THEN
            ALTER TABLE nokker_threads ADD COLUMN title_auto BOOLEAN NOT NULL DEFAULT false;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'nokker_threads'::regclass
                       AND attname = 'pinned' AND NOT attisdropped) THEN
            ALTER TABLE nokker_threads ADD COLUMN pinned BOOLEAN NOT NULL DEFAULT false;
        END IF;
    END IF;
END
$$;

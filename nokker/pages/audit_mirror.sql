-- Comptage, en LECTURE SEULE et en NOMBRES SEULEMENT, des copies miroir de pages qui portent un script (variante B : les pages sont
-- servies sans script). Pendant, côté nokker.ai, de `python -m nokker.pages.audit` (qui compte sur une MACHINE).
--
-- À JOUER d'abord sur une COPIE de la base (NDyGen), jamais sur la base de production sans ordre. Lecture seule : la transaction est
-- `READ ONLY` et se termine par ROLLBACK ; aucune colonne d'identité (machine_id, page_id, tenant_id, title, sha256) n'est sélectionnée,
-- ni aucun morceau de contenu : la seule sortie est UNE ligne de nombres, tous comptes confondus, sans détail par compte ni par machine.
--
-- `lokkal_mirror_pages` est sous RLS FORCÉE (033) : un rôle ordinaire ne verrait que le compte posé par `app.tenant_id`. Un comptage
-- complet demande un rôle qui contourne la RLS (propriétaire de la COPIE) ; ne JAMAIS poser `app.tenant_id` pour le contourner.
--
-- Les motifs sont une BORNE HAUTE du filtre du noyau (`nokker/pages/sanitize.py`, qui lit le HTML avec `html.parser`) : un
-- `<script` ou un `on…=` écrit dans un commentaire ou un texte est compté ici, pas là-bas. `encode(html, 'escape')` ne lève jamais
-- sur un octet invalide (contrairement à `convert_from`). « publiques » = copies qui portent une publication (`public_sha256`).
BEGIN READ ONLY;
SET LOCAL statement_timeout = '120s';

WITH t AS (
    SELECT public_sha256 IS NOT NULL AS is_public,
           encode(html, 'escape') AS h
    FROM lokkal_mirror_pages
), f AS (
    SELECT is_public,
           h ~* '<script' OR h ~* '[[:space:]"''/]on[a-z]+[[:space:]]*=' AS has_script,
           h ~* '<(form|input|button|select|textarea)[[:space:]/>]' AS has_form,
           h ~* '<(iframe|frame|frameset|object|embed|portal|fencedframe|svg|math|video|audio|canvas|applet)[[:space:]/>]' AS has_embed
    FROM t
)
SELECT count(*)                                        AS copies,
       count(*) FILTER (WHERE has_script)              AS with_script,
       count(*) FILTER (WHERE has_form)                AS with_form,
       count(*) FILTER (WHERE has_embed)               AS with_embed,
       count(*) FILTER (WHERE is_public)               AS public_copies,
       count(*) FILTER (WHERE is_public AND has_script) AS public_with_script,
       count(*) FILTER (WHERE is_public AND has_form)   AS public_with_form,
       count(*) FILTER (WHERE is_public AND has_embed)  AS public_with_embed
FROM f;

ROLLBACK;

-- Schéma de la gateway, appliqué à chaque démarrage (idempotent).
-- L'extension pgvector est installée par l'administrateur (Job intake-db-init) ; si elle existe
-- déjà, cette ligne ne fait rien et ne demande aucun droit particulier.
CREATE EXTENSION IF NOT EXISTS vector;
-- Les dossiers et les résumés restent en JSON : ils sont validés par le code avant d'arriver ici.

CREATE TABLE IF NOT EXISTS intake_cases (
    case_id    text PRIMARY KEY,
    data       jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Un créneau ne peut être pris qu'une fois, et un numéro n'a qu'un rendez-vous à la fois
-- (une nouvelle réservation du même numéro déplace l'ancienne).
CREATE TABLE IF NOT EXISTS consultations (
    slot        timestamptz PRIMARY KEY,
    caller_name text NOT NULL,
    phone_key   text NOT NULL UNIQUE,
    booked_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);
-- Les numéros sont désormais rangés en E.164 (« +15551234567 », voir telephone.py). Les
-- rendez-vous pris avant gardaient « 15551234567 » ou « 5551234567 » : on les convertit,
-- sauf si la forme E.164 existe déjà (cette ligne-là reste lisible par le tableau de bord).
UPDATE consultations c SET phone_key = '+1' || c.phone_key
WHERE c.phone_key ~ '^[2-9][0-9]{9}$'
  AND NOT EXISTS (SELECT 1 FROM consultations d WHERE d.phone_key = '+1' || c.phone_key);
UPDATE consultations c SET phone_key = '+' || c.phone_key
WHERE c.phone_key ~ '^1[2-9][0-9]{9}$'
  AND NOT EXISTS (SELECT 1 FROM consultations d WHERE d.phone_key = '+' || c.phone_key);
-- Ce qui reste sous l'ancienne forme a un double en E.164 (le même appelant, réservé deux fois) :
-- on garde la réservation en E.164, la plus récente.
DELETE FROM consultations c
WHERE (c.phone_key ~ '^[2-9][0-9]{9}$' AND EXISTS (SELECT 1 FROM consultations d WHERE d.phone_key = '+1' || c.phone_key))
   OR (c.phone_key ~ '^1[2-9][0-9]{9}$' AND EXISTS (SELECT 1 FROM consultations d WHERE d.phone_key = '+' || c.phone_key));

-- Suivi d'un dossier par le cabinet (tableau de bord) : étape et avocat chargé.
-- Une ligne n'existe qu'une fois le dossier touché ; sans elle, le dossier est « new ».
CREATE TABLE IF NOT EXISTS case_followup (
    case_id    text PRIMARY KEY REFERENCES intake_cases ON DELETE CASCADE,
    status     text NOT NULL DEFAULT 'new'
               CHECK (status IN ('new', 'contacted', 'consult_booked', 'retained', 'declined')),
    assignee   text,
    -- Vérification de conflit d'intérêts : un avocat n'accepte un dossier que « clear ».
    conflict_check text NOT NULL DEFAULT 'pending' CHECK (conflict_check IN ('pending', 'clear', 'conflict')),
    -- Lettre de non-représentation (dossier refusé) : protège le cabinet si la prescription court.
    letter_sent_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
-- Colonnes ajoutées après la première version de la table (bases déjà créées).
ALTER TABLE case_followup ADD COLUMN IF NOT EXISTS conflict_check text NOT NULL DEFAULT 'pending';
ALTER TABLE case_followup ADD COLUMN IF NOT EXISTS letter_sent_at timestamptz;
-- Journal d'un dossier : notes de l'équipe et changements (étape, avocat, rendez-vous).
CREATE TABLE IF NOT EXISTS case_notes (
    note_id    bigserial PRIMARY KEY,
    case_id    text NOT NULL REFERENCES intake_cases ON DELETE CASCADE,
    kind       text NOT NULL CHECK (kind IN ('note', 'event')),
    author     text NOT NULL,
    role       text NOT NULL CHECK (role IN ('attorney', 'staff')),
    body       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS case_notes_case ON case_notes (case_id, created_at);
-- Retrouver le dossier d'un appel (résumé, enregistrement en double par l'agent).
CREATE INDEX IF NOT EXISTS intake_cases_call ON intake_cases ((data->>'call_id'));

-- Un rendez-vous appartient à un dossier (case_id), ou à un numéro tant que l'appel n'a pas
-- encore de dossier. Avant, un numéro n'avait qu'un rendez-vous : deux personnes d'une famille
-- ne pouvaient pas réserver chacune, et corriger un numéro déplaçait le rendez-vous d'un autre.
ALTER TABLE consultations ADD COLUMN IF NOT EXISTS case_id text REFERENCES intake_cases ON DELETE CASCADE;
ALTER TABLE consultations DROP CONSTRAINT IF EXISTS consultations_phone_key_key;
CREATE UNIQUE INDEX IF NOT EXISTS consultations_par_dossier ON consultations (case_id) WHERE case_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS consultations_par_numero ON consultations (phone_key) WHERE case_id IS NULL;
-- Rendez-vous d'avant : rattachés au dossier le plus récent de ce numéro, s'il n'en a pas déjà un.
UPDATE consultations c SET case_id = m.case_id
FROM (
    SELECT DISTINCT ON (k.slot) k.slot, i.case_id
    FROM consultations k JOIN intake_cases i ON i.data->>'phone' = k.phone_key
    WHERE k.case_id IS NULL AND NOT EXISTS (SELECT 1 FROM consultations x WHERE x.case_id = i.case_id)
    ORDER BY k.slot, i.created_at DESC
) m
WHERE c.slot = m.slot;

-- Contraintes des tables créées avant qu'elles n'existent (CREATE TABLE IF NOT EXISTS ne touche
-- pas une table existante) : appliquées aux nouvelles écritures (NOT VALID ne relit pas l'existant).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'case_followup_status_check') THEN
        ALTER TABLE case_followup ADD CONSTRAINT case_followup_status_check
            CHECK (status IN ('new', 'contacted', 'consult_booked', 'retained', 'declined')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'case_followup_conflict_check_check') THEN
        ALTER TABLE case_followup ADD CONSTRAINT case_followup_conflict_check_check
            CHECK (conflict_check IN ('pending', 'clear', 'conflict')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'case_notes_kind_check') THEN
        ALTER TABLE case_notes ADD CONSTRAINT case_notes_kind_check CHECK (kind IN ('note', 'event')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'case_notes_role_check') THEN
        ALTER TABLE case_notes ADD CONSTRAINT case_notes_role_check CHECK (role IN ('attorney', 'staff')) NOT VALID;
    END IF;
END $$;

-- Une ligne par appel : la transcription est écrite dès la fin de l'appel (status = pending),
-- le résumé du summary-worker la complète ensuite (status = done, ou failed).
CREATE TABLE IF NOT EXISTS call_summaries (
    call_id     text PRIMARY KEY,
    data        jsonb NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Base de connaissances du cabinet (RAG) : une ligne par section de connaissances/*.md.
-- vector(1536) correspond à text-embedding-3-small ; changer de modèle demande de recréer la table.
CREATE TABLE IF NOT EXISTS knowledge_chunks (
    id           text PRIMARY KEY,
    source       text NOT NULL,
    title        text NOT NULL,
    content      text NOT NULL,
    content_hash text NOT NULL,
    embedding    vector(1536) NOT NULL,
    indexed_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS knowledge_chunks_embedding
    ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);

-- Affaires (dossiers à plaider) : pièces importées, texte page par page, chronologie sourcée.
-- Les originaux sont conservés tels quels (original) ; le texte lu n'est qu'une copie de travail.
CREATE TABLE IF NOT EXISTS matters (
    matter_id  text PRIMARY KEY,
    title      text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS documents (
    doc_id       text PRIMARY KEY,
    matter_id    text NOT NULL REFERENCES matters ON DELETE CASCADE,
    filename     text NOT NULL,
    sha256       text NOT NULL,
    doc_type     text NOT NULL,
    doc_date     date,
    parties      jsonb NOT NULL DEFAULT '[]',
    title        text NOT NULL DEFAULT '',
    status       text NOT NULL,          -- ok | doublon | version | illisible | incomplet
    related_to   text,                   -- doc_id dont celui-ci est le doublon ou une version
    flags        jsonb NOT NULL DEFAULT '[]',
    original     bytea NOT NULL,
    imported_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS documents_matter ON documents (matter_id);
CREATE TABLE IF NOT EXISTS pages (
    doc_id   text NOT NULL REFERENCES documents ON DELETE CASCADE,
    page_no  int NOT NULL,
    content  text NOT NULL,
    readable boolean NOT NULL,
    PRIMARY KEY (doc_id, page_no)
);
CREATE TABLE IF NOT EXISTS events (
    event_id   text PRIMARY KEY,
    matter_id  text NOT NULL REFERENCES matters ON DELETE CASCADE,
    doc_id     text NOT NULL REFERENCES documents ON DELETE CASCADE,
    page_no    int NOT NULL,
    event_date date,
    title      text NOT NULL,
    quote      text NOT NULL,            -- passage exact de la page, vérifié par le code
    status     text NOT NULL DEFAULT 'proposed',  -- proposed | confirmed | disputed | rejected
    note       text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_matter ON events (matter_id, event_date);

-- Questions litigieuses d'une affaire, avec les pièces qui les appuient ou les contredisent.
CREATE TABLE IF NOT EXISTS issues (
    issue_id  text PRIMARY KEY,
    matter_id text NOT NULL REFERENCES matters ON DELETE CASCADE,
    question  text NOT NULL,
    gaps      jsonb NOT NULL DEFAULT '[]',   -- ce qui manque au dossier pour trancher
    analysed_at timestamptz
);
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id bigserial PRIMARY KEY,
    issue_id    text NOT NULL REFERENCES issues ON DELETE CASCADE,
    doc_id      text NOT NULL REFERENCES documents ON DELETE CASCADE,
    page_no     int NOT NULL,
    stance      text NOT NULL,               -- supports | contradicts | context
    quote       text NOT NULL,               -- passage exact, vérifié par le code
    why         text NOT NULL DEFAULT '',
    warning     text NOT NULL DEFAULT ''
);

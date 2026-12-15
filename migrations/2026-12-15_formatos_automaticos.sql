-- Formatos automáticos: al enviar/cerrar un registro del formato ORIGEN, el
-- sistema crea solo el registro del formato DESTINO (p. ej. PEDIDOS → COMANDA),
-- llenado con los vínculos que el destino ya tiene hacia el origen.
BEGIN;

CREATE TABLE IF NOT EXISTS form_auto_rules (
    id              bigserial PRIMARY KEY,
    source_form_id  bigint NOT NULL REFERENCES forms(id) ON DELETE CASCADE,
    target_form_id  bigint NOT NULL REFERENCES forms(id) ON DELETE CASCADE,
    -- Estado en que nace el registro destino: 'submitted' (enviado) o 'draft'.
    target_status   varchar(20) NOT NULL DEFAULT 'submitted',
    is_active       boolean NOT NULL DEFAULT true,
    created_by      bigint REFERENCES users(id) ON DELETE SET NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT form_auto_rules_par_unico UNIQUE (source_form_id, target_form_id),
    CONSTRAINT form_auto_rules_distintos CHECK (source_form_id <> target_form_id)
);

-- Un registro destino por registro origen y regla: es lo que evita duplicados
-- si el aviso de "terminé de guardar" llega dos veces.
CREATE TABLE IF NOT EXISTS form_auto_runs (
    id                 bigserial PRIMARY KEY,
    rule_id            bigint NOT NULL REFERENCES form_auto_rules(id) ON DELETE CASCADE,
    source_response_id bigint NOT NULL REFERENCES responses(id) ON DELETE CASCADE,
    target_response_id bigint REFERENCES responses(id) ON DELETE SET NULL,
    error              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT form_auto_runs_unico UNIQUE (rule_id, source_response_id)
);

COMMIT;

SELECT table_name FROM information_schema.tables WHERE table_name IN ('form_auto_rules', 'form_auto_runs');

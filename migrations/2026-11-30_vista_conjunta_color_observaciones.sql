-- Vistas conjuntas: columnas extra en la tabla final (semáforo + observaciones).
-- Aplicada SOLO en LOCAL (forms_sfisas@localhost) el 2026-11-30. Prod pendiente.

BEGIN;

ALTER TABLE forms_movimientos ADD COLUMN IF NOT EXISTS row_marks_config TEXT NULL;

CREATE TABLE IF NOT EXISTS forms_movimiento_row_marks (
    id            BIGSERIAL PRIMARY KEY,
    movimiento_id BIGINT NOT NULL REFERENCES forms_movimientos(id) ON DELETE CASCADE,
    response_id   BIGINT NOT NULL REFERENCES responses(id) ON DELETE CASCADE,
    color         VARCHAR(10) NULL CHECK (color IN ('rojo', 'amarillo', 'verde')),
    observacion   TEXT NULL,
    updated_by    BIGINT NULL REFERENCES users(id) ON DELETE SET NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_mov_row_mark UNIQUE (movimiento_id, response_id)
);

COMMIT;

SELECT column_name FROM information_schema.columns
 WHERE table_name = 'forms_movimientos' AND column_name = 'row_marks_config';
SELECT to_regclass('forms_movimiento_row_marks');

-- Rollback:
-- BEGIN;
-- DROP TABLE IF EXISTS forms_movimiento_row_marks;
-- ALTER TABLE forms_movimientos DROP COLUMN IF EXISTS row_marks_config;
-- COMMIT;

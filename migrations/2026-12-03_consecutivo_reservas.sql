-- Consecutivo automático: reservas al abrir el formato (3-dic-2026).
-- Permite que quien reabre el formato reciba el MISMO número y que los
-- números abandonados se reciclen. Ver app/core/consecutivos.py.
BEGIN;

CREATE TABLE IF NOT EXISTS form_sequence_reservations (
    id           BIGSERIAL PRIMARY KEY,
    form_id      BIGINT NOT NULL REFERENCES forms(id) ON DELETE CASCADE,
    question_id  BIGINT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    period       VARCHAR(4) NOT NULL DEFAULT '',
    numero       BIGINT NOT NULL,
    valor        VARCHAR(255) NOT NULL,
    user_id      BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    used_at      TIMESTAMPTZ,
    response_id  BIGINT REFERENCES responses(id) ON DELETE SET NULL,
    CONSTRAINT uq_form_seq_reserva_numero UNIQUE (form_id, question_id, period, numero)
);

CREATE INDEX IF NOT EXISTS ix_form_seq_reserva_libres
    ON form_sequence_reservations (form_id, question_id, period, used_at);

COMMIT;

SELECT count(*) AS reservas FROM form_sequence_reservations;

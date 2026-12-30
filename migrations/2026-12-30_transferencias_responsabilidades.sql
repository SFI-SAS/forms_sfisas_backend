-- Transferir responsabilidades recordando de quién venían: si Daniel le pasa lo
-- suyo a Fredis, después se le puede pasar a otra persona SOLO lo de Daniel.
BEGIN;

CREATE TABLE IF NOT EXISTS responsibility_transfers (
    id            bigserial PRIMARY KEY,
    from_user_id  bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    to_user_id    bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_by    bigint REFERENCES users(id) ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- Cada responsabilidad que se movió. Se identifica por lo que es (tipo, formato
-- y detalle) y no por el id de su fila: editar un formato recrea esas filas.
CREATE TABLE IF NOT EXISTS responsibility_transfer_items (
    id                 bigserial PRIMARY KEY,
    transfer_id        bigint NOT NULL REFERENCES responsibility_transfers(id) ON DELETE CASCADE,
    kind               varchar(20) NOT NULL,
    form_id            bigint NOT NULL REFERENCES forms(id) ON DELETE CASCADE,
    response_id        bigint REFERENCES responses(id) ON DELETE CASCADE,
    -- Paso de aprobación, frecuencia o tipo de aviso, según el caso.
    detail             varchar(60) NOT NULL DEFAULT '',
    -- De quién era al principio. No cambia aunque pase por varias personas.
    original_user_id   bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- Quien la recibió ya la tenía por su cuenta: si la vuelve a pasar, la conserva.
    already_had        boolean NOT NULL DEFAULT false,
    -- Transferencia en la que quien la recibió la volvió a pasar. NULL = la sigue teniendo.
    passed_transfer_id bigint REFERENCES responsibility_transfers(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_responsibility_transfers_to ON responsibility_transfers (to_user_id);
CREATE INDEX IF NOT EXISTS ix_responsibility_transfer_items_transfer ON responsibility_transfer_items (transfer_id);

COMMIT;

SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'responsibility_transfer%';

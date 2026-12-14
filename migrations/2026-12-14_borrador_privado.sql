-- Borrador privado (14-dic-2026): un borrador que NO aparece en otros formatos
-- (listas relacionadas, autocompletados, última respuesta, seriales, archivos).
-- Solo vale mientras status = 'draft'; al enviar se pone en false.
BEGIN;
ALTER TABLE responses ADD COLUMN IF NOT EXISTS is_private boolean NOT NULL DEFAULT false;
COMMIT;

SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 'responses' AND column_name = 'is_private';

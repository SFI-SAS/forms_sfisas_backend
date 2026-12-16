-- Formatos automáticos con condición (16-dic-2026): una regla puede crear el
-- destino solo si lo respondido en el origen cumple una condición, p. ej.
-- «crear DESPACHO solo si ¿ENTREGA A DOMICILIO? es SÍ».
--
-- condicion (NULL = siempre):
--   {"modo": "todas" | "alguna",
--    "items": [{"question_id": 53769, "operador": "es", "valor": "SÍ"}, ...]}
-- operador: es | no_es | contiene | lleno | vacio | mayor | menor
BEGIN;

ALTER TABLE form_auto_rules ADD COLUMN IF NOT EXISTS condicion jsonb;

COMMIT;

SELECT column_name, data_type FROM information_schema.columns
 WHERE table_name = 'form_auto_rules' AND column_name = 'condicion';

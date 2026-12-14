import sys; import os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import importlib.util
spec = importlib.util.spec_from_file_location("ra", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "core", "repetidores_autofill.py"))
ra = importlib.util.module_from_spec(spec); spec.loader.exec_module(ra)
class A:
    def __init__(s, id, q, t, rep=None, idx=None, par=None):
        s.id, s.question_id, s.answer_text, s.repeated_id, s.repeater_row_index, s.parent_repeated_id = id, q, t, rep, idx, par
def test_dos_repetidores_no_se_mezclan_y_una_fila_cuenta():
    ans = [A(1, 10, "9"),                                  # número de pedido, suelto
           A(2, 44, "TORTA CARAMELO", "R1", 0), A(3, 45, "2", "R1", 0),
           A(4, 44, "MEDIA LIBRA", "R1", 1), A(5, 45, "1", "R1", 1),
           A(6, 70, "MENSAJERO", "R2", 0)]                 # otros costos: UNA fila
    b = ra.agrupar_por_repetidor(ans)
    assert [x["repeated_id"] for x in b] == ["R1", "R2"]
    assert len(b[0]["rows"]) == 2 and b[1]["rows"] == [{"70": "MENSAJERO"}]
    diseno = [{"type": "text", "linkExternalId": 900},
              {"type": "repeater", "id": "T-PROD", "props": {"label": "PRODUCTOS"},
               "children": [{"linkExternalId": 144}, {"linkExternalId": 145}]},
              {"type": "repeater", "id": "T-OTROS", "props": {"label": "OTROS"},
               "children": [{"linkExternalId": 170}]}]
    loc = ra.a_destino(b, {"44": "144", "45": "145", "70": "170"}, {"900", "144", "145", "170"}, diseno)
    assert [x["target_repeater_id"] for x in loc] == ["T-PROD", "T-OTROS"]
    assert loc[0]["rows"][1] == {"144": "MEDIA LIBRA", "145": "1"}

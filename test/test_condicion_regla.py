"""Condición de las reglas de formatos automáticos (sin base de datos).

    python -m pytest test/test_condicion_regla.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import condicion_regla as C  # noqa: E402

DOMICILIO, TOTAL, PRODUCTO = 53769, 53783, 53771


def _c(*items, modo="todas"):
    return C.limpiar({"modo": modo, "items": [dict(zip(("question_id", "operador", "valor"), i)) for i in items]})


def test_sin_condicion_aplica_siempre():
    assert C.limpiar(None) is None and C.limpiar({"items": []}) is None
    assert C.cumple(None, {})


def test_es_ignora_tildes_y_mayusculas():
    c = _c((DOMICILIO, "es", "SÍ"))
    assert C.cumple(c, {DOMICILIO: ["si"]})
    assert C.cumple(c, {DOMICILIO: ["Sí"]})
    assert not C.cumple(c, {DOMICILIO: ["NO"]})
    assert not C.cumple(c, {DOMICILIO: [""]})        # sin responder no es «SÍ»
    assert C.cumple(_c((DOMICILIO, "es", "Sí, Tal vez")), {DOMICILIO: ["tal vez"]})


def test_no_es_vacio_lleno_contiene():
    assert C.cumple(_c((DOMICILIO, "no_es", "SÍ")), {DOMICILIO: ["NO"]})
    assert C.cumple(_c((DOMICILIO, "no_es", "SÍ")), {})
    assert C.cumple(_c((DOMICILIO, "vacio", "")), {DOMICILIO: ["", None]})
    assert C.cumple(_c((DOMICILIO, "lleno", "")), {DOMICILIO: ["NO"]})
    assert C.cumple(_c((PRODUCTO, "contiene", "torta")), {PRODUCTO: ["Torta de chocolate"]})


def test_numeros():
    assert C.cumple(_c((TOTAL, "mayor", "100.000")), {TOTAL: ["135000"]})
    assert not C.cumple(_c((TOTAL, "mayor", "100000")), {TOTAL: ["90000"]})
    assert C.cumple(_c((TOTAL, "menor", "100000")), {TOTAL: ["$ 90.000"]})
    assert C._numero("1.234,5") == 1234.5 and C._numero("0.5") == 0.5 and C._numero("abc") is None
    with pytest.raises(ValueError):
        _c((TOTAL, "mayor", "mucho"))


def test_repetidor_basta_una_fila_y_casillas_multiples():
    assert C.cumple(_c((PRODUCTO, "es", "Arepa")), {PRODUCTO: ["Pan", "Arepa"]})
    assert C.cumple(_c((PRODUCTO, "es", "Arepa")), {PRODUCTO: ['["Pan", "Arepa"]']})


def test_todas_y_alguna():
    vals = {DOMICILIO: ["SÍ"], TOTAL: ["90000"]}
    assert not C.cumple(_c((DOMICILIO, "es", "SÍ"), (TOTAL, "mayor", "100000")), vals)
    assert C.cumple(_c((DOMICILIO, "es", "SÍ"), (TOTAL, "mayor", "100000"), modo="alguna"), vals)


def test_texto_para_la_pantalla():
    c = _c((DOMICILIO, "es", "SÍ"), (TOTAL, "mayor", "100000"))
    t = C.texto(c, {str(DOMICILIO): "¿ENTREGA A DOMICILIO?", str(TOTAL): "TOTAL PEDIDO"})
    assert t == "«¿ENTREGA A DOMICILIO?» es SÍ y «TOTAL PEDIDO» es mayor que 100000"


def test_mal_armada():
    with pytest.raises(ValueError):
        C.limpiar({"items": [{"question_id": 1, "operador": "es", "valor": ""}]})
    with pytest.raises(ValueError):
        C.limpiar({"items": [{"question_id": 1, "operador": "raro", "valor": "x"}]})

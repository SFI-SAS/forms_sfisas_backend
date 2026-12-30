from sqlalchemy.orm import Session
from sqlalchemy import and_, func, inspect as sa_inspect
from collections import defaultdict
from copy import deepcopy
from typing import List, Dict, Any
import logging
from datetime import datetime

from app.models import (
    ApprovalStatus, Form, FormApproval, FormApprovalFieldAccess, FormApprovalNotification, FormModerators,
    FormSchedule, Response, ResponseApproval, ResponsibilityTransfer, ResponsibilityTransferItem, User,
)

class ResponsibilityTransferService:
    """
    Servicio para transferir responsabilidades de un usuario a otro
    """
    
    def __init__(self, db: Session):
        self.db = db
        self.logger = logging.getLogger(__name__)
    
    # ── El motor ───────────────────────────────────────────────────────
    #
    # Todo se mueve por aquí, y de cada cosa queda anotado de quién era al
    # principio (responsibility_transfer_items). Así, si Daniel le pasa lo suyo
    # a Fredis, después se puede pasar a otra persona SOLO lo de Daniel.
    #
    # Una responsabilidad se reconoce por su clave (tipo, formato, respuesta,
    # detalle) y no por el id de su fila: editar un formato recrea las filas.

    TIPOS = ('schedules', 'approvals', 'notifications', 'moderators', 'pending_approvals')
    _TABLAS = {
        'schedules': (FormSchedule, lambda x: x.frequency_type),
        'approvals': (FormApproval, lambda x: x.sequence_number),
        'notifications': (FormApprovalNotification, lambda x: x.notify_on),
        'moderators': (FormModerators, lambda x: ''),
    }

    def _filas_de(self, user_id: int) -> Dict[tuple, list]:
        """Lo que tiene hoy una persona, por clave. De las aprobaciones de
        respuestas, solo las PENDIENTES: las resueltas son historia."""
        filas = defaultdict(list)
        for tipo, (modelo, detalle) in self._TABLAS.items():
            for x in self.db.query(modelo).filter(modelo.user_id == user_id).order_by(modelo.id):
                filas[(tipo, x.form_id, None, str(detalle(x)))].append(x)
        pendientes = (
            self.db.query(ResponseApproval, Response.form_id)
            .join(Response, Response.id == ResponseApproval.response_id)
            .filter(ResponseApproval.user_id == user_id, ResponseApproval.status == ApprovalStatus.pendiente)
            .order_by(ResponseApproval.id)
        )
        for x, form_id in pendientes:
            filas[('pending_approvals', form_id, x.response_id, str(x.sequence_number))].append(x)
        return filas

    def _recibido_de_otros(self, user_id: int) -> Dict[tuple, list]:
        """Lo que le pasaron y no ha vuelto a pasar, por clave. Lo que era suyo
        y le devolvieron no cuenta: vuelve a ser suyo."""
        recibido = defaultdict(list)
        items = (
            self.db.query(ResponsibilityTransferItem)
            .join(ResponsibilityTransfer, ResponsibilityTransfer.id == ResponsibilityTransferItem.transfer_id)
            .filter(
                ResponsibilityTransfer.to_user_id == user_id,
                ResponsibilityTransferItem.passed_transfer_id.is_(None),
                ResponsibilityTransferItem.original_user_id != user_id,
            )
            .order_by(ResponsibilityTransferItem.id)
        )
        for i in items:
            recibido[(i.kind, i.form_id, i.response_id, i.detail)].append(i)
        return recibido

    @staticmethod
    def _procedencia(clave: tuple, filas: list, recibido: Dict[tuple, list]):
        """(items recibidos, es heredada, es propia) de una responsabilidad.

        Una respuesta que llegó DESPUÉS de la transferencia no tiene anotación
        propia: se hereda del paso de aprobación por el que le tocó."""
        items, heredada = recibido.get(clave, []), False
        tipo, form_id, _, detalle = clave
        if not items and tipo == 'pending_approvals' and not filas[0].dynamic_source_element_id:
            items = recibido.get(('approvals', form_id, None, detalle), [])
            heredada = bool(items)
        return items, heredada, not items or any(i.already_had for i in items)

    def _transferir(
        self,
        from_user_id: int,
        to_user_id: int,
        hecho_por: int = None,
        form_ids: List[int] = None,
        tipos: List[str] = None,
        origen_id: int = None,
    ) -> Dict[str, Any]:
        """Pasa responsabilidades y devuelve el resumen. No confirma.

        form_ids: None = todos los formatos; una lista = SOLO esos.
        origen_id: None = todo lo suyo; un usuario = SOLO lo que venía de él. Lo
        que además era propio, o le llegó también de otra persona, se copia al
        destino en vez de quitárselo.
        """
        if from_user_id == to_user_id:
            raise ValueError("Elige a una persona distinta para recibir")
        from_user = self.db.query(User).filter(User.id == from_user_id).first()
        to_user = self.db.query(User).filter(User.id == to_user_id).first()
        if not from_user or not to_user:
            raise ValueError("Uno o ambos usuarios no existen")
        if not to_user.is_active:
            raise ValueError(f"{to_user.name} está desactivado y no puede recibir responsabilidades")

        tipos = list(self.TIPOS) if tipos is None else tipos
        transferidas, repetidas = {t: 0 for t in self.TIPOS}, {t: 0 for t in self.TIPOS}
        # Dos transferencias a la vez sobre la misma persona se pisarían.
        self.db.query(User.id).filter(User.id.in_([from_user_id, to_user_id])).order_by(User.id).with_for_update().all()
        filas, recibido = self._filas_de(from_user_id), self._recibido_de_otros(from_user_id)
        filas_destino, recibido_destino = self._filas_de(to_user_id), self._recibido_de_otros(to_user_id)

        registro = ResponsibilityTransfer(from_user_id=from_user_id, to_user_id=to_user_id, created_by=hecho_por)
        self.db.add(registro)
        self.db.flush()

        facial, respuestas, formatos_aprobados = 0, set(), set()
        for clave, xs in filas.items():
            tipo, form_id, response_id, detalle = clave
            if tipo not in tipos or (form_ids is not None and form_id not in form_ids):
                continue
            items, heredada, propia = self._procedencia(clave, xs, recibido)
            if origen_id is None:
                pasan, conserva = items, False
            else:
                pasan = [i for i in items if i.original_user_id == origen_id]
                conserva = propia or len(pasan) < len(items)
                # Una respuesta nueva es una sola tarea: si el paso también es
                # suyo, le queda a él.
                if not pasan or (heredada and conserva):
                    continue

            ya_la_tiene = clave in filas_destino
            if ya_la_tiene:
                repetidas[tipo] += len(xs)
                if not conserva:
                    for x in xs:
                        self.db.delete(x)
            else:
                transferidas[tipo] += len(xs)
                for x in xs:
                    if conserva:
                        x = self._copia(x)
                        self.db.add(x)
                    x.user_id = to_user_id
                    if tipo == 'moderators':
                        x.assigned_at = datetime.now()
                    if tipo == 'pending_approvals' and x.firm_mode == 'facial':
                        facial += 1
            if tipo == 'pending_approvals':
                respuestas.add(response_id)
            elif tipo == 'approvals':
                formatos_aprobados.add(form_id)

            suyas = recibido_destino.get(clave, [])
            propia_del_destino = ya_la_tiene and (not suyas or any(i.already_had for i in suyas))
            origenes = {i.original_user_id for i in pasan}
            if origen_id is None and propia:
                origenes.add(from_user_id)
            for origen in origenes:
                self.db.add(ResponsibilityTransferItem(
                    transfer_id=registro.id, kind=tipo, form_id=form_id, response_id=response_id, detail=detalle,
                    original_user_id=origen, already_had=propia_del_destino,
                ))
            if not heredada:
                for i in pasan:
                    i.passed_transfer_id = registro.id

        # La sesión no vacía sola (autoflush=False), y lo que sigue mira en la
        # base qué le quedó a cada uno.
        self.db.flush()
        cadenas = self._rewire_receiver_chains(from_user_id, to_user_id, respuestas)
        self._ajustar_formatos(from_user_id, to_user_id, formatos_aprobados)
        self.db.flush()

        return {
            "transfer_id": registro.id,
            "from_user_id": from_user_id,
            "to_user_id": to_user_id,
            "from_user": from_user.name,
            "to_user": to_user.name,
            "transferred": transferidas,
            "skipped_duplicates": repetidas,
            "total": sum(transferidas.values()) + sum(repetidas.values()),
            "warnings": {
                # Exigen firma FACIAL: quien las recibe necesita registro facial
                # o no podrá aprobarlas, y eso no se arregla solo.
                "pending_approvals_facial": facial,
                # Recibidores que colgaban del que se va y ahora cuelgan del que llega.
                "receiver_chains_rewired": cadenas,
            },
        }

    @staticmethod
    def _copia(fila):
        columnas = [c.key for c in sa_inspect(type(fila)).column_attrs if c.key != 'id']
        return type(fila)(**{c: deepcopy(getattr(fila, c)) for c in columnas})

    def _ajustar_formatos(self, from_user_id: int, to_user_id: int, form_ids: set) -> None:
        """Lo que va pegado al aprobador en la plantilla del formato: qué campos
        ve o llena, y los recibidores que esperan por él."""
        for form_id in form_ids:
            aprueban = self.db.query(FormApproval).filter(FormApproval.form_id == form_id).all()
            le_queda = any(a.user_id == from_user_id for a in aprueban)
            campos = {c.user_id: c for c in self.db.query(FormApprovalFieldAccess).filter(
                FormApprovalFieldAccess.form_id == form_id,
                FormApprovalFieldAccess.user_id.in_([from_user_id, to_user_id]))}
            config = campos.get(from_user_id)
            if config and to_user_id not in campos:
                if le_queda:
                    config = self._copia(config)
                    self.db.add(config)
                config.user_id = to_user_id
            if not le_queda:
                for a in aprueban:
                    self._cambiar_de_quien_recibe(a, from_user_id, to_user_id)

    def _ejecutar(self, *args, **kwargs) -> Dict[str, Any]:
        try:
            resumen = self._transferir(*args, **kwargs)
            self.db.commit()
            self.logger.info("Transferencia completada: %s", resumen)
            return resumen
        except Exception as e:
            self.db.rollback()
            self.logger.error("Error en transferencia: %s", e)
            raise

    def transfer_all_responsibilities(self, from_user_id: int, to_user_id: int, hecho_por: int = None) -> Dict[str, Any]:
        """Todo lo que tiene una persona, lo propio y lo que recibió de otras."""
        return self._ejecutar(from_user_id, to_user_id, hecho_por)

    def transfer_received_responsibilities(
        self, from_user_id: int, to_user_id: int, origen_id: int, hecho_por: int = None
    ) -> Dict[str, Any]:
        """Solo lo que `from_user_id` tiene porque venía de `origen_id`."""
        if not any(g["user_id"] == origen_id for g in self.get_received(from_user_id)):
            raise ValueError("Esa persona ya no tiene nada recibido de quien elegiste. Actualiza la página")
        return self._ejecutar(from_user_id, to_user_id, hecho_por, origen_id=origen_id)

    def get_received(self, user_id: int) -> List[Dict[str, Any]]:
        """Lo que hoy tiene y venía de otras personas, agrupado por quién era."""
        recibido = self._recibido_de_otros(user_id)
        if not recibido:
            return []
        grupos: Dict[int, Dict[str, Any]] = {}
        for clave, xs in self._filas_de(user_id).items():
            tipo, form_id, _, _ = clave
            items, heredada, propia = self._procedencia(clave, xs, recibido)
            origenes = {i.original_user_id for i in items}
            conserva = propia or len(origenes) > 1
            if heredada and conserva:
                continue
            for origen in origenes:
                g = grupos.setdefault(origen, {"user_id": origen, "total": 0, "forms": {}, "transfers": set()})
                g["total"] += len(xs)
                g["transfers"].update(i.transfer_id for i in items if i.original_user_id == origen)
                f = g["forms"].setdefault(form_id, {"id": form_id, "kinds": [], "keeps": False})
                if tipo not in f["kinds"]:
                    f["kinds"].append(tipo)
                f["keeps"] = f["keeps"] or conserva
        if not grupos:
            return []
        nombres = dict(self.db.query(User.id, User.name).filter(User.id.in_(grupos)).all())
        titulos = dict(self.db.query(Form.id, Form.title).filter(
            Form.id.in_({f for g in grupos.values() for f in g["forms"]})).all())
        salida = []
        for origen, g in grupos.items():
            ultima = self.db.query(func.max(ResponsibilityTransfer.created_at)).filter(
                ResponsibilityTransfer.id.in_(g["transfers"])).scalar()
            formatos = sorted(({**f, "title": titulos.get(f["id"])} for f in g["forms"].values()),
                              key=lambda f: (f["title"] or "").lower())
            salida.append({"user_id": origen, "name": nombres.get(origen), "total": g["total"],
                           "last_transfer_at": ultima, "forms": formatos})
        return sorted(salida, key=lambda g: (g["name"] or "").lower())

    def _rewire_receiver_chains(
        self,
        from_user_id: int,
        to_user_id: int,
        response_ids: set
    ) -> int:
        """Reengancha los recibidores que colgaban del usuario que se va.

        Un recibidor guarda de quién recibe en `receives_from_user_ids`, y el
        motor de la cadena compara esa lista contra el id del aprobador. Si se
        mueve la aprobación de A a B y la lista sigue diciendo A, el recibidor
        se queda esperando a alguien que ya no participa: el formato no llega
        nunca a su destino.

        Solo se toca una respuesta cuando A ya NO tiene ninguna fila en ella. Si
        le queda alguna —por ejemplo una que ya aprobó—, el recibidor sigue
        colgando de A con razón: A aprobó eso de verdad.
        """
        reenganchados = 0

        for response_id in response_ids:
            le_queda_algo = self.db.query(ResponseApproval.id).filter(
                ResponseApproval.response_id == response_id,
                ResponseApproval.user_id == from_user_id,
            ).first()
            if le_queda_algo:
                continue

            participantes = self.db.query(ResponseApproval).filter(
                ResponseApproval.response_id == response_id
            ).all()

            for participante in participantes:
                if self._cambiar_de_quien_recibe(participante, from_user_id, to_user_id):
                    reenganchados += 1
                    self.logger.info(
                        "Recibidor reenganchado: response_id=%s, usuario=%s",
                        response_id, participante.user_id,
                    )

        return reenganchados

    @staticmethod
    def _cambiar_de_quien_recibe(participante, from_user_id: int, to_user_id: int) -> bool:
        lista = participante.receives_from_user_ids or []
        # Los ids pueden venir como número o como texto según quién escribió la lista.
        if not isinstance(lista, list) or str(from_user_id) not in {str(x) for x in lista}:
            return False
        nueva = []
        for x in lista:
            valor = to_user_id if str(x) == str(from_user_id) else x
            if str(valor) not in {str(y) for y in nueva}:
                nueva.append(valor)
        # Se asigna una lista NUEVA: la columna es JSON y editarla en el sitio
        # no se detecta como cambio.
        participante.receives_from_user_ids = nueva
        return True

    def get_user_responsibilities(self, user_id: int) -> Dict[str, List]:
        """
        Obtiene todas las responsabilidades de un usuario, incluyendo la información completa del formulario.
        """
        responsibilities = {
            "schedules": [],
            "approvals": [],
            "notifications": [],
            "moderators": [],
            # Aprobaciones PENDIENTES de respuestas ya enviadas. Van aparte de
            # "approvals": aquellas son la plantilla del formato (a quién le
            # tocará), estas son trabajo concreto parado esperando a esta
            # persona.
            "pending_approvals": []
        }

        # FormSchedule
        schedules = self.db.query(FormSchedule).join(Form).filter(
            FormSchedule.user_id == user_id
        ).all()

        for schedule in schedules:
            form = schedule.form
            responsibilities["schedules"].append({
                "form": {
                    "id": form.id,
                    "title": form.title,
                    "description": form.description,
                    "format_type": form.format_type.name if form.format_type else None,
                    "created_at": form.created_at,
                    "category": {
                        "id": form.category.id if form.category else None,
                        "name": form.category.name if form.category else None,
                        "description": form.category.description if form.category else None,
                    } if form.category else None,
                },
                "frequency_type": schedule.frequency_type,
                "status": schedule.status
            })

        # FormApproval
        approvals = self.db.query(FormApproval).join(Form).filter(
            FormApproval.user_id == user_id
        ).all()

        for approval in approvals:
            form = approval.form
            responsibilities["approvals"].append({
                "form": {
                    "id": form.id,
                    "title": form.title,
                    "description": form.description,
                    "format_type": form.format_type.name if form.format_type else None,
                    "created_at": form.created_at,
                    "category": {
                        "id": form.category.id if form.category else None,
                        "name": form.category.name if form.category else None,
                        "description": form.category.description if form.category else None,
                    } if form.category else None,
                },
                "sequence_number": approval.sequence_number,
                "is_mandatory": approval.is_mandatory,
                "is_active": approval.is_active
            })

        # FormApprovalNotification
        notifications = self.db.query(FormApprovalNotification).join(Form).filter(
            FormApprovalNotification.user_id == user_id
        ).all()

        for notification in notifications:
            form = notification.form
            responsibilities["notifications"].append({
                "form": {
                    "id": form.id,
                    "title": form.title,
                    "description": form.description,
                    "format_type": form.format_type.name if form.format_type else None,
                    "created_at": form.created_at,
                    "category": {
                        "id": form.category.id if form.category else None,
                        "name": form.category.name if form.category else None,
                        "description": form.category.description if form.category else None,
                    } if form.category else None,
                },
                "notify_on": notification.notify_on
            })

        # FormModerators
        moderators = self.db.query(FormModerators).join(Form).filter(
            FormModerators.user_id == user_id
        ).all()

        for moderator in moderators:
            form = moderator.form
            responsibilities["moderators"].append({
                "form": {
                    "id": form.id,
                    "title": form.title,
                    "description": form.description,
                    "format_type": form.format_type.name if form.format_type else None,
                    "created_at": form.created_at,
                    "category": {
                        "id": form.category.id if form.category else None,
                        "name": form.category.name if form.category else None,
                        "description": form.category.description if form.category else None,
                    } if form.category else None,
                },
                "assigned_at": moderator.assigned_at
            })

        # Aprobaciones PENDIENTES de respuestas ya enviadas
        pendientes = (
            self.db.query(ResponseApproval, Response, Form)
            .join(Response, Response.id == ResponseApproval.response_id)
            .join(Form, Form.id == Response.form_id)
            .filter(
                ResponseApproval.user_id == user_id,
                ResponseApproval.status == ApprovalStatus.pendiente,
            )
            .order_by(ResponseApproval.id.desc())
            .all()
        )

        for aprobacion, respuesta, form in pendientes:
            responsibilities["pending_approvals"].append({
                "form": {
                    "id": form.id,
                    "title": form.title,
                    "description": form.description,
                    "format_type": form.format_type.name if form.format_type else None,
                    "created_at": form.created_at,
                    "category": {
                        "id": form.category.id if form.category else None,
                        "name": form.category.name if form.category else None,
                        "description": form.category.description if form.category else None,
                    } if form.category else None,
                },
                "response_id": respuesta.id,
                "submitted_at": respuesta.submitted_at,
                "sequence_number": aprobacion.sequence_number,
                "participant_role": aprobacion.participant_role,
                # Quien la reciba tiene que poder firmar así.
                "firm_mode": aprobacion.firm_mode,
            })

        # Lo que le llegó de otras personas, para poder pasarlo por separado.
        responsibilities["received"] = self.get_received(user_id)
        return responsibilities

    def transfer_specific_responsibilities(
        self,
        from_user_id: int,
        to_user_id: int,
        form_ids: List[int],
        responsibility_types: List[str] = None,
        hecho_por: int = None,
    ) -> Dict[str, Any]:
        """Transfiere SOLO lo de los formatos indicados. `responsibility_types`
        acota además el tipo; por defecto, todos (TIPOS)."""
        desconocidos = [t for t in responsibility_types or [] if t not in self.TIPOS]
        if desconocidos:
            raise ValueError(
                "Tipos de responsabilidad desconocidos: %s. Válidos: %s"
                % (", ".join(desconocidos), ", ".join(self.TIPOS))
            )
        # Lista vacía no es «todos»: sería pasar mucho más de lo pedido.
        if not form_ids:
            raise ValueError("Hay que indicar al menos un formato")
        resumen = self._ejecutar(from_user_id, to_user_id, hecho_por, form_ids=form_ids, tipos=responsibility_types)
        return {**resumen, "form_ids": form_ids, "responsibility_types": responsibility_types or list(self.TIPOS)}

    def transfer_responsibilities_batch(
        self,
        transfers: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Realiza múltiples transferencias en lote
        
        Args:
            transfers: Lista de diccionarios con las transferencias
            [
                {
                    "from_user_id": 1,
                    "to_user_id": 2,
                    "form_ids": [1, 2, 3],  # opcional
                    "responsibility_types": ["schedules", "approvals"]  # opcional
                }
            ]
        """
        results = []
        
        try:
            for transfer in transfers:
                if "form_ids" in transfer:
                    # Transferencia específica
                    result = self.transfer_specific_responsibilities(
                        transfer["from_user_id"],
                        transfer["to_user_id"],
                        transfer["form_ids"],
                        transfer.get("responsibility_types", 
                                   ['schedules', 'approvals', 'notifications', 'moderators'])
                    )
                else:
                    # Transferencia completa
                    # Aquí también se pasaba un tercer argumento
                    # (`exclude_forms`) que esta función nunca ha aceptado. Si
                    # se quiere acotar, el camino es `form_ids`, que es lo que
                    # entiende la transferencia por formatos.
                    result = self.transfer_all_responsibilities(
                        transfer["from_user_id"],
                        transfer["to_user_id"],
                    )
                
                results.append(result)
            
            return results
            
        except Exception as e:
            self.db.rollback()
            raise e

    def get_pending_approvals_by_user(self, user_id: int) -> List[Dict]:
        """
        Obtiene las aprobaciones pendientes para un usuario
        """
        pending_approvals = self.db.query(ResponseApproval).filter(
            and_(
                ResponseApproval.user_id == user_id,
                ResponseApproval.status == ApprovalStatus.pendiente
            )
        ).all()
        
        approvals_data = []
        for approval in pending_approvals:
            approvals_data.append({
                "response_id": approval.response_id,
                "form_id": approval.response.form_id,
                "sequence_number": approval.sequence_number,
                "is_mandatory": approval.is_mandatory,
                "form_title": approval.response.form.title
            })
        
        return approvals_data


import json
import logging
import os
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session
from sqlalchemy import func, case
from typing import Optional, List
from pydantic import BaseModel
from database import get_db
from models.order import Order
from models.bank import Bank
from models.user import User
from models.setting import Setting
from models.sub_admin_country import SubAdminCountry
from models.point import PointTransaction
from models.invite_code import InviteCode
from models.admin_sub_admin import AdminSubAdmin
from models.commission_rule import CommissionRule
from models.country import Country
from schemas.order import OrderOut, OrderStatusUpdate
from datetime import datetime, timedelta, timezone
from services.order_service import advance_order_status, find_sub_admin_for_country
from services import caducidad
from auth.dependencies import require_admin, require_super_admin
from passlib.context import CryptContext
from utils.timezones import country_to_tz
import secrets, os

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

router = APIRouter(prefix="/api/admin", tags=["admin"])
log = logging.getLogger("ppa")

DEFAULT_SETTINGS = {
    "commission_pct": "1.5",
}


def _get_setting(db: Session, key: str) -> str:
    row = db.query(Setting).filter(Setting.key == key).first()
    if row:
        return row.value
    return DEFAULT_SETTINGS.get(key, "")


def _order_with_bank(order, db: Session) -> dict:
    data = OrderOut.model_validate(order).model_dump()
    if order.receiver_bank_id:
        bank = db.query(Bank).filter(Bank.id == order.receiver_bank_id).first()
        data["receiver_bank_name"] = bank.name if bank else None
    else:
        data["receiver_bank_name"] = None
    data["completion_proof_url"] = f"/uploads/completions/{order.completion_proof}" if order.completion_proof else None
    return data


def _parse_dt(s: str):
    from datetime import datetime, timezone
    try:
        s = s.split('.')[0].replace('Z', '')
        dt = datetime.fromisoformat(s)
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _sub_admin_countries(db: Session, user_id: int) -> list:
    rows = db.query(SubAdminCountry).filter(SubAdminCountry.user_id == user_id).all()
    return [r.country for r in rows]


def _paises_ocupados(db: Session, admin: User, excepto_id: int | None = None) -> dict[str, str]:
    """Qué país lleva ya cada sub-admin.

    Un país con dos encargados es el camino a que un envío lo trabajen los dos
    o no lo trabaje ninguno: la cola de cada uno se arma por país, así que la
    misma orden aparecería en dos sitios.

    Se mira solo entre los sub-admins de quien pregunta: cada super-admin lleva
    su propio equipo, y que Freizer tenga encargado para Venezuela no puede
    impedirle a Ender poner el suyo.
    """
    mios = [
        r.sub_admin_id
        for r in db.query(AdminSubAdmin).filter(AdminSubAdmin.admin_id == admin.id).all()
        if r.sub_admin_id != excepto_id
    ]
    if not mios:
        return {}

    filas = (
        db.query(SubAdminCountry, User)
        .join(User, User.id == SubAdminCountry.user_id)
        .filter(
            SubAdminCountry.user_id.in_(mios),
            # Uno en la papelera no ocupa nada: su país tiene que poder darse a
            # otro sin acordarse de vaciar la papelera antes.
            User.deleted_at == None,  # noqa: E711
        )
        .all()
    )
    return {fila.country: (usuario.full_name or usuario.email) for fila, usuario in filas}


def _exigir_paises_libres(db: Session, admin: User, paises: list[str], excepto_id: int | None = None) -> None:
    ocupados = _paises_ocupados(db, admin, excepto_id)
    chocan = [(c, ocupados[c]) for c in paises if c in ocupados]
    if chocan:
        detalle = ", ".join(f"{c} ya lo lleva {quien}" for c, quien in chocan)
        raise HTTPException(status_code=400, detail=detalle)


def _own_order_or_404(db: Session, order_id: int, admin: User) -> Order:
    """Orden del admin que pregunta, o 404.

    La lista ya filtra por super_admin_id, así que un admin no ve las órdenes
    del otro — pero eso es solo la pantalla. Estos endpoints buscaban la orden
    por id a secas, de modo que con el id a mano un super-admin podía aprobar
    o mover la orden de otro. 404 y no 403: si no es suya, para él no existe.
    """
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.super_admin_id == admin.id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    return order


# ── Orders ────────────────────────────────────────────────

@router.get("/orders", response_model=dict)
def list_all_orders(
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    search: Optional[str] = Query(None, alias="q"),
    sub_admin_id: Optional[int] = None,
    country: Optional[str] = None,
    all_orders: bool = False,
    paid_only: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    query = db.query(Order).filter(
        Order.deleted_at == None,
        Order.super_admin_id == _admin.id,
    ).order_by(Order.created_at.asc())

    # Status filter — evaluated first so it always takes precedence
    if status:
        if status == "en_aprobacion":
            query = query.filter(Order.status == "en_aprobacion", Order.payment_proof.isnot(None))
        else:
            query = query.filter(Order.status == status)
    elif not all_orders and not sub_admin_id and not country:
        # Default view (no explicit filters): only actionable orders
        query = query.filter(
            ((Order.status == "en_aprobacion") & (Order.payment_proof.isnot(None))) |
            (Order.status == "completado")
        )
    # else: all_orders=True or sub_admin_id/country provided → no status restriction

    # Sub-admin filter — status-aware to match sub-admin panel logic exactly:
    #   en_aprobacion  → matched by receiver_country (not yet assigned)
    #   en_proceso / completado → matched by sub_admin_id (already assigned)
    if sub_admin_id:
        countries = _sub_admin_countries(db, sub_admin_id)
        if countries:
            query = query.filter(
                ((Order.status == "en_aprobacion") & (Order.receiver_country.in_(countries))) |
                ((Order.status.in_(["en_proceso", "completado"])) & (Order.sub_admin_id == sub_admin_id))
            )
        else:
            query = query.filter(Order.sub_admin_id == sub_admin_id)

    # Órdenes cuyo dinero ya entró. 'pendiente_pago' es una tarjeta creada y
    # sin cobrar: aparece en el pipeline, donde se ve el flujo, pero no en la
    # lista de órdenes ni en los totales, que son el registro de lo recibido.
    if paid_only:
        query = query.filter(Order.status != "pendiente_pago")

    if country:
        query = query.filter(Order.receiver_country == country)

    if search:
        like = f"%{search}%"
        query = query.filter(
            Order.sender_name.ilike(like) |
            Order.receiver_name.ilike(like) |
            Order.order_number.ilike(like) |
            Order.receiver_country.ilike(like) |
            Order.sender_id_num.ilike(like) |
            Order.receiver_account.ilike(like) |
            Order.sender_phone.ilike(like) |
            Order.receiver_phone.ilike(like)
        )

    if date_from:
        dt = _parse_dt(date_from)
        if dt:
            query = query.filter(Order.created_at >= dt)

    if date_to:
        dt = _parse_dt(date_to)
        if dt:
            query = query.filter(Order.created_at <= dt)

    total = query.count()

    # Totales por moneda. Se calculan aquí, sobre la consulta completa, y no
    # sumando los items en el frontend: esa lista viene paginada, así que a
    # partir de page_size órdenes el total mostrado sería menor que el real.
    # Agrupado por moneda porque el cliente elige la divisa de origen
    # (CLP, COP, USD, EUR...) y sumar montos de monedas distintas no significa
    # nada.
    filas = (
            query.order_by(None)  # el ORDER BY created_at rompe el GROUP BY
            .with_entities(
                Order.currency_from,
                func.count(Order.id),
                func.sum(Order.amount_sent),
                func.count(case((Order.status == "completado", Order.id))),
                func.sum(case((Order.status == "completado", Order.amount_sent), else_=0)),
            )
        .group_by(Order.currency_from)
        .all()
    )

    # Cada moneda, además, convertida a pesos chilenos. Un panel con "320.000
    # CLP" y "20.000 USD" en columnas separadas no dice cuánto se movió: hay
    # que sumarlo de cabeza a la tasa del día. Con el equivalente calculado, el
    # desglose pasa a ser el detalle y no la única lectura posible.
    from services.exchange_service import get_rate

    totals = []
    total_clp = 0.0
    for row in filas:
        moneda = row[0]
        monto = float(row[2] or 0)
        completado = float(row[4] or 0)
        tasa = 1.0 if moneda == "CLP" else (get_rate(db, moneda, "CLP") or 0)
        equivalente = monto * tasa if tasa else None
        if equivalente:
            total_clp += equivalente
        totals.append({
            "currency": moneda,
            "count": row[1],
            "amount_sent": monto,
            "completed_count": row[3],
            "completed_amount_sent": completado,
            "amount_clp": equivalente,
        })
    totals.sort(key=lambda t: t["amount_clp"] or t["amount_sent"], reverse=True)

    orders = query.offset((page - 1) * page_size).limit(page_size).all()
    order_ids = [o.id for o in orders]
    points_map = {}
    if order_ids:
        txns = db.query(PointTransaction).filter(
            PointTransaction.order_id.in_(order_ids),
            PointTransaction.type == "earned",
        ).all()
        for t in txns:
            points_map[t.order_id] = t.points
    # Cuánto le queda a cada orden sin pagar antes de caerse sola. Se calcula
    # aquí y no en el navegador porque el plazo lo decide el servidor: si
    # mañana pasa de tres días a cinco, el panel no tiene que enterarse.
    sin_pagar = [o.id for o in orders if o.status == "pendiente_pago" and not o.paid_at]
    mensajes = caducidad.ultimos_mensajes(db, sin_pagar)

    items = []
    for o in orders:
        d = _order_with_bank(o, db)
        d["points_earned"] = points_map.get(o.id, 0)
        d["dias_para_borrar"] = caducidad.dias_restantes(o, mensajes.get(o.id))
        items.append(d)
    return {
        "success": True,
        "data": {
            "items": items,
            "total": total,
            "totals": totals,
            "total_clp": total_clp,
            "page": page,
            "page_size": page_size,
        },
        "message": ""
    }


@router.get("/orders/trash", response_model=dict)
def get_orders_trash_early(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    orders = (
        db.query(Order)
        .filter(Order.deleted_at != None)
        .order_by(Order.deleted_at.desc())
        .all()
    )
    now = datetime.utcnow()
    result = []
    for o in orders:
        days_left = max(0, 30 - (now - o.deleted_at).days)
        result.append({
            "id": o.id,
            "order_number": o.order_number,
            "sender_name": o.sender_name,
            "receiver_name": o.receiver_name,
            "receiver_country": o.receiver_country,
            "amount_sent": o.amount_sent,
            "currency_from": o.currency_from,
            "currency_to": o.currency_to,
            "amount_received": o.amount_received,
            "status": o.status,
            "deleted_at": o.deleted_at.isoformat(),
            "days_left": days_left,
        })
    return {"success": True, "data": result, "message": ""}


@router.get("/orders/{order_id}", response_model=dict)
def get_order_admin(
    order_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    order = _own_order_or_404(db, order_id, _admin)
    data = _order_with_bank(order, db)
    txn = db.query(PointTransaction).filter(
        PointTransaction.order_id == order.id,
        PointTransaction.type == "earned",
    ).first()
    data["points_earned"] = txn.points if txn else 0
    # Include sub-admin info if assigned
    if order.sub_admin_id:
        sa = db.query(User).filter(User.id == order.sub_admin_id).first()
        data["sub_admin_name"] = sa.full_name if sa else None
        data["sub_admin_id"] = order.sub_admin_id
    else:
        # Look up who would handle this country
        countries = (
            db.query(SubAdminCountry)
            .join(User, User.id == SubAdminCountry.user_id)
            .filter(
                SubAdminCountry.country == order.receiver_country,
                User.is_active == True,
                User.role == "sub_admin",
            )
            .first()
        )
        if countries:
            sa = db.query(User).filter(User.id == countries.user_id).first()
            data["sub_admin_name"] = sa.full_name if sa else None
            data["sub_admin_id"] = countries.user_id
        else:
            data["sub_admin_name"] = None
            data["sub_admin_id"] = None
    return {"success": True, "data": data, "message": ""}


@router.patch("/orders/{order_id}/status", response_model=dict)
def update_status(
    order_id: int,
    data: OrderStatusUpdate,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    order = _own_order_or_404(db, order_id, _admin)
    try:
        order = advance_order_status(db, order, data.status)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "data": _order_with_bank(order, db), "message": f"Estado actualizado a {data.status}"}


class ApproveBody(BaseModel):
    confirmation: str


@router.post("/orders/{order_id}/approve", response_model=dict)
def approve_order(
    order_id: int,
    data: ApproveBody,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    if data.confirmation != "COMPROBADO":
        raise HTTPException(status_code=400, detail="Debes escribir COMPROBADO exactamente para confirmar")
    order = _own_order_or_404(db, order_id, _admin)
    if order.status != "en_aprobacion":
        raise HTTPException(status_code=400, detail="La orden no está pendiente de aprobación")
    if not order.payment_proof:
        raise HTTPException(status_code=400, detail="La orden no tiene comprobante adjunto")

    # Aprobar el comprobante no siempre libera el envío: si es el primero de un
    # cliente nuevo y pasa del límite, queda retenido para una segunda mirada.
    # El admin acaba de comprobar que el dinero entró, no quién lo mandó.
    from services import retencion_service
    retener, motivo = retencion_service.evaluar(db, order)

    old_status = order.status
    if retener:
        order.status = "retenido"
        order.hold_reason = motivo
        order.sub_admin_id = None
        sub_admin_id = None
    else:
        sub_admin_id = find_sub_admin_for_country(db, order.receiver_country, order.super_admin_id)
        order.status = "en_proceso"
        order.sub_admin_id = sub_admin_id
    db.commit()
    db.refresh(order)

    try:
        from services.notification_service import notify_status_change, notify_sub_admin
        notify_status_change(db, order, old_status, order.status)
        if sub_admin_id:
            notify_sub_admin(db, order, sub_admin_id)
    except Exception as e:
        print(f"[notify approve] {e}")

    data_out = _order_with_bank(order, db)
    if sub_admin_id:
        sa = db.query(User).filter(User.id == sub_admin_id).first()
        data_out["sub_admin_name"] = sa.full_name if sa else None
        data_out["sub_admin_id"] = sub_admin_id
    return {
        "success": True,
        "data": data_out,
        "message": "Comprobante aprobado — orden derivada al encargado del país"
    }


class RejectBody(BaseModel):
    reason: str


@router.post("/orders/{order_id}/reject", response_model=dict)
def reject_order(
    order_id: int,
    data: RejectBody,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Rechaza el comprobante. No cierra la orden: el cliente puede subir otro.

    El caso normal es un comprobante ilegible o con un monto que no cuadra, no
    un fraude. Al subir uno nuevo (routers/orders.py) la orden vuelve sola a
    en_aprobacion y reaparece en el panel.
    """
    reason = (data.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Escribe el motivo del rechazo")

    order = _own_order_or_404(db, order_id, _admin)
    if order.status != "en_aprobacion":
        raise HTTPException(status_code=400, detail="La orden no está pendiente de aprobación")

    order.status = "rechazado"
    order.rejection_reason = reason
    db.commit()
    db.refresh(order)

    try:
        from services.notification_service import notify
        notify(
            db, order.client_id, order.id, "status_change",
            title=f"Comprobante rechazado: {order.order_number}",
            body=f"{reason} · Sube un comprobante nuevo para reintentar",
        )
    except Exception as e:
        print(f"[notify reject] {e}")

    return {
        "success": True,
        "data": _order_with_bank(order, db),
        "message": "Comprobante rechazado — el cliente puede subir otro",
    }


# ── Stats ─────────────────────────────────────────────────

@router.get("/stats", response_model=dict)
def get_stats(db: Session = Depends(get_db), _admin: User = Depends(require_super_admin)):
    from datetime import datetime, timezone
    now_utc = datetime.now(timezone.utc)
    today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
    today_end = now_utc.replace(hour=23, minute=59, second=59, microsecond=999999).replace(tzinfo=None)
    today_q = db.query(Order).filter(Order.created_at >= today_start, Order.created_at <= today_end, Order.super_admin_id == _admin.id)
    total = today_q.count()
    by_status = dict(
        today_q.with_entities(Order.status, func.count(Order.id))
        .group_by(Order.status)
        .all()
    )
    volume_today = db.query(func.sum(Order.amount_sent)).filter(
        Order.created_at >= today_start, Order.created_at <= today_end,
        Order.super_admin_id == _admin.id,
    ).scalar() or 0
    recent = today_q.order_by(Order.created_at.asc()).all()
    return {
        "success": True,
        "data": {
            "total_orders": total,
            "by_status": by_status,
            "volume_today": round(float(volume_today), 2),
            "recent_orders": [_order_with_bank(o, db) for o in recent],
        },
        "message": ""
    }


# ── Cartera ────────────────────────────────────────────────

# Órdenes que no dejan comisión todavía. Contarlas llenaría la cartera de
# ganancias que no existen:
#
#   pendiente_pago  tarjeta creada y sin cobrar, el dinero nunca salió
#   rechazado       el comprobante no valía, ese dinero no entró
#   en_aprobacion   el cliente subió comprobante y nadie lo ha comprobado aún
#
# 'en_aprobacion' es el caso delicado: hay un comprobante, pero un comprobante
# no es un ingreso hasta que alguien mira el banco y escribe COMPROBADO. Una
# transferencia falsa o de menos importe contaba como ganada.
#
# 'retenido' SÍ cuenta: ahí el admin ya verificó que el dinero entró y lo que
# se detiene es el pago al destinatario, no el cobro.
SIN_COMISION = ("pendiente_pago", "rechazado", "en_aprobacion")


@router.get("/cartera", response_model=dict)
def get_cartera(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Lo ganado en comisiones, transacción a transacción.

    Separado de /orders a propósito: allí el número que importa es el volumen
    movido y las comisiones son una columna más. Aquí es al revés, y mezclar
    ambas lecturas en la misma pantalla hacía que se leyera el volumen como si
    fuera la ganancia.
    """
    from services.exchange_service import get_rate

    base = db.query(Order).filter(
        Order.deleted_at == None,
        Order.super_admin_id == _admin.id,
        Order.status.notin_(SIN_COMISION),
    )
    if date_from:
        dt = _parse_dt(date_from)
        if dt:
            base = base.filter(Order.created_at >= dt)
    if date_to:
        dt = _parse_dt(date_to)
        if dt:
            base = base.filter(Order.created_at <= dt)

    # Los países del desplegable salen del rango de fechas, no de la consulta
    # ya filtrada: si salieran de ella, elegir un país dejaría ese país como
    # única opción y no habría forma de volver a los demás.
    #
    # A los que tienen órdenes se suman los que cubre cada sub-admin, aunque
    # hoy no hayan movido nada. Sin ellos el desplegable cambiaba de un día
    # para otro y no se podía comprobar "¿cuánto dejó Venezuela?" sin saber de
    # antemano que había habido envíos: la respuesta "cero" también es una
    # respuesta, pero antes ni siquiera se podía preguntar.
    por_pais = dict(
        base.with_entities(Order.receiver_country, func.count(Order.id))
        .group_by(Order.receiver_country)
        .all()
    )

    encargados = {}
    vinculados = {
        r.sub_admin_id
        for r in db.query(AdminSubAdmin).filter(AdminSubAdmin.admin_id == _admin.id).all()
    }
    if vinculados:
        filas_sa = (
            db.query(SubAdminCountry.country, User.full_name)
            .join(User, User.id == SubAdminCountry.user_id)
            .filter(
                SubAdminCountry.user_id.in_(vinculados),
                User.role == "sub_admin",
                User.is_active == True,
                User.deleted_at == None,
            )
            .all()
        )
        for pais_sa, nombre in filas_sa:
            if pais_sa:
                encargados.setdefault(pais_sa, []).append(nombre)

    paises = [
        {
            "name": nombre_pais,
            "count": por_pais.get(nombre_pais, 0),
            "sub_admins": sorted(encargados.get(nombre_pais, [])),
        }
        for nombre_pais in sorted(set(por_pais) | set(encargados))
        if nombre_pais
    ]
    # Primero los que tienen movimiento: los de cero son para comprobar, no
    # para el uso diario, y arriba estorbaban.
    paises.sort(key=lambda p: (-p["count"], p["name"]))

    query = base
    if country:
        query = query.filter(Order.receiver_country == country)

    # La comisión está en la moneda de origen, que elige el cliente, así que
    # sumarlas todas en un número no significa nada. Se agrupa por moneda y,
    # además, se convierte a pesos: sin el equivalente hay que sumar de cabeza
    # "12.000 CLP + 40 USD" para saber cuánto se ganó.
    tasas = {}

    def a_clp(moneda: str, monto: float):
        if moneda not in tasas:
            tasas[moneda] = 1.0 if moneda == "CLP" else (get_rate(db, moneda, "CLP") or 0)
        tasa = tasas[moneda]
        return monto * tasa if tasa else None

    filas = (
        query.with_entities(Order.currency_from, func.count(Order.id), func.sum(Order.fee))
        .group_by(Order.currency_from)
        .all()
    )
    totals = []
    total_clp = 0.0
    total_ordenes = 0
    for moneda, cuenta, comision in filas:
        comision = float(comision or 0)
        equivalente = a_clp(moneda, comision)
        if equivalente:
            total_clp += equivalente
        total_ordenes += cuenta
        totals.append({
            "currency": moneda,
            "count": cuenta,
            "fee": comision,
            "fee_clp": equivalente,
        })
    totals.sort(key=lambda t: t["fee_clp"] or t["fee"], reverse=True)

    # Tope alto y sin paginar: la cartera se lee por rango de fechas, y partir
    # un día en páginas rompe los subtotales por día que se muestran arriba de
    # cada grupo.
    ordenes = query.order_by(Order.created_at.desc()).limit(1000).all()

    # Quién atendió cada envío. En una sola consulta y no una por fila: son
    # hasta mil órdenes y el encargado se repite muchísimo.
    #
    # Queda vacío cuando nadie lo atendió todavía, que es lo normal mientras la
    # orden no se ha pagado, pero también pasa si el país no tiene encargado
    # asignado. Se muestra tal cual en vez de inventar un nombre: un hueco aquí
    # es justo lo que hay que ver.
    encargados = {}
    ids_encargados = {o.sub_admin_id for o in ordenes if o.sub_admin_id}
    if ids_encargados:
        encargados = {
            u.id: u.full_name
            for u in db.query(User).filter(User.id.in_(ids_encargados)).all()
        }

    items = [
        {
            "id": o.id,
            "order_number": o.order_number,
            "created_at": o.created_at.isoformat() if o.created_at else None,
            "sender_name": o.sender_name,
            "sender_country": o.sender_country,
            "receiver_name": o.receiver_name,
            "receiver_country": o.receiver_country,
            "status": o.status,
            "amount_sent": float(o.amount_sent or 0),
            "amount_received": float(o.amount_received or 0),
            "currency_from": o.currency_from,
            "currency_to": o.currency_to,
            "fee": float(o.fee or 0),
            "fee_clp": a_clp(o.currency_from, float(o.fee or 0)),
            "sub_admin": encargados.get(o.sub_admin_id),
            "sub_admin_id": o.sub_admin_id,
        }
        for o in ordenes
    ]

    return {
        "success": True,
        "data": {
            "items": items,
            "totals": totals,
            "total_clp": total_clp,
            "total_orders": total_ordenes,
            "countries": paises,
            "truncated": len(ordenes) >= 1000,
        },
        "message": "",
    }


# ── Notifications ──────────────────────────────────────────

@router.get("/notifications", response_model=dict)
def get_admin_notifications(db: Session = Depends(get_db), _admin: User = Depends(require_super_admin)):
    from models.message import Message

    # Orders with uploaded proof awaiting approval (filtered by admin ownership)
    pending = (
        db.query(Order)
        .filter(Order.status == "en_aprobacion", Order.payment_proof.isnot(None), Order.super_admin_id == _admin.id)
        .order_by(Order.created_at.desc())
        .limit(20)
        .all()
    )

    unread_rows = (
        db.query(Order, func.count(Message.id).label("cnt"))
        .join(Message, Message.order_id == Order.id)
        .join(User, Message.sender_id == User.id)
        .filter(User.role == "client", Message.is_read == False, Order.super_admin_id == _admin.id)
        .group_by(Order.id)
        .order_by(Order.updated_at.desc())
        .all()
    )

    return {
        "success": True,
        "data": {
            "pending_orders": [_order_with_bank(o, db) for o in pending],
            "unread_messages": [
                {**_order_with_bank(o, db), "unread_count": cnt}
                for o, cnt in unread_rows
            ],
        },
        "message": ""
    }


# ── Settings ──────────────────────────────────────────────

class SettingsUpdate(BaseModel):
    commission_pct: float


@router.get("/settings", response_model=dict)
def get_settings(db: Session = Depends(get_db), _admin: User = Depends(require_super_admin)):
    commission = float(_get_setting(db, "commission_pct") or "1.5")
    return {
        "success": True,
        "data": {"commission_pct": commission},
        "message": ""
    }


@router.put("/settings", response_model=dict)
def update_settings(
    data: SettingsUpdate,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    row = db.query(Setting).filter(Setting.key == "commission_pct").first()
    if row:
        row.value = str(data.commission_pct)
    else:
        db.add(Setting(key="commission_pct", value=str(data.commission_pct)))
    db.commit()
    return {"success": True, "data": {"commission_pct": data.commission_pct}, "message": "Configuracion guardada"}


# ── User management ───────────────────────────────────────

class UserCreateAdmin(BaseModel):
    email: str
    full_name: str
    password: str
    role: str = "client"
    phone: Optional[str] = None
    country: Optional[str] = None
    managed_countries: Optional[List[str]] = None  # only for sub_admin role


class PasswordChangeAdmin(BaseModel):
    new_password: str


@router.get("/users", response_model=dict)
def list_users(
    role: Optional[str] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    q = db.query(User).filter(User.deleted_at == None)
    if role == "client":
        q = q.filter(User.role == "client", User.super_admin_id == _admin.id)
    elif role == "sub_admin":
        linked_ids = [r.sub_admin_id for r in db.query(AdminSubAdmin).filter(AdminSubAdmin.admin_id == _admin.id).all()]
        q = q.filter(User.role == "sub_admin", User.id.in_(linked_ids)) if linked_ids else q.filter(User.role == "sub_admin", False)
    elif role == "admin":
        q = q.filter(User.role == "admin")
    else:
        # Combined: this admin's clients + linked sub-admins + all admins
        linked_ids = [r.sub_admin_id for r in db.query(AdminSubAdmin).filter(AdminSubAdmin.admin_id == _admin.id).all()]
        from sqlalchemy import or_
        q = q.filter(
            or_(
                (User.role == "client") & (User.super_admin_id == _admin.id),
                (User.role == "sub_admin") & (User.id.in_(linked_ids if linked_ids else [-1])),
                User.role == "admin",
            )
        )
    users = q.order_by(User.created_at.desc()).all()

    # El código con el que se registró cada cliente. Es lo único que lo
    # identifica de forma corta y estable — el correo cambia, el nombre se
    # repite — y hasta ahora solo se veía en la lista de códigos generados,
    # donde había que buscarlo a ojo entre todos los invitados.
    #
    # Una consulta para todos y no una por fila: la lista trae cientos de
    # clientes. Los creados a mano desde el panel no tienen código y se quedan
    # sin él, que es la verdad.
    codigos = {}
    ids_clientes = [u.id for u in users if u.role == "client"]
    if ids_clientes:
        for fila in db.query(InviteCode).filter(InviteCode.used_by_id.in_(ids_clientes)).all():
            codigos[fila.used_by_id] = fila.code

    result = []
    for u in users:
        row = {
            "id": u.id,
            "email": u.email,
            "full_name": u.full_name,
            "role": u.role,
            "phone": u.phone,
            "country": u.country,
            "timezone": u.timezone or 'America/Santiago',
            "is_active": u.is_active,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            # La lista del panel pinta ambas cosas y sin esto llegában siempre
            # como "sin marcar", pasara lo que pasara en la base.
            "is_trusted": bool(getattr(u, "is_trusted", False)),
            "email_verified": bool(getattr(u, "email_verified_at", None)),
        }
        if u.role == "client":
            row["invite_code"] = codigos.get(u.id)
        if u.role == "sub_admin":
            row["managed_countries"] = _sub_admin_countries(db, u.id)
        result.append(row)

    return {"success": True, "data": result, "message": ""}


@router.post("/users", response_model=dict)
def create_user_admin(
    data: UserCreateAdmin,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    # Normalizado: una cuenta creada como PAGOS@… no podía entrar escribiendo
    # pagos@…, porque el login comparaba el texto tal cual.
    correo = (data.email or "").strip().lower()
    if db.query(User).filter(func.lower(User.email) == correo).first():
        raise HTTPException(status_code=400, detail="Email ya registrado")
    if data.role not in ("client", "admin", "sub_admin"):
        raise HTTPException(status_code=400, detail="Rol inválido")
    # Antes de crear nada: si el país ya tiene encargado, el alta no sale
    # adelante a medias con la cuenta hecha y los países sin poner.
    if data.role == "sub_admin" and data.managed_countries:
        _exigir_paises_libres(db, _admin, data.managed_countries)
    hashed = pwd_context.hash(data.password)
    # For sub_admin derive timezone from first managed country; otherwise from personal country
    if data.role == 'sub_admin' and data.managed_countries:
        tz = country_to_tz(data.managed_countries[0])
    else:
        tz = country_to_tz(data.country)
    user = User(
        email=correo,
        full_name=data.full_name,
        password=hashed,
        role=data.role,
        phone=data.phone,
        country=data.country,
        timezone=tz,
        must_change_password=(data.role == 'sub_admin'),
        super_admin_id=_admin.id if data.role == "client" else None,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    if data.role == "sub_admin" and data.managed_countries:
        for c in data.managed_countries:
            db.add(SubAdminCountry(user_id=user.id, country=c))
        db.commit()

        # Los envíos que ya estaban en marcha en esos países pasan a ser suyos.
        #
        # Esto ya se hacía al EDITAR los países de un sub-admin, pero no al
        # crearlo con ellos, que es el caso normal. Un envío aprobado antes de
        # que existiera su encargado se quedaba con el hueco vacío para
        # siempre: no aparecía en la cola de nadie y el cliente esperaba sin
        # que nadie lo estuviera mirando.
        huerfanas = db.query(Order).filter(
            Order.status.in_(["en_aprobacion", "en_proceso"]),
            Order.sub_admin_id == None,
            Order.deleted_at == None,
            Order.receiver_country.in_(data.managed_countries),
        ).all()
        for o in huerfanas:
            o.sub_admin_id = user.id
        if huerfanas:
            db.commit()

    # Link sub-admin to creating admin
    if data.role == "sub_admin":
        existing = db.query(AdminSubAdmin).filter(
            AdminSubAdmin.admin_id == _admin.id,
            AdminSubAdmin.sub_admin_id == user.id,
        ).first()
        if not existing:
            db.add(AdminSubAdmin(admin_id=_admin.id, sub_admin_id=user.id))
            db.commit()

    return {
        "success": True,
        "data": {
            "id": user.id,
            "email": user.email,
            "full_name": user.full_name,
            "role": user.role,
            "is_active": user.is_active,
            "managed_countries": data.managed_countries or [],
        },
        "message": "Usuario creado exitosamente"
    }


def _usuario_gestionable(db: Session, user_id: int, admin: User, incluir_papelera: bool = False) -> User:
    """El usuario, si este super-admin puede tocarlo. Si no, 404.

    Faltaba: /users/{id}/password no miraba de quién era el usuario, así que un
    super-admin podía cambiarle la contraseña a los clientes del otro, o al otro
    super-admin, y quedarse con sus cuentas. La lista de usuarios sí filtraba
    bien, y esa diferencia hacía invisible el agujero desde el panel.

    Se puede gestionar: los clientes propios y los sub-admins vinculados. Nunca
    otro admin, nunca uno mismo — para eso está el perfil.
    """
    q = db.query(User).filter(User.id == user_id)
    if not incluir_papelera:
        q = q.filter(User.deleted_at == None)  # noqa: E711
    user = q.first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="Usa tu perfil para cambiar tus propios datos")

    if user.role == "client" and user.super_admin_id == admin.id:
        return user
    if user.role == "sub_admin":
        vinculado = db.query(AdminSubAdmin).filter(
            AdminSubAdmin.admin_id == admin.id,
            AdminSubAdmin.sub_admin_id == user.id,
        ).first()
        if vinculado:
            return user
    # 404 y no 403: quien no gestiona a alguien tampoco tiene por qué saber que
    # existe.
    raise HTTPException(status_code=404, detail="Usuario no encontrado")


def _confirma_su_clave(admin: User, clave: str) -> None:
    """Exige al super-admin su propia contraseña antes de tocar otra cuenta.

    Cambiar el correo de un sub-admin es quedarse con su cuenta: si alguien deja
    una sesión abierta, esto es lo único que se lo impide.
    """
    if not clave or not pwd_context.verify(clave, admin.password):
        raise HTTPException(status_code=403, detail="Tu contraseña no es correcta")


class UsuarioEditIn(BaseModel):
    full_name: Optional[str] = None
    email: Optional[str] = None
    new_password: Optional[str] = None
    admin_password: str


@router.patch("/users/{user_id}", response_model=dict)
def editar_usuario(
    user_id: int,
    data: UsuarioEditIn,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Nombre, correo y contraseña de un usuario gestionado, de una vez."""
    user = _usuario_gestionable(db, user_id, admin)
    _confirma_su_clave(admin, data.admin_password)

    cambios = []

    ordenes_renombradas = 0

    if data.full_name is not None:
        nombre = data.full_name.strip()
        if not nombre:
            raise HTTPException(status_code=400, detail="El nombre no puede quedar vacío")
        if nombre != user.full_name:
            anterior = user.full_name
            user.full_name = nombre
            cambios.append("nombre")

            # El nombre del sub-admin se lee en vivo en todas partes, asi que
            # ese caso se propaga solo. El del cliente no: `Order.sender_name`
            # es una columna copiada al crear la orden, porque es "a nombre de
            # quien viene el dinero" y el cliente puede escribir otro distinto
            # al pagar.
            #
            # Se renombran las ordenes en las que figuraba el nombre ANTERIOR, y
            # solo esas. Si en alguna escribio un pagador distinto —una empresa,
            # un familiar— esa se deja como esta: ahi el nombre no es el suyo y
            # cambiarlo separaria la orden del comprobante bancario que se subio.
            if user.role == "client" and anterior:
                ordenes_renombradas = (
                    db.query(Order)
                    .filter(Order.client_id == user.id, Order.sender_name == anterior)
                    .update({Order.sender_name: nombre}, synchronize_session=False)
                )

    if data.email is not None:
        correo = data.email.strip().lower()
        if "@" not in correo or "." not in correo.split("@")[-1]:
            raise HTTPException(status_code=400, detail="Ese correo no es válido")
        if correo != (user.email or "").lower():
            existe = db.query(User).filter(
                func.lower(User.email) == correo,
                User.id != user.id,
                User.deleted_at == None,
            ).first()
            if existe:
                raise HTTPException(status_code=400, detail="Ya hay una cuenta con ese correo")
            user.email = correo
            cambios.append("correo")

    if data.new_password:
        if len(data.new_password) < 6:
            raise HTTPException(status_code=400, detail="La contraseña necesita al menos 6 caracteres")
        user.password = pwd_context.hash(data.new_password)
        user.must_change_password = True
        user.password_changed_at = datetime.now(timezone.utc)
        cambios.append("contraseña")

    if not cambios:
        return {"success": True, "data": None, "message": "No había nada que cambiar"}

    db.commit()
    log.info(
        "[admin %s] editó a %s (%s): %s%s",
        admin.id, user.id, user.role, ", ".join(cambios),
        f" — {ordenes_renombradas} órdenes renombradas" if ordenes_renombradas else "",
    )

    mensaje = "Se actualizó " + ", ".join(cambios)
    if ordenes_renombradas:
        mensaje += f". {ordenes_renombradas} " + (
            "orden pasó a ese nombre" if ordenes_renombradas == 1 else "órdenes pasaron a ese nombre"
        )

    return {
        "success": True,
        "data": {
            "id": user.id,
            "full_name": user.full_name,
            "email": user.email,
            "ordenes_renombradas": ordenes_renombradas,
        },
        "message": mensaje,
    }


@router.patch("/users/{user_id}/password", response_model=dict)
def change_user_password(
    user_id: int,
    data: PasswordChangeAdmin,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin)
):
    user = _usuario_gestionable(db, user_id, admin)
    from datetime import timezone as _tz
    user.password = pwd_context.hash(data.new_password)
    user.must_change_password = True  # Fuerza al usuario a cambiar en próximo login
    # Invalida sus sesiones abiertas: entra de nuevo y ve el aviso al instante.
    user.password_changed_at = datetime.now(_tz.utc)
    db.commit()
    return {"success": True, "data": None, "message": "Contraseña actualizada"}


@router.patch("/users/{user_id}/toggle-active", response_model=dict)
def toggle_user_active(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin)
):
    # Misma comprobacion que el resto: sin ella se podia desactivar la cuenta
    # de un cliente de otro super-admin, o la del propio super-admin rival.
    user = _usuario_gestionable(db, user_id, admin)
    user.is_active = not user.is_active
    db.commit()
    return {"success": True, "data": {"is_active": user.is_active}, "message": "Estado actualizado"}


@router.get("/countries/ocupados", response_model=dict)
def paises_ocupados(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Qué país lleva cada sub-admin, para no ofrecer los que ya tienen dueño."""
    return {"success": True, "data": _paises_ocupados(db, _admin), "message": ""}


@router.get("/users/{user_id}/countries", response_model=dict)
def get_user_countries(
    user_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    user = _usuario_gestionable(db, user_id, _admin)
    if user.role != "sub_admin":
        raise HTTPException(status_code=400, detail="Solo sub-administradores tienen países asignados")
    return {"success": True, "data": _sub_admin_countries(db, user_id), "message": ""}


class CountriesUpdate(BaseModel):
    countries: List[str]


@router.put("/users/{user_id}/countries", response_model=dict)
def update_user_countries(
    user_id: int,
    data: CountriesUpdate,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    user = _usuario_gestionable(db, user_id, _admin)
    if user.role != "sub_admin":
        raise HTTPException(status_code=400, detail="Solo sub-administradores tienen países asignados")
    # Los suyos no cuentan como ocupados: está reeditando su propia lista.
    _exigir_paises_libres(db, _admin, data.countries, excepto_id=user_id)
    db.query(SubAdminCountry).filter(SubAdminCountry.user_id == user_id).delete()
    for c in data.countries:
        db.add(SubAdminCountry(user_id=user_id, country=c))
    if data.countries:
        user.timezone = country_to_tz(data.countries[0])
    db.commit()

    # Auto-asignar órdenes pendientes sin encargado para estos países
    if data.countries:
        unassigned = db.query(Order).filter(
            Order.status.in_(["en_aprobacion", "en_proceso"]),
            Order.sub_admin_id == None,
            Order.deleted_at == None,
            Order.receiver_country.in_(data.countries)
        ).all()
        for o in unassigned:
            o.sub_admin_id = user_id
        if unassigned:
            db.commit()

    return {"success": True, "data": data.countries, "message": "Países actualizados"}


@router.delete("/users/{user_id}", response_model=dict)
def delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    user = _usuario_gestionable(db, user_id, admin)
    if user.role == "admin":
        raise HTTPException(status_code=400, detail="No puedes eliminar a un super-admin")
    user.deleted_at = datetime.utcnow()
    db.commit()
    return {"success": True, "data": None, "message": f"{user.full_name} movido a papelera"}


@router.get("/users/trash", response_model=dict)
def get_trash(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    users = (
        db.query(User)
        .filter(User.deleted_at != None)
        .order_by(User.deleted_at.desc())
        .all()
    )
    now = datetime.utcnow()
    result = []
    for u in users:
        days_left = max(0, 30 - (now - u.deleted_at).days)
        result.append({
            "id": u.id,
            "email": u.email,
            "full_name": u.full_name,
            "role": u.role,
            "deleted_at": u.deleted_at.isoformat(),
            "days_left": days_left,
            "expired": days_left == 0,
        })
    return {"success": True, "data": result, "message": ""}


@router.post("/users/{user_id}/restore", response_model=dict)
def restore_user(
    user_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    user = _usuario_gestionable(db, user_id, _admin, incluir_papelera=True)
    if user.deleted_at is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado en papelera")
    user.deleted_at = None
    db.commit()
    return {"success": True, "data": None, "message": f"{user.full_name} restaurado exitosamente"}


@router.get("/sub-admins", response_model=dict)
def list_sub_admins(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin)
):
    linked_ids = {r.sub_admin_id for r in db.query(AdminSubAdmin).filter(AdminSubAdmin.admin_id == _admin.id).all()}
    sub_admins = db.query(User).filter(
        User.id.in_(linked_ids),
        User.role == "sub_admin",
        User.is_active == True,
        User.deleted_at == None,
    ).all()
    result = []
    for sa in sub_admins:
        result.append({
            "id": sa.id,
            "full_name": sa.full_name,
            "email": sa.email,
            "managed_countries": _sub_admin_countries(db, sa.id),
        })
    return {"success": True, "data": result, "message": ""}


# ── Cuentas propias de cobro ──────────────────────────────


class CuentaPropiaIn(BaseModel):
    datos: dict
    activa: bool = True
    # Como la llama el super-admin: con dos cuentas del mismo banco, el número
    # no basta para saber cuál es cuál en el panel.
    alias: Optional[str] = None


@router.get("/cuentas-propias", response_model=dict)
def listar_cuentas_propias(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Las cuentas de cobro de ESTE super-admin, y que campos pide cada pais.

    El catalogo va en la misma respuesta para que el panel pinte el formulario
    sin una segunda llamada, y para que no pueda quedarse desfasado respecto a
    lo que valida el backend.
    """
    from services import cuentas_propias

    from services import stripe_service, koywe_service

    # Dónde hay un botón de tarjeta que se pueda quitar. Son dos fuentes y al
    # cliente le da lo mismo cuál sea: Stripe en USD y EUR, y Koywe con su
    # CARD_PAYMENT en CLP. Sin mirar las dos, el interruptor no aparecía en
    # Chile, que era justo donde sobraba el botón.
    con_tarjeta = set()
    if stripe_service.is_configured():
        con_tarjeta |= set(stripe_service.CARD_CURRENCIES)
    for moneda in cuentas_propias.MONEDAS_ORIGEN:
        try:
            if any(koywe_service.es_tarjeta(m["codigo"]) for m in koywe_service.metodos_de(moneda)):
                con_tarjeta.add(moneda)
        except Exception:
            pass

    # Estado real de las cuentas que emite Koywe. Decir sólo "la emite Koywe"
    # no sirve: puede estar emitida pero deshabilitada, o sin el titular
    # rellenado, y entonces al cliente no se le enseña nada aunque el panel
    # diga que está cubierta. Si su API no responde se sigue adelante sin este
    # dato en vez de tumbar la pantalla entera.
    estado_koywe = {}
    try:
        for cuenta in koywe_service.estado_cuentas():
            estado_koywe[cuenta.get("moneda")] = {
                "publicada": bool(cuenta.get("publicada")),
                "habilitada": bool(cuenta.get("habilitada")),
                "faltan": cuenta.get("faltan") or [],
                "banco": cuenta.get("banco"),
                "numero": cuenta.get("numero"),
            }
    except Exception as e:
        log.warning("[koywe] estado de cuentas no disponible: %s", e)

    # Los nueve países desde los que se puede enviar. Los tres de Koywe no
    # piden datos bancarios, pero sí llevan interruptor de tarjeta.
    paises = {}
    for moneda in cuentas_propias.MONEDAS_ORIGEN:
        info = cuentas_propias.info_de(moneda)
        paises[moneda] = {
            **info,
            "campos": cuentas_propias.PAISES.get(moneda, {}).get("campos", []),
            "koywe": moneda in cuentas_propias.CUBIERTAS_POR_KOYWE,
            "tiene_tarjeta": moneda in con_tarjeta,
            "estado_koywe": estado_koywe.get(moneda),
        }

    return {
        "success": True,
        "data": {
            "catalogo": paises,
            # Por país, que es como se cobra: tres comparten el dólar y en
            # Estados Unidos se cobra por Zelle, no con número de cuenta.
            # Lleva el estado real de la cuenta que emite Koywe y si ese país
            # tiene tarjeta, que son los dos interruptores de la tarjeta.
            "catalogo_paises": [
                {
                    **p,
                    "estado_koywe": estado_koywe.get(p["moneda"]) if p["koywe"] else None,
                    "tiene_tarjeta": p["moneda"] in con_tarjeta,
                }
                for p in cuentas_propias.catalogo_por_pais(db)
            ],
            "cuentas": cuentas_propias.listar(db, _admin.id),
            "cubiertas_por_koywe": list(cuentas_propias.CUBIERTAS_POR_KOYWE),
            "monedas_tarjeta": sorted(con_tarjeta),
        },
        "message": "",
    }


@router.put("/cuentas-propias/{moneda}", response_model=dict)
def guardar_cuenta_propia(
    moneda: str,
    data: CuentaPropiaIn,
    pais: Optional[str] = None,
    cuenta_id: Optional[int] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Crea una cuenta de cobro, o actualiza la de `cuenta_id`.

    Sin `cuenta_id` siempre crea: un país puede tener varias y guardar una
    nueva no debe pisar la que ya estaba.
    """
    from services import cuentas_propias

    try:
        cuenta = cuentas_propias.guardar(
            db, _admin.id, pais or cuentas_propias.info_de(moneda)["pais"],
            moneda, data.datos, data.activa, data.alias or "", cuenta_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "data": cuenta, "message": "Cuenta guardada"}


@router.delete("/cuentas-propias/cuenta/{cuenta_id}", response_model=dict)
def borrar_cuenta_propia(
    cuenta_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Borra una cuenta concreta. Las demás de ese país se quedan."""
    from services import cuentas_propias

    if not cuentas_propias.borrar_una(db, _admin.id, cuenta_id):
        raise HTTPException(status_code=404, detail="Esa cuenta no existe")
    return {"success": True, "data": None, "message": "Cuenta eliminada"}


class TarjetaIn(BaseModel):
    activa: bool


@router.patch("/cuentas-propias/{moneda}/tarjeta", response_model=dict)
def cambiar_tarjeta_pais(
    moneda: str,
    data: TarjetaIn,
    pais: Optional[str] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Enciende o apaga el pago con tarjeta en un país.

    Aparte de guardar la cuenta: se puede querer quitar el botón de tarjeta en
    un país sin haber cargado datos bancarios todavía.
    """
    from services import cuentas_propias

    try:
        cuenta = cuentas_propias.set_tarjeta(db, _admin.id, moneda, data.activa, pais)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "success": True,
        "data": cuenta,
        "message": "Pago con tarjeta activado" if data.activa else "Pago con tarjeta desactivado",
    }


class IntegracionIn(BaseModel):
    activa: bool


@router.patch("/cuentas-propias/{moneda}/integracion", response_model=dict)
def cambiar_integracion_pais(
    moneda: str,
    data: IntegracionIn,
    pais: Optional[str] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Cobrar la transferencia por la integración o libre, a tu propia cuenta."""
    from services import cuentas_propias

    try:
        cuenta = cuentas_propias.set_integracion(db, _admin.id, moneda, data.activa, pais)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "success": True,
        "data": cuenta,
        "message": "Cobra la integración" if data.activa else "Transferencia libre a tu cuenta",
    }


@router.delete("/cuentas-propias/{moneda}", response_model=dict)
def borrar_cuenta_propia(
    moneda: str,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    from services import cuentas_propias

    if not cuentas_propias.borrar(db, _admin.id, moneda):
        raise HTTPException(status_code=404, detail="No tienes cuenta en esa moneda")
    return {"success": True, "data": None, "message": "Cuenta eliminada"}


# ── Banks ─────────────────────────────────────────────────

@router.get("/banks", response_model=dict)
def get_banks(
    country: Optional[str] = None,
    db: Session = Depends(get_db),
):
    q = db.query(Bank).filter(Bank.active == True)
    if country:
        q = q.filter(Bank.country == country)
    banks = q.order_by(Bank.country, Bank.name).all()
    return {
        "success": True,
        "data": [{"id": b.id, "name": b.name, "country": b.country} for b in banks],
        "message": ""
    }


@router.delete("/orders/{order_id}", response_model=dict)
def delete_order(
    order_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    order = db.query(Order).filter(Order.id == order_id, Order.deleted_at == None).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    order.deleted_at = datetime.utcnow()
    db.commit()
    return {"success": True, "data": None, "message": f"Orden {order.order_number} movida a papelera"}


@router.post("/orders/{order_id}/restore", response_model=dict)
def restore_order(
    order_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    order = db.query(Order).filter(Order.id == order_id, Order.deleted_at != None).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada en papelera")
    order.deleted_at = None
    db.commit()
    return {"success": True, "data": None, "message": f"Orden {order.order_number} restaurada"}


# ── Invite Codes ───────────────────────────────────────────

class InviteCodeCreate(BaseModel):
    # Opcional: se puede generar un codigo sin saber a quien se le va a pasar.
    email: Optional[str] = None
    trusted: bool = False


@router.post("/invite-codes", response_model=dict)
def create_invite_code(
    data: InviteCodeCreate,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    code = secrets.token_urlsafe(6).upper()[:8]
    invite = InviteCode(
        code=code,
        email=(data.email or "").strip().lower() or None,
        super_admin_id=_admin.id,
        trusted=bool(data.trusted),
    )
    db.add(invite)
    db.commit()
    db.refresh(invite)
    frontend_url = os.environ.get("FRONTEND_URL", "http://localhost:5173").split(",")[0]
    reg_url = f"{frontend_url}/login?mode=register&code={code}"
    from models.invite_code import MINUTOS_VALIDO
    from datetime import timedelta as _td
    caduca = (invite.created_at + _td(minutes=MINUTOS_VALIDO)) if invite.created_at else None
    return {
        "success": True,
        "data": {
            "id": invite.id,
            "code": invite.code,
            "email": invite.email,
            "registration_url": reg_url,
            "is_used": invite.is_used,
            "created_at": invite.created_at.isoformat() if invite.created_at else None,
            "minutos_valido": MINUTOS_VALIDO,
            "caduca_at": caduca.isoformat() if caduca else None,
        },
        "message": "Código generado exitosamente",
    }


@router.get("/invite-codes", response_model=dict)
def list_invite_codes(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    codes = db.query(InviteCode).filter(
        InviteCode.super_admin_id == _admin.id
    ).order_by(InviteCode.created_at.desc()).all()
    from urllib.parse import quote
    frontend_url = os.environ.get("FRONTEND_URL", "http://localhost:5173")
    result = []
    for c in codes:
        used_by_name = None
        if c.used_by_id:
            u = db.query(User).filter(User.id == c.used_by_id).first()
            used_by_name = u.full_name if u else None
        result.append({
            "id": c.id,
            "code": c.code,
            "email": c.email,
            "is_used": c.is_used,
            "used_by_name": used_by_name,
            "registration_url": f"{frontend_url}/login?mode=register&code={c.code}&email={quote(c.email)}",
            "created_at": c.created_at.isoformat() if c.created_at else None,
        })
    return {"success": True, "data": result, "message": ""}


# ── Sub-admin sharing ──────────────────────────────────────

@router.post("/sub-admins/{sub_admin_id}/link", response_model=dict)
def link_sub_admin(
    sub_admin_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    sub = db.query(User).filter(User.id == sub_admin_id, User.role == "sub_admin").first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-admin no encontrado")
    existing = db.query(AdminSubAdmin).filter(
        AdminSubAdmin.admin_id == _admin.id,
        AdminSubAdmin.sub_admin_id == sub_admin_id,
    ).first()
    if not existing:
        db.add(AdminSubAdmin(admin_id=_admin.id, sub_admin_id=sub_admin_id))
        db.commit()
    return {"success": True, "data": None, "message": "Sub-admin vinculado"}


@router.get("/sub-admins/available", response_model=dict)
def list_available_sub_admins(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    all_sub_admins = db.query(User).filter(
        User.role == "sub_admin",
        User.is_active == True,
        User.deleted_at == None,
    ).all()
    linked = {r.sub_admin_id for r in db.query(AdminSubAdmin).filter(AdminSubAdmin.admin_id == _admin.id).all()}
    result = []
    for sa in all_sub_admins:
        result.append({
            "id": sa.id,
            "full_name": sa.full_name,
            "email": sa.email,
            "managed_countries": _sub_admin_countries(db, sa.id),
            "linked": sa.id in linked,
        })
    return {"success": True, "data": result, "message": ""}


# ── Commission rules ──────────────────────────────────────────────────────────

CLAVE_ORDEN = "orden_paises"


def orden_paises(db: Session) -> list:
    """En qué orden se enseñan los países. Uno solo para todo el sistema.

    Es una prioridad comercial, no un dato del país: Venezuela primero porque
    es a donde va casi todo. Por eso vive en ajustes y no en la tabla de
    países, y por eso es el mismo para todos los orígenes — tener un orden
    distinto por país obligaría a reordenar veinte listas para cambiar una
    prioridad que en realidad es una sola.
    """
    fila = db.query(Setting).filter(Setting.key == CLAVE_ORDEN).first()
    if not fila or not fila.value:
        return []
    try:
        guardado = json.loads(fila.value)
        return [str(x) for x in guardado] if isinstance(guardado, list) else []
    except ValueError:
        return []


def ordena(paises: list, orden: list, nombre=lambda p: p.name) -> list:
    """Coloca primero los del orden guardado y el resto detrás, alfabético.

    Un país recién dado de alta no está en la lista guardada: en vez de
    esconderlo o mandarlo al principio, cae al final por su nombre y ya se
    arrastrará a donde toque.
    """
    if not orden:
        return paises
    posicion = {p: i for i, p in enumerate(orden)}
    return sorted(paises, key=lambda p: (posicion.get(nombre(p), len(orden)), nombre(p)))


def _monedas_de_rutas(db: Session) -> dict:
    """Monedas de origen y destino, sacadas de los paises dados de alta.

    Antes esto era una lista escrita a mano de diez monedas. Se desincronizo de
    la tabla de paises: Ecuador no aparecia por ningun lado —comparte el dolar
    con Estados Unidos y ahi no habia forma de verlo—, y Venezuela salia como
    origen cuando tiene el envio desactivado.

    Varios paises comparten divisa, asi que la etiqueta los nombra a todos:
    "USD · EE.UU., Ecuador, Panama". La bandera es la del primero.
    """
    paises = (
        db.query(Country)
        .filter(Country.active == True, Country.currency != None)
        .order_by(Country.name)
        .all()
    )

    origen, destino, nombres, banderas = [], [], {}, {}
    for c in paises:
        nombres.setdefault(c.currency, []).append(c.name)
        banderas.setdefault(c.currency, c.iso2 or "")
        if c.can_send and c.currency not in origen:
            origen.append(c.currency)
        if c.can_receive and c.currency not in destino:
            destino.append(c.currency)

    etiquetas = {
        cur: f"{', '.join(lista)} ({cur})" for cur, lista in nombres.items()
    }
    # La lista pais a pais, con su bandera. La pantalla pinta un chip por pais
    # —Ecuador y Estados Unidos aparte, cada uno con la suya— aunque la comision
    # se guarde por moneda: sin esto, un pais que comparte divisa no se veia por
    # ningun lado y no habia forma de saber que su ruta estaba cubierta.
    lista_paises = [
        {
            "name": c.name,
            "iso2": c.iso2 or "",
            "currency": c.currency,
            "can_send": bool(c.can_send),
            "can_receive": bool(c.can_receive),
        }
        for c in paises
    ]
    return {
        "origen": origen,
        "destino": destino,
        "etiquetas": etiquetas,
        "banderas": banderas,
        # Ya ordenados: la tabla de destinos y la imagen tienen que salir en el
        # mismo orden, y ese orden se decide aqui una vez.
        "paises": ordena(lista_paises, orden_paises(db), nombre=lambda p: p["name"]),
        "orden": orden_paises(db),
    }


class CommissionRuleIn(BaseModel):
    from_currency: str
    to_currency: str
    commission_pct: float
    apply_to_all: bool = False
    # Ruta concreta. Sin paises, la regla vale para toda la moneda.
    from_country: Optional[str] = None
    to_country: Optional[str] = None


class CommissionRuleDelete(BaseModel):
    from_currency: str
    to_currency: str
    from_country: Optional[str] = None
    to_country: Optional[str] = None


@router.get("/commissions", response_model=dict)
def get_commissions(db: Session = Depends(get_db), admin: User = Depends(require_super_admin)):
    global_default = float(_get_setting(db, "commission_pct") or "1.5")

    # Reglas específicas (from→to real)
    global_rules = {
        f"{r.from_currency}_{r.to_currency}": r.commission_pct
        for r in db.query(CommissionRule).filter(
            CommissionRule.super_admin_id == None,
            CommissionRule.to_currency != '*',
            CommissionRule.from_country == None,
            CommissionRule.to_country == None,
        ).all()
    }
    my_rules = {
        f"{r.from_currency}_{r.to_currency}": r.commission_pct
        for r in db.query(CommissionRule).filter(
            CommissionRule.super_admin_id == admin.id,
            CommissionRule.to_currency != '*',
            CommissionRule.from_country == None,
            CommissionRule.to_country == None,
        ).all()
    }

    # % base por país origen (to_currency='*')
    my_from_defaults = {
        r.from_currency: r.commission_pct
        for r in db.query(CommissionRule).filter(
            CommissionRule.super_admin_id == admin.id,
            CommissionRule.to_currency == '*',
            CommissionRule.from_country == None,
        ).all()
    }
    global_from_defaults = {
        r.from_currency: r.commission_pct
        for r in db.query(CommissionRule).filter(
            CommissionRule.super_admin_id == None,
            CommissionRule.to_currency == '*',
            CommissionRule.from_country == None,
        ).all()
    }

    # Reglas de pais a pais. Mandan sobre las de moneda, que siguen existiendo
    # como precio general de la divisa.
    por_pais = {
        f"{r.from_country}|{r.to_country}": r.commission_pct
        for r in db.query(CommissionRule).filter(
            CommissionRule.from_country != None, CommissionRule.to_country != None,
        ).all()
    }

    def _effective(fc, tc, pais_origen, pais_destino):
        propia = por_pais.get(f"{pais_origen}|{pais_destino}")
        if propia is not None:
            return propia, "mine"
        k = f"{fc}_{tc}"
        if k in my_rules:
            return my_rules[k], "global_rule"
        if k in global_rules:
            return global_rules[k], "global_rule"
        if fc in my_from_defaults:
            return my_from_defaults[fc], "from_default_mine"
        if fc in global_from_defaults:
            return global_from_defaults[fc], "from_default_global"
        return global_default, "default"

    rutas = _monedas_de_rutas(db)
    CURRENCY_LABELS = rutas["etiquetas"]
    CURRENCY_FLAGS = rutas["banderas"]
    paises = rutas["paises"]

    # Una fila por PAIS, no por moneda: Ecuador, Estados Unidos y Panama son
    # tres rutas distintas aunque compartan el dolar.
    matrix = []
    for origen in [p for p in paises if p["can_send"]]:
        for destino in [p for p in paises if p["can_receive"]]:
            if origen["name"] == destino["name"]:
                continue
            eff, src = _effective(
                origen["currency"], destino["currency"], origen["name"], destino["name"],
            )
            matrix.append({
                "from_currency": origen["currency"],
                "to_currency": destino["currency"],
                "from_country": origen["name"],
                "to_country": destino["name"],
                "from_label": origen["name"],
                "to_label": destino["name"],
                "from_flag": origen["iso2"],
                "to_flag": destino["iso2"],
                "my_pct": por_pais.get(f"{origen['name']}|{destino['name']}"),
                "global_pct": global_rules.get(f"{origen['currency']}_{destino['currency']}"),
                "effective_pct": eff,
                "source": src,
            })

    return {
        "success": True,
        "data": {
            "matrix": matrix,
            "global_default": global_default,
            "my_from_defaults": my_from_defaults,
            "global_from_defaults": global_from_defaults,
            # Se mantiene "currencies" por compatibilidad, con la union de
            # ambas: la pantalla la usa para pintar la tabla entera.
            "currencies": rutas["origen"] + [c for c in rutas["destino"] if c not in rutas["origen"]],
            "from_currencies": rutas["origen"],
            "to_currencies": rutas["destino"],
            "paises": rutas["paises"],
            "labels": CURRENCY_LABELS,
            "flags": CURRENCY_FLAGS,
        },
        "message": "",
    }


@router.get("/commissions/all-rates", response_model=dict)
def get_all_rates_for_base(
    from_currency: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    from services.exchange_service import get_rate
    # Los destinos salen de los paises dados de alta, igual que la matriz.
    rates = {}
    for tc in _monedas_de_rutas(db)["destino"]:
        if tc == from_currency:
            continue
        r = get_rate(db, from_currency, tc)
        rates[tc] = r
    return {"success": True, "data": rates, "message": ""}


@router.put("/commissions", response_model=dict)
def set_commission_rule(
    data: CommissionRuleIn,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    if data.from_currency == data.to_currency:
        raise HTTPException(400, "from y to no pueden ser iguales")
    if data.commission_pct < 0 or data.commission_pct > 100:
        raise HTTPException(400, "Comisión debe estar entre 0 y 100")

    def _upsert(to_currency: str, to_country: str = None):
        # Las comisiones son del negocio, no de cada super-admin: se guardan
        # como globales y valen para todos y para las calculadoras publicas.
        #
        # Con paises, la regla es de esa ruta concreta: asi Ecuador puede cobrar
        # distinto que Estados Unidos aunque los dos usen el dolar.
        pais_origen = data.from_country
        filtros = dict(
            from_currency=data.from_currency,
            to_currency=to_currency,
            from_country=pais_origen,
            to_country=to_country,
        )

        # Restos con dueno de la misma ruta: si sobrevivieran ganarian sobre la
        # global y el cambio pareceria no aplicarse.
        db.query(CommissionRule).filter_by(**filtros).filter(
            CommissionRule.super_admin_id != None
        ).delete(synchronize_session=False)

        rule = db.query(CommissionRule).filter_by(**filtros).filter(
            CommissionRule.super_admin_id == None
        ).first()
        if rule:
            rule.commission_pct = data.commission_pct
            rule.updated_at = datetime.utcnow()
        else:
            db.add(CommissionRule(
                super_admin_id=None, commission_pct=data.commission_pct, **filtros
            ))

    if data.apply_to_all:
        # "Aplicar a todos" = el mismo % para TODOS LOS DESTINOS de esta
        # moneda de origen, solo para quien lo pulsa.
        #
        # Antes significaba otra cosa: escribía una regla global y una por
        # cada super-admin del sistema, así que un admin cambiaba en silencio
        # los precios de los demás. Con un solo admin no se notaba; con dos es
        # justo lo contrario del aislamiento que tiene el resto del panel.
        for c in db.query(Country).filter(
            Country.active == True, Country.can_receive == True
        ).all():
            if c.currency == data.from_currency and c.name == data.from_country:
                continue
            _upsert(c.currency, c.name)
    else:
        _upsert(data.to_currency, data.to_country)

    db.commit()
    return {"success": True, "data": {}, "message": "Comisión guardada"}


# ── Países ────────────────────────────────────────────────
# Lista única para toda la plataforma, no por super-admin: el calculador del
# home es público y no tiene forma de saber de qué admin mostrar los países.


class CountryCreate(BaseModel):
    name: str
    currency: str
    iso2: str
    can_send: bool = False
    can_receive: bool = True


class CountryUpdate(BaseModel):
    name: Optional[str] = None
    currency: Optional[str] = None
    iso2: Optional[str] = None
    can_send: Optional[bool] = None
    can_receive: Optional[bool] = None
    active: Optional[bool] = None


def _country_dict(c: Country) -> dict:
    return {
        "id": c.id, "name": c.name, "currency": c.currency, "iso2": c.iso2,
        "can_send": c.can_send, "can_receive": c.can_receive, "active": c.active,
    }


@router.get("/countries", response_model=dict)
def list_countries(db: Session = Depends(get_db), _admin: User = Depends(require_super_admin)):
    rows = db.query(Country).order_by(Country.name).all()
    return {"success": True, "data": [_country_dict(c) for c in rows], "message": ""}


@router.post("/countries", response_model=dict)
def create_country(
    data: CountryCreate,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    name = data.name.strip()
    iso2 = data.iso2.strip().lower()
    currency = data.currency.strip().upper()
    if not name or not currency:
        raise HTTPException(status_code=400, detail="Nombre y moneda son obligatorios")
    # iso2 obligatorio y de dos letras: es lo que dibuja la bandera. Sin él el
    # país sale sin bandera en los desplegables.
    if len(iso2) != 2 or not iso2.isalpha():
        raise HTTPException(status_code=400, detail="El código de bandera debe ser de 2 letras (ej: cl, co)")
    if db.query(Country).filter(func.lower(Country.name) == name.lower()).first():
        raise HTTPException(status_code=400, detail=f"Ya existe un país llamado {name}")

    country = Country(
        name=name, currency=currency, iso2=iso2,
        can_send=data.can_send, can_receive=data.can_receive, active=True,
    )
    db.add(country)
    db.commit()
    db.refresh(country)
    return {"success": True, "data": _country_dict(country), "message": f"{name} añadido"}


@router.patch("/countries/{country_id}", response_model=dict)
def update_country(
    country_id: int,
    data: CountryUpdate,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    country = db.query(Country).filter(Country.id == country_id).first()
    if not country:
        raise HTTPException(status_code=404, detail="País no encontrado")

    if data.name is not None:
        country.name = data.name.strip()
    if data.currency is not None:
        country.currency = data.currency.strip().upper()
    if data.iso2 is not None:
        iso2 = data.iso2.strip().lower()
        if len(iso2) != 2 or not iso2.isalpha():
            raise HTTPException(status_code=400, detail="El código de bandera debe ser de 2 letras")
        country.iso2 = iso2
    if data.can_send is not None:
        country.can_send = data.can_send
    if data.can_receive is not None:
        country.can_receive = data.can_receive
    if data.active is not None:
        country.active = data.active

    db.commit()
    db.refresh(country)
    return {"success": True, "data": _country_dict(country), "message": "País actualizado"}


@router.delete("/countries/{country_id}", response_model=dict)
def delete_country(
    country_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Desactiva el país en vez de borrarlo.

    Las órdenes guardan el país como texto (`receiver_country`), así que
    borrar la fila dejaría el historial mostrando países que ya no existen y
    los sub-admins asignados a ese país sin referencia. Desactivar lo saca de
    los desplegables y conserva todo lo demás.
    """
    country = db.query(Country).filter(Country.id == country_id).first()
    if not country:
        raise HTTPException(status_code=404, detail="País no encontrado")
    country.active = False
    db.commit()
    return {"success": True, "data": _country_dict(country), "message": f"{country.name} desactivado"}


@router.delete("/commissions", response_model=dict)
def delete_commission_rule(
    data: CommissionRuleDelete,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    # La ruta exacta, incluidos los restos con dueno de antes.
    db.query(CommissionRule).filter_by(
        from_currency=data.from_currency,
        to_currency=data.to_currency,
        from_country=data.from_country,
        to_country=data.to_country,
    ).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "data": {}, "message": "Regla eliminada"}


def _pais_del_cartel(db: Session, nombre: str, sentido: str = "envia") -> Country:
    """El país del que va el cartel, mirando en la dirección que toca."""
    pais = db.query(Country).filter(Country.name == nombre, Country.active == True).first()
    if not pais:
        raise HTTPException(status_code=404, detail="País no encontrado")
    if sentido == "recibe":
        if not pais.can_receive:
            raise HTTPException(status_code=400, detail=f"{pais.name} no recibe envíos")
    elif not pais.can_send:
        raise HTTPException(status_code=400, detail=f"Desde {pais.name} no se puede enviar")
    return pais


def _tasa_de_ruta(db: Session, desde: Country, hacia: Country) -> Optional[float]:
    """A cuánto sale esa ruta: la tasa con la comisión de ESA ruta descontada.

    Es la misma cuenta que hace /rates/convert, que es lo que ven todas las
    calculadoras, así que la imagen y el cliente dicen lo mismo.
    """
    from services.exchange_service import get_rate
    from services.order_service import _get_commission

    tasa = get_rate(db, desde.currency, hacia.currency)
    if not tasa:
        return None
    pct = _get_commission(
        db, desde.currency, hacia.currency, None,
        from_country=desde.name, to_country=hacia.name,
    )
    return tasa * (1 - pct / 100)


# Carteles donde el precio se publica al revés: lo que cuesta UNA unidad de la
# moneda del destino, en vez de lo que vale una del origen.
#
# Chile hacia los países que trabajan en dólares o en euros. La tasa de esa
# ruta es 0,00093 y no le dice nada a nadie; invertida son 1.075 pesos por
# dólar, y el cliente multiplica: quiero recibir 100 en Ecuador, mando 107.500.
#
# Es la inversa de la tasa publicada, no el dólar del día más la comisión. La
# comisión se descuenta de lo que llega, no se suma al precio: con 988 x 1,08
# el cliente mandaría 106.800 y recibiría 99,4 dólares, y el cartel le habría
# mentido por unos centavos.
#
# El euro va igual. Ojo con no confundirlo con el cartel de lo que LLEGA, que
# publica el euro a la par a propósito: son dos carteles distintos.
PRECIO_INVERTIDO = {("Chile", "USD"), ("Chile", "EUR")}


def _publica_invertido(origen: Country, destino: Country) -> bool:
    return (origen.name, (destino.currency or "").upper()) in PRECIO_INVERTIDO


def _clave_recargo(iso2: str, sentido: str = "envia") -> str:
    from services.imagen_tasas import clave_imagen

    return f"recargo_{clave_imagen(iso2, sentido)}"


def recargos(db: Session, iso2: str, sentido: str = "envia") -> dict:
    """Porcentaje que se le suma al precio de cada país, por cartel.

    Es un margen comercial encima del precio de mercado y se escribe a mano,
    así que vive en ajustes y no se calcula: un 3% aquí significa que ese país
    se publica un 3% por encima de lo que dice la fuente.
    """
    fila = db.query(Setting).filter(Setting.key == _clave_recargo(iso2, sentido)).first()
    if not fila or not fila.value:
        return {}
    try:
        datos = json.loads(fila.value)
        return {k: float(v) for k, v in datos.items()} if isinstance(datos, dict) else {}
    except (ValueError, TypeError):
        return {}


def _filas_de_tasas(db: Session, pais: Country, sentido: str = "envia") -> list[dict]:
    """Una fila por país del listado, con la tasa de su ruta.

    En `envia`, `pais` es el origen y las filas son los destinos. En `recibe`
    es al revés: el cartel es de lo que llega a `pais` y cada fila es un país
    que le manda, con lo que vale allí un... perdón, con lo que se recibe aquí
    por una unidad de la moneda de allí.

    Salen TODOS los países del listado. Al que le falte la tasa viene con None
    y en la imagen sale con una raya: si está dado de alta, tiene que verse.

    Algunas rutas publican el precio invertido; ver PRECIO_INVERTIDO.
    """
    from services.exchange_service import get_rate
    from services.order_service import _get_commission

    recibe = sentido == "recibe"
    margenes = recargos(db, pais.iso2 or "", sentido)
    otros = db.query(Country).filter(
        Country.active == True,
        Country.can_send == True if recibe else Country.can_receive == True,
    ).order_by(Country.name).all()
    # El mismo orden que la tabla de Comisiones por ruta: la imagen es esa
    # tabla, y verlas en orden distinto no tendria explicacion.
    otros = ordena(otros, orden_paises(db))

    filas = []
    for otro in otros:
        if otro.name == pais.name:
            continue

        texto = None
        extra = margenes.get(otro.name)
        if recibe:
            # El cartel de lo que llega no cotiza la ruta, sino a cómo está
            # cada moneda: cuántas unidades por un dólar, que es el precio al
            # que se compra. En los países que ya usan el dólar eso sería 1 y
            # no dice nada, así que ahí sale un porcentaje.
            #
            # Y ahí el margen no puede multiplicar nada, porque no hay tasa:
            # es el porcentaje que se publica. Escribir 12 en Estados Unidos
            # pone 12% en el cartel, en vez de la comisión de la ruta. Sin
            # margen sigue saliendo esa comisión, como siempre.
            if (otro.currency or "").upper() == "USD":
                if extra:
                    pct = extra
                else:
                    pct = _get_commission(
                        db, otro.currency, pais.currency, None,
                        from_country=otro.name, to_country=pais.name,
                    )
                valor, texto = None, f"{pct:g}%"
            elif (otro.currency or "").upper() == "EUR":
                # El euro se publica a la par a propósito. Su cambio real anda
                # por 0,87 y el cartel diría eso, que para quien lo lee no es
                # un precio sino un número raro; la casa lo trabaja 1 a 1.
                # Con margen escrito manda el margen, igual que en los dólares.
                valor, texto = None, (f"{extra:g}%" if extra else "1 a 1")
            else:
                valor = get_rate(db, "USD", otro.currency)

            # En los demás sí hay tasa, y el margen se le suma por encima.
            if valor is not None and extra:
                valor = valor * (1 + extra / 100)
        else:
            valor = _tasa_de_ruta(db, pais, otro)
            # Hay rutas que se publican al revés; ver PRECIO_INVERTIDO.
            if valor and _publica_invertido(pais, otro):
                valor = 1 / valor

        filas.append({
            "name": otro.name,
            "iso2": otro.iso2 or "",
            "currency": otro.currency,
            "tasa": valor,
            "recargo": margenes.get(otro.name, 0),
            # Cuando lo que va escrito no es un número, viene ya hecho.
            "texto": texto,
        })

    if not filas:
        raise HTTPException(status_code=400, detail="No hay países dados de alta para ese listado")
    return filas


# ── La calculadora para compartir ───────────────────────────────────────────
#
# Un enlace público, sin sesión, con la calculadora grande y un botón que
# escribe por WhatsApp al número de ESE super admin. Lo único que cambia de un
# enlace a otro es el número: las comisiones son globales (ver rates.convert),
# así que las cifras son las mismas en todos.
#
# El enlace lleva un código al azar y no el id del super admin. Con el id, que
# va de uno en adelante, cualquiera recorre la lista entera y se lleva el
# nombre y el teléfono de todos los que tengan uno puesto.
ALFABETO_CODIGO = "abcdefghjkmnpqrstuvwxyz23456789"


def _clave_wsap(dueno_id: int) -> str:
    return f"calc_wsap_{dueno_id}"


def _clave_codigo(dueno_id: int) -> str:
    return f"calc_codigo_{dueno_id}"


def clave_dueno_calc(codigo: str) -> str:
    """De código a dueño. Lo lee también el enlace público, en rates.py."""
    return f"calc_dueno_{codigo}"


def solo_digitos(numero: str) -> str:
    """El teléfono como lo quiere wa.me: dígitos, con el país delante.

    Se escribe de muchas formas —+56 9 1234 5678, 912345678, (56) 9 1234 5678—
    y todas tienen que acabar en el mismo sitio. Un móvil chileno son nueve
    dígitos que empiezan por nueve; si llega así, se le pone el 56 delante,
    que es lo que se olvida siempre.
    """
    limpio = "".join(c for c in str(numero or "") if c.isdigit())
    if len(limpio) == 9 and limpio.startswith("9"):
        limpio = "56" + limpio
    return limpio


def codigo_de_calculadora(db: Session, dueno_id: int) -> str:
    """El código del enlace. Se crea la primera vez y ya no cambia."""
    fila = db.query(Setting).filter(Setting.key == _clave_codigo(dueno_id)).first()
    if fila and fila.value:
        return fila.value
    codigo = "".join(secrets.choice(ALFABETO_CODIGO) for _ in range(10))
    db.add(Setting(key=_clave_codigo(dueno_id), value=codigo))
    db.add(Setting(key=clave_dueno_calc(codigo), value=str(dueno_id)))
    db.commit()
    return codigo


class WhatsappIn(BaseModel):
    whatsapp: str = ""


@router.get("/calculadora", response_model=dict)
def ver_calculadora(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """El enlace para compartir y el número al que escribe su botón."""
    fila = db.query(Setting).filter(Setting.key == _clave_wsap(_admin.id)).first()
    return {
        "success": True,
        "data": {
            "whatsapp": fila.value if fila else "",
            "codigo": codigo_de_calculadora(db, _admin.id),
        },
        "message": "",
    }


@router.put("/calculadora", response_model=dict)
def guardar_calculadora(
    data: WhatsappIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda el número. Vacío quita el botón del enlace, no lo deja roto."""
    numero = solo_digitos(data.whatsapp)
    if numero and not 8 <= len(numero) <= 15:
        raise HTTPException(status_code=400, detail="Ese número no parece un teléfono")

    clave = _clave_wsap(_admin.id)
    fila = db.query(Setting).filter(Setting.key == clave).first()
    if fila:
        fila.value = numero
    else:
        db.add(Setting(key=clave, value=numero))
    db.commit()
    return {
        "success": True,
        "data": {"whatsapp": numero, "codigo": codigo_de_calculadora(db, _admin.id)},
        "message": "Guardado",
    }


def _clave_posicion(iso2: str, sentido: str = "envia") -> str:
    from services.imagen_tasas import clave_imagen

    return f"imagen_tabla_{clave_imagen(iso2, sentido)}"


def _posicion_guardada(db: Session, iso2: str, sentido: str = "envia") -> dict:
    from services.imagen_tasas import POSICION_POR_DEFECTO

    fila = db.query(Setting).filter(Setting.key == _clave_posicion(iso2, sentido)).first()
    if not fila or not fila.value:
        return dict(POSICION_POR_DEFECTO)
    try:
        return {**POSICION_POR_DEFECTO, **json.loads(fila.value)}
    except ValueError:
        return dict(POSICION_POR_DEFECTO)


class OrdenPaisesIn(BaseModel):
    orden: List[str]


@router.put("/countries/orden", response_model=dict)
def guardar_orden_paises(
    data: OrdenPaisesIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda en qué orden se enseñan los países. Uno solo para todo.

    No se valida contra la tabla de países a propósito: si un país se da de
    baja y vuelve, su sitio en la lista sigue ahí esperándolo. Los nombres que
    ya no existen no estorban, simplemente no casan con nadie.
    """
    orden = [str(x).strip() for x in data.orden if str(x).strip()]
    fila = db.query(Setting).filter(Setting.key == CLAVE_ORDEN).first()
    if fila:
        fila.value = json.dumps(orden, ensure_ascii=False)
    else:
        db.add(Setting(key=CLAVE_ORDEN, value=json.dumps(orden, ensure_ascii=False)))
    db.commit()
    return {"success": True, "data": {"orden": orden}, "message": "Orden guardado"}


class RecargoIn(BaseModel):
    pais: str
    porcentaje: float


@router.put("/commissions/imagen/recargo", response_model=dict)
def guardar_recargo(
    data: RecargoIn,
    from_country: str,
    sentido: str = "envia",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Margen que se le suma al precio de un país en ese cartel.

    Cero lo quita en vez de guardar un cero: así la lista solo tiene países
    con margen de verdad y se ve de un vistazo cuáles llevan.
    """
    pais = _pais_del_cartel(db, from_country, sentido)
    guardados = recargos(db, pais.iso2 or "", sentido)

    pct = round(float(data.porcentaje), 4)
    if abs(pct) > 100:
        raise HTTPException(status_code=400, detail="El margen no puede pasar del 100%")
    if pct:
        guardados[data.pais] = pct
    else:
        guardados.pop(data.pais, None)

    clave = _clave_recargo(pais.iso2 or "", sentido)
    fila = db.query(Setting).filter(Setting.key == clave).first()
    texto = json.dumps(guardados, ensure_ascii=False)
    if fila:
        fila.value = texto
    else:
        db.add(Setting(key=clave, value=texto))
    db.commit()
    return {"success": True, "data": guardados, "message": "Margen guardado"}


@router.get("/commissions/imagen")
def imagen_de_tasas(
    from_country: str,
    sentido: str = "envia",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Imagen con la tasa a la que se envía a cada país desde `from_country`.

    Es a cuánto se cambia una unidad de la moneda de origen, con la comisión de
    ESA ruta ya descontada: el precio real, no la tasa de mercado.

    Si hay una imagen subida para el país se usa tal cual y solo se le dibuja
    encima la tabla, donde la haya dejado el editor.
    """
    from fastapi.responses import Response
    from services import imagen_tasas

    pais = _pais_del_cartel(db, from_country, sentido)
    filas = _filas_de_tasas(db, pais, sentido)
    datos = {"name": pais.name, "iso2": pais.iso2 or "", "currency": pais.currency}
    png = imagen_tasas.generar(datos, filas,
                               _posicion_guardada(db, pais.iso2, sentido), sentido)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


# def (no async): codificar el vídeo es bloqueante y tarda segundos. En async
# def congelaría el event loop y con él todas las demás peticiones.
@router.get("/commissions/imagen/video")
def video_de_tasas(
    from_country: str,
    sentido: str = "envia",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """El mismo cartel, en movimiento, si el fondo activo se subió animado.

    Sale en MP4 con la tabla de tasas pegada sobre cada fotograma. Si la
    máquina no tuviera ffmpeg se cae a GIF, y por eso la respuesta dice de qué
    tipo es en vez de darlo por hecho.
    """
    from fastapi.responses import Response
    from services import imagen_tasas

    pais = _pais_del_cartel(db, from_country, sentido)
    filas = _filas_de_tasas(db, pais, sentido)
    datos = {"name": pais.name, "iso2": pais.iso2 or "", "currency": pais.currency}
    try:
        cuerpo, ext = imagen_tasas.generar_video(
            datos, filas, _posicion_guardada(db, pais.iso2, sentido), sentido)
    except ValueError as e:
        # Falta el fondo animado o el GIF no se puede leer: es algo que el
        # super-admin puede arreglar subiendo otro, así que se le dice.
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        log.exception("[tasas] no se pudo armar el vídeo de %s", pais.name)
        raise HTTPException(status_code=500, detail="No se pudo armar el vídeo")

    tipo = "video/mp4" if ext == "mp4" else "image/gif"
    return Response(content=cuerpo, media_type=tipo, headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="tasas-{pais.iso2 or "cartel"}.{ext}"',
    })


@router.get("/commissions/imagen/editor", response_model=dict)
def editor_de_imagen(
    from_country: str,
    sentido: str = "envia",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Lo que necesita el editor: si hay fondo, dónde va la tabla y qué filas.

    Las filas van ya formateadas igual que en la imagen, para que lo que se
    arrastra en pantalla sea lo mismo que va a salir.
    """
    from services.imagen_tasas import (
        ANCHO, ALTO, ANCHO_FINAL, ALTO_FINAL, abrevia, formatea_tasa,
        listar_fondos, ruta_fondo,
    )

    pais = _pais_del_cartel(db, from_country, sentido)
    return {
        "success": True,
        "data": {
            "lienzo": {"ancho": ANCHO_FINAL, "alto": ALTO_FINAL},
            # El tamaño exacto al que conviene subir la imagen. No es el del
            # lienzo: el cartel se dibuja al doble y se guarda al doble, así
            # que una imagen de 560x827 se tendría que ampliar y saldría
            # blanda. Lo manda el servidor para que no haya dos sitios
            # diciendo la medida y un día no coincidan.
            "subida": {"ancho": ANCHO, "alto": ALTO},
            "tiene_fondo": bool(ruta_fondo(pais.iso2 or "", sentido)),
            # Las imágenes guardadas de este país: la normal, la de fiestas
            # patrias, la del Cyber... y cuál está en uso.
            "fondos": listar_fondos(pais.iso2 or "", sentido),
            "posicion": _posicion_guardada(db, pais.iso2, sentido),
            # El orden completo, no solo el de estas filas: quien reordene
            # desde aqui tiene que devolver la lista entera o los paises que no
            # salen en este listado perderian su sitio.
            "orden": orden_paises(db),
            "filas": [
                {
                    "name": f["name"], "iso2": f["iso2"], "currency": f["currency"],
                    "abrev": abrevia(f["name"]),
                    "tasa": f["texto"] or formatea_tasa(f["tasa"]),
                    # Para que la casilla del margen enseñe lo que hay guardado.
                    "recargo": f.get("recargo") or 0,
                }
                for f in _filas_de_tasas(db, pais, sentido)
            ],
        },
        "message": "",
    }


@router.get("/commissions/imagen/fondo")
def ver_fondo(
    from_country: str,
    sentido: str = "envia",
    fondo_id: Optional[str] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """La imagen subida de ese país, para pintarla debajo del editor."""
    from fastapi.responses import FileResponse
    from services.imagen_tasas import ruta_fondo

    pais = _pais_del_cartel(db, from_country, sentido)
    if fondo_id:
        from services.imagen_tasas import _carpeta, clave_imagen
        ruta = os.path.join(_carpeta(clave_imagen(pais.iso2 or "", sentido)), f"{fondo_id}.jpg")
        ruta = ruta if os.path.exists(ruta) else None
    else:
        ruta = ruta_fondo(pais.iso2 or "", sentido)
    if not ruta:
        raise HTTPException(status_code=404, detail="Ese listado no tiene imagen de fondo")
    return FileResponse(ruta, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})


# def (no async): lee el fichero y lo convierte con Pillow, que es bloqueante.
# En async def eso congelaría el event loop y con él todas las demás peticiones.
@router.post("/commissions/imagen/fondo", response_model=dict)
def subir_fondo(
    from_country: str,
    sentido: str = "envia",
    titulo: str = "",
    fondo_id: Optional[str] = None,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Sube la imagen de fondo de un país. Se guarda recortada a 560x827."""
    from services.imagen_tasas import guardar_fondo

    pais = _pais_del_cartel(db, from_country, sentido)
    if not pais.iso2:
        raise HTTPException(status_code=400, detail=f"{pais.name} no tiene código de país")

    permitidas = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif"}
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in permitidas:
        raise HTTPException(
            status_code=400,
            detail="Ese tipo de archivo no sirve. Acepta JPG, PNG, GIF, WEBP o HEIC.",
        )

    datos = file.file.read()
    # Un GIF animado pesa mucho más que una foto quieta, y el tope de 12 MB
    # dejaba fuera casi cualquiera. Se guarda tal cual —de él sale el vídeo—,
    # así que el límite va por el tipo de archivo.
    tope = 40 if ext in (".gif", ".webp") else 12
    if len(datos) > tope * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"La imagen pesa más de {tope} MB")
    try:
        entrada = guardar_fondo(pais.iso2, datos, sentido, titulo or "", fondo_id)
    except Exception:
        raise HTTPException(status_code=400, detail="No se pudo leer esa imagen")

    return {"success": True, "data": entrada, "message": f"Imagen de {pais.name} guardada"}


@router.delete("/commissions/imagen/fondo", response_model=dict)
def quitar_fondo(
    from_country: str,
    sentido: str = "envia",
    fondo_id: Optional[str] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Quita la imagen subida. El país vuelve a la versión automática."""
    from services.imagen_tasas import borrar_fondo

    pais = _pais_del_cartel(db, from_country, sentido)
    if not borrar_fondo(pais.iso2 or "", sentido, fondo_id):
        raise HTTPException(status_code=404, detail="Esa imagen no existe")
    return {"success": True, "data": None, "message": "Imagen eliminada"}


class FondoIn(BaseModel):
    titulo: Optional[str] = None


@router.patch("/commissions/imagen/fondo/{fondo_id}", response_model=dict)
def usar_fondo(
    fondo_id: str,
    from_country: str,
    data: FondoIn = None,
    sentido: str = "envia",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Pone esa imagen como la que se usa, o le cambia el título.

    Con `titulo` renombra; sin él, la activa. Solo puede haber una activa: es
    la que sale en el cartel hasta que se elija otra.
    """
    from services.imagen_tasas import activar_fondo, renombrar_fondo

    pais = _pais_del_cartel(db, from_country, sentido)
    iso2 = pais.iso2 or ""

    if data and data.titulo is not None:
        if not renombrar_fondo(iso2, fondo_id, data.titulo, sentido):
            raise HTTPException(status_code=404, detail="Esa imagen no existe")
        return {"success": True, "data": None, "message": "Nombre guardado"}

    if not activar_fondo(iso2, fondo_id, sentido):
        raise HTTPException(status_code=404, detail="Esa imagen no existe")
    return {"success": True, "data": None, "message": "Ahora se usa esta imagen"}


class PosicionTablaIn(BaseModel):
    x: int
    y: int
    ancho: Optional[int] = None
    alto: Optional[int] = None
    letra: Optional[int] = None
    negrita: Optional[bool] = None
    etiqueta: Optional[str] = None


@router.put("/commissions/imagen/tabla", response_model=dict)
def mover_tabla(
    from_country: str,
    data: PosicionTablaIn,
    sentido: str = "envia",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda dónde va el bloque de países y tasas sobre la imagen del país."""
    from services.imagen_tasas import ANCHO_FINAL, ALTO_FINAL, ETIQUETAS

    pais = _pais_del_cartel(db, from_country, sentido)
    actual = _posicion_guardada(db, pais.iso2, sentido)
    ancho = int(data.ancho or actual["ancho"])
    alto = int(data.alto or actual["alto"])
    letra = int(data.letra or actual.get("letra") or 100)

    # Se deja salir un poco por los bordes —a veces se quiere el bloque a
    # sangre— pero no tanto como para perderlo de vista y no poder recuperarlo.
    margen = 40
    posicion = {
        "x": max(-margen, min(int(data.x), ANCHO_FINAL - margen)),
        "y": max(-margen, min(int(data.y), ALTO_FINAL - margen)),
        "ancho": max(120, min(ancho, ANCHO_FINAL)),
        "alto": max(80, min(alto, ALTO_FINAL)),
        # Tamaño de letra en %. El dibujo no deja que desborde la pastilla,
        # así que pasarse solo significa que deja de crecer.
        "letra": max(50, min(letra, 220)),
        # `or` no vale aquí: apagar la negrita manda False y se perdería.
        "negrita": (data.negrita if data.negrita is not None
                    else actual.get("negrita", True)),
        # Qué se escribe en cada fila: el país, su abreviatura o la divisa.
        "etiqueta": (data.etiqueta if data.etiqueta in ETIQUETAS
                     else actual.get("etiqueta", "pais")),
    }

    clave = _clave_posicion(pais.iso2, sentido)
    fila = db.query(Setting).filter(Setting.key == clave).first()
    if fila:
        fila.value = json.dumps(posicion)
    else:
        db.add(Setting(key=clave, value=json.dumps(posicion)))
    db.commit()
    return {"success": True, "data": posicion, "message": "Posición guardada"}


@router.delete("/commissions/imagen/tabla", response_model=dict)
def centrar_tabla(
    from_country: str,
    sentido: str = "envia",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Devuelve el bloque a su sitio de fábrica."""
    from services.imagen_tasas import POSICION_POR_DEFECTO

    pais = _pais_del_cartel(db, from_country, sentido)
    db.query(Setting).filter(Setting.key == _clave_posicion(pais.iso2, sentido)).delete()
    db.commit()
    return {"success": True, "data": dict(POSICION_POR_DEFECTO), "message": "Posición restablecida"}


@router.get("/commissions/preview", response_model=dict)
def preview_commission(
    from_currency: str,
    to_currency: str,
    amount: float,
    from_country: Optional[str] = None,
    to_country: Optional[str] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    from services.order_service import _get_commission
    from services.exchange_service import get_rate
    pct = _get_commission(db, from_currency, to_currency, admin.id,
                          from_country=from_country, to_country=to_country)
    rate = get_rate(db, from_currency, to_currency)
    fee = round(amount * pct / 100, 2)
    net = amount - fee
    received = round(net * rate, 2) if rate else None
    return {
        "success": True,
        "data": {
            "from_currency": from_currency,
            "to_currency": to_currency,
            "amount": amount,
            "commission_pct": pct,
            "fee": fee,
            "net_amount": net,
            "rate": rate,
            "amount_received": received,
        },
        "message": "",
    }


# ── Retenciones ───────────────────────────────────────────────

class LiberarIn(BaseModel):
    confiable: bool = False


class RechazarRetenidaIn(BaseModel):
    motivo: str


@router.get("/holds", response_model=dict)
def listar_retenciones(
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Envíos detenidos esperando revisión.

    Solo los de los clientes de este super-admin: una retención incluye el
    nombre del receptor y el monto, y eso no se comparte entre cuentas.
    """
    filas = db.query(Order).filter(
        Order.status == "retenido",
        Order.deleted_at == None,
        Order.super_admin_id == admin.id,
    ).order_by(Order.created_at.desc()).all()

    salida = []
    for o in filas:
        cliente = db.query(User).filter(User.id == o.client_id).first()
        salida.append({
            "id": o.id,
            "order_number": o.order_number,
            "amount_sent": o.amount_sent,
            "currency_from": o.currency_from,
            "amount_received": o.amount_received,
            "currency_to": o.currency_to,
            "receiver_name": o.receiver_name,
            "receiver_country": o.receiver_country,
            "receiver_id_num": o.receiver_id_num,
            "payment_method": o.payment_method,
            "hold_reason": o.hold_reason,
            "paid_at": o.paid_at.isoformat() if o.paid_at else None,
            "created_at": o.created_at.isoformat() if o.created_at else None,
            "cliente": {
                "id": cliente.id if cliente else None,
                "full_name": cliente.full_name if cliente else None,
                "email": cliente.email if cliente else None,
                "phone": cliente.phone if cliente else None,
                "document_type": getattr(cliente, "document_type", None) if cliente else None,
                "document_number": getattr(cliente, "document_number", None) if cliente else None,
                "email_verified": bool(getattr(cliente, "email_verified_at", None)) if cliente else False,
                "is_trusted": bool(getattr(cliente, "is_trusted", False)) if cliente else False,
            } if cliente else None,
        })

    return {"success": True, "data": salida, "message": ""}


@router.post("/holds/{order_id}/release", response_model=dict)
def liberar_retencion(
    order_id: int,
    data: LiberarIn,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Deja pasar el envío: se asigna encargado y sigue su curso normal."""
    from datetime import datetime, timezone

    order = db.query(Order).filter(
        Order.id == order_id,
        Order.status == "retenido",
        Order.deleted_at == None,
        Order.super_admin_id == admin.id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Retención no encontrada")

    order.status = "en_proceso"
    order.sub_admin_id = find_sub_admin_for_country(db, order.receiver_country, order.super_admin_id)
    order.released_at = datetime.now(timezone.utc)
    order.released_by_id = admin.id

    # Marcar al cliente como confiable es opcional y va aquí a propósito: es
    # el momento en que alguien acaba de comprobar quién es. Sus próximos
    # envíos ya no se retienen.
    if data.confiable and order.client_id:
        cliente = db.query(User).filter(User.id == order.client_id).first()
        if cliente:
            cliente.is_trusted = True

    db.commit()
    db.refresh(order)

    try:
        from services.notification_service import notify_status_change, notify_sub_admin
        notify_status_change(db, order, "retenido", "en_proceso")
        if order.sub_admin_id:
            notify_sub_admin(db, order, order.sub_admin_id)
    except Exception as e:
        log.error("[retencion] liberada pero fallaron las notificaciones: %s", e)

    return {"success": True, "data": None, "message": f"{order.order_number} liberada"}


@router.post("/holds/{order_id}/reject", response_model=dict)
def rechazar_retencion(
    order_id: int,
    data: RechazarRetenidaIn,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Rechaza el envío retenido.

    No devuelve el dinero: eso se hace fuera, por el mismo medio por el que
    entró. Aquí solo se deja constancia de que no se va a entregar.
    """
    motivo = (data.motivo or "").strip()
    if not motivo:
        raise HTTPException(status_code=400, detail="Escribe el motivo del rechazo")

    order = db.query(Order).filter(
        Order.id == order_id,
        Order.status == "retenido",
        Order.deleted_at == None,
        Order.super_admin_id == admin.id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Retención no encontrada")

    order.status = "rechazado"
    order.rejection_reason = motivo
    db.commit()

    try:
        from services.notification_service import notify_status_change
        notify_status_change(db, order, "retenido", "rechazado")
    except Exception as e:
        log.error("[retencion] rechazada pero fallaron las notificaciones: %s", e)

    return {"success": True, "data": None, "message": f"{order.order_number} rechazada"}


class ConfiableIn(BaseModel):
    is_trusted: bool


@router.put("/users/{user_id}/trusted", response_model=dict)
def marcar_confiable(
    user_id: int,
    data: ConfiableIn,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Marca o desmarca a un cliente como confiable."""
    cliente = db.query(User).filter(
        User.id == user_id,
        User.deleted_at == None,
    ).first()
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if cliente.role == "client" and cliente.super_admin_id != admin.id:
        raise HTTPException(status_code=403, detail="Ese cliente no es tuyo")

    cliente.is_trusted = bool(data.is_trusted)
    db.commit()
    return {
        "success": True,
        "data": {"is_trusted": cliente.is_trusted},
        "message": "Cliente marcado como confiable" if cliente.is_trusted else "Marca de confianza retirada",
    }


# ── Correo saliente (SMTP) ────────────────────────────────
#
# Sin esto la verificación por correo está escrita pero muerta: no hay por
# dónde meter las credenciales. Se guardan cifradas, igual que las de Stripe o
# Koywe, y la contraseña nunca vuelve al navegador.


class SmtpIn(BaseModel):
    email_verificacion_activa: Optional[str] = None
    email_provider: Optional[str] = None
    email_api_key: Optional[str] = None
    gmail_service_account: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[str] = None
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from: Optional[str] = None


def _gmail_resumen(crudo: str) -> Optional[dict]:
    """De quién es la cuenta de servicio guardada, sin su clave privada."""
    if not crudo:
        return None
    import json
    try:
        sa = json.loads(crudo)
    except Exception:
        return {"invalido": True}
    return {
        "client_email": sa.get("client_email"),
        "client_id": sa.get("client_id"),
        "project_id": sa.get("project_id"),
    }


@router.get("/smtp", response_model=dict)
def get_smtp(db: Session = Depends(get_db), _admin: User = Depends(require_super_admin)):
    from services import email_service as em
    from services import secret_store as ss

    def leer(clave):
        return (ss.get_secret(db, clave) or "").strip()

    # Host, puerto y remitente van enteros: no son secretos y verlos completos
    # es lo que permite comprobar que el servidor es el que toca.
    return {
        "success": True,
        "data": {
            "email_provider": em.proveedor(),
            "email_api_key": ss.mask(leer(em.CLAVE_API_KEY)),
            # Del JSON solo sale de quién es: la clave privada no vuelve al
            # navegador, pero el correo de la cuenta y su id de cliente son
            # justo lo que hay que copiar en la consola de administración.
            "gmail_service_account": _gmail_resumen(leer(em.CLAVE_GMAIL_SA)),
            "smtp_host": leer(em.CLAVE_HOST),
            "smtp_port": leer(em.CLAVE_PUERTO) or "587",
            "smtp_user": leer(em.CLAVE_USUARIO),
            "smtp_password": ss.mask(leer(em.CLAVE_PASSWORD)),
            "smtp_from": leer(em.CLAVE_REMITENTE),
            "activa": em.activa(),
            "credenciales_listas": em.credenciales_listas(),
            "listo": em.configurado(),
            # Los puertos SMTP están cerrados de salida en el droplet. La
            # pantalla lo avisa para que nadie pierda una tarde peleando con
            # una contraseña que está bien.
            "smtp_bloqueado": True,
        },
        "message": "",
    }


@router.put("/smtp", response_model=dict)
def save_smtp(
    data: SmtpIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda las credenciales. Un campo vacío no borra: se manda BORRAR."""
    from services import email_service as em
    from services import secret_store as ss

    guardados = []
    for campo in em.CAMPOS:
        valor = getattr(data, campo, None)
        if valor is None:
            continue
        valor = valor.strip()
        if campo == em.CLAVE_ACTIVA:
            # Aquí "0" es una respuesta, no un campo sin rellenar.
            ss.set_secret(db, campo, "1" if valor == "1" else "0")
            guardados.append("verificación " + ("activada" if valor == "1" else "desactivada"))
            continue
        if not valor:
            continue
        if valor == "BORRAR":
            ss.set_secret(db, campo, "")
            guardados.append(f"{campo} borrado")
            continue
        if campo == em.CLAVE_GMAIL_SA:
            import json
            try:
                sa = json.loads(valor)
            except Exception:
                raise HTTPException(status_code=400, detail="Eso no es un JSON válido. Pega el archivo entero que descarga Google.")
            faltan = [c for c in ("client_email", "private_key", "client_id") if not sa.get(c)]
            if faltan:
                raise HTTPException(
                    status_code=400,
                    detail=f"Al JSON le falta {', '.join(faltan)}. Tiene que ser la clave de una cuenta de servicio, no la de un cliente OAuth.",
                )
        if campo == em.CLAVE_PROVEEDOR:
            valor = valor.strip().lower()
            if valor not in em.PROVEEDORES:
                raise HTTPException(status_code=400, detail=f"Proveedor no válido: {valor}")
        if campo == em.CLAVE_PUERTO:
            try:
                int(valor)
            except ValueError:
                raise HTTPException(status_code=400, detail="El puerto tiene que ser un número (587 o 465)")
        ss.set_secret(db, campo, valor)
        guardados.append(campo)

    if not guardados:
        return {"success": True, "data": {}, "message": "No había nada que guardar"}
    # forzar: el cache de 30 segundos haría que la pantalla siguiera diciendo
    # "sin configurar" justo después de guardar.
    return {"success": True, "data": {"listo": em.configurado(forzar=True)}, "message": "Guardado"}


@router.post("/smtp/test", response_model=dict)
def test_smtp(db: Session = Depends(get_db), _admin: User = Depends(require_super_admin)):
    """Comprueba las credenciales sin escribirle a nadie."""
    from services import email_service as em

    ok, motivo = em.probar_conexion()
    if not ok:
        raise HTTPException(status_code=400, detail=motivo)
    return {"success": True, "data": {}, "message": motivo}


@router.post("/clients/{user_id}/verify-email", response_model=dict)
def verificar_correo_a_mano(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Marca el correo de un cliente como verificado desde el panel.

    Es la salida para el cliente que no recibe el código —buzón lleno, correo
    corporativo que filtra, o los que ya estaban registrados antes de que esto
    existiera—. Queda a criterio del admin, que es quien conoce al cliente.
    """
    from datetime import datetime, timezone

    cliente = db.query(User).filter(User.id == user_id, User.deleted_at == None).first()
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if cliente.role == "client" and cliente.super_admin_id != admin.id:
        raise HTTPException(status_code=403, detail="Ese cliente no es tuyo")

    cliente.email_verified_at = datetime.now(timezone.utc)
    db.commit()
    return {"success": True, "data": {"email_verified": True}, "message": "Correo marcado como verificado"}

"""Cobro con tarjeta (Stripe).

Regla de oro: el navegador no decide si una orden está pagada. El cliente
puede editar la respuesta de JavaScript, cerrar la pestaña a mitad o abrir la
URL de éxito a mano. La única señal que mueve una orden a en_proceso es el
webhook firmado que manda Stripe.
"""
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from urllib.parse import parse_qsl
from sqlalchemy.orm import Session

from database import SessionLocal, get_db
from models.order import Order
from models.user import User
from models.stripe_account import StripeAccount
from auth.dependencies import get_current_user, get_current_user_optional, require_super_admin
from services import stripe_service, koywe_service, global66_service, haulmer_service
from services.order_service import find_sub_admin_for_country

router = APIRouter(prefix="/api/payments", tags=["payments"])
log = logging.getLogger("ppa")


def frontend_base() -> str:
    """Dominio al que vuelve el cliente despues de pagar.

    FRONTEND_URL puede llevar varios origenes separados por coma mientras se
    cambia de dominio (ver main.py). Aqui hace falta UNO: el primero, que es el
    canonico. Sin esto la lista entera acababa pegada dentro de la URL de vuelta
    y el cliente terminaba en una direccion que no existe.
    """
    valor = os.environ.get("FRONTEND_URL", "")
    primero = valor.split(",")[0].strip().rstrip("/")
    return primero or "https://cambios.ksatokio.com"

# Los errores de Stripe se devuelven como 400, no como 502/503. El sitio está
# detrás de Cloudflare, que reemplaza cualquier 5xx del origen por su propia
# pantalla ("The origin web server returned an invalid or incomplete
# response"): el admin veía un error de infraestructura en vez del motivo
# real, que era una casilla sin rellenar en su panel de Stripe.


@router.get("/config", response_model=dict)
def payment_config(quien: Optional[User] = Depends(get_current_user_optional)):
    """Lo que el navegador necesita saber para pintar el formulario.

    `quien` es opcional: la web sin sesion tambien pide esto. Sirve para anadir
    las cuentas de cobro del super-admin de quien pregunta, que son distintas
    para cada uno y no pueden ir en una respuesta comun.
    """
    # El catálogo entero de una vez: el selector cambia de moneda sin volver a
    # preguntar. Sale de la API de Koywe (cacheado), no de una lista nuestra,
    # y viene vacío si no está configurado o si no responde — así nadie elige
    # un método que después no se puede cobrar.
    koywe_metodos = koywe_service.metodos_publicos()
    # Monedas en las que Koywe tiene una cuenta bancaria emitida Y ya se
    # rellenó el titular. El cliente que elija "Transferencia" en una de ellas
    # ve esos datos en vez de los de una cuenta nuestra, y el dinero cae
    # directo en el saldo de su país.
    try:
        koywe_cuentas = koywe_service.cuentas_completas()
    except Exception as e:
        log.warning("[koywe] cuentas no disponibles para /config: %s", e)
        koywe_cuentas = {}

    # Umbral de retencion, para poder avisar ANTES de que pague. Retener sin
    # haberlo advertido es peor: el cliente ya puso el dinero.
    from database import SessionLocal
    from services import retencion_service, cuentas_propias
    _db = SessionLocal()
    cuentas_admin = {}
    monedas_tarjeta = list(stripe_service.CARD_CURRENCIES)
    # Haulmer cobra siempre en pesos chilenos, pase lo que pase con la moneda
    # del envío: si el cliente envía dólares, se le cobra el equivalente en
    # CLP. Por eso la lista no es la de monedas que admite —admite una— sino
    # aquellas desde las que sabemos convertir hoy.
    haulmer_monedas = []
    # Y la tasa de cada una, solo para poder enseñar la cifra aproximada antes
    # de que el cliente se comprometa. La que se cobra la calcula el backend al
    # abrir el cobro, con la tasa de ese momento.
    haulmer_tasas = {}
    try:
        retencion = {
            "activa": retencion_service.activa(_db),
            "umbral_clp": retencion_service.umbral_clp(_db),
        }
        # Las cuentas del super-admin de quien pregunta, en las monedas que
        # Koywe no cubre. Sin sesion no hay dueno y va vacio: el selector de
        # moneda de la pantalla de envio solo ofrece transferencia donde
        # realmente hay a donde transferir.
        if quien is not None:
            dueno = quien.id if quien.role == "admin" else quien.super_admin_id
            for moneda in cuentas_propias.MONEDAS:
                propias = cuentas_propias.para_cliente(_db, dueno, moneda)
                if propias:
                    # La primera es la que se enseña por defecto; van todas
                    # para que el cliente pueda elegir banco.
                    cuentas_admin[moneda] = {**propias[0], "todas": propias}
            # Y se quitan las monedas donde su super-admin apago la tarjeta.
            # Esta pantalla decide el metodo ANTES de que exista la orden, asi
            # que sin filtrar aqui el boton seguia saliendo al crear el envio y
            # solo desaparecia despues.
            monedas_tarjeta = [
                m for m in monedas_tarjeta
                if cuentas_propias.tarjeta_activa(_db, dueno, m)
            ]
            # Lo mismo con la tarjeta que sirve Koywe (CARD_PAYMENT en CLP):
            # es otro boton "Tarjeta" y el interruptor tiene que quitarlo
            # tambien, o apagarlo en Chile no hacia nada.
            koywe_metodos = {
                mon: [x for x in lista if not koywe_service.es_tarjeta(x.get("codigo"))]
                     if not cuentas_propias.tarjeta_activa(_db, dueno, mon) else lista
                for mon, lista in koywe_metodos.items()
            }
            # Y la cuenta de la integracion se retira donde este apagada, para
            # que el navegador caiga en la propia. El frontend prefiere la de
            # Koywe cuando existe, asi que dejarla aqui la haria ganar igual.
            koywe_cuentas = {
                mon: c for mon, c in koywe_cuentas.items()
                if cuentas_propias.usa_integracion(_db, dueno, mon)
            }
            # Haulmer va con el mismo interruptor de tarjeta que Stripe: al
            # cliente le da igual quién cobra, ve «tarjeta», y apagarla en un
            # país tiene que quitar los dos botones.
            if haulmer_service.pasarela_lista() or haulmer_service.link_de_pago():
                from services.exchange_service import get_rate
                for moneda in cuentas_propias.MONEDAS:
                    if not cuentas_propias.tarjeta_activa(_db, dueno, moneda):
                        continue
                    if moneda == haulmer_service.MONEDA:
                        haulmer_monedas.append(moneda)
                        haulmer_tasas[moneda] = 1
                        continue
                    # Sin tasa a CLP no se puede cobrar: mejor no ofrecerlo que
                    # llevar al cliente a un error al final del formulario.
                    tasa = get_rate(_db, moneda, haulmer_service.MONEDA)
                    if tasa:
                        haulmer_monedas.append(moneda)
                        haulmer_tasas[moneda] = tasa
    except Exception as e:
        log.warning("[config] no se pudieron leer ajustes del cliente: %s", e)
        retencion = {"activa": False, "umbral_clp": None}
    finally:
        _db.close()

    return {
        "success": True,
        "data": {
            "retencion": retencion,
            # Cuentas de cobro propias del super-admin, por moneda. Se suman a
            # las de Koywe, que solo existen en MXN, ARS y CLP.
            "cuentas_propias": cuentas_admin,
            "enabled": stripe_service.is_configured(),
            "publishable_key": stripe_service.publishable_key(),
            "currencies": monedas_tarjeta,
            # El link de pago va aparte de la pasarela: no necesita
            # credenciales, solo la dirección del link.
            "link_pago": {
                "enabled": bool(haulmer_monedas) and bool(haulmer_service.link_de_pago()),
                "url": haulmer_service.link_de_pago(),
                "currencies": haulmer_monedas,
                "tasas": haulmer_tasas,
                "moneda": haulmer_service.MONEDA,
            },
            "haulmer": {
                "enabled": bool(haulmer_monedas) and haulmer_service.pasarela_lista(),
                # Desde qué monedas se puede pagar con él. El cargo siempre sale
                # en CLP.
                "currencies": haulmer_monedas,
                "tasas": haulmer_tasas,
                "moneda": haulmer_service.MONEDA,
                "nombre": "Tarjeta (Haulmer)",
            },
            "koywe": {
                "enabled": bool(koywe_metodos),
                "currencies": sorted(koywe_metodos.keys()),
                "methods": koywe_metodos,
                "transfer_accounts": koywe_cuentas,
                # Tipos de documento válidos por moneda, para el desplegable
                # que se le pide al pagador cuando el método lo exige.
                "documentos": {
                    moneda: koywe_service.documentos_de(moneda) for moneda in koywe_metodos
                },
            },
        },
        "message": "",
    }


# def y no async def: la librería de Stripe es síncrona y sale a la red. En
# async def bloquearía el event loop y con él el chat y todo lo demás.
@router.post("/orders/{order_id}/intent", response_model=dict)
def create_intent(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.client_id == current_user.id,
        Order.deleted_at == None,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if (order.payment_method or "").lower() != "tarjeta":
        raise HTTPException(status_code=400, detail="Esta orden no es de pago con tarjeta")
    if order.paid_at:
        raise HTTPException(status_code=400, detail="Esta orden ya está pagada")
    if (order.currency_from or "").upper() not in stripe_service.CARD_CURRENCIES:
        raise HTTPException(
            status_code=400,
            detail=f"El pago con tarjeta solo está disponible en {' y '.join(stripe_service.CARD_CURRENCIES)}",
        )
    # El interruptor por país se comprueba también aquí, no solo al pintar el
    # menú: esconder un botón no es cerrar una puerta, y esta es la llamada que
    # de verdad crea el cobro.
    from services import cuentas_propias
    if not cuentas_propias.tarjeta_activa(db, order.super_admin_id, (order.currency_from or "").upper()):
        raise HTTPException(
            status_code=400,
            detail="El pago con tarjeta no está disponible para este país",
        )

    try:
        result = stripe_service.create_payment_intent(order, db)
    except stripe_service.StripeNotConfigured as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Stripe rechazó la operación: {e}")

    order.payment_intent_id = result["payment_intent_id"]
    db.commit()

    return {
        "success": True,
        "data": {
            "client_secret": result["client_secret"],
            "publishable_key": stripe_service.publishable_key(),
            # Si la orden se cobra en la cuenta de un admin, Stripe.js tiene
            # que inicializarse apuntando a esa cuenta o el client_secret no
            # se puede confirmar.
            "connected_account_id": result.get("connected_account_id"),
        },
        "message": "",
    }


# ── Claves de la plataforma ───────────────────────────────────────────────────


class StripeKeysIn(BaseModel):
    secret_key: Optional[str] = None
    publishable_key: Optional[str] = None
    webhook_secret: Optional[str] = None
    connect_webhook_secret: Optional[str] = None


@router.get("/stripe/keys", response_model=dict)
def get_stripe_keys(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Estado de las claves. Nunca devuelve los secretos completos.

    La clave pública sí va entera: es la que el navegador usa de todos modos.
    Las secretas salen enmascaradas (sk_live_••••4242), lo justo para saber
    cuál está puesta sin poder copiarla desde aquí.
    """
    from services import secret_store as ss

    modo = stripe_service.get_mode()
    k = stripe_service.clave_de

    def leer(nombre, m):
        return ss.get_secret(db, k(nombre, m))

    secreta = leer(stripe_service.CLAVE_SECRETA, modo)
    webhook = leer(stripe_service.CLAVE_WEBHOOK, modo)
    connect = leer(stripe_service.CLAVE_WEBHOOK_CONNECT, modo)

    # Qué hay guardado en el OTRO modo, para que el interruptor avise antes de
    # cambiar en vez de dejar el cobro apagado sin explicación.
    otro = "live" if modo == "test" else "test"
    otro_listo = bool(leer(stripe_service.CLAVE_SECRETA, otro) and leer(stripe_service.CLAVE_WEBHOOK, otro))

    return {
        "success": True,
        "data": {
            "modo": modo,
            "secret_key": ss.mask(secreta),
            "publishable_key": stripe_service.publishable_key(),
            "webhook_secret": ss.mask(webhook),
            "connect_webhook_secret": ss.mask(connect),
            "listo": bool(secreta and webhook),
            "otro_modo_listo": otro_listo,
            # Si la clave viene del .env no se puede editar desde aquí: se
            # sobrescribiría la de la base y seguiría mandando la del entorno.
            "desde_env": bool(not secreta and modo == "live" and os.environ.get("STRIPE_SECRET_KEY")),
        },
        "message": "",
    }


class ModoIn(BaseModel):
    modo: str


@router.put("/stripe/mode", response_model=dict)
def cambiar_modo(
    data: ModoIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Cambia entre claves de prueba y reales.

    No borra nada: cada juego de claves se queda en su sitio y esto solo
    decide cuál se usa. Cambiar a un modo sin claves apaga el pago con
    tarjeta, que es lo correcto — mejor oculto que cobrando con las claves
    equivocadas.
    """
    if data.modo not in stripe_service.MODOS:
        raise HTTPException(status_code=400, detail="Modo inválido")
    stripe_service.set_mode(db, data.modo)
    return {
        "success": True,
        "data": {"modo": data.modo, "listo": stripe_service.is_configured()},
        "message": "Modo de prueba activado" if data.modo == "test" else "Modo real activado",
    }


@router.put("/stripe/keys", response_model=dict)
def save_stripe_keys(
    data: StripeKeysIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda las claves cifradas.

    Un campo vacío o ausente NO borra la clave existente: el formulario nunca
    recibe los secretos, así que enviarlos vacíos es lo normal cuando el admin
    solo quiere cambiar uno. Para borrar se manda la palabra BORRAR.
    """
    from services import secret_store as ss

    campos = [
        # rk_ son las claves restringidas. Se aceptan, pero tienen que llevar
        # permisos de PaymentIntents y de Connect (cuentas y enlaces de alta);
        # si les falta alguno, Stripe responde con un error de permisos al
        # usarla, no al guardarla.
        (data.secret_key, stripe_service.CLAVE_SECRETA,
         ("sk_test_", "sk_live_", "rk_test_", "rk_live_"), "clave secreta"),
        (data.publishable_key, stripe_service.CLAVE_PUBLICA, ("pk_test_", "pk_live_"), "clave publicable"),
        (data.webhook_secret, stripe_service.CLAVE_WEBHOOK, ("whsec_",), "secreto del webhook"),
        (data.connect_webhook_secret, stripe_service.CLAVE_WEBHOOK_CONNECT, ("whsec_",), "secreto del webhook de Connect"),
    ]

    modo = stripe_service.get_mode()

    guardadas = []
    for valor, clave, prefijos, etiqueta in campos:
        if valor is None:
            continue
        valor = valor.strip()
        if not valor:
            continue
        if valor == "BORRAR":
            ss.set_secret(db, stripe_service.clave_de(clave, modo), "")
            guardadas.append(f"{etiqueta} borrada")
            continue
        if not valor.startswith(prefijos):
            raise HTTPException(
                status_code=400,
                detail=f"La {etiqueta} debería empezar por {' o '.join(prefijos)}",
            )
        # Pegar una clave real teniendo puesto el modo prueba (o al revés) es
        # el error que acaba cobrando de verdad a un cliente sin querer. El
        # prefijo lo delata, así que se rechaza en vez de guardarlo.
        if "_test_" in valor and modo == "live":
            raise HTTPException(
                status_code=400,
                detail=f"Esa {etiqueta} es de prueba y estás en modo real. Cambia el interruptor a «Prueba» y vuelve a pegarla.",
            )
        if "_live_" in valor and modo == "test":
            raise HTTPException(
                status_code=400,
                detail=f"Esa {etiqueta} es real y estás en modo prueba. Cambia el interruptor a «Real» y vuelve a pegarla.",
            )
        ss.set_secret(db, stripe_service.clave_de(clave, modo), valor)
        guardadas.append(etiqueta)

    if not guardadas:
        return {"success": True, "data": {}, "message": "No había nada que guardar"}

    return {"success": True, "data": {}, "message": "Guardado: " + ", ".join(guardadas)}


# ── Haulmer / TUU Pago Online (tarjeta, cobrada en pesos chilenos) ────────


class HaulmerKeysIn(BaseModel):
    haulmer_rut: Optional[str] = None
    haulmer_api_key: Optional[str] = None
    haulmer_account_id: Optional[str] = None
    haulmer_secret_key: Optional[str] = None
    haulmer_pos_api_key: Optional[str] = None
    haulmer_shop_name: Optional[str] = None
    haulmer_platform_secret: Optional[str] = None
    haulmer_link_url: Optional[str] = None


@router.get("/haulmer/keys", response_model=dict)
def get_haulmer_keys(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Estado de las credenciales de Haulmer, con la API key enmascarada.

    El RUT va entero: no es un secreto y verlo completo es la forma de
    comprobar que es el del comercio. El identificador de cuenta no aparece
    porque no se guarda: se pide a Haulmer en cada cobro con la API key.
    """
    from services import secret_store as ss

    modo = haulmer_service.get_mode()
    creds = haulmer_service.credenciales(modo)
    base = frontend_base()

    return {
        "success": True,
        "data": {
            "modo": modo,
            "base_url": haulmer_service.base_url(modo),
            "listo": haulmer_service.is_configured(modo),
            "moneda": haulmer_service.MONEDA,
            "comercio": haulmer_service.nombre_comercio(),
            "plataforma": haulmer_service.identificador_plataforma(),
            "link_url": haulmer_service.link_de_pago(),
            # La dirección a la que Haulmer avisa cuando el cobro se completa.
            # Va dentro de cada cobro, así que no hay nada que registrar en su
            # panel; verla sirve para revisar los avisos que llegan.
            "webhook_url": f"{base}/api/payments/haulmer/webhook",
            "haulmer_rut": creds[haulmer_service.CLAVE_RUT],
            "haulmer_api_key": ss.mask(creds[haulmer_service.CLAVE_API_KEY]),
            "haulmer_account_id": creds[haulmer_service.CLAVE_ACCOUNT],
            "haulmer_secret_key": ss.mask(creds[haulmer_service.CLAVE_SECRET]),
            "haulmer_pos_api_key": ss.mask(creds[haulmer_service.CLAVE_POS]),
        },
        "message": "",
    }


class HaulmerModeIn(BaseModel):
    modo: str


@router.put("/haulmer/mode", response_model=dict)
def set_haulmer_mode(
    data: HaulmerModeIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Cambia Haulmer entre integración y real. No toca Stripe ni Koywe."""
    try:
        haulmer_service.set_mode(db, data.modo)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "success": True,
        "data": {"modo": data.modo, "listo": haulmer_service.is_configured(data.modo)},
        "message": f"Haulmer en modo {'real' if data.modo == 'live' else 'prueba'}",
    }


@router.put("/haulmer/keys", response_model=dict)
def save_haulmer_keys(
    data: HaulmerKeysIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda las credenciales cifradas, en el modo activo.

    Un campo vacío no borra nada: el formulario nunca recibe el secreto, así
    que mandarlo vacío es lo normal cuando solo se cambia el otro. Para borrar
    se manda BORRAR, igual que en Stripe y en Koywe.
    """
    from services import secret_store as ss
    from models.setting import Setting

    modo = haulmer_service.get_mode()
    guardados = []
    for campo in haulmer_service.CAMPOS:
        valor = getattr(data, campo, None)
        if valor is None:
            continue
        valor = valor.strip()
        if not valor:
            continue
        if valor == "BORRAR":
            ss.set_secret(db, haulmer_service.clave_de(campo, modo), "")
            guardados.append(f"{campo} borrado")
            continue
        ss.set_secret(db, haulmer_service.clave_de(campo, modo), valor)
        guardados.append(campo)

    # Ni el nombre del comercio ni el identificador de plataforma son secretos:
    # el primero lo ve el cliente al pagar y el segundo lo publica su propio
    # plugin. Van en ajustes normales para poder leerlos sin descifrar nada.
    for valor, clave, etiqueta in (
        (data.haulmer_shop_name, haulmer_service.AJUSTE_COMERCIO, "nombre del comercio"),
        (data.haulmer_platform_secret, haulmer_service.AJUSTE_PLATAFORMA, "identificador de plataforma"),
        (data.haulmer_link_url, haulmer_service.AJUSTE_LINK, "link de pago"),
    ):
        texto = (valor or "").strip()
        if not texto:
            continue
        fila = db.query(Setting).filter(Setting.key == clave).first()
        nuevo = "" if texto == "BORRAR" else texto
        if fila:
            fila.value = nuevo
        elif nuevo:
            db.add(Setting(key=clave, value=nuevo))
        db.commit()
        guardados.append(etiqueta)

    if not guardados:
        return {"success": True, "data": {}, "message": "No había nada que guardar"}

    # Las claves de cobro en memoria se pidieron con la API key anterior.
    haulmer_service.olvidar_claves()

    return {
        "success": True,
        "data": {"listo": haulmer_service.is_configured(modo)},
        "message": f"Guardado ({len(guardados)})",
    }


@router.get("/haulmer/test", response_model=dict)
def probar_haulmer(_admin: User = Depends(require_super_admin)):
    """Comprueba las credenciales y abre un cobro de prueba.

    Dos pasos, porque fallan por motivos distintos: primero se piden a Haulmer
    las claves de cobro con el RUT y la API key —ahí se ve si las credenciales
    valen— y después se abre un cobro mínimo, que es donde se ve si el
    comercio está activo. El cobro queda abandonado en su panel, como un
    carrito vacío: nadie lo paga.
    """
    if not haulmer_service.is_configured():
        raise HTTPException(
            status_code=400,
            detail="Faltan credenciales: o el id de cuenta y la llave secreta, o el RUT "
                   "y la clave secreta de Pago Online")

    try:
        claves = haulmer_service.claves_de_firma(refrescar=True)
    except haulmer_service.HaulmerError as e:
        haulmer_service.marcar_verificada(False)
        raise HTTPException(status_code=400, detail=str(e))

    base = frontend_base()
    try:
        cobro = haulmer_service.crear_cobro(
            referencia=haulmer_service.referencia_para("PRUEBA"),
            monto_clp=haulmer_service.MIN_CLP,
            email=_admin.email or "prueba@ksaglobal-evolution.com",
            nombre=_admin.full_name or "Prueba Integracion",
            telefono=_admin.phone or "",
            descripcion="Prueba de conexion",
            url_callback=f"{base}/api/payments/haulmer/webhook",
            url_completo=f"{base}/dashboard",
            url_cancelado=f"{base}/dashboard",
        )
    except haulmer_service.HaulmerError as e:
        haulmer_service.marcar_verificada(False)
        raise HTTPException(status_code=400, detail=str(e))

    haulmer_service.marcar_verificada(True)
    return {
        "success": True,
        "data": {
            "tipo": cobro["tipo"],
            "modo": haulmer_service.get_mode(),
            "account_id": claves["account_id"],
        },
        "message": f"Conexión correcta — comercio {claves['account_id']}",
    }


@router.get("/haulmer/ventas", response_model=dict)
def ventas_haulmer(
    dias: int = 7,
    _admin: User = Depends(require_super_admin),
):
    """Las ventas que Haulmer tiene registradas del comercio.

    Con la API key del panel, que es distinta de las credenciales de la
    pasarela. Sirve para comprobar si un cobro entró —el link de pago no avisa
    de nada— sin tener que entrar a su Espacio de Trabajo.
    """
    from datetime import date, timedelta

    hasta = date.today()
    desde = hasta - timedelta(days=max(1, min(int(dias), 30)))
    try:
        datos = haulmer_service.transacciones(desde, hasta)
    except haulmer_service.HaulmerError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {"success": True, "data": {**datos, "desde": desde.isoformat(),
                                      "hasta": hasta.isoformat()}, "message": ""}


@router.post("/orders/{order_id}/haulmer/checkout", response_model=dict)
def crear_checkout_haulmer(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Abre el cobro con tarjeta y dice a dónde mandar al cliente.

    Convierte a pesos si la orden está en otra moneda y deja constancia del
    monto convertido: el aviso que llegue después se comprueba contra ese
    número, no contra la tasa del día. Esto NO marca nada como pagado.
    """
    from models.haulmer_charge import HaulmerCharge

    order = db.query(Order).filter(
        Order.id == order_id,
        Order.client_id == current_user.id,
        Order.deleted_at == None,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if not haulmer_service.es_metodo(order.payment_method):
        raise HTTPException(status_code=400, detail="Esta orden no se paga por Haulmer")
    if order.paid_at:
        raise HTTPException(status_code=400, detail="Esta orden ya está pagada")

    try:
        monto_clp, tasa = haulmer_service.monto_en_clp(
            db, float(order.amount_sent or 0), order.currency_from)
    except haulmer_service.HaulmerError as e:
        raise HTTPException(status_code=400, detail=str(e))

    base = frontend_base()
    referencia = haulmer_service.referencia_para(order.order_number)
    modo = haulmer_service.get_mode()

    # La fila va antes de salir a la red: si su respuesta se pierde por el
    # camino y el cliente igualmente paga, el aviso encuentra a qué orden
    # pertenece y por cuánto se abrió.
    cobro_db = HaulmerCharge(
        order_id=order.id,
        reference=referencia,
        amount_clp=monto_clp,
        amount_from=float(order.amount_sent or 0),
        currency_from=(order.currency_from or "").upper(),
        rate=tasa,
        status="creado",
        mode=modo,
    )
    db.add(cobro_db)
    db.commit()

    try:
        cobro = haulmer_service.crear_cobro(
            referencia=referencia,
            monto_clp=monto_clp,
            email=current_user.email or "",
            nombre=order.sender_name or current_user.full_name or "",
            telefono=order.sender_phone or current_user.phone or "",
            descripcion=f"Envio {order.order_number}",
            url_callback=f"{base}/api/payments/haulmer/webhook",
            url_completo=f"{base}/orders/{order.id}",
            url_cancelado=f"{base}/orders/{order.id}",
            modo=modo,
        )
    except haulmer_service.HaulmerError as e:
        cobro_db.status = "fallido"
        cobro_db.last_message = str(e)[:400]
        db.commit()
        log.error("[haulmer] cobro rechazado para %s (%s CLP): %s",
                  order.order_number, monto_clp, e)
        # 400 y no 5xx: Cloudflare cambia cualquier 5xx del origen por su
        # propia pantalla y el motivo real no llegaría al cliente.
        raise HTTPException(status_code=400, detail=str(e))

    order.payment_intent_id = referencia
    db.commit()

    return {
        "success": True,
        "data": {
            # 'enlace' se abre tal cual; 'formulario' lo manda el navegador por
            # POST con estos campos.
            "tipo": cobro["tipo"],
            "url": cobro["url"],
            "campos": cobro["campos"] if cobro["tipo"] == "formulario" else None,
            "monto_clp": monto_clp,
            "moneda": haulmer_service.MONEDA,
            "tasa": tasa,
        },
        "message": "",
    }


def _haulmer_pagada(datos: dict):
    """Procesa un aviso ya verificado: marca la orden como pagada.

    Lo que se comprueba antes de tocar nada: que la referencia sea de un cobro
    nuestro, que el resultado sea 'completed' y que el monto sea exactamente el
    que se pidió. Cualquier diferencia se anota y la orden se queda como
    está, para que la revise una persona.
    """
    from models.haulmer_charge import HaulmerCharge

    referencia = (datos.get("x_reference") or "").strip()
    resultado = (datos.get("x_result") or "").strip().lower()

    orden_id = numero = None
    db = SessionLocal()
    try:
        cobro = db.query(HaulmerCharge).filter(
            HaulmerCharge.reference == referencia).first()
        if not cobro:
            log.info("[haulmer] aviso de %r sin cobro nuestro — se ignora", referencia[:60])
            return

        cobro.last_message = (datos.get("x_message") or resultado)[:400]

        if resultado != "completed":
            cobro.status = "fallido" if resultado == "failed" else "creado"
            db.commit()
            log.info("[haulmer] %s: resultado %s — la orden sigue sin pagar",
                     referencia, resultado or "(vacio)")
            return

        try:
            pagado = float(datos.get("x_amount") or 0)
        except (TypeError, ValueError):
            pagado = 0.0
        if abs(pagado - float(cobro.amount_clp or 0)) > 1:
            cobro.status = "fallido"
            db.commit()
            log.error("[haulmer] %s: pagaron %s y el cobro era de %s CLP — NO se marca pagada",
                      referencia, pagado, cobro.amount_clp)
            return

        moneda = (datos.get("x_currency") or haulmer_service.MONEDA).upper()
        if moneda != haulmer_service.MONEDA:
            cobro.status = "fallido"
            db.commit()
            log.error("[haulmer] %s: el aviso viene en %s — NO se marca pagada",
                      referencia, moneda)
            return

        orden = db.query(Order).filter(Order.id == cobro.order_id).first()
        if not orden:
            log.error("[haulmer] %s: el cobro apunta a una orden que ya no existe", referencia)
            return

        cobro.status = "pagado"
        cobro.paid_at = datetime.now(timezone.utc)
        db.commit()

        if orden.paid_at:
            log.info("[haulmer] %s ya estaba pagada — aviso repetido", orden.order_number)
            return

        orden_id, numero = orden.id, orden.order_number
    finally:
        db.close()

    if orden_id:
        _mark_paid(referencia, order_id=orden_id, order_number=numero, proveedor="haulmer")


def _campos_del_aviso(cuerpo: bytes) -> dict:
    """Los campos de un aviso de Haulmer, con los acentos intactos.

    Aquí no se usa `request.form()` por un motivo que costó un pago real:
    Starlette descodifica los cuerpos `x-www-form-urlencoded` como latin-1
    (`parse_qsl(..., encoding="latin-1")`), así que `Transacci%C3%B3n` llegaba
    como `TransacciÃ³n`. Haulmer firma sobre `Transacción`, y al rehacer el
    HMAC con el texto estropeado no cuadraba ni una vez:

        con el texto como lo entrega Starlette   53e2da9de266…   ✗
        con el texto reparado a UTF-8            41fbc6ff2ef6…   ✓  (la suya)

    El cliente pagó 51.794 CLP, Haulmer avisó once veces, se rechazaron las
    once, y la orden se quedó en «pendiente de pago». Cualquier aviso con una
    tilde, una ñ o un acento en `x_message` caía igual, que es la mayoría:
    sus mensajes van en castellano.

    Así que el cuerpo se lee crudo y se descodifica como UTF-8, que es lo que
    manda. Si algún día llegara en latin-1 de verdad, `replace` evita la
    excepción y la firma simplemente no cuadrará, que es el camino seguro.
    """
    texto = cuerpo.decode("utf-8", "replace")
    return {
        k: v for k, v in parse_qsl(texto, keep_blank_values=True, encoding="utf-8")
    }


def _haulmer_aviso_rechazado(datos: dict, motivo: str):
    """Deja rastro de un aviso que no se pudo verificar, y avisa.

    Se rechaza igual —marcar una orden como pagada sin comprobar la firma es
    dejar que cualquiera lo haga con un POST— pero no se pierde en silencio.

    Hubo un cobro real por el que pasó esto: el cliente pagó 50 USD, Haulmer
    mandó el aviso seis veces en seis minutos, la firma no cuadró las seis, y
    lo único que quedó fue una línea en el registro del servidor. La orden se
    quedó en «pendiente de pago» con el dinero ya cobrado, y nadie se enteró
    hasta que el cliente lo dijo.

    Así que lo que llegó se guarda en la fila del cobro, donde el panel lo
    puede leer, y se le avisa al admin dueño de la orden. El valor de la firma
    recibida se recorta: no sirve de nada entero y es material de credencial.
    """
    from models.haulmer_charge import HaulmerCharge

    referencia = (datos.get("x_reference") or "").strip()

    # Lo que llegó, en claro menos la firma. Son los campos del propio aviso
    # —referencia, resultado, monto— y es justo lo que hace falta para saber
    # por qué no cuadra el cálculo.
    visible = {k: v for k, v in sorted(datos.items()) if k != "x_signature"}
    firma = (datos.get("x_signature") or "")[:12]
    log.error("[haulmer] aviso RECHAZADO (%s) ref=%r firma=%s… campos=%s",
              motivo, referencia[:60], firma, visible)

    if not referencia:
        return

    db = SessionLocal()
    try:
        cobro = db.query(HaulmerCharge).filter(
            HaulmerCharge.reference == referencia).first()
        if not cobro:
            return
        # El estado NO se toca: puede ser un pago de verdad, y ponerlo en
        # «fallido» sería afirmar algo que no se sabe.
        cobro.last_message = f"AVISO RECHAZADO ({motivo}): {visible}"[:400]
        db.commit()

        orden = db.query(Order).filter(Order.id == cobro.order_id).first()
        if not orden:
            return
        from services.notification_service import notify_owning_admin
        notify_owning_admin(
            db, orden, "payment_warning",
            f"Aviso de pago sin verificar: {orden.order_number}",
            f"Haulmer avisó de un cobro de {int(cobro.amount_clp or 0):,} CLP y la firma no "
            f"cuadró ({motivo}). La orden sigue sin pagar. Revísalo antes de que el cliente "
            f"lo reclame.".replace(",", "."))
    except Exception:
        log.exception("[haulmer] no se pudo anotar el aviso rechazado de %r", referencia[:60])
    finally:
        db.close()


@router.post("/haulmer/webhook")
async def haulmer_webhook(request: Request):
    """Recibe el aviso de Haulmer.

    Aquí la firma sí decide: Haulmer entrega el secreto del comercio, así que
    un aviso que no cuadre se rechaza sin llegar a la base. No hay modo
    permisivo como en Koywe porque no hace falta —el secreto lo tenemos desde
    el primer día— y aceptar sin firma sería dejar que cualquiera marcara
    órdenes como pagadas con un POST.

    El cuerpo viene como formulario (`application/x-www-form-urlencoded`), no
    como JSON.
    """
    crudo = await request.body() or b""

    datos = _campos_del_aviso(crudo)

    if not datos:
        # Por si algún día lo mandan en JSON: se acepta el cuerpo igualmente y
        # la firma se comprueba igual. JSON ya trae su codificación definida,
        # así que aquí no hay nada que reparar.
        try:
            cuerpo = json.loads(crudo or b"{}")
            if isinstance(cuerpo, dict):
                datos = {k: v for k, v in cuerpo.items() if isinstance(v, str)}
        except ValueError:
            datos = {}

    if not datos:
        log.error("[haulmer] aviso vacío o ilegible")
        raise HTTPException(status_code=400, detail="Aviso ilegible")

    if not haulmer_service.verificar_firma(datos):
        await run_in_threadpool(_haulmer_aviso_rechazado, datos, "firma inválida")
        raise HTTPException(status_code=400, detail="Firma inválida")

    cuenta = (datos.get("x_account_id") or "").strip()
    try:
        nuestra = haulmer_service.claves_de_firma()["account_id"]
    except haulmer_service.HaulmerError:
        # La firma ya demuestra que el aviso es de nuestro comercio; si su API
        # no responde ahora, no se descarta un pago real por eso.
        nuestra = ""
    if nuestra and cuenta and cuenta != nuestra:
        log.error("[haulmer] aviso de la cuenta %s, que no es la nuestra — se ignora", cuenta)
        return {"received": True}

    await run_in_threadpool(_haulmer_pagada, datos)
    return {"received": True}


# ── Koywe (cobros en Chile) ───────────────────────────────────────────────────


class KoyweKeysIn(BaseModel):
    koywe_api_key: Optional[str] = None
    koywe_secret: Optional[str] = None
    koywe_org_id: Optional[str] = None
    koywe_merchant_id: Optional[str] = None
    koywe_webhook_secret: Optional[str] = None


@router.get("/koywe/keys", response_model=dict)
def get_koywe_keys(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Estado de las credenciales de Koywe, enmascaradas.

    El id de organización y el de comercio van enteros: no son secretos, solo
    identifican la cuenta, y verlos completos ayuda a comprobar que son los
    que mandó Koywe.
    """
    from services import secret_store as ss

    modo = koywe_service.get_mode()
    creds = koywe_service.credenciales(modo)
    publicos = (koywe_service.CLAVE_ORG, koywe_service.CLAVE_MERCHANT)
    base = frontend_base()

    # El catálogo aquí va entero, incluidos los métodos que aún no se ofrecen,
    # para que el admin vea qué tiene contratado y por qué falta alguno. Si
    # Koywe no responde queda vacío, sin romper la pantalla de ajustes.
    try:
        metodos = koywe_service.catalogo(modo)
    except koywe_service.KoyweError as e:
        log.warning("[koywe] catálogo no disponible en ajustes: %s", e)
        metodos = {}

    return {
        "success": True,
        "data": {
            "modo": modo,
            "base_url": koywe_service.base_url(modo),
            # La URL que hay que registrar en su panel para recibir los avisos.
            "webhook_url": f"{base}/api/payments/koywe/webhook",
            "listo": koywe_service.is_configured(modo),
            # Koywe no entrega el secreto de firma. Se dice explícitamente para
            # que un campo vacío no parezca un olvido.
            "firma_disponible": koywe_service.firma_disponible(modo),
            "currencies": list(koywe_service.KOYWE_CURRENCIES),
            "methods": metodos,
            **{c: (creds[c] if c in publicos else ss.mask(creds[c])) for c in koywe_service.CAMPOS},
        },
        "message": "",
    }


class KoyweModeIn(BaseModel):
    modo: str


@router.put("/koywe/mode", response_model=dict)
def set_koywe_mode(
    data: KoyweModeIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Cambia Koywe entre prueba y real, sin tocar el modo de Stripe.

    Son interruptores separados a propósito: el sandbox de Koywe se pide por
    correo y llega cuando llega, así que atar los dos obligaría a dejar Stripe
    en prueba —o a cobrar de verdad— solo por el estado del otro proveedor.
    """
    try:
        koywe_service.set_mode(db, data.modo)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "success": True,
        "data": {"modo": data.modo, "listo": koywe_service.is_configured(data.modo)},
        "message": f"Koywe en modo {'real' if data.modo == 'live' else 'prueba'}",
    }


@router.put("/koywe/keys", response_model=dict)
def save_koywe_keys(
    data: KoyweKeysIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda las credenciales cifradas, en el modo activo.

    Un campo vacío no borra lo guardado: el formulario nunca recibe los
    secretos, así que mandarlos vacíos es lo normal al cambiar solo uno. Para
    borrar se manda BORRAR, igual que en Stripe.
    """
    from services import secret_store as ss

    modo = koywe_service.get_mode()
    guardados = []
    for campo in koywe_service.CAMPOS:
        valor = getattr(data, campo, None)
        if valor is None:
            continue
        valor = valor.strip()
        if not valor:
            continue
        if valor == "BORRAR":
            ss.set_secret(db, koywe_service.clave_de(campo, modo), "")
            guardados.append(f"{campo} borrado")
            continue
        ss.set_secret(db, koywe_service.clave_de(campo, modo), valor)
        guardados.append(campo)

    if not guardados:
        return {"success": True, "data": {}, "message": "No había nada que guardar"}

    # Credenciales nuevas: el token y el catálogo en memoria son de las viejas.
    koywe_service._olvidar_cache()

    return {
        "success": True,
        "data": {"listo": koywe_service.is_configured(modo)},
        "message": f"Guardado ({len(guardados)})",
    }


class KoyweCuentaIn(BaseModel):
    moneda: str
    titular: Optional[str] = None
    banco: Optional[str] = None
    documento: Optional[str] = None
    tipo_cuenta: Optional[str] = None
    nota: Optional[str] = None
    habilitada: bool = False


@router.get("/koywe/accounts", response_model=dict)
def get_koywe_accounts(_admin: User = Depends(require_super_admin)):
    """Cuentas de transferencia emitidas por Koywe y qué les falta.

    El número lo da su API; el titular y el banco no vienen por ningún lado y
    sin ellos nadie puede completar una transferencia, así que se rellenan a
    mano aquí.
    """
    try:
        return {"success": True, "data": koywe_service.estado_cuentas(), "message": ""}
    except koywe_service.KoyweError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/koywe/accounts", response_model=dict)
def save_koywe_account(
    data: KoyweCuentaIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda el titular y el banco de la cuenta de una moneda."""
    try:
        guardado = koywe_service.guardar_beneficiario(db, data.moneda, data.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Lo guardado puede no bastar: la cuenta compartida trae titular y banco de
    # su API, así que aquí se mira el resultado fundido, no solo lo escrito.
    estado = next(
        (c for c in koywe_service.estado_cuentas() if c["moneda"] == data.moneda.upper()),
        {"faltan": [c for c in koywe_service.BENEFICIARIO_MINIMO if not guardado.get(c)],
         "publicada": False},
    )

    if estado["publicada"]:
        mensaje = f"Cuenta {data.moneda.upper()} visible para los clientes"
    elif estado["faltan"]:
        mensaje = f"Guardado, pero falta {', '.join(estado['faltan'])}"
    else:
        mensaje = "Guardado. Marca «Mostrar a los clientes» para publicarla"

    return {
        "success": True,
        "data": {"moneda": data.moneda.upper(), **estado},
        "message": mensaje,
    }


@router.get("/koywe/movements", response_model=dict)
def koywe_movements(
    moneda: str,
    dias: int = 15,
    _admin: User = Depends(require_super_admin),
):
    """Entradas de dinero en la cuenta de Koywe de esa moneda.

    Se consulta al aprobar una transferencia: el comprobante lo sube el
    cliente, esto es el movimiento real en la cuenta. Solo lee.
    """
    try:
        return {"success": True, "data": koywe_service.movimientos(moneda, dias), "message": ""}
    except koywe_service.KoyweError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/koywe/test", response_model=dict)
def probar_koywe(_admin: User = Depends(require_super_admin)):
    """Comprueba las credenciales contra su API sin cobrar nada.

    Sirve para saber si lo que se acaba de pegar funciona. Sin esto, el primer
    aviso de que una credencial está mal lo daría un cliente intentando pagar.
    """
    try:
        return {"success": True, "data": koywe_service.probar_conexion(), "message": "Conexión correcta"}
    except koywe_service.KoyweError as e:
        raise HTTPException(status_code=400, detail=str(e))


# def y no async def: httpx sale a la red de forma síncrona y bloquearía el
# event loop, y con él el chat de todos los demás.
@router.post("/orders/{order_id}/koywe/checkout", response_model=dict)
def crear_checkout_koywe(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Abre el cobro en Koywe y devuelve la URL donde el cliente paga.

    El método ya se eligió al crear la orden y se guardó en `payment_method`,
    así que reintentar un pago abandonado no obliga a rellenar el envío otra
    vez. Esto NO marca nada como pagado: eso lo hace el webhook firmado.
    """
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.client_id == current_user.id,
        Order.deleted_at == None,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if not koywe_service.es_metodo(order.payment_method):
        raise HTTPException(status_code=400, detail="Esta orden no se paga por Koywe")
    if order.paid_at:
        raise HTTPException(status_code=400, detail="Esta orden ya está pagada")

    base = frontend_base()

    try:
        cobro = koywe_service.crear_cobro(
            order, order.payment_method, f"{base}/orders/{order.id}",
            email=current_user.email or "")
    except koywe_service.KoyweError as e:
        # Al log ANTES de responder. Sin esto, un cobro rechazado dejaba en el
        # journal un 400 pelado y el motivo real —el que trae su cuerpo de
        # error— solo lo veía el cliente en pantalla, que no lo va a copiar.
        log.error("[koywe] cobro rechazado para %s (%s %s por %s): %s",
                  order.order_number, order.amount_sent, order.currency_from,
                  order.payment_method, e)
        # 400 y no 5xx: Cloudflare sustituye cualquier 5xx del origen por su
        # propia pantalla de error y el motivo real no llegaría al cliente.
        raise HTTPException(status_code=400, detail=f"Koywe rechazó el cobro: {e}")

    order.payment_intent_id = cobro["koywe_order_id"]
    db.commit()

    return {
        "success": True,
        "data": {
            # `tipo` decide qué hace el navegador: 'enlace' es una redirección
            # al portal, 'qr' una imagen que el cliente escanea sin salir.
            "tipo": cobro["tipo"],
            "url": cobro["url"],
            "qr": cobro["qr"],
            "metodo": cobro["metodo"],
        },
        "message": "",
    }


class MetodoIn(BaseModel):
    payment_method: str


@router.put("/orders/{order_id}/method", response_model=dict)
def cambiar_metodo(
    order_id: int,
    data: MetodoIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cambia el método de pago de una orden que quedó sin cobrar.

    Existe porque un pago pendiente casi nunca se resuelve reintentando lo
    mismo: si la tarjeta fue rechazada o el portal falló, mandar al cliente
    otra vez al mismo sitio repite el error. Aquí elige de nuevo, sin volver a
    rellenar el envío.

    Solo mientras nadie haya pagado. Una orden cobrada no puede cambiar de
    método: el dinero ya entró por uno concreto.
    """
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.client_id == current_user.id,
        Order.deleted_at == None,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if order.paid_at:
        raise HTTPException(status_code=400, detail="Esta orden ya está pagada")
    if order.status not in ("pendiente_pago", "rechazado"):
        raise HTTPException(
            status_code=400,
            detail="Solo se puede cambiar el método de una orden sin pagar")

    metodo = (data.payment_method or "").strip().lower()
    moneda = (order.currency_from or "").upper()

    from services import cuentas_propias

    tarjeta_permitida = cuentas_propias.tarjeta_activa(db, order.super_admin_id, moneda)
    permitidos = {"transferencia"}
    if (
        stripe_service.is_configured()
        and moneda in stripe_service.CARD_CURRENCIES
        and tarjeta_permitida
    ):
        permitidos.add("tarjeta")
    permitidos |= {
        m["codigo"].lower()
        for m in koywe_service.metodos_de(moneda)
        if not (koywe_service.es_tarjeta(m["codigo"]) and not tarjeta_permitida)
    }

    if metodo not in permitidos:
        raise HTTPException(
            status_code=400,
            detail=f"«{data.payment_method}» no se puede usar para pagar en {moneda}")

    order.payment_method = metodo
    # El cobro anterior queda huérfano a propósito: apuntaba al método viejo y
    # reutilizarlo devolvería al cliente al portal que acaba de descartar.
    order.payment_intent_id = None
    db.commit()

    log.info("[pagos] %s cambia de método a %s", order.order_number, metodo)
    return {
        "success": True,
        "data": {"payment_method": metodo, "status": order.status},
        "message": "",
    }


@router.get("/orders/{order_id}/methods", response_model=dict)
def metodos_de_orden(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Con qué puede pagar el cliente esta orden concreta.

    Se calcula aquí y no en el navegador porque depende de la moneda de la
    orden y de lo que cada proveedor admita hoy; ofrecer uno que no se puede
    cobrar deja al cliente atascado.
    """
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.client_id == current_user.id,
        Order.deleted_at == None,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")

    moneda = (order.currency_from or "").upper()
    metodos = [{
        "codigo": "transferencia",
        "nombre": "Transferencia",
        "desc": "Sube tu comprobante",
        "icono": "🏦",
    }]
    # El super-admin puede apagar la tarjeta pais por pais: donde no tiene
    # integracion real, el boton llevaba a un cobro que fallaba y el cliente
    # creia que el problema era su tarjeta.
    from services import cuentas_propias
    tarjeta_ok = cuentas_propias.tarjeta_activa(db, order.super_admin_id, moneda)
    if (
        stripe_service.is_configured()
        and moneda in stripe_service.CARD_CURRENCIES
        and tarjeta_ok
    ):
        metodos.append({
            "codigo": "tarjeta", "nombre": "Pago con tarjeta",
            "desc": "Portal de pago", "icono": "💳",
        })
    # Koywe también sirve tarjeta en algunas monedas (CARD_PAYMENT en CLP). El
    # interruptor del super-admin tiene que quitar ESE botón igual que el de
    # Stripe: al cliente le da lo mismo quién lo cobra, ve "Tarjeta".
    # Haulmer: tarjeta cobrada en pesos chilenos, venga el envío en la moneda
    # que venga. Se ofrece solo si sabemos convertir, para que el botón no
    # lleve a un error al final.
    link_pago = haulmer_service.link_de_pago()
    if (haulmer_service.pasarela_lista() or link_pago) and tarjeta_ok:
        try:
            monto_clp, _tasa = haulmer_service.monto_en_clp(
                db, float(order.amount_sent or 0), moneda)
        except haulmer_service.HaulmerError:
            monto_clp = None
        if monto_clp and haulmer_service.pasarela_lista():
            metodos.append({
                "codigo": haulmer_service.METODO,
                "nombre": "Tarjeta (Haulmer)",
                "desc": f"Se cobra {monto_clp:,} CLP".replace(",", "."),
                "icono": "💳",
                "monto_clp": monto_clp,
            })
        # El link no avisa de nada cuando se paga, así que se comprueba con el
        # comprobante, igual que una transferencia. Por eso es otro botón y no
        # el mismo de arriba.
        if monto_clp and link_pago:
            metodos.append({
                "codigo": haulmer_service.METODO_LINK,
                "nombre": "Link de pago",
                "desc": f"Paga {monto_clp:,} CLP con tarjeta".replace(",", "."),
                "icono": "🔗",
                "monto_clp": monto_clp,
                "url": link_pago,
            })

    metodos += [
        {"codigo": m["codigo"].lower(), "nombre": m["nombre"],
         "desc": m["desc"], "icono": m.get("icono") or "💸",
         # Qué datos del pagador exige. El navegador los pide antes de
         # intentar el cobro, en vez de que Koywe lo rechace después.
         "requiere": m.get("requiere") or []}
        for m in koywe_service.metodos_de(moneda)
        if not (koywe_service.es_tarjeta(m["codigo"]) and not tarjeta_ok)
    ]

    # La cuenta de la integracion solo si este super-admin la tiene encendida
    # para el pais. Apagada, la transferencia va libre a su propia cuenta.
    cuenta = None
    if cuentas_propias.usa_integracion(db, order.super_admin_id, moneda):
        try:
            cuenta = koywe_service.cuentas_completas().get(moneda)
        except Exception:
            cuenta = None

    # Sin integracion, o donde Koywe no emite cuenta, se usa la que haya
    # cargado el dueno de este cliente. Es por super-admin: la orden ya sabe de
    # quien es, asi que nadie ve la cuenta de otro.
    if not cuenta:
        propias = cuentas_propias.para_cliente(
            db, order.super_admin_id, moneda, getattr(order, "sender_country", None))
        # La primera para lo de siempre y la lista entera para que el cliente
        # pueda elegir: una casa puede tener dos bancos en el mismo pais.
        cuenta = propias[0] if propias else None
        cuentas_del_pais = propias
    else:
        cuentas_del_pais = [cuenta]

    # Sin cuenta no hay a donde transferir. Ofrecer el metodo igual dejaba al
    # cliente con "sube tu comprobante" y ningun dato bancario: pagaba a ciegas
    # o abandonaba. Se retira, igual que la tarjeta cuando falta Stripe.
    if not cuenta:
        metodos = [m for m in metodos if m["codigo"] != "transferencia"]

    return {
        "success": True,
        "data": {
            "actual": (order.payment_method or "").lower(),
            "moneda": moneda,
            "metodos": metodos,
            "cuenta_transferencia": cuenta,
            # Todas las del país, para que el cliente elija banco cuando hay
            # más de una. La de arriba sigue siendo la que se enseña primero.
            "cuentas_transferencia": cuentas_del_pais,
            # Para poder pedir lo que falte sin salir de la pantalla: PSE no
            # cobra sin documento, apellido y teléfono de quien paga.
            "documentos": koywe_service.documentos_de(moneda),
            "pagador": {
                "nombre": order.sender_name,
                "tipo_documento": order.sender_id_type,
                "documento": order.sender_id_num,
                "telefono": order.sender_phone,
            },
        },
        "message": "",
    }


class PagadorIn(BaseModel):
    sender_name: Optional[str] = None
    sender_id_type: Optional[str] = None
    sender_id_num: Optional[str] = None
    sender_phone: Optional[str] = None


@router.put("/orders/{order_id}/payer", response_model=dict)
def actualizar_pagador(
    order_id: int,
    data: PagadorIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Completa los datos de quien paga, cuando el método los exige.

    PSE en Colombia no cobra sin documento, apellido y teléfono del pagador, y
    el formulario de envío nunca los pidió: se toman del nombre de la cuenta.
    En vez de mandar al cliente a editar su perfil y volver a empezar, se
    piden en el momento y se guardan en la orden.

    Solo mientras no esté pagada: después, estos datos son parte del registro
    de un cobro que ya ocurrió.
    """
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.client_id == current_user.id,
        Order.deleted_at == None,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if order.paid_at:
        raise HTTPException(status_code=400, detail="Esta orden ya está pagada")

    if data.sender_name and data.sender_name.strip():
        order.sender_name = data.sender_name.strip()
    if data.sender_phone and data.sender_phone.strip():
        order.sender_phone = data.sender_phone.strip()
    if data.sender_id_num and data.sender_id_num.strip():
        order.sender_id_num = data.sender_id_num.strip()
    if data.sender_id_type and data.sender_id_type.strip():
        tipo = koywe_service.tipo_documento(data.sender_id_type)
        if not tipo:
            raise HTTPException(
                status_code=400,
                detail=f"«{data.sender_id_type}» no es un tipo de documento válido")
        order.sender_id_type = tipo

    db.commit()
    return {"success": True, "data": {}, "message": "Datos guardados"}


def _koywe_pagada(evento: dict):
    """Comprueba el aviso contra la API de Koywe y marca la orden pagada.

    Del aviso NO se cree nada. Solo se usa para saber de qué orden habla; que
    esté pagada, y por cuánto, se lo preguntamos a Koywe con nuestras
    credenciales. Por eso este endpoint puede vivir sin firma: un POST
    inventado no encuentra orden, o encuentra una que Koywe dice que no está
    pagada, y no pasa nada.

    El orden de los pasos importa. Primero se busca la orden en nuestra base y
    solo si existe y está sin pagar se sale a la red: así un tercero que
    bombardee el endpoint no nos convierte en generador de tráfico contra
    Koywe.
    """
    info = koywe_service.datos_de_evento(evento)
    koywe_id, external = info["koywe_id"], info["external_id"]
    numero = koywe_service.orden_de_externo(external)
    tipo = info["tipo"]

    db = SessionLocal()
    try:
        orden = None
        if koywe_id:
            orden = db.query(Order).filter(Order.payment_intent_id == koywe_id).first()
        if not orden and numero:
            orden = db.query(Order).filter(Order.order_number == numero).first()

        if not orden:
            # Normal: una organización de Koywe manda todos sus eventos a todos
            # sus endpoints, así que aquí caen también los de otros sistemas.
            log.info("[koywe] %s de %s (external_id=%s) sin orden nuestra — se ignora",
                     tipo, koywe_id, external)
            return
        if orden.paid_at:
            log.info("[koywe] %s ya estaba pagada — se ignora el aviso repetido",
                     orden.order_number)
            return

        orden_id = orden.id
        numero_orden = orden.order_number
        monto_nuestro = float(orden.amount_sent or 0)
        moneda_nuestra = (orden.currency_from or "").upper()
        koywe_id = koywe_id or (orden.payment_intent_id or "")
    finally:
        db.close()

    if not koywe_id:
        log.error("[koywe] %s: el aviso no trae id de orden y no hay uno guardado — "
                  "NO se marca pagada", numero_orden)
        return

    # Aquí está la verificación de verdad.
    try:
        real = koywe_service.confirmar_pago(koywe_id)
    except koywe_service.KoyweError as e:
        # Sin confirmación no se marca nada. Koywe reintenta ante 5xx, así que
        # se devuelve error para que vuelvan a intentarlo cuando su API o la
        # red se recuperen.
        log.error("[koywe] %s: no se pudo confirmar %s contra su API — %s",
                  numero_orden, koywe_id, e)
        raise

    if not real["pagada"]:
        log.error("[koywe] %s: el aviso decía %s pero su API dice %s — NO se marca pagada",
                  numero_orden, tipo, real["estado"] or "(sin estado)")
        return

    # Que la orden confirmada sea la nuestra y no otra: si el external_id que
    # nos devuelven no lleva a nuestro número de orden, algo se cruzó.
    numero_real = koywe_service.orden_de_externo(real.get("external_id"))
    if numero_real and numero_real != numero_orden:
        log.error("[koywe] %s: la orden %s en Koywe pertenece a %s — NO se marca pagada",
                  numero_orden, koywe_id, numero_real)
        return

    if real["monto"] is not None and abs(float(real["monto"]) - monto_nuestro) > 0.01:
        log.error("[koywe] %s: Koywe cobró %s y la orden es de %s — NO se marca pagada",
                  numero_orden, real["monto"], monto_nuestro)
        return
    if real["moneda"] and real["moneda"] != moneda_nuestra:
        log.error("[koywe] %s: Koywe cobró en %s y la orden es en %s — NO se marca pagada",
                  numero_orden, real["moneda"], moneda_nuestra)
        return

    _mark_paid(koywe_id, order_id=orden_id, order_number=numero_orden, proveedor="koywe")


@router.post("/koywe/webhook")
async def koywe_webhook(request: Request):
    """Recibe los eventos de Koywe.

    La defensa de verdad es que cada aviso se contrasta contra la API de Koywe
    antes de tocar una orden (ver `_koywe_pagada`): del cuerpo del aviso no se
    cree nada.

    Encima de eso va la firma. Koywe calcula HMAC-SHA256 del cuerpo exacto con
    el secreto del endpoint y lo manda en `Koywe-Signature`. Si el secreto está
    guardado, se comprueba; y si no cuadra se anota, pero el aviso SIGUE su
    curso hasta que `koywe_firma_estricta` esté encendido. Es a propósito: si
    el formato de la cabecera resultara ser distinto del que esperamos
    (base64, con prefijo, sobre otro cuerpo), rechazar de entrada dejaría
    envíos pagados sin avanzar y sin rastro de por qué. Con el modo estricto
    apagado, el registro dice si las firmas cuadran; cuando se confirme que sí,
    se enciende y a partir de ahí un aviso mal firmado se rechaza sin llegar a
    la base.

    async def porque hace falta el cuerpo crudo para poder validar la firma; el
    trabajo con la base y con su API, que sí bloquea, va al threadpool.
    """
    payload = await request.body()

    if koywe_service.firma_disponible():
        if koywe_service.verificar_firma(payload, request.headers.get("Koywe-Signature")):
            log.info("[koywe] aviso con firma válida")
        elif koywe_service.firma_estricta():
            raise HTTPException(status_code=400, detail="Firma inválida")
        else:
            log.error("[koywe] FIRMA QUE NO CUADRA (cabecera=%r). El aviso sigue "
                      "porque se confirma contra su API; revisar antes de "
                      "encender koywe_firma_estricta",
                      (request.headers.get("Koywe-Signature") or "")[:80])

    try:
        evento = json.loads(payload)
    except ValueError:
        log.error("[koywe] aviso que no era JSON: %r", payload[:1000])
        return {"received": True}

    tipo = (evento.get("type") or "") if isinstance(evento, dict) else ""
    if tipo in ("order.paid", "order.completed"):
        await run_in_threadpool(_koywe_pagada, evento)
    elif tipo in ("bank_income.received", "bank_income.rejected"):
        await run_in_threadpool(_koywe_deposito, evento)

    # 200 a todo lo demás: reintentar un evento que no nos interesa (o que ya
    # procesamos) solo lo trae otra vez.
    return {"received": True}


def _koywe_deposito(evento: dict):
    """Guarda una transferencia recibida en la cuenta de Koywe. No aprueba nada.

    A diferencia de un cobro por Khipu o PSE, aquí no hay orden en Koywe contra
    la que confirmar: es dinero que llegó a la cuenta bancaria del comercio. La
    cuenta es por moneda y no por cliente —lo permite solo su API—, así que el
    aviso no puede traer nuestro número de orden y el cruce se hace por monto,
    moneda y nombre del remitente.

    Eso acierta casi siempre, y "casi" no basta para mover dinero solo: se
    guarda como sugerencia y decide el admin. Es el mismo criterio que con
    Global66, y por eso comparten tabla y función de cruce.
    """
    from models.bank_deposit import BankDeposit

    datos = koywe_service.datos_de_bank_income(evento)
    ident = datos.get("id")
    if not ident:
        log.warning("[koywe] aviso de transferencia sin identificador: %s",
                    json.dumps(evento)[:2000])
        return

    # El identificador lleva prefijo del proveedor: la tabla es compartida con
    # Global66 y `transaction_id` es único, así que dos avisos distintos con el
    # mismo id nativo se pisarían.
    tx = f"koywe:{ident}"

    db = SessionLocal()
    try:
        dep = db.query(BankDeposit).filter(BankDeposit.transaction_id == tx).first()
        nuevo = dep is None
        if nuevo:
            dep = BankDeposit(provider="koywe", transaction_id=tx)
            db.add(dep)

        dep.tipo = (evento.get("type") or "").split(".")[-1].upper() or None
        dep.amount = datos.get("monto")
        dep.currency = datos.get("moneda")
        dep.country_code = datos.get("pais")
        dep.remitter_name = datos.get("remitente")
        dep.remitter_bank = datos.get("banco")
        dep.account_branch = f"Koywe {datos.get('moneda') or ''}".strip()
        dep.status = datos.get("estado") or (
            "RECEIVED" if evento.get("type") == "bank_income.received" else "REJECTED")
        dep.raw = json.dumps(evento)[:20000]

        # Si algún día mandan una referencia escrita por el cliente y resulta
        # ser nuestro número de orden, se aprovecha: es una prueba mucho más
        # fuerte que el parecido de un nombre.
        orden_ref = None
        referencia = (datos.get("referencia") or "").strip()
        if referencia:
            numero = koywe_service.orden_de_externo(referencia)
            if numero:
                orden_ref = db.query(Order).filter(
                    Order.order_number == numero,
                    Order.deleted_at == None,
                ).first()

        if not dep.applied:
            if orden_ref:
                dep.match_order_id = orden_ref.id
                dep.match_note = f"{orden_ref.order_number}: la referencia de la transferencia lo dice"
            else:
                try:
                    dep.match_order_id, dep.match_note = global66_service.sugerir_orden(db, dep)
                except Exception as e:
                    dep.match_order_id, dep.match_note = None, "No se pudo calcular el cruce"
                    log.warning("[koywe] fallo al cruzar el depósito %s: %s", tx, e)

        db.commit()
        log.info("[koywe] transferencia %s %s %s %s -> %s",
                 "nueva" if nuevo else "actualizada", tx, dep.amount, dep.currency, dep.match_note)

        # Y si el cruce es de los que no dejan duda —monto al céntimo y el
        # nombre del remitente coincidiendo en varias palabras— la orden pasa
        # sola a en_proceso. Las condiciones están en deposito_auto; cuando no
        # se cumplen, el depósito se queda sugerido y lo aprueba el admin, que
        # es como funcionaba antes.
        from services import deposito_auto
        deposito_auto.intentar(db, dep, _mark_paid)
    except Exception as e:
        db.rollback()
        # Koywe sí reintenta ante 5xx, así que aquí se propaga: es preferible
        # que lo vuelvan a mandar a perder el aviso de una transferencia.
        log.error("[koywe] NO SE PUDO GUARDAR la transferencia: %s | cuerpo=%s",
                  e, json.dumps(evento)[:4000])
        raise
    finally:
        db.close()


# ── Global66 (transferencias bancarias a nuestras cuentas) ────────────────────


class Global66KeysIn(BaseModel):
    global66_webhook_key: Optional[str] = None
    global66_client_id: Optional[str] = None
    global66_client_secret: Optional[str] = None


@router.get("/global66/keys", response_model=dict)
def get_global66_keys(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Estado de las credenciales de Global66, enmascaradas."""
    from services import secret_store as ss

    modo = stripe_service.get_mode()
    creds = global66_service.credenciales(modo)

    base = frontend_base()

    return {
        "success": True,
        "data": {
            "modo": modo,
            "base_url": global66_service.base_url(modo),
            # La URL que hay que pegar en su panel al registrar el endpoint.
            "webhook_url": f"{base}/api/payments/global66/webhook",
            "webhook_listo": global66_service.webhook_listo(modo),
            "api_lista": global66_service.api_lista(modo),
            **{
                c: (creds[c] if c in global66_service.CAMPOS_PUBLICOS else ss.mask(creds[c]))
                for c in global66_service.CAMPOS
            },
        },
        "message": "",
    }


@router.put("/global66/keys", response_model=dict)
def save_global66_keys(
    data: Global66KeysIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Guarda las credenciales cifradas, en el modo activo.

    Un campo vacío no borra lo guardado. Para borrar se manda BORRAR, igual
    que en Stripe y en Koywe.
    """
    from services import secret_store as ss

    modo = stripe_service.get_mode()
    guardados = []
    for campo in global66_service.CAMPOS:
        valor = getattr(data, campo, None)
        if valor is None:
            continue
        valor = valor.strip()
        if not valor:
            continue
        if valor == "BORRAR":
            ss.set_secret(db, global66_service.clave_de(campo, modo), "")
            guardados.append(f"{campo} borrado")
            continue
        ss.set_secret(db, global66_service.clave_de(campo, modo), valor)
        guardados.append(campo)

    if not guardados:
        return {"success": True, "data": {}, "message": "No había nada que guardar"}

    return {
        "success": True,
        "data": {"webhook_listo": global66_service.webhook_listo(modo)},
        "message": f"Guardado ({len(guardados)})",
    }


@router.get("/global66/deposits", response_model=dict)
def list_global66_deposits(
    limit: int = 30,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Últimos avisos recibidos, con la orden que probablemente les corresponde.

    El movimiento bancario en sí es de la empresa y lo ve cualquier
    super-admin. La orden sugerida NO: si pertenece a los clientes de otro
    super-admin, solo se dice que la hay, sin número ni nombres.
    """
    from models.bank_deposit import BankDeposit

    filas = (
        db.query(BankDeposit)
        .order_by(BankDeposit.received_at.desc())
        .limit(min(max(limit, 1), 100))
        .all()
    )

    salida = []
    for d in filas:
        orden = None
        if d.match_order_id:
            o = db.query(Order).filter(Order.id == d.match_order_id).first()
            if o and o.super_admin_id == admin.id:
                orden = {
                    "id": o.id,
                    "order_number": o.order_number,
                    "sender_name": o.sender_name,
                    "amount_sent": o.amount_sent,
                    "currency_from": o.currency_from,
                    "status": o.status,
                }
            elif o:
                orden = {"id": None, "order_number": "(de otro super-admin)"}

        salida.append({
            "id": d.id,
            # La tabla es compartida: aquí caen los avisos de Global66 y los de
            # transferencias a la cuenta de Koywe. Sin esto no se distinguen.
            "provider": d.provider,
            "transaction_id": d.transaction_id,
            "tipo": d.tipo,
            "amount": d.amount,
            "currency": d.currency,
            "country_code": d.country_code,
            "account_branch": d.account_branch,
            "remitter_name": d.remitter_name,
            "remitter_bank": d.remitter_bank,
            "status": d.status,
            # Koywe usa RECEIVED/REJECTED, Global66 COMPLETED/PAID/... Cada uno
            # con su vocabulario: mezclarlos daría por bueno un rechazo.
            "confirmado": (
                (d.status or "").upper() == "RECEIVED" if d.provider == "koywe"
                else global66_service.es_confirmado(d.status)
            ),
            "match_note": d.match_note,
            "orden": orden,
            "received_at": d.received_at.isoformat() if d.received_at else None,
        })

    return {"success": True, "data": salida, "message": ""}


def _guardar_deposito(cuerpo: dict):
    """Guarda el aviso y calcula la orden sugerida. No aprueba nada.

    Idempotente por `transaction_id`: Global66 manda el mismo depósito otra vez
    cuando cambia de estado (PENDING → COMPLETED). En ese caso se actualiza la
    fila existente en vez de crear una segunda, que haría parecer que entró el
    dinero dos veces.
    """
    from models.bank_deposit import BankDeposit

    datos = cuerpo.get("data") or cuerpo
    tx = str(datos.get("transactionId") or "").strip()
    if not tx:
        log.warning("[global66] aviso sin transactionId: %s", json.dumps(cuerpo)[:2000])
        return

    def _num(valor):
        try:
            return float(valor)
        except (TypeError, ValueError):
            return None

    db = SessionLocal()
    try:
        dep = db.query(BankDeposit).filter(BankDeposit.transaction_id == tx).first()
        nuevo = dep is None
        if nuevo:
            dep = BankDeposit(provider="global66", transaction_id=tx)
            db.add(dep)

        dep.tipo = datos.get("type")
        dep.amount = _num(datos.get("originAmount"))
        dep.currency = (datos.get("originCurrencyCode") or "").upper() or None
        dep.amount_usd = _num(datos.get("originAmountUSD"))
        dep.country_code = datos.get("originCountryCode")
        dep.account_branch = datos.get("accountBranch")
        dep.remitter_name = datos.get("thirdPartyClientName")
        dep.remitter_bank = datos.get("remitterBankName")
        dep.customer_id = str(datos.get("customerId") or "") or None
        dep.status = datos.get("status")
        dep.raw = json.dumps(cuerpo)[:20000]

        # El cruce se recalcula mientras nadie lo haya usado todavía: entre el
        # PENDING y el COMPLETED puede haber aparecido la orden.
        if not dep.applied:
            try:
                dep.match_order_id, dep.match_note = global66_service.sugerir_orden(db, dep)
            except Exception as e:
                dep.match_order_id, dep.match_note = None, "No se pudo calcular el cruce"
                log.warning("[global66] fallo al cruzar %s: %s", tx, e)

        db.commit()
        log.info(
            "[global66] %s %s %s %s -> %s",
            "nuevo" if nuevo else "actualizado",
            tx, dep.amount, dep.currency, dep.match_note,
        )

        # Mismo criterio que con Koywe: los dos son dinero que llega a una
        # cuenta bancaria y se cruza igual, así que se aprueban igual.
        from services import deposito_auto
        deposito_auto.intentar(db, dep, _mark_paid)
    except Exception as e:
        db.rollback()
        # Global66 no reintenta: si esto falla, el aviso solo existe en este
        # log. Se escribe entero a propósito para poder rehacerlo a mano.
        log.error("[global66] NO SE PUDO GUARDAR el aviso: %s | cuerpo=%s", e, json.dumps(cuerpo)[:4000])
    finally:
        db.close()


class DepositoAutoIn(BaseModel):
    activo: bool


@router.get("/depositos/auto", response_model=dict)
def estado_deposito_auto(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    from services import deposito_auto

    return {"success": True, "data": {"activo": deposito_auto.activo(db)}, "message": ""}


@router.put("/depositos/auto", response_model=dict)
def cambiar_deposito_auto(
    data: DepositoAutoIn,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_super_admin),
):
    """Enciende o apaga que una transferencia se apruebe sola.

    Apagarlo no pierde nada: los depósitos siguen llegando y cruzándose, solo
    que esperan a que un admin los aplique.
    """
    from services import deposito_auto

    deposito_auto.set_activo(db, data.activo)
    return {
        "success": True,
        "data": {"activo": data.activo},
        "message": ("Las transferencias que cuadren se aprobarán solas"
                    if data.activo else "Las transferencias las aprobará un admin"),
    }


@router.post("/global66/webhook")
async def global66_webhook(request: Request):
    """Recibe los avisos de dinero recibido.

    Global66 no reintenta si respondemos con error, así que la única respuesta
    distinta de 200 es 401 por clave mala. Cualquier otro problema se registra
    y se contesta 200: reintentar no va a pasar, y devolver 500 solo añadiría
    ruido sin recuperar el aviso.
    """
    if not global66_service.verificar_api_key(request.headers.get("x-api-key")):
        raise HTTPException(status_code=401, detail="Clave inválida")

    try:
        cuerpo = await request.json()
    except Exception:
        crudo = (await request.body())[:2000]
        log.error("[global66] cuerpo no era JSON: %r", crudo)
        return {"received": True}

    if not isinstance(cuerpo, dict):
        log.error("[global66] cuerpo con forma inesperada: %r", str(cuerpo)[:1000])
        return {"received": True}

    await run_in_threadpool(_guardar_deposito, cuerpo)
    return {"received": True}


# ── Stripe Connect: cada super-admin conecta su cuenta ────────────────────────

def _account_state(acc) -> dict:
    if not acc:
        return {"connected": False, "charges_enabled": False, "details_submitted": False, "account_id": None}
    return {
        "connected": True,
        "charges_enabled": acc.charges_enabled,
        "details_submitted": acc.details_submitted,
        "account_id": acc.account_id,
    }


@router.get("/stripe/account", response_model=dict)
def my_stripe_account(
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Estado de la cuenta conectada del admin que pregunta.

    Refresca contra Stripe: el admin puede haber terminado su verificación
    hace un minuto en otra pestaña, y hasta entonces `charges_enabled` sigue
    en false aquí y sus clientes cobrarían en la cuenta de la plataforma.
    """
    acc = db.query(StripeAccount).filter(StripeAccount.super_admin_id == admin.id).first()
    if acc and stripe_service.is_configured():
        try:
            estado = stripe_service.fetch_account_status(acc.account_id)
            acc.charges_enabled = estado["charges_enabled"]
            acc.details_submitted = estado["details_submitted"]
            db.commit()
        except Exception as e:
            print(f"[stripe] no se pudo refrescar {acc.account_id}: {e}")

    return {
        "success": True,
        "data": {
            **_account_state(acc),
            "platform_configured": stripe_service.is_configured(),
        },
        "message": "",
    }


@router.post("/stripe/account/onboard", response_model=dict)
def start_onboarding(
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Devuelve la URL del formulario de alta de Stripe."""
    if not stripe_service.is_configured():
        raise HTTPException(status_code=400, detail="Falta configurar las claves de Stripe")

    acc = db.query(StripeAccount).filter(StripeAccount.super_admin_id == admin.id).first()
    try:
        if not acc:
            account_id = stripe_service.create_connected_account(admin.email)
            acc = StripeAccount(super_admin_id=admin.id, account_id=account_id)
            db.add(acc)
            db.commit()
            db.refresh(acc)

        base = frontend_base()
        url = stripe_service.onboarding_link(
            acc.account_id,
            return_url=f"{base}/admin/settings",
            refresh_url=f"{base}/admin/settings",
        )
    except stripe_service.StripeNotConfigured as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Stripe rechazó la operación: {e}")

    return {"success": True, "data": {"url": url}, "message": ""}


@router.get("/stripe/account/dashboard", response_model=dict)
def stripe_dashboard_link(
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Enlace al panel de Stripe del propio admin, para ver sus cobros."""
    acc = db.query(StripeAccount).filter(StripeAccount.super_admin_id == admin.id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="No tienes cuenta conectada")
    try:
        return {"success": True, "data": {"url": stripe_service.login_link(acc.account_id)}, "message": ""}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Stripe rechazó la operación: {e}")


def _mark_paid(
    payment_intent_id: str,
    order_id: int | None = None,
    order_number: str | None = None,
    proveedor: str = "stripe",
):
    """Marca la orden como pagada y la deriva al encargado del país.

    Se ejecuta desde el webhook de Stripe o el de Koywe: la mecánica es la
    misma y lo único que cambia es de dónde sale la referencia del cobro.

    Idempotente: los dos proveedores reintentan los eventos y pueden entregar
    el mismo varias veces; si ya está pagada no se hace nada, porque volver a
    notificar al encargado le haría creer que hay dos envíos.

    `order_number` es la vía de Koywe: su aviso trae el `externalId` que le
    pusimos, así que la orden se encuentra aunque se haya perdido el id que
    guardamos al abrir el checkout.
    """
    db = SessionLocal()
    try:
        order = None
        if order_id:
            order = db.query(Order).filter(Order.id == order_id).first()
        if not order and payment_intent_id:
            order = db.query(Order).filter(Order.payment_intent_id == payment_intent_id).first()
        if not order and order_number:
            order = db.query(Order).filter(Order.order_number == order_number).first()
        if not order:
            log.warning("[%s] pago %s sin orden asociada — se ignora", proveedor, payment_intent_id)
            return
        if order.paid_at:
            return  # ya procesado

        order.paid_at = datetime.now(timezone.utc)
        order.payment_intent_id = payment_intent_id
        old_status = order.status

        # Primer envío grande de un cliente nuevo: se detiene aquí.
        #
        # El dinero ya entró; lo que se retiene es el pago al destinatario, que
        # es el único momento en que todavía se puede deshacer. No se asigna
        # encargado: mientras esté retenida no debe aparecer en la cola de
        # nadie salvo del super-admin.
        from services import retencion_service
        retener, motivo = retencion_service.evaluar(db, order)

        if retener:
            order.status = "retenido"
            order.hold_reason = motivo
            order.sub_admin_id = None
        else:
            order.status = "en_proceso"
            order.sub_admin_id = find_sub_admin_for_country(
                db, order.receiver_country, order.super_admin_id
            )
        db.commit()
        db.refresh(order)

        try:
            from services.notification_service import notify_status_change, notify_sub_admin, notify_owning_admin
            notify_status_change(db, order, old_status, order.status)
            if retener:
                notify_owning_admin(
                    db, order, "order_held",
                    title=f"Envío retenido: {order.order_number}",
                    body=motivo,
                )
            elif order.sub_admin_id:
                notify_sub_admin(db, order, order.sub_admin_id)
        except Exception as e:
            log.error("[%s] pago registrado pero fallaron las notificaciones: %s", proveedor, e)

        log.info("[%s] %s pagada (%s)", proveedor, order.order_number, payment_intent_id)
    finally:
        db.close()


@router.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Recibe los eventos de Stripe.

    async def porque hace falta el cuerpo crudo de la petición para validar la
    firma (`await request.body()`); el trabajo con la base, que sí bloquea, se
    manda al threadpool.
    """
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")

    try:
        event = stripe_service.verify_webhook(payload, signature)
    except stripe_service.StripeNotConfigured as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        # Firma inválida: o es un intento de marcar órdenes como pagadas a
        # mano, o el secreto del .env no coincide con el del panel de Stripe.
        raise HTTPException(status_code=400, detail="Firma inválida")

    if event["type"] == "payment_intent.succeeded":
        intent = event["data"]["object"]
        raw_order_id = (intent.get("metadata") or {}).get("order_id")
        try:
            order_id = int(raw_order_id) if raw_order_id else None
        except ValueError:
            order_id = None
        await run_in_threadpool(_mark_paid, intent["id"], order_id)

    # 200 siempre que la firma sea válida: un error aquí hace que Stripe
    # reintente el evento en bucle.
    return {"received": True}

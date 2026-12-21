import asyncio
import json
import logging
import os
import re
import secrets
import sys
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telethon import TelegramClient, events, functions, types
from telethon.errors import FloodWaitError, RandomIdDuplicateError
from telethon.extensions import html

# ========================= CONFIGURACION ==============================
# Se conservaron los identificadores de tu archivo original para que no
# necesites .env. No compartas el API_HASH ni tu archivo .session.
API_ID = 34501633
API_HASH = "cc60b8ad4b4e95ab0908e6ef379efc49"

# ID del grupo VIP utilizado en una version previa del proyecto.
# Debes ser administrador y poder crear invitaciones y expulsar usuarios.
GRUPO_VIP = -1004361223083
API_BASE = "https://bot-apis-zkmk.vercel.app"

BASE = Path(__file__).resolve().parent
SESION = BASE / "loschuckys_sesion"
QR_URL = "https://i.postimg.cc/sfccGwZ0/image.png"
QR_ARCHIVO = BASE / "qr_pago.png"
IMAGEN_ASESOR = BASE / "asesor.png"
NUMERO_CUENTA = "09400141002543052450"
ESTADO_ARCHIVO = BASE / "estado_vip.json"
CONTROL_ARCHIVO = BASE / "control_chats.json"
LINKS_ARCHIVO = BASE / "links_vip.json"
ACTIVACIONES_ARCHIVO = BASE / "activaciones_vip.json"
RECORDATORIOS_ARCHIVO = BASE / "recordatorios_pago.json"
BIENVENIDAS_ARCHIVO = BASE / "bienvenidas_vip.json"
VIGENCIA_PAGO = 7 * 86400
VIGENCIA_LINK = 86400
MONITOREO_SEGUNDOS = 300
DELAY_RECORDATORIO_PAGO = 300  # 5 minutos despues de enviar QR/datos de pago
MAX_RECORDATORIOS_PAGO = 1     # Solo avisa 1 vez y luego ya no insiste
RECONEXION_SEGUNDOS = 10
ZONA_PERU = timezone(timedelta(hours=-5))  # Peru no utiliza horario de verano

PLANES = {
    "7": {"nombre": "7 DÍAS", "precio": 5, "dias": 7},
    "30": {"nombre": "30 DÍAS", "precio": 20, "dias": 30},
    "60": {"nombre": "2 MESES (60 DÍAS)", "precio": 35, "dias": 60},
    "permanente": {"nombre": "PAGO ÚNICO (PERMANENTE)", "precio": 50, "dias": None},
}
OPCIONES = {"1": "7", "2": "30", "3": "60", "4": "permanente"}

logger = logging.getLogger("loschuckys.vip")
logger.setLevel(logging.INFO)
if not logger.handlers:
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    file_handler = RotatingFileHandler(
        BASE / "bot_vip.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    logger.addHandler(stream)
    logger.addHandler(file_handler)

client = TelegramClient(
    str(SESION), API_ID, API_HASH,
    auto_reconnect=True, connection_retries=10, retry_delay=5,
    request_retries=5, timeout=20,
)

estados = {}               # chat_id => ultima seleccion de plan/pago
controles = {}             # chat_id => True (on) o False (off)
links = {}                 # chat_id => link emitido, pendiente de ingreso
activaciones = {}          # chat_id => alta confirmada y su vencimiento
recordatorios_pago = {}    # chat_id => {"ultimo": epoch, "enviados": int}
bloqueos = {}              # bloqueos por chat para respuestas/activaciones
bienvenidas = {}            # clave por cuenta y usuario => entrega del menú
cuenta_id = None
consultas_estado = {}      # ultima respuesta a una consulta de estado por chat
COOLDOWN_ESTADO = 120      # evita respuestas identicas seguidas
MENSAJES_SIN_RESPUESTA = frozenset({
    "ya", "ok", "okay", "oki", "vale", "listo", "gracias",
    "muchas gracias", "dale", "bien", "entendido", "perfecto", "si",
    "esta bien", "de acuerdo", "ok gracias", "ya gracias",
})
CONSULTAS_DE_ESTADO = frozenset({
    "estado", "/estado", "mi estado", "estado de mi pago",
    "mi pago", "como va mi pago", "como esta mi pago",
    "estado del pago", "mi comprobante",
})


def leer_json(ruta, defecto=None):
    if defecto is None:
        defecto = {}
    try:
        if not ruta.is_file():
            return defecto
        valor = json.loads(ruta.read_text(encoding="utf-8"))
        if not isinstance(valor, dict):
            logger.warning("El archivo %s no contiene un objeto JSON", ruta.name)
            return defecto
        return valor
    except (OSError, ValueError, TypeError) as exc:
        logger.error("Error al leer %s: %s", ruta.name, exc)
        return defecto


def escribir_json(ruta, datos):
    temporal = ruta.with_suffix(ruta.suffix + ".tmp")
    temporal.write_text(json.dumps(datos, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporal, ruta)


def guardar_datos():
    try:
        escribir_json(ESTADO_ARCHIVO, estados)
        escribir_json(CONTROL_ARCHIVO, controles)
        escribir_json(LINKS_ARCHIVO, links)
        escribir_json(ACTIVACIONES_ARCHIVO, activaciones)
        escribir_json(RECORDATORIOS_ARCHIVO, recordatorios_pago)
    except OSError:
        logger.exception("No se pudieron guardar todos los archivos de estado")


def cargar_datos():
    # Un registro ilegible podría provocar que se vuelvan a enviar todos los menús.
    if BIENVENIDAS_ARCHIVO.exists():
        registro = json.loads(BIENVENIDAS_ARCHIVO.read_text(encoding="utf-8"))
        if not isinstance(registro, dict) or any(
            not isinstance(entrada, dict)
            or type(entrada.get("mensaje")) is not int
            or type(entrada.get("random_id")) is not int
            or type(entrada.get("enviada")) is not bool
            for entrada in registro.values()
        ):
            raise ValueError("Registro de bienvenidas inválido")
        bienvenidas.update(registro)
    viejos = leer_json(ESTADO_ARCHIVO)
    viejos.pop("_sistema", None)
    for uid, estado in viejos.items():
        if isinstance(estado, (int, float)):
            estado = {"fecha": float(estado), "estado": "pendiente", "plan": None}
        if isinstance(estado, dict):
            estados[str(uid)] = estado
    controles.update({str(k): bool(v) for k, v in leer_json(CONTROL_ARCHIVO).items()})
    links.update(leer_json(LINKS_ARCHIVO))
    activaciones.update(leer_json(ACTIVACIONES_ARCHIVO))
    for uid, rec in leer_json(RECORDATORIOS_ARCHIVO).items():
        if isinstance(rec, dict):
            recordatorios_pago[str(uid)] = {
                "ultimo": float(rec.get("ultimo", 0) or 0),
                "enviados": int(rec.get("enviados", 0) or 0),
            }


def limpiar_recordatorio(uid):
    uid = str(uid)
    if uid in recordatorios_pago:
        recordatorios_pago.pop(uid, None)
        guardar_datos()


def programar_recordatorio_unico(uid):
    uid = str(uid)
    if uid not in recordatorios_pago:
        recordatorios_pago[uid] = {"ultimo": time.time(), "enviados": 0}
        escribir_json(RECORDATORIOS_ARCHIVO, recordatorios_pago)


def estado_actual(uid):
    uid = str(uid)
    estado = estados.get(uid)
    if not isinstance(estado, dict):
        return None
    try:
        if estado.get("estado") != "activo" and time.time() - float(estado.get("fecha", 0)) >= VIGENCIA_PAGO:
            estados.pop(uid, None)
            recordatorios_pago.pop(uid, None)
            guardar_datos()
            return None
    except (TypeError, ValueError):
        return None
    return estado


def fijar_estado(uid, nuevo, plan=None):
    uid = str(uid)
    estados[uid] = {"fecha": time.time(), "estado": nuevo, "plan": plan}
    if nuevo in ("revision", "activo"):
        recordatorios_pago.pop(uid, None)
    guardar_datos()


def normalizar(texto):
    texto = unicodedata.normalize("NFD", str(texto or "").lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", texto).strip()


def detectar_plan(texto):
    """Solo devuelve un plan si el texto NO contiene planes contradictorios."""
    t = normalizar(texto)
    if t in OPCIONES:
        return OPCIONES[t]
    encontrados = set()
    patrones = {
        "permanente": r"\b(permanente|pago\s+unico|para\s+siempre|de\s+por\s+vida|infinito)\b",
        "60": r"\b(2\s*meses|dos\s*meses|60\s*dias)\b",
        "30": r"\b(30\s*dias|1\s*mes|un\s*mes|mensual)\b",
        "7": r"\b(7\s*dias|una\s*semana|1\s*semana)\b",
    }
    for codigo, patron in patrones.items():
        if re.search(patron, t):
            encontrados.add(codigo)
    for codigo, p in PLANES.items():
        precio = p["precio"]
        if re.search(rf"\bs\s*/\s*{precio}\b(?![.,]\d)|(?<![\d.,]){precio}\s*(?:soles|sol)\b", t):
            encontrados.add(codigo)
    return next(iter(encontrados)) if len(encontrados) == 1 else None


def interpretar_plan_admin(argumento):
    t = normalizar(argumento)
    if not t:
        return None
    directos = {
        "5": "7", "7": "7", "20": "30", "30": "30",
        "35": "60", "60": "60", "50": "permanente",
        "1": "7", "2": "30", "3": "60", "4": "permanente",
        "permanente": "permanente", "infinito": "permanente",
    }
    return directos.get(t) or detectar_plan(t)


def pide_menu(texto):
    t = normalizar(texto)
    return bool(re.search(r"(^|\s)(/vip|/start|planes?|precios?|tarifas?|costos?|menu|vip)(?=\W|$)", t)
                or "cuanto cuesta" in t or "que planes" in t)


def es_imagen(event):
    if event.message.photo:
        return True
    archivo = event.message.file
    return bool(archivo and (archivo.mime_type or "").startswith("image/"))


def texto_planes():
    return (
        "👑 <b>LOS CHUCKYS — PLANES VIP</b>\n\n"
        "1️⃣ <b>7 DÍAS</b> — S/ 5\n"
        "2️⃣ <b>30 DÍAS</b> — S/ 20 🔥 MÁS VENDIDO\n"
        "3️⃣ <b>2 MESES (60 DÍAS)</b> — S/ 35\n"
        "4️⃣ <b>PAGO ÚNICO</b> — S/ 50 💎 PERMANENTE\n\n"
        "✍️ Responde <b>1, 2, 3 o 4</b> o escribe: <i>Quiero comprar el plan VIP de 7 días</i>.\n"
        "💳 Te enviaré el QR y los datos de pago."
    )


async def enviar(event, texto, **kwargs):
    return await event.respond(texto, parse_mode="html", **kwargs)


async def enviar_bienvenida(event, uid):
    clave = f"{cuenta_id}:{uid}"
    registro = bienvenidas.get(clave)
    if registro and registro["enviada"]:
        return event.id == registro["mensaje"]

    if registro is None:
        registro = {
            "mensaje": event.id,
            "random_id": secrets.randbits(63) or 1,
            "enviada": False,
        }
        bienvenidas[clave] = registro
    # Persistir el identificador antes de cualquier intento y reutilizarlo tras un reinicio.
    escribir_json(BIENVENIDAS_ARCHIVO, bienvenidas)
    texto, entidades = html.parse(texto_planes())
    try:
        await client(functions.messages.SendMessageRequest(
            peer=await event.get_input_chat(),
            message=texto,
            entities=entidades,
            random_id=registro["random_id"],
        ))
    except RandomIdDuplicateError:
        logger.info("Telegram ya procesó la bienvenida para chat=%s", uid)

    registro["enviada"] = True
    try:
        escribir_json(BIENVENIDAS_ARCHIVO, bienvenidas)
    except OSError:
        registro["enviada"] = False
        raise
    return event.id == registro["mensaje"]


def preparar_qr():
    if QR_ARCHIVO.is_file() and QR_ARCHIVO.stat().st_size > 0:
        return
    try:
        req = urllib.request.Request(QR_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as respuesta:
            contenido = respuesta.read()
        if not contenido:
            raise ValueError("QR vacio")
        QR_ARCHIVO.write_bytes(contenido)
    except Exception as exc:
        logger.warning("No se pudo descargar QR, se usara la URL: %s", exc)


async def mandar_pago(event, uid, plan):
    p = PLANES[plan]
    if not QR_ARCHIVO.is_file() or QR_ARCHIVO.stat().st_size == 0:
        await asyncio.to_thread(preparar_qr)

    qr_enviado = False
    if QR_ARCHIVO.is_file() and QR_ARCHIVO.stat().st_size > 0:
        try:
            await event.respond(file=str(QR_ARCHIVO))
            qr_enviado = True
        except Exception as exc:
            logger.warning("No se pudo enviar QR local: %s", exc)

    if not qr_enviado:
        try:
            await event.respond(file=QR_URL)
            qr_enviado = True
        except Exception as exc:
            logger.warning("No se pudo enviar QR desde URL: %s", exc)

    if not qr_enviado:
        await enviar(event, "📲 No pude adjuntar la imagen. QR de pago: " + escape(QR_URL))

    await enviar(event,
        "👑 <b>LOS CHUCKYS — DETALLES DE PAGO</b>\n\n"
        f"📦 <b>Plan:</b> {p['nombre']}\n"
        f"💰 <b>Precio:</b> S/ {p['precio']}\n\n"
        "🏦 <b>TRANSFERENCIA BANCARIA</b>\n"
        f"Cuenta: <code>{escape(NUMERO_CUENTA)}</code>\n\n"
        "✅ Verifica el titular antes de transferir.\n"
        "📸 Cuando realices el pago, envía tu captura aquí para activar tu VIP."
    )
    fijar_estado(uid, "pendiente", plan)
    programar_recordatorio_unico(uid)


async def revisar_recordatorios_pago():
    for uid in list(recordatorios_pago):
        rec = recordatorios_pago.get(uid)
        if not rec or rec["enviados"] >= MAX_RECORDATORIOS_PAGO:
            continue
        if time.time() - rec["ultimo"] < DELAY_RECORDATORIO_PAGO:
            continue
        bloqueo = bloqueos.setdefault(uid, asyncio.Lock())
        async with bloqueo:
            rec = recordatorios_pago.get(uid)
            if not rec or rec["enviados"] >= MAX_RECORDATORIOS_PAGO:
                continue
            if time.time() - rec["ultimo"] < DELAY_RECORDATORIO_PAGO:
                continue
            estado = estado_actual(uid)
            if not estado or estado.get("estado") != "pendiente" or controles.get(uid, True) is False:
                continue
            enlace = links.get(uid)
            if enlace and enlace.get("estado") == "pendiente":
                continue
            act = activaciones.get(uid)
            if act and (act.get("permanente") or float(act.get("vence") or 0) > time.time()):
                continue

            p = PLANES.get(estado.get("plan"))
            if p is None:
                continue
            # Reservar el aviso antes de enviarlo para evitar insistir tras un fallo incierto.
            rec["enviados"] = MAX_RECORDATORIOS_PAGO
            try:
                escribir_json(RECORDATORIOS_ARCHIVO, recordatorios_pago)
            except OSError:
                rec["enviados"] = 0
                raise
            try:
                usuario = await client.get_entity(int(uid))
                if not isinstance(usuario, types.User) or usuario.bot or usuario.is_self:
                    continue
                await client.send_message(
                    usuario,
                    f"¿Deseas realizar el pago del plan <b>{p['nombre']}</b> "
                    f"(<b>S/ {p['precio']}</b>)? Si necesitas el QR y los datos de pago, "
                    "responde <b>QR</b>. Si ya pagaste, puedes enviar el comprobante aquí.",
                    parse_mode="html",
                )
            except FloodWaitError as exc:
                rec["enviados"] = 0
                rec["ultimo"] = time.time() + exc.seconds - DELAY_RECORDATORIO_PAGO
                escribir_json(RECORDATORIOS_ARCHIVO, recordatorios_pago)
                return
            except Exception:
                logger.exception("No se pudo confirmar el aviso de pago para chat=%s", uid)


async def vigilar_recordatorios():
    while True:
        try:
            await revisar_recordatorios_pago()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error en el bucle de recordatorio de pago")
        await asyncio.sleep(10)


async def mandar_recibido(event, plan):
    if IMAGEN_ASESOR.is_file():
        try:
            await event.respond(file=str(IMAGEN_ASESOR))
        except Exception:
            logger.warning("No se pudo enviar asesor.png")
    detalle = ""
    if plan in PLANES:
        p = PLANES[plan]
        detalle = f"📦 <b>Plan:</b> {p['nombre']} (S/ {p['precio']})\n\n"
    await enviar(event,
        "👑 <b>LOS CHUCKYS — VIP</b>\n\n"
        "✅ <b>Comprobante recibido.</b>\n\n" + detalle +
        "⏳ Un asesor revisará el pago. El acceso se activará cuando se confirme."
    )


def fecha_peru(epoch):
    return datetime.fromtimestamp(float(epoch), ZONA_PERU).strftime("%d/%m/%Y %I:%M %p")


async def grupo_entidad():
    if not GRUPO_VIP:
        raise RuntimeError("Falta configurar GRUPO_VIP")
    return await client.get_entity(GRUPO_VIP)


async def crear_enlace_unico(chat_id, plan):
    grupo = await grupo_entidad()
    fecha = datetime.now(timezone.utc) + timedelta(seconds=VIGENCIA_LINK)
    invitacion = await client(functions.messages.ExportChatInviteRequest(
        peer=grupo, expire_date=fecha, usage_limit=1,
        title=f"VIP {str(chat_id)[-6:]} {plan}",
    ))
    enlace = getattr(invitacion, "link", "")
    if not enlace or not enlace.startswith("https://t.me/"):
        raise RuntimeError("Telegram no genero un enlace de invitacion valido")
    return enlace


async def responder_activacion(event, argumento):
    chat_id = str(event.chat_id)
    if not event.is_private or event.chat_id is None:
        return
    plan = interpretar_plan_admin(argumento)
    if plan is None and event.is_reply:
        respondido = await event.get_reply_message()
        if respondido:
            plan = detectar_plan(respondido.raw_text or "")
    if plan is None:
        estado = estado_actual(chat_id)
        plan = estado.get("plan") if estado else None
    if plan not in PLANES:
        await enviar(event,
            "⚠️ <b>No pude identificar el plan.</b>\n"
            "Responde al mensaje del plan o usa <code>actívate 7</code>, "
            "<code>actívate 30</code>, <code>actívate 60</code> o <code>actívate 50</code>."
        )
        return

    existente = activaciones.get(chat_id)
    if isinstance(existente, dict) and (existente.get("permanente") or float(existente.get("vence", 0) or 0) > time.time()):
        limpiar_recordatorio(chat_id)
        await enviar(event, "ℹ️ <b>Este cliente ya tiene una membresía VIP activa.</b> No crearé un enlace duplicado.")
        return

    anterior = links.get(chat_id)
    if isinstance(anterior, dict) and anterior.get("plan") == plan and anterior.get("estado") == "pendiente" and float(anterior.get("expira_link", 0)) > time.time():
        await enviar(event,
            "🔗 <b>Enlace VIP que ya estaba pendiente:</b>\n"
            f"{escape(anterior['enlace'])}\n\n"
            f"📦 {PLANES[plan]['nombre']} | ⌛ Válido hasta {fecha_peru(anterior['expira_link'])} (Perú)."
        )
        return

    try:
        enlace = await crear_enlace_unico(chat_id, plan)
    except Exception as exc:
        logger.exception("No se pudo generar el enlace para %s", chat_id)
        await enviar(event, "❌ <b>No se pudo crear el enlace VIP.</b> Revisa que la cuenta sea administradora del grupo y tenga permiso para crear enlaces. No se ha activado ninguna membresía.")
        return
    expira = time.time() + VIGENCIA_LINK
    links[chat_id] = {
        "enlace": enlace, "plan": plan, "estado": "pendiente",
        "creado": time.time(), "expira_link": expira, "inicio": None,
    }
    limpiar_recordatorio(chat_id)
    fijar_estado(chat_id, "pendiente", plan)
    p = PLANES[plan]
    await enviar(event,
        "👑 <b>LOS CHUCKYS — ACCESO VIP</b>\n\n"
        "✅ <b>Pago validado por un asesor.</b>\n"
        f"📦 <b>Plan:</b> {p['nombre']}\n"
        f"💰 <b>Precio:</b> S/ {p['precio']}\n"
        "🔐 <b>Enlace personal (1 uso):</b>\n"
        f"{escape(enlace)}\n\n"
        "⏳ <b>Plazo para unirte:</b> 24 horas.\n"
        "📅 Los días empiezan a contar cuando se registre tu ingreso al grupo.\n"
        "🚫 No compartas este enlace."
    )
    logger.info("Enlace entregado chat=%s plan=%s", chat_id, plan)


async def marcar_ingreso(chat_id, usuario):
    chat_id = str(chat_id)
    registro = links.get(chat_id)
    if not isinstance(registro, dict) or registro.get("estado") != "pendiente":
        return
    bloqueo = bloqueos.setdefault(chat_id, asyncio.Lock())
    async with bloqueo:
        registro = links.get(chat_id)
        if not registro or registro.get("estado") != "pendiente":
            return
        plan = registro.get("plan")
        if plan not in PLANES:
            return
        inicio = time.time()
        dias = PLANES[plan]["dias"]
        fecha_final = inicio + dias * 86400 if dias else None
        activaciones[chat_id] = {
            "plan": plan, "inicio": inicio, "vence": fecha_final,
            "permanente": dias is None, "enlace": registro["enlace"],
        }
        registro["estado"] = "activado"
        registro["inicio"] = inicio
        fijar_estado(chat_id, "activo", plan)
        guardar_datos()
        logger.info("ALTA VIP REGISTRADA chat=%s plan=%s", chat_id, plan)
        try:
            vencimiento = "Sin vencimiento" if dias is None else fecha_peru(fecha_final) + " (Perú)"
            await client.send_message(int(chat_id),
                "✅ <b>¡TU VIP ESTÁ ACTIVO!</b>\n"
                f"📦 Plan: <b>{PLANES[plan]['nombre']}</b>\n"
                f"📅 Vence: <b>{escape(vencimiento)}</b>", parse_mode="html")
        except Exception as exc:
            logger.warning("Registro confirmado pero no se pudo notificar a %s: %s", chat_id, exc)


async def _esta_en_grupo(grupo, chat_id):
    try:
        await client(functions.channels.GetParticipantRequest(channel=grupo, participant=int(chat_id)))
        return True
    except Exception as exc:
        if "UserNotParticipant" in type(exc).__name__ or "ParticipantIdInvalid" in type(exc).__name__:
            return False
        raise


async def revisar_ingresos():
    pendientes = [(uid, r) for uid, r in list(links.items())
                  if isinstance(r, dict) and r.get("estado") == "pendiente"]
    if not pendientes:
        return
    grupo = await grupo_entidad()
    for uid, registro in pendientes:
        try:
            if not await _esta_en_grupo(grupo, uid):
                continue
            usuario = await client.get_entity(int(uid))
            await marcar_ingreso(uid, usuario)
        except Exception as exc:
            logger.warning("No se pudo comprobar ingreso de %s: %s", uid, exc)


async def revisar_vencimientos():
    ahora = time.time()
    grupo = None
    for uid, registro in list(activaciones.items()):
        if not isinstance(registro, dict) or registro.get("permanente"):
            continue
        try:
            vencimiento = float(registro.get("vence", 0))
        except (TypeError, ValueError):
            continue
        if not vencimiento or vencimiento > ahora:
            continue
        try:
            if grupo is None:
                grupo = await grupo_entidad()
            await client.kick_participant(grupo, int(uid))
            activaciones.pop(uid, None)
            if estados.get(uid, {}).get("estado") == "activo":
                estados.pop(uid, None)
            guardar_datos()
            logger.info("Membresia vencida: usuario %s expulsado del VIP", uid)
            try:
                await client.send_message(int(uid), "⌛ Tu membresía VIP ha vencido. Escribe /vip si deseas renovarla.")
            except Exception:
                pass
        except Exception:
            logger.exception("No se pudo expulsar el usuario VIP vencido %s", uid)


async def vigilar_vip():
    while True:
        try:
            await revisar_ingresos()
            await revisar_vencimientos()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error en el mantenimiento de VIP")
        await asyncio.sleep(MONITOREO_SEGUNDOS)


async def gestionar_admin(event):
    if not event.is_private or not event.out or event.chat_id is None:
        return
    texto = normalizar(event.raw_text or "")
    uid = str(event.chat_id)
    if texto in ("/off", "off"):
        controles[uid] = False
        guardar_datos()
        await enviar(event, "🔕 <b>Respuestas automáticas DESACTIVADAS</b> solamente para este chat. Escribe <code>/on</code> para reactivarlas.")
        logger.info("OFF chat=%s", uid)
        return
    if texto in ("/on", "on"):
        controles[uid] = True
        guardar_datos()
        await enviar(event, "🔔 <b>Respuestas automáticas ACTIVADAS</b> para este chat.")
        logger.info("ON chat=%s", uid)
        return
    m = re.fullmatch(r"/?(?:activate|activar|activa|activame)(?:\s+(.+))?", texto)
    if m:
        await responder_activacion(event, (m.group(1) or "").strip())
        return
    if texto in ("/desactivate", "desactivate", "/desactivar", "desactivar"):
        registro = activaciones.get(uid)
        if not registro:
            await enviar(event, "ℹ️ Este chat no tiene una activación VIP local que pueda revocar.")
            return
        try:
            grupo = await grupo_entidad()
            await client.kick_participant(grupo, int(uid))
        except Exception as exc:
            logger.error("Error al retirar VIP %s: %s", uid, exc)
            await enviar(event, "❌ No se pudo quitar el acceso del grupo; la activación sigue guardada.")
            return
        activaciones.pop(uid, None)
        if estados.get(uid, {}).get("estado") == "activo":
            estados.pop(uid, None)
        guardar_datos()
        await enviar(event, "✅ <b>Acceso VIP retirado</b> de este chat.")
        return


async def gestionar_cliente(event):
    if not event.is_private or event.out or event.chat_id is None:
        return
    uid = str(event.chat_id)
    texto = (event.raw_text or "").strip()
    bloqueo = bloqueos.setdefault(uid, asyncio.Lock())
    async with bloqueo:
        try:
            if controles.get(uid, True) is False:
                return
            remitente = await event.get_sender()
            if not isinstance(remitente, types.User) or remitente.bot or remitente.is_self or remitente.id == cuenta_id:
                return
            if await enviar_bienvenida(event, uid):
                return
            estado = estado_actual(uid)
            if es_imagen(event):
                plan = estado.get("plan") if estado else None
                if estado and estado.get("estado") in ("revision", "activo"):
                    limpiar_recordatorio(uid)
                    return
                if not estado:
                    await enviar(event, "📸 Recibí la imagen. Para asociar el pago, indícame primero qué plan VIP deseas: <code>/vip</code>.")
                    return
                await mandar_recibido(event, plan)
                fijar_estado(uid, "revision", plan)
                return
            texto_n = normalizar(texto)
            if not texto_n or texto_n in MENSAJES_SIN_RESPUESTA:
                return
            if texto_n in ("/off", "off", "/on", "on", "/activate", "activate", "activar"):
                await enviar(event, "ℹ️ Este comando es exclusivo del administrador. Usa <code>/vip</code> para consultar los planes.")
                return
            if texto_n.rstrip("?!.,") in ("no deseo pagar", "no quiero pagar", "no me interesa"):
                if uid in recordatorios_pago:
                    recordatorios_pago[uid]["enviados"] = MAX_RECORDATORIOS_PAGO
                    guardar_datos()
                return
            if texto_n in ("qr", "/qr", "reenviar", "pagar"):
                plan = estado.get("plan") if estado else None
                if plan in PLANES:
                    await mandar_pago(event, uid, plan)
                else:
                    await enviar(event, texto_planes())
                return
            if re.search(r"\bno\s+(?:quiero|deseo|voy a comprar)\b", texto_n):
                return
            consulta_precio = re.search(r"\b(?:precios?|tarifas?|costos?|cuanto cuesta)\b", texto_n)
            plan = detectar_plan(texto)
            if plan and not consulta_precio:
                await mandar_pago(event, uid, plan)
                return
            if pide_menu(texto):
                await enviar(event, texto_planes())
                return
            if estado and estado.get("estado") in ("activo", "revision", "pendiente"):
                if texto_n in CONSULTAS_DE_ESTADO:
                    ahora = time.monotonic()
                    if ahora - consultas_estado.get(uid, -COOLDOWN_ESTADO) >= COOLDOWN_ESTADO:
                        consultas_estado[uid] = ahora
                        if estado["estado"] == "activo":
                            await enviar(event, "✅ Tu acceso VIP ya está activo. Si necesitas ayuda, un asesor te responderá.")
                        elif estado["estado"] == "revision":
                            await enviar(event, "⏳ Tu pago está en revisión. Un asesor confirmará la activación.")
                        else:
                            p = PLANES.get(estado.get("plan"))
                            detalle = f" {p['nombre']} (S/ {p['precio']})" if p else ""
                            await enviar(event, "📲 Ya te envié los datos de pago" + detalle + ". Envía el comprobante para su revisión, o escribe <code>QR</code> para volver a verlos.")
                return
            if texto_n in ("ayuda", "/help"):
                await enviar(event, texto_planes())
        except FloodWaitError as exc:
            logger.warning("FloodWait de %s: %s s", uid, exc.seconds)
        except Exception:
            logger.exception("Error al responder al usuario %s", uid)


@client.on(events.NewMessage)
async def on_mensaje(event):
    if event.out:
        if not event.is_private or event.chat_id is None:
            return
        # Las respuestas salientes también generan eventos. Solo los comandos
        # escritos en el chat necesitan competir por el bloqueo.
        texto = normalizar(event.raw_text)
        if not re.fullmatch(r"/?(?:on|off|desactivar|desactivate|activate|activar|activa|activame)(?:\s+.+)?", texto):
            return
        async with bloqueos.setdefault(str(event.chat_id), asyncio.Lock()):
            await gestionar_admin(event)
    else:
        await gestionar_cliente(event)


@client.on(events.ChatAction)
async def on_union(event):
    if event.chat_id != GRUPO_VIP:
        return
    if not (event.user_joined or event.user_added):
        return
    try:
        usuarios = await event.get_users()
        for usuario in usuarios:
            if usuario is not None:
                await marcar_ingreso(str(usuario.id), usuario)
    except Exception:
        logger.exception("Error al detectar ingreso en grupo VIP")


async def iniciar():
    global cuenta_id
    if API_ID <= 0 or not API_HASH:
        raise RuntimeError("Completa API_ID y API_HASH")
    cargar_datos()
    await asyncio.to_thread(preparar_qr)
    if "--login" in sys.argv:
        await client.start()
        usuario = await client.get_me()
        logger.info("Sesion iniciada para la cuenta %s (%s)", usuario.first_name, usuario.id)
        await client.disconnect()
        return
    while True:
        mantenimiento = None
        recordatorios = None
        try:
            await client.connect()
            if not await client.is_user_authorized():
                logger.error("La sesion no existe: ejecuta python3 bot_vip.py --login")
                return
            cuenta = await client.get_me()
            cuenta_id = cuenta.id
            logger.info("LOSCHUCKYS VIP LISTO | cuenta=%s id=%s | /on /off /activate", cuenta.first_name, cuenta.id)
            mantenimiento = asyncio.create_task(vigilar_vip())
            recordatorios = asyncio.create_task(vigilar_recordatorios())
            await client.run_until_disconnected()
        except asyncio.CancelledError:
            raise
        except KeyboardInterrupt:
            raise
        except Exception:
            logger.exception("Conexion de Telegram interrumpida")
        finally:
            for tarea in (mantenimiento, recordatorios):
                if tarea:
                    tarea.cancel()
                    await asyncio.gather(tarea, return_exceptions=True)
            await client.disconnect()
        logger.info("Reconexion en %s segundos", RECONEXION_SEGUNDOS)
        await asyncio.sleep(RECONEXION_SEGUNDOS)


if __name__ == "__main__":
    try:
        asyncio.run(iniciar())
    except KeyboardInterrupt:
        logger.info("Detenido manualmente")
    except Exception:
        logger.exception("No se pudo iniciar el programa")
        sys.exit(1)

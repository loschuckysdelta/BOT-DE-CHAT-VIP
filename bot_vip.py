import asyncio
import json
import logging
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telethon import TelegramClient, events, functions
from telethon.errors import FloodWaitError

# ========================= CONFIGURACION ==============================
# Se conservaron los identificadores de tu archivo original para que no
# necesites .env. No compartas el API_HASH ni tu archivo .session.
API_ID = 34501633
API_HASH = "cc60b8ad4b4e95ab0908e6ef379efc49"

# ID del grupo VIP utilizado en una version previa del proyecto.
# Debes ser administrador y poder crear invitaciones y expulsar usuarios.
GRUPO_VIP = -1004361223083
API_BASE = "https://bot-apis-zkmk.vercel.app"
RUTA_REGISTRAR_LINK = "/api/vip/links"
RUTA_ACTIVAR = "/api/vip/activate"
RUTA_MEMBRESIAS = "/api/vip"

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
VIGENCIA_PAGO = 7 * 86400
VIGENCIA_LINK = 86400
MONITOREO_SEGUNDOS = 300
INTERVALO_RECORDATORIO_PAGO = 60  # Insiste cada 60 segundos (1 minuto)
MAX_RECORDATORIOS_PAGO = 0       # 0 = insistir hasta que pague/envie captura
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

estados = {}            # chat_id => ultima seleccion de plan/pago
controles = {}          # chat_id => True (on) o False (off)
links = {}              # chat_id => link emitido, pendiente de ingreso
activaciones = {}       # chat_id => alta confirmada y su vencimiento
recordatorios_pago = {} # chat_id => {"ultimo": epoch, "enviados": int}
bloqueos = {}           # bloqueos por chat para no duplicar enlaces/respuestas
consultas_estado = {}   # ultima respuesta a una consulta de estado por chat
COOLDOWN_ESTADO = 120   # evita respuestas identicas seguidas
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


def iniciar_recordatorio(uid):
    uid = str(uid)
    recordatorios_pago[uid] = {
        "ultimo": time.time(),
        "enviados": 0,
    }
    guardar_datos()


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
        if re.search(rf"\bs\s*/\s*{precio}\b|\b{precio}\s*(?:soles|sol)\b", t):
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
    return bool(re.search(r"(^|\s)(/vip|vip|/start|planes?|precios?|tarifas?|costos?|menu)(\s|$)", t)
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
    iniciar_recordatorio(uid)


async def revisar_recordatorios_pago():
    if INTERVALO_RECORDATORIO_PAGO <= 0:
        return
    ahora = time.time()
    for uid, estado in list(estados.items()):
        if not isinstance(estado, dict):
            continue
        # Solo insistir si sigue pendiente de pago/captura
        if estado.get("estado") != "pendiente":
            recordatorios_pago.pop(str(uid), None)
            continue
        # Respetar /off en el chat
        if controles.get(str(uid), True) is False:
            continue
        # Si ya tiene activación VIP confirmada, no insistir
        act = activaciones.get(str(uid))
        if isinstance(act, dict) and (act.get("permanente") or float(act.get("vence", 0) or 0) > ahora):
            fijar_estado(str(uid), "activo", estado.get("plan"))
            continue
        # Verificar vigencia general del pago pendiente
        if estado_actual(uid) is None:
            continue

        rec = recordatorios_pago.get(str(uid))
        if not isinstance(rec, dict):
            rec = {"ultimo": float(estado.get("fecha", ahora)), "enviados": 0}
            recordatorios_pago[str(uid)] = rec

        enviados = int(rec.get("enviados", 0) or 0)
        if MAX_RECORDATORIOS_PAGO > 0 and enviados >= MAX_RECORDATORIOS_PAGO:
            continue

        ultimo = float(rec.get("ultimo", 0) or 0)
        if ahora - ultimo < INTERVALO_RECORDATORIO_PAGO:
            continue

        bloqueo = bloqueos.setdefault(str(uid), asyncio.Lock())
        async with bloqueo:
            # Revalidar dentro del lock por si acaba de pagar o enviar captura
            estado_actual_chk = estado_actual(uid)
            if not estado_actual_chk or estado_actual_chk.get("estado") != "pendiente":
                recordatorios_pago.pop(str(uid), None)
                continue
            if controles.get(str(uid), True) is False:
                continue
            rec = recordatorios_pago.get(str(uid), {"ultimo": ultimo, "enviados": enviados})
            if time.time() - float(rec.get("ultimo", 0) or 0) < INTERVALO_RECORDATORIO_PAGO:
                continue

            plan = estado_actual_chk.get("plan")
            p = PLANES.get(plan)
            detalle_plan = f" del plan <b>{p['nombre']}</b> (<b>S/ {p['precio']}</b>)" if p else ""
            try:
                await client.send_message(
                    int(uid),
                    f"⏰ <b>LOS CHUCKYS — RECORDATORIO DE PAGO</b>\n\n"
                    f"Amigo, sigue pendiente tu pago{detalle_plan} 👑\n"
                    f"🏦 Cuenta: <code>{escape(NUMERO_CUENTA)}</code>\n"
                    f"📲 Si necesitas ver el QR nuevamente, escribe <code>QR</code>.\n\n"
                    f"📸 <b>Envía aquí la captura del pago</b> cuando lo realices para activar tu acceso.",
                    parse_mode="html",
                )
                rec["ultimo"] = time.time()
                rec["enviados"] = int(rec.get("enviados", 0) or 0) + 1
                recordatorios_pago[str(uid)] = rec
                guardar_datos()
                logger.info("Recordatorio de pago #%s enviado a chat=%s", rec["enviados"], uid)
            except FloodWaitError as exc:
                logger.warning("FloodWait en recordatorio para %s: %s s", uid, exc.seconds)
                await asyncio.sleep(min(exc.seconds, 30))
                break
            except Exception as exc:
                logger.warning("No se pudo enviar recordatorio de pago a %s: %s", uid, exc)
                rec["ultimo"] = time.time()
                recordatorios_pago[str(uid)] = rec
                guardar_datos()

        await asyncio.sleep(0.5)


async def vigilar_recordatorios():
    while True:
        try:
            await revisar_recordatorios_pago()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error en el bucle de recordatorios de pago")
        await asyncio.sleep(5)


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


def _http_api_sync(ruta, metodo="GET", datos=None):
    url = API_BASE.rstrip("/") + ruta
    body = json.dumps(datos, ensure_ascii=False).encode("utf-8") if datos is not None else None
    req = urllib.request.Request(
        url, data=body, method=metodo,
        headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "LosChuckysVIP/2"},
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            status = resp.status
            contenido = resp.read(1_000_000).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as exc:
        detalle = exc.read(500).decode("utf-8", "replace")
        raise RuntimeError(f"La API devolvio HTTP {exc.code}: {detalle}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"No se pudo conectar con la API: {exc}") from exc
    try:
        respuesta = json.loads(contenido) if contenido else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError("La API no devolvio JSON valido") from exc
    if not 200 <= status < 300:
        raise RuntimeError(f"La API devolvio HTTP {status}")
    if isinstance(respuesta, dict):
        if respuesta.get("success") is False or respuesta.get("ok") is False:
            raise RuntimeError(f"La API rechazo la solicitud: {str(respuesta)[:250]}")
        if "error" in respuesta and respuesta["error"]:
            raise RuntimeError(f"La API reporto error: {str(respuesta['error'])[:250]}")
    return respuesta


async def api(ruta, metodo="GET", datos=None):
    return await asyncio.to_thread(_http_api_sync, ruta, metodo, datos)


def fecha_peru(epoch):
    return datetime.fromtimestamp(float(epoch), ZONA_PERU).strftime("%d/%m/%Y %I:%M %p")


async def registrar_link(chat_id, plan, enlace):
    respuesta = await api(RUTA_REGISTRAR_LINK, "POST", {
        "invite_link": enlace, "plan": plan,
        "used": False, "chat_id": int(chat_id),
    })
    logger.info("Enlace registrado en API para chat=%s", chat_id)
    return respuesta


async def activar_en_api(chat_id, registro, usuario):
    return await api(RUTA_ACTIVAR, "POST", {
        "inviteLink": registro["enlace"],
        "telegramUserId": int(chat_id),
        "username": getattr(usuario, "username", None) or "",
    })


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
    try:
        await registrar_link(chat_id, plan, enlace)
    except Exception as exc:
        logger.error("No se pudo registrar link %s en API: %s", chat_id, exc)
        await enviar(event,
            "❌ <b>No se pudo registrar el enlace en la API VIP.</b>\n"
            f"Detalle: <code>{escape(str(exc)[:250])}</code>\n"
            "No se ha entregado acceso. Comprueba /api/vip/links."
        )
        return

    expira = time.time() + VIGENCIA_LINK
    links[chat_id] = {
        "enlace": enlace, "plan": plan, "estado": "pendiente",
        "creado": time.time(), "expira_link": expira, "inicio": None,
    }
    fijar_estado(chat_id, "pendiente", plan)
    guardar_datos()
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
        try:
            respuesta = await activar_en_api(chat_id, registro, usuario)
        except Exception as exc:
            logger.error("El usuario %s ingreso, pero /api/vip/activate fallo: %s", chat_id, exc)
            registro["error_api"] = str(exc)[:250]
            guardar_datos()
            return
        inicio = time.time()
        dias = PLANES[plan]["dias"]
        fecha_final = inicio + dias * 86400 if dias else None
        if isinstance(respuesta, dict):
            dato = respuesta.get("membership") or respuesta.get("data") or respuesta
            if isinstance(dato, dict) and dato.get("expiresAt") and dias:
                valor = dato["expiresAt"]
                try:
                    if isinstance(valor, (int, float)):
                        fecha_final = float(valor) / (1000 if valor > 1e11 else 1)
                    elif isinstance(valor, str):
                        fecha_final = datetime.fromisoformat(valor.replace("Z", "+00:00")).timestamp()
                except (ValueError, TypeError):
                    logger.warning("expiresAt invalido de la API, se conserva calculo local")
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
            guardar_datos()
            logger.info("Membresia vencida: usuario %s expulsado del VIP", uid)
            try:
                await client.send_message(int(uid), "⌛ Tu membresía VIP ha vencido. Escribe /vip si deseas renovarla.")
            except Exception:
                pass
        except Exception:
            logger.exception("No se pudo expulsar el usuario VIP vencido %s", uid)


async def verificar_api():
    try:
        valor = await api(RUTA_MEMBRESIAS)
        if isinstance(valor, dict):
            miembros = valor.get("memberships")
            if isinstance(miembros, list):
                logger.info("API VIP disponible; %s membresias consultables", len(miembros))
    except Exception as exc:
        logger.warning("Consulta API VIP fallida: %s", exc)


async def vigilar_vip():
    while True:
        try:
            await revisar_ingresos()
            await revisar_vencimientos()
            await verificar_api()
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
        recordatorios_pago.pop(uid, None)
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
        bloqueo = bloqueos.setdefault(uid, asyncio.Lock())
        async with bloqueo:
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
        guardar_datos()
        await enviar(event, "✅ <b>Acceso VIP retirado</b> de este chat. Comprueba aparte la baja en tu API.")
        return


async def gestionar_cliente(event):
    if not event.is_private or event.out or event.chat_id is None:
        return
    uid = str(event.chat_id)
    if controles.get(uid, True) is False:
        return
    texto = (event.raw_text or "").strip()
    bloqueo = bloqueos.setdefault(uid, asyncio.Lock())
    async with bloqueo:
        try:
            remitente = await event.get_sender()
            if remitente and getattr(remitente, "bot", False):
                return
            estado = estado_actual(uid)
            if es_imagen(event):
                plan = estado.get("plan") if estado else None
                if estado and estado.get("estado") == "revision":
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
            if normalizar(texto) in ("qr", "/qr", "reenviar", "pagar"):
                plan = estado.get("plan") if estado else None
                if plan in PLANES:
                    await mandar_pago(event, uid, plan)
                else:
                    await enviar(event, texto_planes())
                return
            plan = detectar_plan(texto)
            if plan:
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
            if texto_n in ("hola", "buenas", "buenos dias", "buenas tardes", "buenas noches", "ayuda", "/help"):
                await enviar(event, texto_planes())
        except FloodWaitError as exc:
            logger.warning("FloodWait de %s: %s s", uid, exc.seconds)
            await asyncio.sleep(min(exc.seconds, 120))
        except Exception:
            logger.exception("Error al responder al usuario %s", uid)


@client.on(events.NewMessage)
async def on_mensaje(event):
    if event.out:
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
```[cite: 1]

### Detalle importante para producción
Si en algún momento tienes varios compradores pendientes al mismo tiempo y notas que Telegram aplica `FloodWait` por enviar mensajes cada 60 segundos, basta con cambiar `INTERVALO_RECORDATORIO_PAGO = 60` a `120` o `180`. Si quieres que en cada recordatorio también vuelva a adjuntar la imagen del QR en vez de solo el texto con el comando `QR`, avísame y lo ajustamos.

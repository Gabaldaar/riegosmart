# network_manager.py - Máquina de estados de red y exclusión mutua WiFi/BLE
# Patrón basado en Dosimat IoT V2 / network_manager.py
# Adaptado para Control de Riego Smart
import network
import time
import json
import gc
import usocket as socket
import uasyncio as asyncio
import riego_core
import sys_log
import ble_service

# Usar la versión local corregida de simple.py para evitar bloqueos síncronos en el socket
from simple import MQTTClient

def log_debug(msg):
    try:
        t = time.localtime()
        hora = f"{t[3]:02d}:{t[4]:02d}:{t[5]:02d}"
        line = f"[{hora}] {msg}"
        print(line)
        with open("boot_debug.txt", "a") as f:
            f.write(line + "\n")
    except:
        pass

# ── Estados de Red ────────────────────────────────────────────────────────────
STATE_INIT            = 0
STATE_BLE_ONLY        = 1
STATE_WIFI_CONNECTING = 2
STATE_WIFI_ONLINE     = 3
STATE_FALLBACK_BLE    = 4

current_state  = STATE_INIT
wifi_conectado = False
_notificado_boot = False
mqtt_client    = None
mqtt_loop_task = None
mqtt_lock      = asyncio.Lock()
cached_mqtt_ip = None
wdt_ref        = None   # Referencia al WDT de main.py para hacer feed() en esperas largas

# Ventana máxima de Fallback BLE antes de reintentar WiFi.
# ⚑ El contador se REINICIA mientras haya un cliente BLE activo (ver gestionar_interfaces_network).
ventana_fallback_ble_s = 180   # 3 minutos

# ── Constantes MQTT ────────────────────────────────────────────────────────────
MQTT_BROKER = "broker.hivemq.com"
MQTT_PORT   = 1883
HIVEMQ_IPS  = ["18.197.15.210", "3.68.171.238"]
cached_mqtt_ip = None

def resolver_broker_ipv4():
    """Resuelve la IP IPv4 del broker o recurre a las IPs directas de HiveMQ para evitar timeouts de DNS."""
    global cached_mqtt_ip
    if cached_mqtt_ip:
        return cached_mqtt_ip

    # Intentar resolver por DNS asegurando IPv4 (para evitar IPv6 no ruteable en repetidores)
    try:
        ai = socket.getaddrinfo(MQTT_BROKER, MQTT_PORT)
        for entry in ai:
            if len(entry[-1]) == 2:
                cached_mqtt_ip = entry[-1][0]
                log_debug(f"[DNS] '{MQTT_BROKER}' resuelto a IPv4: {cached_mqtt_ip}")
                return cached_mqtt_ip
    except Exception as e:
        log_debug(f"[DNS] DNS de Movistar demoro o fallo ({e})")

    # Fallback inmediato a las IPs públicas oficiales de HiveMQ
    import urandom
    cached_mqtt_ip = HIVEMQ_IPS[urandom.getrandbits(1)]
    log_debug(f"[DNS] Usando IP directa de respaldo de HiveMQ: {cached_mqtt_ip}")
    return cached_mqtt_ip


def get_state_name():
    names = {0: "INIT", 1: "BLE_ONLY", 2: "WIFI_CONNECTING",
             3: "WIFI_ONLINE", 4: "FALLBACK_BLE"}
    return names.get(current_state, "UNKNOWN")


# ======================================================================
# MQTT — CALLBACK Y CONEXIÓN ASÍNCRONA
# ======================================================================

def mqtt_callback(topic, msg):
    try:
        payload = json.loads(msg.decode('utf-8'))
        payload['_origen'] = 'MQTT'
        asyncio.create_task(riego_core.procesar_comando(payload))
    except Exception as e:
        print("[MQTT_CB] Error al procesar mensaje:", e)


async def conectar_mqtt_async():
    global mqtt_client, mqtt_loop_task, cached_mqtt_ip
    if not wifi_conectado:
        return False

    try:
        # Cerrar conexión anterior si existe
        async with mqtt_lock:
            if mqtt_client:
                try:
                    mqtt_client.disconnect()
                except:
                    pass
                mqtt_client = None

        gc.collect()
        await asyncio.sleep_ms(300)

        import urandom
        client_id = f"riego_{riego_core.chip_id}_{urandom.getrandbits(16)}"

        target_server = resolver_broker_ipv4()
        log_debug(f"[MQTT] Conectando a {target_server}:{MQTT_PORT}...")
        if wdt_ref: wdt_ref.feed()

        _client = MQTTClient(client_id, target_server, port=MQTT_PORT, keepalive=60)
        _client.set_callback(mqtt_callback)
        _client.connect(clean_session=True)

        if wdt_ref: wdt_ref.feed()

        # Aplicar timeout nativo al socket MQTT (10.0s)
        if hasattr(_client, 'sock') and _client.sock:
            try:
                _client.sock.settimeout(10.0)
            except:
                pass

        # Suscribirse al topic de comandos (hash seguro)
        topic_hash = riego_core.calcular_hash_seguro()
        if topic_hash:
            topic_sub = f"riego/{topic_hash}/cmd"
            _client.subscribe(topic_sub)
            log_debug(f"[MQTT] Suscrito a: {topic_sub}")
        else:
            log_debug("[MQTT] Sin token. Conectado sin suscripción a /cmd.")

        async with mqtt_lock:
            mqtt_client = _client

        # Cancelar loop anterior e iniciar uno nuevo
        if mqtt_loop_task:
            try: mqtt_loop_task.cancel()
            except: pass
        mqtt_loop_task = asyncio.create_task(loop_mqtt_escucha())

        # Enviar telemetría inicial para que la app reciba el estado actual
        log_debug("[MQTT] Conectado. Enviando telemetría inicial...")
        asyncio.create_task(riego_core.enviar_telemetria())
        return True

    except Exception as e:
        log_debug(f"[MQTT] Error al establecer conexión: {e}")
        # Si falló la conexión con esta IP, rotar de IP para el siguiente intento
        if cached_mqtt_ip == HIVEMQ_IPS[0]:
            cached_mqtt_ip = HIVEMQ_IPS[1]
        elif cached_mqtt_ip == HIVEMQ_IPS[1]:
            cached_mqtt_ip = None
        else:
            cached_mqtt_ip = HIVEMQ_IPS[0]
        mqtt_client = None
        return False

async def loop_mqtt_escucha():
    """Polling no bloqueante de mensajes MQTT con keep-alive por PING y watchdog de silencio."""
    global mqtt_client
    last_ping = time.time()
    last_recv = time.time()
    MAX_SILENCE_S = 65

    while wifi_conectado and mqtt_client is not None:
        try:
            # Tomar referencia LOCAL sin mantener el lock durante check_msg().
            # check_msg() es síncrono (sin await), por lo que en asyncio cooperativo
            # ninguna otra tarea puede modificar mqtt_client mientras corre.
            _mc = mqtt_client
            got_data = False
            if _mc is not None:
                if wdt_ref: wdt_ref.feed()   # Alimentar WDT antes de posible bloqueo
                got_data = _mc.check_msg()
                if wdt_ref: wdt_ref.feed()   # Alimentar WDT tras check_msg
                if got_data:
                    last_recv = time.time()

            now = time.time()
            if now - last_ping >= 30:
                _mc2 = mqtt_client
                if _mc2 is not None:
                    try:
                        if wdt_ref: wdt_ref.feed()
                        _mc2.ping()
                    except Exception as ep:
                        print("[MQTT] Error enviando PING:", ep)
                        mqtt_client = None
                        break
                last_ping = now
                print("[MQTT] PING enviado al broker.")

            # Watchdog: sin datos por MAX_SILENCE_S → conexión silenciosamente muerta
            if now - last_recv > MAX_SILENCE_S:
                print(f"[MQTT] Sin respuesta por {MAX_SILENCE_S}s. Forzando reconexión.")
                mqtt_client = None
                break

        except OSError as e:
            err_code = e.args[0] if e.args else None
            # EAGAIN / timeout de no-bloqueo son normales, ignorar
            if err_code not in (11, 110, 115, 116):
                print("[MQTT] Desconexión de socket. Código:", err_code)
                async with mqtt_lock:
                    mqtt_client = None
                break
        except Exception as e:
            print("[MQTT] Excepción en loop de escucha:", e)
            async with mqtt_lock:
                mqtt_client = None
            break
        await asyncio.sleep_ms(200)


# ======================================================================
# WIFI — HELPERS
# ======================================================================

async def conectar_wifi_non_blocking(wlan):
    """Conecta a la red WiFi guardada en flash esperando tanto RF como IP asignada por DHCP."""
    global wifi_conectado
    try:
        with open("wifi_config.json", "r") as f:
            cred = json.load(f)
            ssid     = str(cred.get("ssid", "")).strip()
            password = str(cred.get("pass", "")).strip()
    except:
        log_debug("[WIFI] Sin credenciales configuradas.")
        return False

    if not ssid:
        return False

    log_debug(f"[WIFI] Conectando a AP: {ssid}...")
    wlan.connect(ssid, password)

    # Espera no bloqueante de hasta 20 segundos (40 × 500 ms)
    # Requiere obligatoriamente enlace RF Y que DHCP haya entregado una IP real (no 0.0.0.0)
    for i in range(40):
        if wdt_ref: wdt_ref.feed()
        if wlan.isconnected():
            cfg = wlan.ifconfig()
            if cfg[0] != "0.0.0.0":
                wifi_conectado = True
                log_debug(f"[WIFI] Conectado exitosamente. IP={cfg[0]}, GW={cfg[2]}, DNS={cfg[3]}")

                # Sincronización horaria NTP + DS3231
                try:
                    if wdt_ref: wdt_ref.feed()
                    import ntptime
                    ntptime.host = "pool.ntp.org"
                    ntptime.settime()
                    if wdt_ref: wdt_ref.feed()
                    if riego_core.reloj_rtc:
                        local_now = time.time() - 10800  # Ajuste UTC-3 (Argentina)
                        t = time.localtime(local_now)
                        riego_core.reloj_rtc.set_time(t)
                        log_debug("[NTP] DS3231 sincronizado por NTP.")
                except Exception as e:
                    log_debug(f"[NTP] Error sincronización: {e}")

                global _notificado_boot
                if not _notificado_boot:
                    _notificado_boot = True
                    disparar_webhook_notificacion("reinicio_equipo")

                return True
            else:
                if i % 4 == 0:
                    log_debug(f"[WIFI] Asociado a RF. Esperando IP por DHCP ({i+1}/40)...")
        await asyncio.sleep_ms(500)

    log_debug("[WIFI] Timeout al conectar WiFi o asignar IP DHCP.")
    return False

def comprobar_internet():
    """Verifica conectividad real (8.8.8.8:53). Robusto ante agotamiento de sockets."""
    try:
        gc.collect()
        s = socket.socket()
        s.settimeout(4.0)
        try:
            if wdt_ref: wdt_ref.feed()
            s.connect(("8.8.8.8", 53))
            s.close()
            return True
        except:
            try: s.close()
            except: pass
            return False
    except OSError as e:
        print("[NET] comprobar_internet error:", e)
        return False


def tiene_credenciales_wifi():
    """Comprueba si existe un archivo wifi_config.json con SSID válido."""
    try:
        with open("wifi_config.json", "r") as f:
            c = json.load(f)
            return bool(c.get("ssid"))
    except:
        return False


# ======================================================================
# MÁQUINA DE ESTADOS — ORQUESTADOR PRINCIPAL DE INTERFACES RF
# ======================================================================

async def gestionar_interfaces_network():
    """
    Orquestador de la máquina de estados de red.
    Garantiza exclusión mutua entre WiFi y BLE (no pueden estar activos simultáneamente).

    Estados:
      INIT            → detecta credenciales y decide el estado inicial
      BLE_ONLY        → sin WiFi; BLE activo para provisioning
      WIFI_CONNECTING → intentando conectar WiFi (BLE apagado)
      WIFI_ONLINE     → WiFi+MQTT activos; monitorea enlace
      FALLBACK_BLE    → WiFi caído; BLE activo; ⚑ pausa si hay sesión BLE activa
    """
    global current_state, wifi_conectado, mqtt_client
    wlan = network.WLAN(network.STA_IF)
    intentos_fallidos_mqtt = 0

    while True:
        tiene_creds = tiene_credenciales_wifi()

        # ─── STATE_INIT ───────────────────────────────────────────────────────
        if current_state == STATE_INIT:
            try:
                with open("boot_debug.txt", "w") as f:
                    f.write("=== INICIO SISTEMA ===\n")
            except:
                pass
            if tiene_creds:
                log_debug("[NET] Credenciales detectadas en inicio. Conectando WiFi...")
                current_state = STATE_WIFI_CONNECTING
            else:
                log_debug("[NET] Sin credenciales. Arrancando BLE de configuración...")
                current_state = STATE_BLE_ONLY

        # ─── STATE_BLE_ONLY ───────────────────────────────────────────────────
        elif current_state == STATE_BLE_ONLY:
            # Exclusión mutua: asegurar WiFi apagado y estabilizar radio RF
            if wlan.active():
                wlan.active(False)
                gc.collect()
                await asyncio.sleep_ms(500)

            await ble_service.start_ble_service(name=f"Riego_{riego_core.chip_id[-4:]}")

            # Si se recibieron credenciales vía BLE, transicionar de inmediato
            if tiene_creds:
                print("[NET] Credenciales recibidas por BLE. Cambiando a WiFi...")
                current_state = STATE_WIFI_CONNECTING
                continue   # Re-iterar sin dormir para no demorar la transición
            await asyncio.sleep(2)

        # ─── STATE_WIFI_CONNECTING ────────────────────────────────────────────
        elif current_state == STATE_WIFI_CONNECTING:
            # Exclusión mutua: apagar BLE antes de encender WiFi
            await ble_service.stop_ble_service()
            await asyncio.sleep_ms(300)
            wlan.active(True)
            try:
                # Maximizar sensibilidad RF y emisión al estar alimentado a 220V/red
                wlan.config(pm=wlan.PM_NONE)      # Sin ahorro de energía (receptor continuo)
            except Exception as e_pm:
                pass
            try:
                wlan.config(txpower=20)          # Máxima potencia de transmisión (20 dBm)
            except Exception as e_tx:
                pass
            gc.collect()

            success = await conectar_wifi_non_blocking(wlan)
            if success:
                intentos_fallidos_mqtt = 0
                current_state = STATE_WIFI_ONLINE
            else:
                print("[NET] Fallo al conectar WiFi. Activando Fallback BLE...")
                current_state = STATE_FALLBACK_BLE

        # ─── STATE_WIFI_ONLINE ────────────────────────────────────────────────
        elif current_state == STATE_WIFI_ONLINE:
            # Monitorear enlace WiFi físico Y validez de la IP asignada
            if not wlan.isconnected() or wlan.ifconfig()[0] == "0.0.0.0":
                log_debug("[NET] Enlace WiFi o IP perdida. Pasando a Fallback BLE...")
                wifi_conectado = False
                async with mqtt_lock:
                    mqtt_client = None
                intentos_fallidos_mqtt = 0
                current_state = STATE_FALLBACK_BLE
            else:
                # Mantener conexión MQTT activa
                if mqtt_client is None:
                    log_debug("[NET] Intentando conectar MQTT...")
                    mqtt_ok = await conectar_mqtt_async()
                    if mqtt_ok:
                        intentos_fallidos_mqtt = 0
                    else:
                        intentos_fallidos_mqtt += 1
                        espera_reintento = 5
                        log_debug(f"[NET] Fallo conexión MQTT ({intentos_fallidos_mqtt}/6). Reintentando en {espera_reintento}s...")

                        # Si falla 6 veces seguidas (~30 segundos):
                        # Enlace con repetidor posiblemente congelado. Desconectar WiFi para forzar reconexión limpia
                        if intentos_fallidos_mqtt >= 6:
                            log_debug("[NET] 6 fallos seguidos de MQTT. Desconectando WiFi para renegociar enlace con repetidor...")
                            wlan.disconnect()
                            wifi_conectado = False
                            async with mqtt_lock:
                                mqtt_client = None
                            intentos_fallidos_mqtt = 0
                            current_state = STATE_FALLBACK_BLE

                        await asyncio.sleep(espera_reintento)
                        continue
                else:
                    intentos_fallidos_mqtt = 0

            # Esperar 5s entre chequeos normales
            await asyncio.sleep(5)

        # ─── STATE_FALLBACK_BLE ───────────────────────────────────────────────
        elif current_state == STATE_FALLBACK_BLE:
            # Exclusión mutua: apagar WiFi, encender BLE temporal (pausa RF)
            wlan.active(False)
            wifi_conectado = False
            async with mqtt_lock:
                mqtt_client = None
            gc.collect()
            await asyncio.sleep_ms(500)

            await ble_service.start_ble_service(name=f"Riego_{riego_core.chip_id[-4:]}")

            # ⚑ FIX CLAVE:
            # El contador se reinicia mientras haya un usuario conectado por BLE.
            # El equipo NUNCA interrumpe una sesión activa para reconectar WiFi.
            print(f"[NET] Ventana Fallback BLE activa (máx {ventana_fallback_ble_s}s, pausa si hay sesión)...")
            segundos_esperados = 0
            while segundos_esperados < ventana_fallback_ble_s:
                if current_state != STATE_FALLBACK_BLE:
                    break
                if ble_service.is_ble_connected():
                    # Hay un usuario conectado: reiniciar contador para no cortarle
                    segundos_esperados = 0
                else:
                    segundos_esperados += 1
                await asyncio.sleep(1)

            # Ventana completada sin clientes activos → reiniciar limpiamente para reactivar WiFi
            # (Evita el kernel panic LoadProhibited al alternar radios en MicroPython ESP32)
            if current_state == STATE_FALLBACK_BLE:
                print("[NET] Ventana Fallback completada sin clientes BLE. Reiniciando limpiamente para reactivar WiFi...")
                await asyncio.sleep(1)
                machine.reset()


# ======================================================================
# TAREAS DE COMUNICACIÓN
# ======================================================================

async def procesar_cola_ble():
    """Lee comandos de la cola BLE y los pasa al núcleo funcional de riego."""
    while True:
        cmd_dict = await ble_service.rx_queue.get()
        if isinstance(cmd_dict, dict):
            cmd_dict['_origen'] = 'BLE'
        await riego_core.procesar_comando(cmd_dict)


async def tarea_tx_queue():
    """
    Desencola mensajes de tx_queue de riego_core y los transmite por el canal activo.

    Routing MQTT por tipo de mensaje:
      TELEMETRIA                      → riego/{hash}/telemetry
      CONFIG, ACK_CFG, ACK_WIFI, ...  → riego/{hash}/config
      LOG_ENTRY, LOGS_END, ...        → riego/{hash}/logs
    """
    global mqtt_client
    while True:
        try:
            msg_dict = await riego_core.tx_queue.get()
            destino = msg_dict.pop("_destino", "ALL")

            # — Canal BLE ─────────────────────────────────────────────────────
            if destino in ("ALL", "BLE"):
                if ble_service.is_ble_connected():
                    await ble_service.send_json_async(msg_dict)

            # — Canal MQTT ────────────────────────────────────────────────────
            if destino in ("ALL", "MQTT"):
                # Referencia local sin lock: check_msg() y publish() no pueden
                # interleavearse en asyncio cooperativo (ambos son síncronos).
                _mc = mqtt_client
                if _mc and wifi_conectado:
                    try:
                        topic_hash = riego_core.calcular_hash_seguro()
                        if topic_hash:
                            tipo = msg_dict.get("tipo", "")
                            if tipo in ("LOG_ENTRY", "LOGS_END", "LOGS_LIST"):
                                suffix = "logs"
                            elif tipo in ("CONFIG", "ACK_CFG", "ACK_CONFIG",
                                          "ACK_WIFI", "NEED_INIT", "CONFIG_PROG"):
                                suffix = "config"
                            else:
                                suffix = "telemetry"

                            topic_pub = f"riego/{topic_hash}/{suffix}".encode('utf-8')
                            json_bytes = json.dumps(msg_dict).encode('utf-8')

                            MAX_MQTT_PAYLOAD = 8192
                            if len(json_bytes) > MAX_MQTT_PAYLOAD:
                                print(f"[NET_TX] Payload {len(json_bytes)}B excede límite. Descartando.")
                                gc.collect()
                            else:
                                # WDT alimentado antes y después de publish() para evitar crash
                                # si SockWrapper.write() tarda (máx 5 reintentos × 3s = 15s).
                                if wdt_ref: wdt_ref.feed()
                                _mc.publish(topic_pub, json_bytes)
                                if wdt_ref: wdt_ref.feed()
                                gc.collect()

                    except MemoryError:
                        print("[NET_TX] Memoria insuficiente. Reclamando RAM...")
                        gc.collect()
                    except OSError as e:
                        print("[NET_TX] Error de socket publicando MQTT:", e)
                        mqtt_client = None
                    except Exception as e:
                        print("[NET_TX] Error publicando MQTT:", e)

            await asyncio.sleep_ms(50)

        except Exception as e:
            print("[NET_TX] Error general en tarea_tx_queue:", e)
            await asyncio.sleep_ms(100)


# ======================================================================
# WEBHOOK DIRECTO A CLOUD FUNCTIONS (NOTIFICACIONES PUSH PWA CERRADA)
# ======================================================================

def disparar_webhook_notificacion(evento, extra=None):
    """Lanza una tarea asíncrona no bloqueante para notificar a Cloud Functions."""
    if not wifi_conectado:
        return
    try:
        asyncio.create_task(_enviar_http_push(evento, extra or {}))
    except Exception as e:
        print("[PUSH_HTTP] Error creando tarea:", e)


async def _enviar_http_push(evento, extra):
    """Envío HTTP POST puro (Puerto 80, sin SSL) a ntfy.sh con textos personalizados y botón de acción."""
    s = None
    try:
        prefs = riego_core.config_data.get("notificaciones", {})

        # Comprobar selectores de usuario antes de enviar
        if evento == "inicio_prog" and not prefs.get("inicio_riego", True):
            return
        if evento == "fin_prog" and not prefs.get("fin_riego", True):
            return
        if evento in ("sensor_lluvia_mojado", "sensor_lluvia_seco", "fin_secado") and not prefs.get("sensor_lluvia", True):
            return
        if evento == "sin_programas" and not prefs.get("sin_programas", True):
            return
        if evento == "fallo_corriente" and not prefs.get("fallo_corriente", True):
            return
        if evento == "reinicio_equipo" and not prefs.get("reinicio_equipo", True):
            return

        gc.collect()
        topic = f"riego_{riego_core.chip_id[-4:].lower()}"
        
        prog = extra.get("prog", "Manual")
        zonas = extra.get("zonas", "las zonas")
        hora = extra.get("hora", "")

        # Mapear evento a título, mensaje y tag único
        if evento == "inicio_prog":
            titulo = "Inicio de Riego"
            mensaje = f"El Programa {prog} inició el riego de {zonas}." if prog != "Manual" else f"Se inició el riego manual de {zonas}."
            tags = "droplet"
            prioridad = "default"
        elif evento == "fin_prog":
            titulo = "Riego Finalizado"
            hora_txt = f" a las {hora}" if hora else ""
            mensaje = f"El Programa {prog} terminó de regar las zonas {zonas}{hora_txt}." if prog != "Manual" else f"El riego manual terminó de regar las zonas {zonas}{hora_txt}."
            tags = "white_check_mark"
            prioridad = "default"
        elif evento == "sensor_lluvia_mojado":
            titulo = "Sensor de Lluvia"
            mensaje = "Se detectó lluvia. Riego suspendido automáticamente."
            tags = "cloud_rain"
            prioridad = "high"
        elif evento == "sensor_lluvia_seco":
            horas_sec = extra.get("horas", 1)
            titulo = "Sensor en Secado"
            mensaje = f"La lluvia se detuvo. Esperando {horas_sec}h de secado antes de reanudar el riego."
            tags = "hourglass_flowing_sand"
            prioridad = "default"
        elif evento == "fin_secado":
            titulo = "Sensor de Lluvia Seco"
            mensaje = "El sensor de lluvia se secó por completo. El riego automático vuelve a estar activo."
            tags = "sunny"
            prioridad = "default"
        elif evento == "sin_programas":
            titulo = "Advertencia de Riego"
            mensaje = "No hay ningún programa de riego activo en el sistema."
            tags = "calendar"
            prioridad = "high"
        elif evento == "fallo_corriente":
            titulo = "Alerta Eléctrica"
            mensaje = extra.get("msg", "Cortocircuito o sobrecorriente detectada en las electroválvulas. Riego abortado por seguridad.")
            tags = "zap"
            prioridad = "urgent"
        elif evento == "reinicio_equipo":
            t_fin = riego_core.get_time()
            hora_str = f"{t_fin[3]:02d}:{t_fin[4]:02d}"
            titulo = "Equipo Reiniciado"
            mensaje = f"El controlador de riego se ha iniciado correctamente a las {hora_str}."
            tags = "arrows_counterclockwise"
            prioridad = "default"
        elif evento == "clima_lluvia":
            titulo = "Pronóstico de Lluvia"
            mensaje = extra.get("msg", "Se pronostican precipitaciones. Te sugerimos pausar el riego.")
            tags = "umbrella"
            prioridad = "default"
        else:
            titulo = "Alerta de Riego"
            mensaje = f"Evento: {evento}"
            tags = "bell"
            prioridad = "default"

        if wdt_ref: wdt_ref.feed()

        # Socket TCP estándar en puerto 80 (consume menos de 1KB de RAM y no requiere mbedTLS)
        s = socket.socket()
        s.settimeout(4.0)
        addr = socket.getaddrinfo("ntfy.sh", 80)[0][-1]
        s.connect(addr)

        msg_bytes = mensaje.encode("utf-8")
        req = (
            f"POST /{topic} HTTP/1.1\r\n"
            f"Host: ntfy.sh\r\n"
            f"Title: {titulo}\r\n"
            f"Priority: {prioridad}\r\n"
            f"Tags: {tags}\r\n"
            f"Actions: view, Abrir Smart Riego, https://miriego-smart.web.app\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(msg_bytes)}\r\n"
            f"Connection: close\r\n\r\n"
        )

        s.write(req.encode("utf-8") + msg_bytes)
        print(f"[PUSH_HTTP] Notificación enviada a https://ntfy.sh/{topic} (Título: {titulo})")
    except Exception as e:
        print(f"[PUSH_HTTP] Error notificando \"{evento}\":", e)
    finally:
        if s:
            try:
                s.close()
            except:
                pass
        gc.collect()


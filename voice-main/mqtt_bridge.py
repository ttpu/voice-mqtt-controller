"""MQTT-мост для голосового агента.

Одно постоянное подключение к брокеру: слушает все топики ("#"), помнит последние
значения, обновляет постоянную память (memory.py) и публикует с проверкой.
"""
import os
import re
import threading
from collections import deque
import time
import uuid

import memory

try:
    import paho.mqtt.client as mqtt
except ImportError:  # сервер не падает, если paho ещё не установлен
    mqtt = None

BROKER = os.getenv("MQTT_BROKER", "")
PORT = int(os.getenv("MQTT_PORT") or 1883)
USERNAME = os.getenv("MQTT_USERNAME", "")
PASSWORD = os.getenv("MQTT_PASSWORD", "")

LED_COMMANDS = set(memory.LED_COMMANDS)
MAX_TOPICS = 500
OWN_ECHO_WINDOW = 5.0  # секунд: эхо собственной публикации не считаем сообщением «из брокера»

_lock = threading.Lock()
_client = None
_connected = threading.Event()
_alerts = deque(maxlen=30)  # фразы, которые ещё не озвучены (таймер закончился, шаги say, итоги сценариев)
_started = False
_hooks = []       # колбэки планировщика: fn(topic, payload, is_echo, retained)

topics = {}       # topic -> {"payload","ts","count","retained"}
_own = {}         # (topic, payload) -> ts публикации
_pending = {}     # отправка в чужой топик, ждущая «да» пользователя


def _my_prefix():
    return f"ttpu/{memory.cfg('my_name')}/"


def _on_connect(client, userdata, flags, reason_code, properties):
    code = getattr(reason_code, "value", reason_code)
    if code == 0:
        _connected.set()
        client.subscribe("#", qos=0)
        print("[mqtt] подключено, слушаю #", flush=True)
    else:
        _connected.clear()
        print(f"[mqtt] отказ брокера: {reason_code}", flush=True)


def _on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    _connected.clear()
    print(f"[mqtt] отключено: {reason_code}", flush=True)


def _on_message(client, userdata, msg):
    payload = msg.payload.decode("utf-8", errors="replace")
    now = time.time()
    with _lock:
        rec = topics.get(msg.topic)
        if rec is None:
            if len(topics) >= MAX_TOPICS:
                oldest = min(topics, key=lambda t: topics[t]["ts"])
                del topics[oldest]
            rec = {"count": 0}
            topics[msg.topic] = rec
        prev = rec.get("payload")
        rec.update(payload=payload, ts=now, retained=bool(msg.retain))
        rec["count"] += 1
        own_ts = _own.get((msg.topic, payload))
        is_echo = own_ts is not None and now - own_ts < OWN_ECHO_WINDOW
        for k in [k for k, v in _own.items() if now - v > 60]:
            del _own[k]
    # таймер на ESP32 закончился: запоминаем событие, веб-страница озвучит его сама (см. /alerts в app.py)
    if (msg.topic == _my_prefix() + "timer/state" and not msg.retain
            and payload.startswith("state=done") and not (prev or "").startswith("state=done")):
        _alerts.append({"ts": now, "payload": payload})
    if not is_echo:
        memory.record_payload(msg.topic, payload, "broker")
    for hook in list(_hooks):
        try:
            hook(msg.topic, payload, is_echo, bool(msg.retain))
        except Exception as exc:
            print(f"[mqtt] ошибка обработчика: {exc}", flush=True)


def add_message_hook(fn):
    """Подписка на каждое входящее сообщение брокера (используют правила планировщика)."""
    if fn not in _hooks:
        _hooks.append(fn)


def topic_snapshot(topic):
    """(payload, счётчик сообщений, время) последнего сообщения топика или None."""
    with _lock:
        r = topics.get(topic)
        return (r["payload"], r["count"], r["ts"]) if r else None


def push_alert(text):
    """Поставить фразу в очередь: веб-страница озвучит её, когда бот молчит (см. /alerts в app.py)."""
    _alerts.append({"ts": time.time(), "text": str(text)[:300]})


def available():
    return mqtt is not None


def ensure_started():
    """Ленивый запуск: в debug-режиме Flask даёт два процесса, подключаемся только там, где реально работаем."""
    global _client, _started
    memory.load()
    memory.start_saver()
    if mqtt is None:
        return False
    with _lock:
        if _started:
            return True
        _started = True
    _client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"voice-agent-{uuid.uuid4().hex[:8]}",
    )
    _client.username_pw_set(USERNAME, PASSWORD)
    _client.on_connect = _on_connect
    _client.on_disconnect = _on_disconnect
    _client.on_message = _on_message
    _client.reconnect_delay_set(min_delay=1, max_delay=15)
    _client.connect_async(BROKER, PORT, keepalive=60)
    _client.loop_start()
    _connected.wait(timeout=5)
    return True


def _need_connection():
    if mqtt is None:
        return "Библиотека paho-mqtt не установлена (pip install paho-mqtt)."
    if not BROKER:
        return "В .env не задан MQTT_BROKER (и MQTT_PORT, MQTT_USERNAME, MQTT_PASSWORD)."
    ensure_started()
    if not _connected.is_set() and not _connected.wait(timeout=5):
        return "Нет связи с MQTT-брокером."
    return None


def _age(ts):
    return round(time.time() - ts, 1)


# ---------------------------------------------------------------- инструменты

def scan_topics(seconds=None, active_within=None, topic_filter="#"):
    """Какие топики сейчас живые. Ждёт `seconds` секунд, чтобы поймать свежие сообщения."""
    err = _need_connection()
    if err:
        return {"ok": False, "error": err}
    seconds = memory.cfg("scan_seconds") if seconds is None else seconds
    active_within = memory.cfg("active_window") if active_within is None else active_within
    seconds = max(0, min(float(seconds), 10))
    active_within = max(1, float(active_within))
    time.sleep(seconds)
    now = time.time()
    out = []
    with _lock:
        for t, r in topics.items():
            if not mqtt.topic_matches_sub(topic_filter, t):
                continue
            age = now - r["ts"]
            if age <= active_within:
                name, _ = memory.device_by_topic(t)
                out.append({
                    "topic": t,
                    "registered_as": name,
                    "last_payload": r["payload"][:80],
                    "seconds_ago": round(age, 1),
                    "messages": r["count"],
                })
        total = len(topics)
    out.sort(key=lambda x: x["seconds_ago"])
    return {
        "ok": True,
        "active_topics": out[:30],
        "active_count": len(out),
        "known_topics_total": total,
        "window_seconds": active_within,
    }


def read_topic(topic, wait_seconds=0):
    """Последнее значение топика. При wait_seconds ждёт новое сообщение."""
    err = _need_connection()
    if err:
        return {"ok": False, "error": err}
    wait_seconds = max(0, min(float(wait_seconds), 15))
    with _lock:
        before = topics.get(topic, {}).get("count", 0)
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        with _lock:
            if topics.get(topic, {}).get("count", 0) > before:
                break
        time.sleep(0.2)
    with _lock:
        r = topics.get(topic)
        if not r:
            return {"ok": True, "topic": topic, "seen": False,
                    "note": "Сообщений в этом топике с момента запуска не было."}
        return {"ok": True, "topic": topic, "seen": True,
                "payload": r["payload"][:300], "seconds_ago": _age(r["ts"]),
                "messages": r["count"]}


def publish(topic, payload, force=False):
    err = _need_connection()
    if err:
        return {"ok": False, "error": err}
    topic = (topic or "").strip()
    payload = "" if payload is None else str(payload)
    if not topic or "#" in topic or "+" in topic:
        return {"ok": False, "error": "Нужен конкретный топик без # и +."}

    name, dev = memory.device_by_topic(topic)
    if dev:
        bad = memory.validate_payload(topic, payload)
        if bad:
            return {"ok": False, "error": bad}
    else:
        mine = topic.startswith(_my_prefix())
        if not mine and memory.cfg("confirm_foreign_topics") and not force:
            _pending.clear()
            _pending.update(topic=topic, payload=payload, ts=time.time())
            return {"ok": False, "needs_confirmation": True,
                    "error": f"Топик {topic} не зарегистрирован и не из твоего пространства ({_my_prefix()}…). "
                             "Спроси пользователя, точно ли отправлять туда, и жди его «да». "
                             "После «да» вызови confirm_send, сам force не ставь."}

    try:
        with _lock:
            _own[(topic, payload)] = time.time()
        info = _client.publish(topic, payload=payload, qos=1)
        info.wait_for_publish(timeout=5)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            return {"ok": False, "error": f"Ошибка публикации, код {info.rc}"}
    except Exception as exc:
        return {"ok": False, "error": f"Ошибка публикации: {exc}"}

    memory.record_payload(topic, payload, "command")
    return {"ok": True, "topic": topic, "payload": payload, "device": name}


def send_command(device, payload, force=False):
    """Команда зарегистрированному устройству по имени или псевдониму."""
    name, d = memory.find_device(device)
    if not d:
        return {"ok": False, "error": f"Не знаю устройство «{device}». Список: list_devices."}
    res = publish(d["topic"], payload, force=force)
    if res.get("ok") and d["kind"] == "leds":
        res["note"] = "Команда отправлена. Прошивка не подтверждает выполнение, состояние в памяти считается по команде."
    return res


def led_command(command, target="mine"):
    """Короткий путь для ламп: mine — свои, friend — друга."""
    return send_command("friend_leds" if target == "friend" else "my_leds", (command or "").strip().lower())


def set_leds(colors, state="on", exclusive=False, target="mine"):
    """Несколько ламп за один вызов. exclusive: сначала alloff, потом включаем только перечисленные."""
    if isinstance(colors, str):
        colors = [colors]
    valid = set(memory.COLORS) | {"all"}
    colors = [str(c).strip().lower() for c in (colors or [])]
    bad = [c for c in colors if c not in valid]
    if not colors or bad:
        return {"ok": False, "error": f"Цвета: {', '.join(sorted(valid))}. Не подошло: {bad or 'пустой список'}."}
    state = "off" if str(state).strip().lower() == "off" else "on"
    device = "friend_leds" if target == "friend" else "my_leds"
    cmds = ["alloff"] if (exclusive and state == "on") else []
    cmds += [c + state for c in colors]
    sent, errors = [], []
    for i, cmd in enumerate(cmds):
        res = send_command(device, cmd)
        if res.get("ok"):
            sent.append(cmd)
        else:
            errors.append({"command": cmd, "error": res.get("error")})
            break
        if i < len(cmds) - 1:
            time.sleep(0.15)  # чтобы прошивка успела обработать подряд идущие сообщения
    return {"ok": not errors, "device": device, "sent": sent, "errors": errors,
            "note": "Отправлены именно эти команды. Прошивка не подтверждает выполнение."}


def confirm_pending(user_confirmed):
    """Выполняет отложенную отправку в чужой топик, только если пользователь в этой реплике сказал «да»."""
    if not user_confirmed:
        return {"ok": False, "error": "Пользователь в этой реплике не подтверждал. Сначала спроси и дождись «да»."}
    if not _pending or time.time() - _pending.get("ts", 0) > 180:
        _pending.clear()
        return {"ok": False, "error": "Нет ожидающей отправки (или прошло больше трёх минут). Попроси пользователя повторить."}
    topic, payload = _pending["topic"], _pending["payload"]
    _pending.clear()
    return publish(topic, payload, force=True)


def device_status(device=None):
    """Состояние устройств из памяти. Без аргумента — все."""
    err = _need_connection()
    snap = memory.snapshot()
    devs = snap["devices"]
    if device:
        name, d = memory.find_device(device)
        if not d:
            return {"ok": False, "error": f"Не знаю устройство «{device}»."}
        devs = {name: d}
    out = {}
    for name, d in devs.items():
        entry = {
            "topic": d["topic"], "kind": d["kind"], "writable": d.get("writable", True),
            "state": d["state"],
            "state_age_s": round(time.time() - d["state_ts"], 1) if d.get("state_ts") else None,
            "state_source": d.get("state_source"),
        }
        with _lock:
            r = topics.get(d["topic"])
        entry["last_seen_on_broker_s"] = _age(r["ts"]) if r else None
        out[name] = entry
    return {"ok": True, "broker_connected": err is None, "devices": out}


def live_info(limit=200):
    """Для визуального конфигуратора: что сейчас видно на брокере (новые сверху)."""
    ensure_started()
    now = time.time()
    with _lock:
        rows = sorted(topics.items(), key=lambda x: x[1]["ts"], reverse=True)
    out = []
    for t, r in rows[:limit]:
        name, _ = memory.device_by_topic(t)
        out.append({
            "topic": t,
            "payload": r["payload"][:120],
            "age": round(now - r["ts"], 1),
            "count": r["count"],
            "retained": bool(r.get("retained")),
            "registered_as": name,
        })
    return {"connected": _connected.is_set(), "broker": f"{BROKER}:{PORT}",
            "total": len(rows), "topics": out}


# ---------------------------------------------------------------- таймер, моторчик, зуммер (ESP32)

_TIMER_THEN = ("beep", "open", "close", "leds", "none")


def _to_seconds(v):
    """30, "90", "5m", "1m30", "1:30" -> секунды (1..86400) или None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        s = int(round(v))
    else:
        t = str(v).strip().lower().replace(" ", "")
        if re.fullmatch(r"\d{1,3}:\d{1,2}", t):
            m, sec = t.split(":")
            s = int(m) * 60 + int(sec)
        elif re.fullmatch(r"\d+[hms](?:\d+[hms])*\d*|\d+", t):
            mult = {"h": 3600, "m": 60, "s": 1, "": 1}
            s = sum(int(n) * mult[u] for n, u in re.findall(r"(\d+)([hms]?)", t))
        else:
            return None
    return s if 1 <= s <= 86400 else None


def _parse_kv(text):
    out = {}
    for part in (text or "").split():
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


def _ask_state(cmd_device, state_device, wait=3):
    """Просит ESP32 прислать состояние (команда status) и ждёт свежий ответ из state-топика."""
    err = _need_connection()
    if err:
        return {"ok": False, "error": err}
    _, d = memory.find_device(state_device)
    if not d:
        return {"ok": False, "error": f"Нет устройства «{state_device}» в памяти."}
    topic = d["topic"]
    with _lock:
        before = topics.get(topic, {}).get("count", 0)
    sent = send_command(cmd_device, "status")
    if not sent.get("ok"):
        return sent
    deadline = time.time() + max(1.0, min(float(wait), 8.0))
    while time.time() < deadline:
        with _lock:
            r = topics.get(topic)
            fresh = (r["payload"], r["count"]) if r and r["count"] > before else None
        if fresh:
            return {"ok": True, "live": True, **_parse_kv(fresh[0]), "raw": fresh[0]}
        time.sleep(0.15)
    with _lock:
        r = topics.get(topic)
        last = (r["payload"], _age(r["ts"])) if r else None
    if last:
        return {"ok": True, "live": False, "raw": last[0], "seconds_ago": last[1],
                "note": "ESP32 не ответил сразу, это последнее известное значение."}
    return {"ok": False, "error": "ESP32 не отвечает: стенд выключен или в него не залита прошивка с таймером."}


def timer_control(action, seconds=None, then=None):
    """Таймер аппарата: start | add | pause | resume | stop | status."""
    action = (action or "").strip().lower()
    if action == "status":
        return timer_status()
    if action in ("start", "add"):
        s = _to_seconds(seconds)
        if s is None:
            return {"ok": False, "error": "Нужно время в секундах, от 1 до 86400."}
        payload = f"{action} {s}"
        if action == "start":
            items = [then] if isinstance(then, str) else list(then or [])
            flat = []
            for it in items:
                flat += [x for x in re.split(r"[+\s,]+", str(it).strip().lower()) if x]
            bad = [x for x in flat if x not in _TIMER_THEN]
            if bad:
                return {"ok": False, "error": f"then: {', '.join(_TIMER_THEN)}. Не подошло: {bad}."}
            if flat:
                payload += " " + "+".join(dict.fromkeys(flat))
    elif action in ("pause", "resume", "stop"):
        payload = action
    else:
        return {"ok": False, "error": "action: start, add, pause, resume, stop, status."}
    res = send_command("timer", payload)
    if res.get("ok"):
        res["note"] = "Команда ушла на ESP32. Реальное состояние покажет timer_status."
    return res


def timer_status(wait_seconds=3):
    """Реальное состояние таймера с ESP32: state, left (сек), total (сек), then."""
    return _ask_state("timer", "timer_state", wait_seconds)


def servo_control(action, angle=None, speed=None, hold_seconds=None):
    """Моторчик (серво): open | close | center | angle | sweep | stop | speed | status."""
    action = (action or "").strip().lower()
    if action == "status":
        return servo_status()
    if action == "angle":
        try:
            a = int(round(float(angle)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Для angle нужен угол 0-180."}
        if not 0 <= a <= 180:
            return {"ok": False, "error": "Угол должен быть от 0 до 180."}
        payload = f"angle {a}"
    elif action == "open":
        payload = "open"
        if hold_seconds is not None:
            try:
                h = int(round(float(hold_seconds)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "hold_seconds: число секунд."}
            if not 1 <= h <= 3600:
                return {"ok": False, "error": "hold_seconds: от 1 до 3600."}
            payload = f"open {h}"
    elif action in ("close", "center", "sweep", "stop"):
        payload = action
    elif action == "speed":
        sp = (speed or "").strip().lower()
        if sp not in ("fast", "normal", "slow"):
            return {"ok": False, "error": "speed: fast, normal или slow."}
        payload = f"speed {sp}"
    else:
        return {"ok": False, "error": "action: open, close, center, angle, sweep, stop, speed, status."}
    res = send_command("servo", payload)
    if res.get("ok"):
        res["note"] = "Команда ушла на ESP32, мотор двигается плавно. Реальное положение покажет servo_status."
    return res


def servo_status(wait_seconds=3):
    """Реальное положение моторчика с ESP32: angle, target, mode."""
    return _ask_state("servo", "servo_state", wait_seconds)


def buzzer_control(action, count=None):
    """Зуммер: beep (count писков) | alarm | off."""
    action = (action or "").strip().lower()
    if action == "beep":
        try:
            n = int(count) if count is not None else 1
        except (TypeError, ValueError):
            return {"ok": False, "error": "count: число от 1 до 20."}
        if not 1 <= n <= 20:
            return {"ok": False, "error": "count: число от 1 до 20."}
        payload = "beep" if n == 1 else f"beep {n}"
    elif action in ("alarm", "off"):
        payload = action
    else:
        return {"ok": False, "error": "action: beep, alarm, off."}
    return send_command("buzzer", payload)


def pop_alerts(max_age=120):
    """Невоспроизведённые события «таймер закончился» (не старше max_age секунд). Забирает их из очереди."""
    now = time.time()
    out = []
    while _alerts:
        a = _alerts.popleft()
        if now - a["ts"] <= max_age:
            out.append(a)
    return out

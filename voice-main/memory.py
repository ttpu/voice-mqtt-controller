"""Постоянная память голосового админа: устройства (топики + состояния), заметки, настройки.

Хранится в memory.json рядом с приложением. Запись атомарная и отложенная
(не чаще раза в пару секунд), перед перезаписью остаётся memory.json.bak.
"""
import copy
import re
import json
import os
import threading
import time

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory.json")

LED_COMMANDS = [
    "allon", "alloff",
    "redon", "redoff", "greenon", "greenoff",
    "blueon", "blueoff", "yellowon", "yellowoff",
]
COLORS = ("red", "green", "blue", "yellow")

# ключ -> (тип, минимум, максимум)
CONFIG_SCHEMA = {
    "my_name": (str, None, None),
    "friend_name": (str, None, None),
    "scan_seconds": (float, 0, 10),
    "active_window": (float, 1, 3600),
    "confirm_foreign_topics": (bool, None, None),
}

_lock = threading.RLock()
_dirty = False
_data = None


def _lcd_device(me):
    return {
        "topic": f"ttpu/{me}/lcd",
        "kind": "sensor",
        "description": "Экран LCD 16x2 на ESP32: любой текст идёт по нему бегущей строкой "
                       "(кириллица транслитерируется, экран её не умеет). Состояние = последний текст.",
        "writable": True,
        "allowed": [],
        "aliases": ["экран", "дисплей", "lcd", "бегущая строка", "табло"],
        "state": "unknown",
        "state_ts": None,
        "state_source": None,
    }


def _iot_devices(me):
    """Таймер, моторчик (серво) и зуммер на ESP32. Команды с параметрами проверяются шаблонами (patterns)."""
    base = f"ttpu/{me}/"
    dur = r"\d+[hms](?:\d+[hms])*\d*|\d+|\d{1,3}:\d{1,2}"  # без вложенных квантификаторов: нет катастрофического отката
    then = r"(?:\s+(?:open|close|beep|leds|none)(?:[+\s](?:open|close|beep|leds|none))*)?"

    def dev(suffix, description, writable, allowed, aliases, patterns=None, hint=""):
        return {
            "topic": base + suffix,
            "kind": "sensor",
            "description": description,
            "writable": writable,
            "allowed": allowed,
            "patterns": patterns or [],
            "hint": hint,
            "aliases": aliases,
            "state": "unknown",
            "state_ts": None,
            "state_source": None,
        }

    return {
        "timer": dev(
            "timer",
            "Таймер аппарата на ESP32 (обратный отсчёт, показ на LCD, по окончании писк/мотор/лампы). "
            "Управлять через инструмент set_timer; настоящее состояние в timer_state.",
            True, ["pause", "resume", "stop", "status"], ["таймер", "обратный отсчёт"],
            patterns=[rf"start\s+(?:{dur}){then}", rf"add\s+(?:{dur})"],
            hint="start <время> [open|close|beep|leds|none], add <время>; время: 30, 90s, 5m, 1m30, 1:30"),
        "timer_state": dev(
            "timer/state",
            "Реальное состояние таймера, его присылает ESP32: state=idle|running|paused|done left=<сек> total=<сек> then=<действие>. Только чтение.",
            False, [], ["состояние таймера", "сколько осталось"]),
        "servo": dev(
            "servo",
            "Моторчик (серво, 0-180°) аппарата на ESP32: плавно двигается, open = 90°, close = 0°. "
            "Управлять через инструмент servo_control; настоящее положение в servo_state.",
            True, ["open", "close", "center", "sweep", "stop", "status"],
            ["моторчик", "мотор", "серво", "сервопривод", "двигатель", "дверца", "заслонка"],
            patterns=[r"(?:angle|set|goto)[\s:]+\d{1,3}", r"speed[\s:]+(?:fast|normal|slow)", r"open\s+\d{1,4}"],
            hint="angle <0-180>, speed fast|normal|slow, open <сек> (откроется и сам закроется)"),
        "servo_state": dev(
            "servo/state",
            "Реальное положение моторчика, присылает ESP32: angle=<град> target=<град> mode=idle|moving|sweep. Только чтение.",
            False, [], ["положение мотора", "угол мотора"]),
        "buzzer": dev(
            "buzzer",
            "Зуммер (пищалка) аппарата на ESP32. Управлять через инструмент buzzer_control.",
            True, ["beep", "alarm", "off", "stop"], ["зуммер", "пищалка", "бузер", "сигнал", "звук"],
            patterns=[r"beep\s+\d{1,2}"], hint="beep <число писков>"),
    }


def _default():
    me, friend = "bahodir", "Qayumjonov"
    return {
        "version": 4,
        "config": {
            "my_name": me,
            "friend_name": friend,
            "scan_seconds": 3.0,
            "active_window": 60.0,
            "confirm_foreign_topics": True,
        },
        "devices": {
            "my_leds": {
                "topic": f"ttpu/{me}/led",
                "kind": "leds",
                "description": "Четыре светодиода моего ESP32 в Wokwi: red, green, blue, yellow",
                "writable": True,
                "allowed": list(LED_COMMANDS),
                "aliases": ["лампы", "светодиоды", "мои лампы", "свет", "лампочки"],
                "state": {c: False for c in COLORS},
                "state_ts": None,
                "state_source": None,
            },
            "my_button": {
                "topic": f"ttpu/{me}/button",
                "kind": "sensor",
                "description": "Кнопка моего ESP32: button pressed / not pressed",
                "writable": True,
                "allowed": ["button pressed", "not pressed"],
                "aliases": ["кнопка", "моя кнопка"],
                "state": "unknown",
                "state_ts": None,
                "state_source": None,
            },
            "friend_leds": {
                "topic": f"ttpu/{friend}/led",
                "kind": "leds",
                "description": "Светодиоды стенда друга (Qayumjonov)",
                "writable": True,
                "allowed": list(LED_COMMANDS),
                "aliases": ["лампы друга", "стенд друга", "друг"],
                "state": {c: False for c in COLORS},
                "state_ts": None,
                "state_source": None,
            },
            "lcd": _lcd_device(me),
            **_iot_devices(me),
            "clock": {
                "topic": "time/now",
                "kind": "sensor",
                "description": "Время с брокера, обновляется раз в 30 секунд. Только чтение.",
                "writable": False,
                "allowed": [],
                "aliases": ["время", "часы"],
                "state": "unknown",
                "state_ts": None,
                "state_source": None,
            },
        },
        "notes": [],
    }


def load():
    global _data
    with _lock:
        if _data is not None:
            return _data
        data = None
        for p in (PATH, PATH + ".bak"):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                break
            except (OSError, ValueError):
                continue
        if not isinstance(data, dict) or "devices" not in data:
            data = _default()
        data.setdefault("config", {})
        for k, v in _default()["config"].items():
            data["config"].setdefault(k, v)
        data.setdefault("notes", [])
        data.setdefault("scenarios", {})   # именованные сценарии планировщика
        data.setdefault("triggers", [])    # правила «когда в топике X, запусти сценарий»
        if data.get("version", 1) < 2:
            # v2: добавлен экран LCD. Один раз, чтобы удалённое вручную не возвращалось.
            lcd = _lcd_device(data["config"].get("my_name", "bahodir"))
            devs = data["devices"]
            if "lcd" not in devs and not any(d.get("topic") == lcd["topic"] for d in devs.values()):
                devs["lcd"] = lcd
            data["version"] = 2
            mark_dirty()
        if data.get("version", 1) < 3:
            # v3: команды *only убраны, в сохранённых списках допустимых значений ламп их быть не должно
            for d in data["devices"].values():
                if d.get("kind") == "leds":
                    d["allowed"] = [a for a in d.get("allowed", []) if not str(a).lower().endswith("only")]
            data["version"] = 3
            mark_dirty()
        if data.get("version", 1) < 4:
            # v4: таймер, моторчик (серво) и зуммер; один раз, чтобы удалённое вручную не возвращалось
            devs = data["devices"]
            used = {d.get("topic") for d in devs.values()}
            for nm, dv in _iot_devices(data["config"].get("my_name", "bahodir")).items():
                if nm not in devs and dv["topic"] not in used:
                    devs[nm] = dv
            data["version"] = 4
            mark_dirty()
        _data = data
        return _data


def mark_dirty():
    global _dirty
    with _lock:
        _dirty = True


def save_now():
    global _dirty
    with _lock:
        if _data is None:
            return
        tmp = PATH + ".tmp"
        try:
            if os.path.exists(PATH):
                try:
                    os.replace(PATH, PATH + ".bak")
                except OSError:
                    pass
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, PATH)
            _dirty = False
        except OSError as exc:
            print(f"[memory] не удалось сохранить: {exc}", flush=True)


def _saver():
    while True:
        time.sleep(2)
        if _dirty:
            save_now()


_saver_started = False


def start_saver():
    global _saver_started
    with _lock:
        if _saver_started:
            return
        _saver_started = True
    threading.Thread(target=_saver, daemon=True).start()


def snapshot():
    with _lock:
        return copy.deepcopy(load())


# ------------------------------------------------------------ устройства

def _norm(s):
    return (s or "").strip().lower()


def find_device(ref):
    """Ищет устройство по имени, топику или псевдониму. Возвращает (name, device) или (None, None)."""
    ref_n = _norm(ref)
    if not ref_n:
        return None, None
    with _lock:
        devs = load()["devices"]
        if ref in devs:
            return ref, devs[ref]
        for name, d in devs.items():
            if _norm(name) == ref_n or _norm(d.get("topic")) == ref_n:
                return name, d
        for name, d in devs.items():
            if ref_n in [_norm(a) for a in d.get("aliases", [])]:
                return name, d
    return None, None


def device_by_topic(topic):
    with _lock:
        for name, d in load()["devices"].items():
            if d.get("topic") == topic:
                return name, d
    return None, None


def apply_led(state, cmd):
    cmd = _norm(cmd)
    if cmd == "allon":
        for c in COLORS:
            state[c] = True
    elif cmd == "alloff":
        for c in COLORS:
            state[c] = False
    elif cmd.endswith("on") and cmd[:-2] in COLORS:
        state[cmd[:-2]] = True
    elif cmd.endswith("off") and cmd[:-3] in COLORS:
        state[cmd[:-3]] = False


def record_payload(topic, payload, source="broker"):
    """Обновляет запомненное состояние устройства по сообщению в его топике."""
    with _lock:
        name, d = device_by_topic(topic)
        if not d:
            return
        if d["kind"] == "leds":
            if _norm(payload) in LED_COMMANDS:
                apply_led(d["state"], payload)
            else:
                return
        else:
            d["state"] = payload.strip()[:200]
        d["state_ts"] = time.time()
        d["state_source"] = source
        mark_dirty()


def _matches_pattern(patterns, payload):
    p = (payload or "").strip()
    for pat in patterns:
        try:
            if re.fullmatch(pat, p, re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def validate_payload(topic, payload):
    """None, если можно слать; иначе текст ошибки. Для известных топиков проверяет список допустимых значений."""
    name, d = device_by_topic(topic)
    if not d:
        return None
    if not d.get("writable", True):
        return f"Устройство «{name}» только для чтения."
    allowed = d.get("allowed") or []
    patterns = d.get("patterns") or []
    if patterns and _matches_pattern(patterns, payload):
        return None
    if (allowed or patterns) and payload.strip().lower() not in [a.lower() for a in allowed] and payload.strip() not in allowed:
        shown = list(allowed) + ([d["hint"]] if d.get("hint") else [])
        return f"В топик «{name}» ({topic}) можно слать только: {', '.join(shown)}."
    return None


def register_device(name, topic, description="", writable=True, allowed=None, aliases=None, kind="sensor", overwrite=False, patterns=None, hint=""):
    name = (name or "").strip()
    topic = (topic or "").strip()
    if not name or not topic:
        return {"ok": False, "error": "Нужны имя и топик."}
    if "#" in topic or "+" in topic:
        return {"ok": False, "error": "Топик должен быть конкретным, без # и +."}
    if kind not in ("leds", "sensor"):
        return {"ok": False, "error": "kind: leds или sensor."}
    with _lock:
        devs = load()["devices"]
        if name in devs and not overwrite:
            return {"ok": False, "error": f"Устройство «{name}» уже есть. Для замены нужен overwrite=true после согласия пользователя."}
        other, _ = device_by_topic(topic)
        if other and other != name:
            return {"ok": False, "error": f"Топик уже занят устройством «{other}»."}
        state = {c: False for c in COLORS} if kind == "leds" else "unknown"
        if kind == "leds" and not allowed:
            allowed = list(LED_COMMANDS)
        devs[name] = {
            "topic": topic,
            "kind": kind,
            "description": description or "",
            "writable": bool(writable),
            "allowed": [str(a) for a in (allowed or [])],
            "aliases": [str(a) for a in (aliases or [])],
            "patterns": [str(p) for p in (patterns or [])],
            "hint": str(hint or ""),
            "state": state,
            "state_ts": None,
            "state_source": None,
        }
        mark_dirty()
    return {"ok": True, "device": name, "topic": topic}


def update_device(name, **fields):
    allowed_fields = {"topic", "description", "writable", "allowed", "aliases", "kind", "patterns", "hint"}
    dev_name, d = find_device(name)
    if not d:
        return {"ok": False, "error": f"Не знаю устройство «{name}»."}
    bad = set(fields) - allowed_fields
    if bad:
        return {"ok": False, "error": f"Нельзя менять поля: {sorted(bad)}"}
    with _lock:
        if "topic" in fields:
            t = str(fields["topic"]).strip()
            if not t or "#" in t or "+" in t:
                return {"ok": False, "error": "Топик должен быть конкретным, без # и +."}
            other, _ = device_by_topic(t)
            if other and other != dev_name:
                return {"ok": False, "error": f"Топик уже занят устройством «{other}»."}
            d["topic"] = t
        if "kind" in fields:
            if fields["kind"] not in ("leds", "sensor"):
                return {"ok": False, "error": "kind: leds или sensor."}
            if fields["kind"] != d["kind"]:
                d["kind"] = fields["kind"]
                d["state"] = {c: False for c in COLORS} if d["kind"] == "leds" else "unknown"
        for k in ("description", "hint"):
            if k in fields:
                d[k] = str(fields[k])
        if "writable" in fields:
            d["writable"] = bool(fields["writable"])
        for k in ("allowed", "aliases", "patterns"):
            if k in fields:
                d[k] = [str(x) for x in (fields[k] or [])]
        mark_dirty()
        return {"ok": True, "device": dev_name, "now": copy.deepcopy(d)}


def remove_device(name):
    dev_name, d = find_device(name)
    if not d:
        return {"ok": False, "error": f"Не знаю устройство «{name}»."}
    with _lock:
        del load()["devices"][dev_name]
        mark_dirty()
    return {"ok": True, "removed": dev_name}


def set_state(ref, state):
    """Ручная правка запомненного состояния (когда память расходится с реальностью)."""
    dev_name, d = find_device(ref)
    if not d:
        return {"ok": False, "error": f"Не знаю устройство «{ref}»."}
    with _lock:
        if d["kind"] == "leds":
            if isinstance(state, str):
                if _norm(state) not in LED_COMMANDS:
                    return {"ok": False, "error": "Для ламп состояние задаётся словарём цветов или командой вроде alloff."}
                apply_led(d["state"], state)
            elif isinstance(state, dict):
                for c, v in state.items():
                    if c not in COLORS:
                        return {"ok": False, "error": f"Неизвестный цвет {c}. Есть: {', '.join(COLORS)}."}
                    d["state"][c] = bool(v)
            else:
                return {"ok": False, "error": "Состояние ламп: словарь цветов или команда."}
        else:
            d["state"] = str(state)[:200]
        d["state_ts"] = time.time()
        d["state_source"] = "manual"
        mark_dirty()
        return {"ok": True, "device": dev_name, "state": copy.deepcopy(d["state"]),
                "note": "Это поправка памяти, на само устройство ничего не отправлено."}


# ------------------------------------------------------------ заметки

def add_note(text):
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "Пустая заметка."}
    with _lock:
        notes = load()["notes"]
        nid = (max([n["id"] for n in notes]) + 1) if notes else 1
        notes.append({"id": nid, "text": text[:400], "ts": time.time()})
        del notes[:-50]
        mark_dirty()
    return {"ok": True, "id": nid}


def remove_note(note_id=None, contains=None):
    with _lock:
        notes = load()["notes"]
        if note_id is not None:
            keep = [n for n in notes if n["id"] != int(note_id)]
        elif contains:
            keep = [n for n in notes if _norm(contains) not in _norm(n["text"])]
        else:
            return {"ok": False, "error": "Нужен id или фрагмент текста."}
        removed = len(notes) - len(keep)
        notes[:] = keep
        if removed:
            mark_dirty()
    return {"ok": True, "removed": removed}


# ------------------------------------------------------------ настройки

def lock():
    """Общая блокировка памяти: планировщик меняет сценарии и правила под ней."""
    return _lock


def get_config():
    with _lock:
        return {"ok": True, "config": dict(load()["config"]), "keys": {k: v[0].__name__ for k, v in CONFIG_SCHEMA.items()}}


def set_config(key, value):
    if key not in CONFIG_SCHEMA:
        return {"ok": False, "error": f"Нет такой настройки. Есть: {', '.join(CONFIG_SCHEMA)}."}
    typ, lo, hi = CONFIG_SCHEMA[key]
    try:
        if typ is bool:
            if isinstance(value, str):
                value = _norm(value) in ("true", "1", "да", "yes", "on")
            value = bool(value)
        elif typ is float:
            value = float(value)
            if (lo is not None and value < lo) or (hi is not None and value > hi):
                return {"ok": False, "error": f"{key} должен быть от {lo} до {hi}."}
        else:
            value = str(value).strip()
            if not value:
                return {"ok": False, "error": "Пустое значение."}
    except (TypeError, ValueError):
        return {"ok": False, "error": f"Неверное значение для {key}."}
    with _lock:
        load()["config"][key] = value
        mark_dirty()
    return {"ok": True, "key": key, "value": value}


def cfg(key):
    with _lock:
        return load()["config"].get(key, _default()["config"].get(key))


# ------------------------------------------------------------ сводка для промпта

def _age(ts):
    if not ts:
        return "не обновлялось"
    s = int(time.time() - ts)
    if s < 90:
        return f"{s} с назад"
    if s < 5400:
        return f"{s // 60} мин назад"
    return f"{s // 3600} ч назад"


def summary_for_prompt():
    with _lock:
        data = load()
        lines = ["ПАМЯТЬ (актуальна на этот запрос):", "Устройства:"]
        for name, d in data["devices"].items():
            if d["kind"] == "leds":
                on = [c for c, v in d["state"].items() if v]
                st = "горят: " + (", ".join(on) if on else "ничего")
            else:
                st = str(d["state"])
            rw = "чтение и запись" if d.get("writable", True) else "только чтение"
            if d.get("writable", True) and d["kind"] != "leds":
                al = list(d.get("allowed") or []) + ([d["hint"]] if d.get("hint") else [])
                rw += "; принимает " + (", ".join(al) if al else "любой текст")
            src = {"manual": "поправлено вручную", "command": "по отправленной команде", "broker": "из брокера"}.get(d.get("state_source"), "")
            alias = ", ".join(d.get("aliases", []))
            lines.append(f"- {name}: топик {d['topic']}, {rw}; состояние: {st} ({_age(d.get('state_ts'))}{', ' + src if src else ''}); псевдонимы: {alias or '—'}")
        notes = data.get("notes", [])
        lines.append("Заметки:" + (" нет" if not notes else ""))
        for n in notes[-15:]:
            lines.append(f"- #{n['id']}: {n['text']}")
        sc = data.get("scenarios", {})
        lines.append("Сценарии (сохранённые планы):" + (" нет" if not sc else ""))
        for sn, s in list(sc.items())[:15]:
            lines.append(f"- {sn}: {s.get('description') or s.get('title', '')} ({s.get('actions', '?')} действий)")
        tr = data.get("triggers", [])
        lines.append("Правила на события:" + (" нет" if not tr else ""))
        for t in tr[:15]:
            cond = f"= «{t['equals']}»" if t.get("equals") is not None else f"содержит «{t.get('contains')}»"
            lines.append(f"- {t['name']}: когда {t['topic']} {cond} → сценарий {t['scenario']}"
                         f"{'' if t.get('enabled', True) else ' (выключено)'}")
        c = data["config"]
        lines.append("Настройки: " + ", ".join(f"{k}={v}" for k, v in c.items()))
        return "\n".join(lines)

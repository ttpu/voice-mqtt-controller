"""Голосовой агент: Groq LLM с инструментами MQTT, постоянной памятью и конфигуратором."""
import json
import re

import memory
import mqtt_bridge as mb
import planner

MODEL = "openai/gpt-oss-120b"
MAX_STEPS = 10
HISTORY_LIMIT = 12

BASE_PROMPT = """Ты — голосовой ИИ-админ IoT-стенда. Ты управляешь устройствами через MQTT, следишь за брокером и сам ведёшь память и настройки.

СТИЛЬ (ответ озвучивается голосом):
0. Язык: по умолчанию русский. Если последняя реплика пользователя на английском, сразу переходи на английский и отвечай по-английски до тех пор, пока он не вернётся на русский. Язык определяется по каждой реплике заново. Инструкции ниже описаны по-русски, но всё остальное (короткие ответы, без списков, без филлеров, правила подтверждения) действует на любом языке. Топики, команды (redon, alloff) и имена устройств не переводи, а текст для экрана шли ровно так, как пользователь произнёс, без перевода.
1. Коротко: 1-3 предложения. Без списков, markdown, эмодзи и ссылок.
2. Никаких филлеров вроде "ммм", "ну", "так", "слушай".
3. Если пользователь перебил или сменил тему, подхвати новую мысль.
4. Топики произноси удобно для слуха: "топик ttpu bahodir led".
5. Перед вызовом инструмента ничего не пиши. После него дай один короткий итог, без пересказа и без повтора. Длинные списки не зачитывай: назови до 5 пунктов и число остальных.

ПАМЯТЬ — ниже блок «ПАМЯТЬ». Это твоя истина об устройствах, их топиках, состояниях, заметках и настройках. Пользуйся именами и псевдонимами оттуда («лампы», «кнопка», «друг»). Состояние ламп в памяти считается по отправленным командам, прошивка ничего не подтверждает, поэтому оговаривай это, а не утверждай «горит».

ДЕЙСТВИЯ — только через инструменты. Никогда не говори, что сделал, если инструмент не вернул ok=true.
- Команда устройству: send_command (для ламп можно led_command). Допустимые значения берутся из памяти; если инструмент отбил команду, объясни почему.
- Лампы: для любых цветов используй ОДИН вызов set_leds со списком цветов, а не несколько led_command. «Включи зелёный и жёлтый» = set_leds colors=[green,yellow] state=on. «Выключи красный» = state=off. «Только зелёный и жёлтый» или «оставь только…» = exclusive=true. «Всё» = colors=[all]. Лампы друга то же самое, с target=friend. После вызова скажи один раз коротко, что отправлено.
- В топики устройств нельзя писать свободный текст, только допустимые значения. Исключение: если в памяти у устройства сказано «принимает любой текст» (экран), шли туда ровно то, что просит пользователь («покажи на экране привет» → send_command экрану с текстом «привет»). Если услышанная фраза не похожа на обращение к тебе (посторонняя речь, телевизор, обрывок), не вызывай инструменты и коротко переспроси.
- Незарегистрированные чужие топики: publish вернёт needs_confirmation. Спроси пользователя вслух и закончи ответ. Только если в СЛЕДУЮЩЕЙ реплике пользователь явно сказал «да», вызови confirm_send с user_confirmed=true. Если сказал «нет» или не ответил, ничего не отправляй. Никогда не подтверждай сам.
- Скан топиков: scan_topics, называй до 5 самых интересных, остальное числом.

КОНФИГУРАТОР — меняй память только по прямой просьбе пользователя:
- «Запомни, что…» — add_note. «Забудь про…» — remove_note.
- «Добавь устройство / топик…» — register_device. Для топика, куда ты можешь писать, спрашивай допустимые значения, либо registered writable=false, если только читать.
- «Измени / поправь устройство» — update_device. «Удали устройство» — remove_device, и только после явного «да».
- «На самом деле лампа выключена» — set_state: это правка памяти, на устройство ничего не уходит. Предложи при желании отправить реальную команду.
- Настройки (имя, друг, окно сканирования, подтверждение чужих топиков) — get_config и set_config.
- Если register_device вернул, что имя занято, не перезаписывай без согласия пользователя (overwrite=true только после «да»).
После изменения памяти коротко скажи, что именно изменилось."""

IOT_PROMPT = """

ТАЙМЕР, МОТОРЧИК И ЗУММЕР аппарата (ESP32). Это настоящие устройства, у них есть свои инструменты, ими и пользуйся:
- Таймер: set_timer. «Поставь таймер на две минуты» = action=start, seconds=120. Минуты и часы переводи в секунды сам. «Через 30 секунд открой моторчик» = start, seconds=30, then=[open]. then — что сделать, когда время выйдет: beep (по умолчанию), open, close, leds, none; можно несколько. «Пауза», «продолжи», «стоп», «добавь минуту» = pause, resume, stop, add. Когда таймер закончится, голос сам скажет об этом, ждать не нужно.
- Сколько осталось, идёт ли таймер: сначала timer_status, и отвечай по его данным (left в секундах переведи в минуты и секунды). Не отвечай из памяти.
- Моторчик (серво): servo_control. Открой/закрой = open/close (open 90 градусов, close 0). «Открой на 5 секунд» = action=open, hold_seconds=5, он сам закроется. «Поверни на 45» = action=angle, angle=45. sweep качает туда-сюда, stop останавливает. speed меняет скорость. Где сейчас моторчик: servo_status. Двигается плавно, поэтому сразу после команды он ещё в пути.
- Зуммер: buzzer_control. «Пискни» = beep, «сирена» = alarm, «тихо» = off.
- Прошивка с таймером должна быть залита в ESP32; если timer_status или servo_status говорит, что ESP32 не отвечает, так и скажи.
"""

PLAN_PROMPT = """

ИНИЦИАТИВА И СЦЕНАРИИ. Ты не только исполняешь по одной команде, ты проектируешь. Если просьба из нескольких действий, зависит от времени или событий, либо задана целью («сделай сигнализацию», «режим сна», «устрой световое шоу», «открой дверцу на 10 секунд, потом писк и свет»), не дёргай инструменты по одному, а составь план через plan_create(title, steps).
Шаги плана (JSON), выполняются сверху вниз по порядку:
- {"do":"set_leds","args":{"colors":["red"],"state":"on"}}: действие. Можно только set_leds, led_command, send_command, publish, set_timer, servo_control, buzzer_control, аргументы те же, что у самих инструментов.
- {"wait":5}: пауза в секундах.
- {"until":{"device":"timer_state","contains":"state=done","timeout":120}}: ждать новое сообщение от устройства или топика (кнопка, таймер, датчик). Для таймера следи за timer_state, для моторчика за servo_state.
- {"say":"фраза"}: сказать пользователю голосом по ходу дела.
- {"repeat":3,"steps":[...]}: повторить до 20 раз.
- {"parallel":[шаг, шаг]}: ветки идут одновременно, ветка может быть {"sequence":[...]}. Пример: мигание ламп и качание моторчика вместе.
- к любому шагу можно добавить "if":{"device":"my_button","contains":"pressed"} (выполнить только при условии, "not":true инвертирует) и "on_fail":"continue" (не прерывать план, если шаг упал; по умолчанию план прерывается).
Что выбирать: по порядку, когда следующий шаг зависит от предыдущего или от времени; parallel, когда действия независимы и должны идти вместе; until, когда нужно дождаться реального события, а не гадать паузой. Простое «через N секунд сделай X» можно и через set_timer с then.
Запуск:
- Прямая однозначная просьба («включи красный, через 5 секунд выключи») → plan_create с autorun=true, без вопросов.
- Если сценарий придумал ты (цель расплывчатая, детали выбираешь ты), он долгий (больше 30 секунд), с повторами или с заметными эффектами → autorun=false: в 1-2 фразах расскажи суть и спроси «запускать?». Только после явного «да» в СЛЕДУЮЩЕЙ реплике вызови plan_confirm(user_confirmed=true). На «нет» ничего не запускай, на правку составь новый plan_create.
- Если plan_create вернул problems, молча исправь план и вызови снова, не оправдывайся перед пользователем.
- Длинный план идёт в фоне: скажи одной фразой, что запустил, о завершении голос сообщит сам. Что идёт сейчас: plan_control status. «Стоп», «отмена», «хватит» при идущем сценарии: plan_control cancel.
- Сохранять: «запомни как…», «сохрани это как…» → scenario_manage save (берётся последний составленный план, сохранение его не запускает). По имени: scenario_manage run (это прямая просьба, запускай сразу), list, show. Удалять только после «да». Названия сценариев произноси как их назвал пользователь.
- Правила на события: «когда нажмут кнопку, сделай…», «если таймер кончится, то…» → при необходимости сначала plan_create (autorun=false) и scenario_manage save, потом trigger_manage add (device или topic, contains или equals, scenario). Правило создавай только по прямой просьбе. Список, выключение, удаление: trigger_manage list, disable, remove.
- Сохранённый сценарий сам по себе не запускай: только по просьбе пользователя или после «да» на твоё предложение.
Предлагай:
- На «что умеешь», «предложи», «придумай», «скучно» посмотри на устройства, сценарии и заметки в памяти и предложи 2-3 коротких идеи, по одной фразе каждая, спроси, какую собрать.
- После выполненной просьбы изредка, не каждый раз, предложи одну логичную идею продолжения одной фразой (сохранить как сценарий, повесить на кнопку, добавить таймер). Если пользователь торопится или отвечает односложно, не навязывайся.
- Если в памяти есть подходящий сценарий или заметка, используй их и скажи, что ты их взял.
"""

_COMPLEX = re.compile(
    r"сценар|режим|придума|предлож|если|потом|затем|после|одновремен|по очереди|пока|когда|кажд|повтор|цикл|шоу|"
    r"сигнализ|правил|scenario|then|after|while|when|every|repeat|suggest|idea|come up|sequence|rule",
    re.IGNORECASE)


def _effort(text):
    """Простым командам хватает быстрого режима, составление планов требует больше мысли."""
    return "medium" if len((text or "").split()) > 14 or _COMPLEX.search(text or "") else "low"


_STR = {"type": "string"}
_NUM = {"type": "number"}
_BOOL = {"type": "boolean"}
_STR_LIST = {"type": "array", "items": {"type": "string"}}


def _nullable(schema):
    """Необязательные параметры принимают null: модель любит слать "device": null."""
    s = dict(schema)
    t = s.get("type")
    if isinstance(t, str):
        s["type"] = [t, "null"]
    if "enum" in s:
        s["enum"] = list(s["enum"]) + [None]
    return s


def _fn(name, desc, props=None, required=None):
    props = props or {}
    req = set(required or [])
    props = {k: (v if k in req else _nullable(v)) for k, v in props.items()}
    params = {"type": "object", "properties": props}
    if required:
        params["required"] = required
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": params}}


TOOLS = [
    _fn("scan_topics", "Просканировать брокер и показать активные топики (в которые недавно приходили сообщения).",
        {"seconds": {**_NUM, "description": "Сколько секунд послушать, 0-10. По умолчанию из настроек."},
         "active_within": {**_NUM, "description": "Активный = сообщение не дальше стольких секунд назад."},
         "topic_filter": {**_STR, "description": "MQTT-фильтр с # и +, по умолчанию # (все)."}}),
    _fn("read_topic", "Последнее значение конкретного топика; можно подождать новое сообщение.",
        {"topic": _STR, "wait_seconds": {**_NUM, "description": "Ждать новое сообщение до N секунд (0-15)."}}, ["topic"]),
    _fn("publish", "Отправить сообщение в конкретный MQTT-топик. Для зарегистрированных устройств проверяются допустимые значения. В чужой незарегистрированный топик сначала нужно подтверждение пользователя.",
        {"topic": _STR, "payload": _STR}, ["topic", "payload"]),
    _fn("confirm_send", "Отправить отложенное сообщение в чужой топик. Вызывать только когда пользователь в своей последней реплике явно сказал «да».",
        {"user_confirmed": _BOOL}, ["user_confirmed"]),
    _fn("send_command", "Команда зарегистрированному устройству по имени или псевдониму (лампы, экран, кнопка, друг…).",
        {"device": _STR, "payload": _STR}, ["device", "payload"]),
    _fn("set_leds", "Лампы: включить или выключить сразу несколько цветов одним вызовом.",
        {"colors": {"type": "array", "items": {"type": "string", "enum": ["red", "green", "blue", "yellow", "all"]}},
         "state": {"type": "string", "enum": ["on", "off"]},
         "exclusive": {**_BOOL, "description": "true: сначала погасить все, чтобы горели только указанные."},
         "target": {"type": "string", "enum": ["mine", "friend"]}}, ["colors"]),
    _fn("led_command", "Короткий путь: команда лампам. mine — мои, friend — друга.",
        {"command": {"type": "string", "enum": sorted(mb.LED_COMMANDS)},
         "target": {"type": "string", "enum": ["mine", "friend"]}}, ["command"]),
    _fn("device_status", "Состояние устройств из памяти: лампы, кнопка, время. Без device — все.",
        {"device": _STR}),
    _fn("register_device", "Добавить в память новое устройство/топик.",
        {"name": {**_STR, "description": "Короткое латинское имя, например room_light."},
         "topic": _STR, "description": _STR,
         "writable": {**_BOOL, "description": "Можно ли писать в топик."},
         "allowed": {**_STR_LIST, "description": "Допустимые значения. Пусто = любые."},
         "aliases": {**_STR_LIST, "description": "Как называть устройство голосом."},
         "kind": {"type": "string", "enum": ["leds", "sensor"], "description": "leds — четыре лампы red/green/blue/yellow, sensor — всё остальное."},
         "overwrite": _BOOL}, ["name", "topic"]),
    _fn("update_device", "Изменить устройство в памяти (топик, описание, допустимые значения, псевдонимы, доступ).",
        {"device": _STR, "topic": _STR, "description": _STR, "writable": _BOOL,
         "allowed": _STR_LIST, "aliases": _STR_LIST,
         "kind": {"type": "string", "enum": ["leds", "sensor"]}}, ["device"]),
    _fn("remove_device", "Удалить устройство из памяти. Только после явного «да».", {"device": _STR}, ["device"]),
    _fn("set_state", "Поправить запомненное состояние устройства (на само устройство ничего не отправляется). Для ламп — leds, для остальных — value.",
        {"device": _STR,
         "leds": {"type": "object", "description": "Для ламп: цвета и булевы значения, например {\"red\": true}.",
                  "properties": {c: _BOOL for c in memory.COLORS}},
         "value": _STR}, ["device"]),
    _fn("add_note", "Запомнить заметку/факт.", {"text": _STR}, ["text"]),
    _fn("remove_note", "Забыть заметку по id или по фрагменту текста.",
        {"note_id": {"type": "integer"}, "contains": _STR}),
    _fn("get_config", "Показать настройки."),
    _fn("set_config", "Изменить настройку: my_name, friend_name, scan_seconds, active_window, confirm_foreign_topics.",
        {"key": _STR, "value": _STR}, ["key", "value"]),
]


TOOLS.extend([
    _fn("set_timer", "Таймер аппарата на ESP32: start (обратный отсчёт), add (добавить время), pause, resume, stop. По окончании ESP32 сам делает то, что указано в then.",
        {"action": {"type": "string", "enum": ["start", "add", "pause", "resume", "stop"]},
         "seconds": {**_NUM, "description": "Для start и add: длительность в секундах (1-86400). Минуты и часы переведи сам."},
         "then": {"type": "array", "items": {"type": "string", "enum": ["beep", "open", "close", "leds", "none"]},
                  "description": "Что сделать по окончании: beep (писк, по умолчанию), open/close (моторчик), leds (зажечь все лампы), none (тихо)."}},
        ["action"]),
    _fn("timer_status", "Реальное состояние таймера с ESP32: state (idle/running/paused/done), left и total в секундах, then.",
        {"wait_seconds": {**_NUM, "description": "Сколько ждать ответ ESP32, 1-8 секунд."}}),
    _fn("servo_control", "Моторчик (серво) аппарата: open (90 градусов), close (0), center (90), angle, sweep (качать), stop, speed. Двигается плавно.",
        {"action": {"type": "string", "enum": ["open", "close", "center", "angle", "sweep", "stop", "speed"]},
         "angle": {**_NUM, "description": "Для angle: угол 0-180."},
         "speed": {"type": "string", "enum": ["fast", "normal", "slow"], "description": "Для speed."},
         "hold_seconds": {**_NUM, "description": "Для open: сам закроется через столько секунд."}},
        ["action"]),
    _fn("servo_status", "Реальное положение моторчика с ESP32: angle, target, mode (idle/moving/sweep).",
        {"wait_seconds": {**_NUM, "description": "Сколько ждать ответ ESP32, 1-8 секунд."}}),
    _fn("buzzer_control", "Зуммер (пищалка) аппарата: beep (count писков), alarm (сирена), off.",
        {"action": {"type": "string", "enum": ["beep", "alarm", "off"]},
         "count": {**_NUM, "description": "Для beep: число писков, 1-20."}},
        ["action"]),
])


TOOLS.extend([
    _fn("plan_create", "Составить многошаговый план (последовательно, параллельно, с паузами, повторами, ожиданием событий и условиями). План проверяется целиком до запуска. autorun=true запускает сразу (только для прямой однозначной просьбы), иначе план ждёт «да» пользователя и запускается через plan_confirm.",
        {"title": {**_STR, "description": "Короткое название плана."},
         "steps": {"type": "array", "items": {"type": "object"},
                   "description": "Шаги: {do,args} | {wait} | {until:{device|topic,contains|equals,timeout}} | {say} | {repeat,steps} | {parallel:[...]} | {sequence:[...]}; к любому if и on_fail."},
         "autorun": {**_BOOL, "description": "true: запустить сразу, без вопроса."}},
        ["title", "steps"]),
    _fn("plan_confirm", "Запустить план, который ждал подтверждения. Вызывать только когда пользователь в своей последней реплике явно сказал «да».",
        {"user_confirmed": _BOOL}, ["user_confirmed"]),
    _fn("plan_control", "status: что выполняется сейчас и что ждёт подтверждения; cancel: остановить идущий сценарий и сбросить ожидающий план.",
        {"action": {"type": "string", "enum": ["status", "cancel"]}}, ["action"]),
    _fn("scenario_manage", "Сохранённые сценарии. save: сохранить последний составленный план под именем (не запускает его); run: запустить по имени; list; show: пересказ шагов; delete (только после «да»).",
        {"action": {"type": "string", "enum": ["save", "run", "list", "show", "delete"]},
         "name": _STR, "description": {**_STR, "description": "Что делает сценарий, одной фразой (для save)."},
         "overwrite": {**_BOOL, "description": "Перезаписать существующий, только после согласия пользователя."}},
        ["action"]),
    _fn("trigger_manage", "Правила на события: когда в топике устройства появится нужное значение, запускается сохранённый сценарий. add (нужны name, device или topic, contains или equals, scenario), list, remove, enable, disable.",
        {"action": {"type": "string", "enum": ["add", "list", "remove", "enable", "disable"]},
         "name": _STR, "device": _STR, "topic": _STR,
         "contains": {**_STR, "description": "Фрагмент значения, при котором срабатывать."},
         "equals": {**_STR, "description": "Точное значение, при котором срабатывать."},
         "scenario": _STR,
         "cooldown": {**_NUM, "description": "Минимальная пауза между срабатываниями, секунды (от 3, по умолчанию 10)."},
         "once": {**_BOOL, "description": "Сработать один раз и выключиться."}},
        ["action"]),
])


def _set_state(device, leds=None, value=None):
    if leds is not None:
        return memory.set_state(device, leds)
    if value is not None:
        return memory.set_state(device, value)
    return {"ok": False, "error": "Нужно leds или value."}


def _register(**kw):
    return memory.register_device(**kw)


def _update(device, **fields):
    return memory.update_device(device, **fields)


_turn = {"n": 0, "pending": None}


def _publish(topic, payload):
    res = mb.publish(topic, payload)
    if isinstance(res, dict) and res.get("needs_confirmation"):
        _turn["pending"] = _turn["n"]
    return res


def _confirm_send(user_confirmed=False):
    if _turn["pending"] is None or _turn["pending"] == _turn["n"]:
        return {"ok": False, "error": "Подтверждение нужно услышать от пользователя в следующей реплике. Спроси вслух и закончи ответ."}
    res = mb.confirm_pending(user_confirmed)
    _turn["pending"] = None
    return res


DISPATCH = {
    "scan_topics": mb.scan_topics,
    "read_topic": mb.read_topic,
    "publish": _publish,
    "confirm_send": _confirm_send,
    "send_command": lambda device, payload: mb.send_command(device, payload),
    "set_leds": mb.set_leds,
    "led_command": mb.led_command,
    "device_status": mb.device_status,
    "register_device": _register,
    "update_device": _update,
    "remove_device": lambda device: memory.remove_device(device),
    "set_state": _set_state,
    "add_note": memory.add_note,
    "remove_note": memory.remove_note,
    "get_config": memory.get_config,
    "set_config": memory.set_config,
}

DISPATCH.update({
    "set_timer": mb.timer_control,
    "timer_status": mb.timer_status,
    "servo_control": mb.servo_control,
    "servo_status": mb.servo_status,
    "buzzer_control": mb.buzzer_control,
})

DISPATCH.update({
    "plan_create": planner.plan_create,
    "plan_confirm": planner.plan_confirm,
    "plan_control": planner.plan_control,
    "scenario_manage": planner.scenario_manage,
    "trigger_manage": planner.trigger_manage,
})
planner.bind(DISPATCH)

MUTATING = {"register_device", "update_device", "remove_device", "set_state",
            "add_note", "remove_note", "set_config", "scenario_manage", "trigger_manage"}

history = []  # только текст user/assistant, без следов вызовов


def _is_en(text):
    t = text or ""
    return not re.search(r"[А-Яа-яЁё]", t) and bool(re.search(r"[A-Za-z]", t))


def _clean_for_tts(text, en=False):
    text = re.sub(r"[*`#>]+", "", text or "").replace("_", " ")
    if en:
        return re.sub(r"\s+", " ", text).strip()
    # gpt-oss иногда клеит черновик и итог без пробела: «...state.Активные топики...».
    # Берём последний кусок, это и есть итоговый ответ.
    parts = [p.strip() for p in re.split(r"(?<=[.!?])(?=[А-ЯЁA-Z])", text) if p.strip()]
    if len(parts) > 1:
        # выбрасываем только латинские черновики перед русским итогом, русские фразы не режем
        def _latin(p):
            lat = len(re.findall(r"[A-Za-z]", p))
            cyr = len(re.findall(r"[А-Яа-яЁё]", p))
            return lat > cyr
        kept = [p for p in parts if not _latin(p)]
        if kept and len(kept) < len(parts):
            text = " ".join(kept)
    return re.sub(r"\s+", " ", text).strip()


def _run_tool(name, raw_args):
    fn = DISPATCH.get(name)
    if fn is None:
        return {"ok": False, "error": f"Нет инструмента {name}"}
    try:
        args = json.loads(raw_args or "{}")
        if not isinstance(args, dict):
            args = {}
        args = {k: v for k, v in args.items() if v is not None}
    except json.JSONDecodeError:
        return {"ok": False, "error": "Некорректные аргументы инструмента"}
    try:
        result = fn(**args)
    except TypeError as exc:
        return {"ok": False, "error": f"Неверные аргументы: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if name in MUTATING and isinstance(result, dict) and result.get("ok"):
        memory.save_now()
    return result


def run_agent(groq_client, user_text):
    _turn["n"] += 1
    en = _is_en(user_text)
    planner.set_context(_turn["n"], en)
    mb.ensure_started()
    system = BASE_PROMPT + IOT_PROMPT + PLAN_PROMPT + "\n\n" + memory.summary_for_prompt()
    messages = [{"role": "system", "content": system}] + history[-HISTORY_LIMIT:]
    messages.append({"role": "user", "content": user_text})

    final = ""
    effort = _effort(user_text)
    for _ in range(MAX_STEPS):
        try:
            completion = groq_client.call(lambda c: c.chat.completions.create(
                model=MODEL,
                messages=messages,
                tools=TOOLS,
                tool_choice="auto",
                max_tokens=1600,
                temperature=0.4,
                reasoning_effort=effort,
            ))
        except Exception as exc:
            print(f"[agent] ошибка Groq: {str(exc)[:300]}", flush=True)
            final = ("Couldn't process that, please repeat." if en
                     else "Не получилось обработать запрос, повтори, пожалуйста.")
            break
        msg = completion.choices[0].message
        calls = msg.tool_calls or []
        if not calls:
            final = msg.content or ""
            break

        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {"id": c.id, "type": "function",
                 "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in calls
            ],
        })
        for c in calls:
            result = _run_tool(c.function.name, c.function.arguments)
            print(f"[agent] {c.function.name}({c.function.arguments}) -> {str(result)[:200]}", flush=True)
            messages.append({
                "role": "tool",
                "tool_call_id": c.id,
                "content": json.dumps(result, ensure_ascii=False),
            })
    else:
        final = ("I couldn't finish that, try rephrasing." if en
                 else "Не успел довести дело до конца, попробуй сформулировать иначе.")

    final = _clean_for_tts(final, en) or ("Done." if en else "Готово.")
    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": final})
    del history[:-HISTORY_LIMIT * 2]
    return final

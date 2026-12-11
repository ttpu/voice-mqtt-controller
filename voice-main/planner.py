"""Планировщик сценариев: агент сам проектирует многошаговые планы.

План = дерево шагов:
  {"do": "<инструмент>", "args": {...}}   действие (set_leds, set_timer, servo_control, ...)
  {"wait": секунды}                        пауза
  {"until": {"device"|"topic", "contains"|"equals", "timeout", "fresh"}}   ждать событие от устройства
  {"say": "фраза"}                         сказать голосом по ходу дела
  {"repeat": N, "steps": [...]}            повтор
  {"parallel": [шаг, шаг, ...]}            ветки идут одновременно (ветка может быть {"sequence": [...]})
  {"sequence": [...]}                      вложенная последовательность
К любому шагу: "if": {...условие...} и "on_fail": "continue".

Всё выполняется в фоновом потоке. План сначала проверяется целиком (устройства, значения,
лимиты) и только потом запускается. Сценарии и правила на события хранятся в memory.json.
"""
import copy
import inspect
import json
import threading
import time
import uuid

import memory
import mqtt_bridge as mb

ACTION_TOOLS = ("set_leds", "led_command", "send_command", "publish",
                "set_timer", "servo_control", "buzzer_control")
KINDS = ("do", "wait", "until", "say", "repeat", "parallel", "sequence")
_RESERVED = {"do", "args", "if", "on_fail", "note"}

MAX_DEPTH = 3
MAX_ACTIONS = 60        # действий после раскрытия повторов
MAX_WAIT = 300.0        # одна пауза
MAX_UNTIL = 600.0       # одно ожидание события
MAX_TOTAL = 1200.0      # оценка длительности всего плана
MAX_REPEAT = 20
MAX_PARALLEL = 6
START_WAIT = 4.0        # сколько ждём завершения быстрого плана прямо в ответе
PENDING_TTL = 600.0
MIN_COOLDOWN = 3.0

_lock = threading.RLock()
_dispatch = {}
_ctx = {"turn": 0, "en": False}
_pending = None   # план, ждущий «да» пользователя
_last = None      # последний составленный план (его можно сохранить как сценарий)
_run = None       # текущий/последний запуск


def bind(dispatch):
    """Агент передаёт свою таблицу инструментов; заодно подписываемся на сообщения брокера (правила)."""
    _dispatch.clear()
    _dispatch.update(dispatch)
    mb.add_message_hook(_on_message)


def set_context(turn, en=False):
    _ctx["turn"] = turn
    _ctx["en"] = bool(en)


# ------------------------------------------------------------------ условия

def _num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        s = mb._to_seconds(v)
        return float(s) if s else None


def _norm_cond(c, where, errs, until=False):
    if not isinstance(c, dict):
        errs.append(f"{where}: условие должно быть объектом {{device|topic, contains|equals}}")
        return None
    ref = c.get("device") or c.get("topic")
    if not ref:
        errs.append(f"{where}: нужен device или topic")
        return None
    name, d = memory.find_device(str(ref))
    topic = d["topic"] if d else str(ref).strip()
    if not topic or "#" in topic or "+" in topic:
        errs.append(f"{where}: топик должен быть конкретным")
        return None
    contains, equals = c.get("contains"), c.get("equals")
    if contains is None and equals is None:
        errs.append(f"{where}: нужен contains или equals")
        return None
    out = {"device": name, "topic": topic,
           "contains": None if contains is None else str(contains),
           "equals": None if equals is None else str(equals),
           "negate": bool(c.get("not"))}
    if until:
        t = _num(c.get("timeout", 60))
        if t is None or not (0 < t <= MAX_UNTIL):
            errs.append(f"{where}: timeout от 1 до {int(MAX_UNTIL)} секунд")
            return None
        out["timeout"] = t
        out["fresh"] = c.get("fresh", True) is not False
    return out


def _cond_value(c):
    """Текущее значение для условия: лампы по запомненному состоянию, остальное по последнему сообщению брокера."""
    name = c.get("device")
    d = None
    if name:
        _, d = memory.find_device(name)
        if d and d.get("kind") == "leds" and isinstance(d.get("state"), dict):
            on = [k for k, v in d["state"].items() if v]
            return ",".join(on) or "none"
    snap = mb.topic_snapshot(c["topic"])
    if snap:
        return snap[0]
    if d and isinstance(d.get("state"), str) and d["state"] != "unknown":
        return d["state"]
    return None


def _match(c, value):
    if value is None:
        ok = False
    else:
        v = str(value).strip().lower()
        if c.get("equals") is not None:
            ok = v == str(c["equals"]).strip().lower()
        else:
            ok = str(c.get("contains") or "").strip().lower() in v
    return (not ok) if c.get("negate") else ok


# ------------------------------------------------------------------ проверка плана

def _check_action(name, args):
    """None, если действие допустимо; иначе текст ошибки (модель по нему исправит план)."""
    fn = _dispatch.get(name)
    if name not in ACTION_TOOLS or fn is None:
        return f"инструмент «{name}» нельзя использовать в плане. Можно: {', '.join(ACTION_TOOLS)}"
    try:
        inspect.signature(fn).bind(**args)
    except TypeError as exc:
        return f"неверные аргументы {name}: {exc}"
    if name == "send_command":
        _, d = memory.find_device(args.get("device"))
        if not d:
            return f"неизвестное устройство «{args.get('device')}»"
        return memory.validate_payload(d["topic"], str(args.get("payload", "")))
    if name == "publish":
        topic = str(args.get("topic", "")).strip()
        if not topic or "#" in topic or "+" in topic:
            return "publish: нужен конкретный топик без # и +"
        _, d = memory.device_by_topic(topic)
        if not d and not topic.startswith(f"ttpu/{memory.cfg('my_name')}/"):
            return f"в плане нельзя писать в чужой незарегистрированный топик {topic}"
        return memory.validate_payload(topic, str(args.get("payload", "")))
    if name == "set_leds":
        cols = args.get("colors")
        cols = [cols] if isinstance(cols, str) else cols
        valid = set(memory.COLORS) | {"all"}
        if not cols or any(str(c).lower() not in valid for c in cols):
            return "set_leds: colors из red, green, blue, yellow, all"
    if name == "led_command" and str(args.get("command", "")).lower() not in memory.LED_COMMANDS:
        return f"led_command: допустимо {', '.join(memory.LED_COMMANDS)}"
    if name == "set_timer":
        a = str(args.get("action", "")).lower()
        if a not in ("start", "add", "pause", "resume", "stop"):
            return "set_timer: action start|add|pause|resume|stop"
        if a in ("start", "add") and mb._to_seconds(args.get("seconds")) is None:
            return "set_timer: seconds от 1 до 86400"
    if name == "servo_control":
        a = str(args.get("action", "")).lower()
        if a not in ("open", "close", "center", "angle", "sweep", "stop", "speed"):
            return "servo_control: action open|close|center|angle|sweep|stop|speed"
        if a == "angle":
            n = _num(args.get("angle"))
            if n is None or not 0 <= n <= 180:
                return "servo_control angle: 0-180"
        if a == "speed" and str(args.get("speed", "")).lower() not in ("fast", "normal", "slow"):
            return "servo_control speed: fast|normal|slow"
    if name == "buzzer_control" and str(args.get("action", "")).lower() not in ("beep", "alarm", "off"):
        return "buzzer_control: action beep|alarm|off"
    return None


def _norm_steps(steps, path, depth, acc):
    out, total = [], 0.0
    if not isinstance(steps, list) or not steps:
        acc["errors"].append(f"шаги {path or '(верх)'}: нужен непустой список")
        return out, 0.0
    for i, st in enumerate(steps, 1):
        p = f"{path}.{i}" if path else str(i)
        step, dur = _norm_step(st, p, depth, acc)
        if step:
            out.append(step)
            total += dur
    return out, total


def _norm_step(st, p, depth, acc):
    errs = acc["errors"]
    if depth > MAX_DEPTH:
        errs.append(f"шаг {p}: слишком глубокая вложенность (максимум {MAX_DEPTH})")
        return None, 0.0
    if not isinstance(st, dict):
        errs.append(f"шаг {p}: должен быть объектом")
        return None, 0.0
    st = {k: v for k, v in st.items() if v is not None}
    kinds = [k for k in KINDS if k in st]
    if len(kinds) != 1:
        errs.append(f"шаг {p}: нужен ровно один из {'/'.join(KINDS)}, сейчас: {kinds or 'ничего'}")
        return None, 0.0
    kind = kinds[0]
    step = {"kind": kind,
            "on_fail": "continue" if str(st.get("on_fail", "")).lower() == "continue" else "abort"}
    if "if" in st:
        c = _norm_cond(st["if"], f"шаг {p} (if)", errs)
        if c is None:
            return None, 0.0
        step["if"] = c
    dur = 0.0

    if kind == "do":
        name = str(st["do"]).strip()
        args = st.get("args")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                errs.append(f"шаг {p}: args не разобрать как JSON")
                return None, 0.0
        if args is None:
            args = {k: v for k, v in st.items() if k not in _RESERVED}
        if not isinstance(args, dict):
            errs.append(f"шаг {p}: args должен быть объектом")
            return None, 0.0
        args = {k: v for k, v in args.items() if v is not None}
        if "payload" in args:
            args["payload"] = str(args["payload"])
        bad = _check_action(name, args)
        if bad:
            errs.append(f"шаг {p}: {bad}")
            return None, 0.0
        step.update(do=name, args=args)
        acc["actions"] += 1
        cols = args.get("colors")
        dur = 0.2 * (len(cols) + 1) if isinstance(cols, list) else 0.4

    elif kind == "wait":
        w = _num(st["wait"])
        if w is None or not (0 < w <= MAX_WAIT):
            errs.append(f"шаг {p}: wait от 0 до {int(MAX_WAIT)} секунд")
            return None, 0.0
        step["wait"], dur = w, w

    elif kind == "until":
        c = _norm_cond(st["until"], f"шаг {p} (until)", errs, until=True)
        if c is None:
            return None, 0.0
        step["until"], dur = c, c["timeout"]

    elif kind == "say":
        text = str(st["say"]).strip()
        if not text or len(text) > 200:
            errs.append(f"шаг {p}: say непустой текст до 200 символов")
            return None, 0.0
        step["say"] = text
        acc["actions"] += 1

    elif kind == "repeat":
        n = _num(st["repeat"])
        if n is None or not (1 <= n <= MAX_REPEAT):
            errs.append(f"шаг {p}: repeat от 1 до {MAX_REPEAT}")
            return None, 0.0
        n = int(n)
        before = acc["actions"]
        body, bd = _norm_steps(st.get("steps"), p, depth + 1, acc)
        if not body:
            return None, 0.0
        acc["actions"] += (acc["actions"] - before) * (n - 1)
        step.update(times=n, steps=body)
        dur = bd * n

    elif kind == "parallel":
        kids = st["parallel"]
        if not isinstance(kids, list) or not (1 <= len(kids) <= MAX_PARALLEL):
            errs.append(f"шаг {p}: parallel это список из 1-{MAX_PARALLEL} шагов")
            return None, 0.0
        children, mx = [], 0.0
        for j, k in enumerate(kids, 1):
            ch, d = _norm_step(k, f"{p}.{j}", depth + 1, acc)
            if ch:
                children.append(ch)
                mx = max(mx, d)
        if not children:
            return None, 0.0
        step["children"], dur = children, mx

    elif kind == "sequence":
        body, bd = _norm_steps(st["sequence"], p, depth + 1, acc)
        if not body:
            return None, 0.0
        step["steps"], dur = body, bd

    return step, dur


def _build(title, raw):
    """Проверяет и нормализует план. Возвращает (план, ошибки)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None, ["steps: некорректный JSON"]
    acc = {"errors": [], "actions": 0}
    norm, est = _norm_steps(raw, "", 1, acc)
    if acc["actions"] > MAX_ACTIONS:
        acc["errors"].append(f"слишком много действий ({acc['actions']}, максимум {MAX_ACTIONS})")
    if est > MAX_TOTAL:
        acc["errors"].append(f"план слишком долгий (~{int(est)} с, максимум {int(MAX_TOTAL)})")
    if acc["errors"]:
        return None, acc["errors"]
    return {"title": (str(title or "сценарий")).strip()[:60], "raw": copy.deepcopy(raw),
            "steps": norm, "est": round(est, 1), "actions": acc["actions"], "created": time.time()}, []


def _brief(args):
    return ", ".join(f"{k}={v}" for k, v in args.items())[:70]


def _cond_text(c):
    val = c["equals"] if c.get("equals") is not None else c.get("contains")
    op = "=" if c.get("equals") is not None else "содержит"
    return f"{c.get('device') or c['topic']} {'не ' if c.get('negate') else ''}{op} {val}"


def _outline(steps, ind=0):
    pad, out = "  " * ind, []
    for st in steps:
        k = st["kind"]
        cond = f" [если {_cond_text(st['if'])}]" if "if" in st else ""
        if k == "do":
            out.append(f"{pad}{st['do']}({_brief(st['args'])}){cond}")
        elif k == "wait":
            out.append(f"{pad}ждать {st['wait']:g} с{cond}")
        elif k == "until":
            out.append(f"{pad}ждать: {_cond_text(st['until'])} (до {st['until']['timeout']:g} с){cond}")
        elif k == "say":
            out.append(f"{pad}сказать: {st['say']}{cond}")
        elif k == "repeat":
            out.append(f"{pad}повторить {st['times']} раз:{cond}")
            out += _outline(st["steps"], ind + 1)
        elif k == "parallel":
            out.append(f"{pad}одновременно:{cond}")
            for ch in st["children"]:
                out += _outline([ch], ind + 1)
        elif k == "sequence":
            out.append(f"{pad}по порядку:{cond}")
            out += _outline(st["steps"], ind + 1)
    return out


# ------------------------------------------------------------------ исполнение

class _Run:
    def __init__(self, plan, source):
        self.id = uuid.uuid4().hex[:6]
        self.title = plan["title"]
        self.steps = plan["steps"]
        self.total = plan["actions"]
        self.source = source
        self.state = "running"
        self.error = None
        self.log = []
        self.done = 0
        self.started = time.time()
        self.finished = None
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.detached = False   # true: итог озвучит голос сам (план остался работать в фоне)
        self.en = _ctx["en"]
        self.thread = None

    def note(self, msg):
        self.log.append(f"{round(time.time() - self.started, 1)}с {msg}")
        del self.log[:-40]


def _call(name, args):
    fn = _dispatch.get(name)
    if fn is None:
        return {"ok": False, "error": f"нет инструмента {name}"}
    try:
        return fn(**args)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _sleep(run, sec):
    end = time.time() + sec
    while time.time() < end:
        if run.cancel.is_set():
            return False
        time.sleep(min(0.2, max(0.0, end - time.time())))
    return not run.cancel.is_set()


def _wait_until(run, c):
    """ok | timeout | cancelled. fresh=true: нужно сообщение, пришедшее уже после начала ожидания."""
    deadline = time.time() + c["timeout"]
    snap = mb.topic_snapshot(c["topic"])
    base = snap[1] if snap else 0
    _, d = memory.find_device(c.get("device") or "")
    fresh = c.get("fresh", True) and not (d and d.get("kind") == "leds")
    while time.time() < deadline:
        if run.cancel.is_set():
            return "cancelled"
        if fresh:
            snap = mb.topic_snapshot(c["topic"])
            if snap and snap[1] > base:
                if _match(c, snap[0]):
                    return "ok"
                base = snap[1]
        elif _match(c, _cond_value(c)):
            return "ok"
        time.sleep(0.15)
    return "timeout"


def _exec_steps(run, steps):
    for st in steps:
        if run.cancel.is_set() or not _exec_step(run, st):
            return False
    return True


def _exec_step(run, st):
    if run.cancel.is_set():
        return False
    c = st.get("if")
    if c is not None and not _match(c, _cond_value(c)):
        run.note(f"шаг «{st['kind']}» пропущен: условие не выполнено")
        return True
    k, err = st["kind"], None
    if k == "do":
        res = _call(st["do"], st["args"])
        run.done += 1
        if isinstance(res, dict) and res.get("ok"):
            run.note(f"{st['do']}: ok")
        else:
            why = res.get("error") if isinstance(res, dict) else None
            err = f"{st['do']}: {why or 'не удалось'}"
    elif k == "wait":
        run.note(f"жду {st['wait']:g} с")
        if not _sleep(run, st["wait"]):
            return False
    elif k == "until":
        run.note(f"жду событие: {_cond_text(st['until'])}")
        r = _wait_until(run, st["until"])
        if r == "cancelled":
            return False
        if r == "timeout":
            err = f"не дождался события ({_cond_text(st['until'])})"
        else:
            run.note("событие пришло")
    elif k == "say":
        mb.push_alert(st["say"])
        run.done += 1
        run.note(f"говорю: {st['say'][:50]}")
    elif k in ("repeat", "sequence", "parallel"):
        prev_err = run.error
        if k == "repeat":
            ok = all(_exec_steps(run, st["steps"]) for _ in range(st["times"]))
        elif k == "sequence":
            ok = _exec_steps(run, st["steps"])
        else:
            results = []

            def work(ch):
                results.append(_exec_step(run, ch))

            ths = [threading.Thread(target=work, args=(ch,), daemon=True) for ch in st["children"]]
            for t in ths:
                t.start()
            for t in ths:
                while t.is_alive():
                    t.join(0.2)
            ok = len(results) == len(ths) and all(results)
        if not ok:
            if run.cancel.is_set():
                return False
            if st["on_fail"] == "continue":
                run.error = prev_err
                return True
            return False
        return True
    if err:
        run.note("ошибка: " + err)
        if st["on_fail"] == "continue":
            return True
        run.error = run.error or err
        return False
    return True


def _announce_text(run):
    pref = ""
    if run.source.startswith("trigger:"):
        nm = run.source.split(":", 1)[1]
        pref = f"Rule {nm} fired. " if run.en else f"Правило «{nm}» сработало. "
    if run.state == "done":
        return pref + (f"Scenario {run.title} is done." if run.en else f"Сценарий «{run.title}» выполнен.")
    why = (run.error or "")[:120]
    return pref + (f"Scenario {run.title} stopped: {why}." if run.en else f"Сценарий «{run.title}» остановился: {why}.")


def _main(run):
    try:
        ok = _exec_steps(run, run.steps)
        state = "cancelled" if run.cancel.is_set() else ("done" if ok else "failed")
    except Exception as exc:
        state, run.error = "failed", str(exc)
    with run.lock:
        run.state, run.finished = state, time.time()
        announce = run.detached
    run.note(f"итог: {state}")
    if announce and state in ("done", "failed"):
        mb.push_alert(_announce_text(run))


def _view(run, tail=6):
    return {"title": run.title, "state": run.state, "actions_done": run.done, "actions_total": run.total,
            "elapsed_s": round((run.finished or time.time()) - run.started, 1),
            "error": run.error, "log": run.log[-tail:]}


def _launch(plan, source="user", wait=True):
    global _run
    with _lock:
        if _run is not None and _run.state == "running":
            return {"ok": False, "error": f"Сейчас идёт сценарий «{_run.title}». Остановить: plan_control cancel."}
        run = _Run(plan, source)
        run.detached = not wait
        _run = run
    run.thread = threading.Thread(target=_main, args=(run,), daemon=True)
    run.thread.start()
    if not wait:
        return {"ok": True, "started": True, "background": True}
    run.thread.join(START_WAIT)
    with run.lock:
        finished = run.finished is not None
        if not finished:
            run.detached = True
    view = _view(run)
    if finished:
        res = {"ok": run.state == "done", "finished": True, **view}
        if run.state == "failed":
            res["note"] = "План остановился на ошибке, объясни пользователю коротко, что не получилось."
        return res
    return {"ok": True, "started": True, "finished": False, "background": True, **view,
            "note": "План идёт в фоне. Скажи одной фразой, что запустил; о завершении голос сообщит сам."}


# ------------------------------------------------------------------ инструменты агента

def plan_create(title, steps, autorun=False):
    """Составить план. autorun=true: запустить сразу (прямая просьба); иначе ждёт «да» пользователя."""
    global _pending, _last
    plan, errs = _build(title, steps)
    if not plan:
        return {"ok": False, "error": "План не принят. Исправь и вызови plan_create снова.", "problems": errs[:8]}
    with _lock:
        _last = plan
        _pending = None if autorun else dict(plan, turn=_ctx["turn"])
    if autorun:
        return _launch(plan)
    return {"ok": True, "pending": True, "title": plan["title"], "actions": plan["actions"],
            "estimated_seconds": round(plan["est"]), "outline": _outline(plan["steps"])[:14],
            "note": "План ещё НЕ запущен. Перескажи суть в 1-2 фразах и спроси, запускать ли. "
                    "Жди явного «да» в следующей реплике, потом plan_confirm."}


def plan_confirm(user_confirmed=False):
    """Запустить план, ожидавший подтверждения. Только после явного «да» в СЛЕДУЮЩЕЙ реплике."""
    global _pending
    if not user_confirmed:
        return {"ok": False, "error": "Пользователь не подтверждал. Сначала спроси и дождись «да»."}
    with _lock:
        p = _pending
        if not p:
            return {"ok": False, "error": "Нет плана, ожидающего подтверждения."}
        if p["turn"] == _ctx["turn"]:
            return {"ok": False, "error": "Подтверждение нужно услышать в следующей реплике. Спроси вслух и закончи ответ."}
        if time.time() - p["created"] > PENDING_TTL:
            _pending = None
            return {"ok": False, "error": "План устарел. Составь его заново."}
        _pending = None
    return _launch(p)


def plan_control(action="status"):
    """status: что сейчас выполняется; cancel: остановить идущий сценарий и сбросить ожидающий план."""
    global _pending
    a = str(action or "status").lower()
    with _lock:
        run, pend = _run, _pending
    if a == "cancel":
        stopped = False
        if run is not None and run.state == "running":
            run.cancel.set()
            stopped = True
            if run.thread:
                run.thread.join(1.5)
        with _lock:
            had_pending = _pending is not None
            _pending = None
        if not stopped and not had_pending:
            return {"ok": True, "note": "Ничего не выполнялось и не ожидало запуска."}
        return {"ok": True, "cancelled_running": stopped, "dropped_pending": had_pending,
                "note": "Уже отправленные устройствам команды отменить нельзя: моторчик, лампы и таймер остаются как есть."}
    if a != "status":
        return {"ok": False, "error": "action: status или cancel."}
    return {"ok": True, "running": _view(run) if run else None,
            "pending_plan": pend["title"] if pend else None}


def _find_scenario(name):
    n = memory._norm(name)
    with memory.lock():
        sc = memory.load().setdefault("scenarios", {})
        for k, v in sc.items():
            if memory._norm(k) == n:
                return k, v
    return None, None


def scenario_manage(action, name=None, description=None, overwrite=False):
    """Именованные сценарии: save (последний составленный план), run, list, show, delete."""
    global _last
    a = str(action or "").lower()
    if a == "list":
        with memory.lock():
            sc = memory.load().setdefault("scenarios", {})
            items = [{"name": k, "description": v.get("description", ""), "actions": v.get("actions"),
                      "estimated_seconds": round(v.get("est", 0))} for k, v in sc.items()]
        return {"ok": True, "scenarios": items}
    if not name or not str(name).strip():
        return {"ok": False, "error": "Нужно имя сценария."}
    name = str(name).strip()[:40]
    if a == "save":
        plan = _pending or _last
        if not plan:
            return {"ok": False, "error": "Нет составленного плана. Сначала plan_create."}
        with memory.lock():
            k, _ = _find_scenario(name)
            if k and not overwrite:
                return {"ok": False, "error": f"Сценарий «{k}» уже есть. Перезаписать можно только после согласия пользователя (overwrite=true)."}
            memory.load()["scenarios"][k or name] = {
                "title": plan["title"], "description": (description or plan["title"])[:200],
                "steps": copy.deepcopy(plan["raw"]), "est": plan["est"], "actions": plan["actions"],
                "saved": time.time()}
            memory.mark_dirty()
        return {"ok": True, "saved": k or name}
    k, s = _find_scenario(name)
    if not s:
        return {"ok": False, "error": f"Нет сценария «{name}». Список: scenario_manage list."}
    if a == "delete":
        with memory.lock():
            del memory.load()["scenarios"][k]
            tr = memory.load().setdefault("triggers", [])
            dropped = [t["name"] for t in tr if t.get("scenario") == k]
            tr[:] = [t for t in tr if t.get("scenario") != k]
            memory.mark_dirty()
        return {"ok": True, "deleted": k, "rules_removed": dropped}
    plan, errs = _build(s.get("title", k), s["steps"])
    if not plan:
        return {"ok": False, "error": "Сценарий больше не проходит проверку (устройства или значения изменились).", "problems": errs[:6]}
    if a == "show":
        return {"ok": True, "name": k, "description": s.get("description"), "outline": _outline(plan["steps"])[:20]}
    if a == "run":
        with _lock:
            _last = plan
        return _launch(plan)
    return {"ok": False, "error": "action: save, run, list, show, delete."}


def _walk(steps):
    for st in steps:
        yield st
        for key in ("steps", "children"):
            if key in st:
                yield from _walk(st[key])


def _written_topics(steps):
    topics = set()
    for st in _walk(steps):
        if st["kind"] != "do":
            continue
        n, a = st["do"], st["args"]
        ref = {"send_command": a.get("device"), "set_timer": "timer", "servo_control": "servo",
               "buzzer_control": "buzzer",
               "set_leds": "friend_leds" if a.get("target") == "friend" else "my_leds",
               "led_command": "friend_leds" if a.get("target") == "friend" else "my_leds"}.get(n)
        if n == "publish":
            topics.add(str(a.get("topic", "")).strip())
        elif ref:
            _, d = memory.find_device(ref)
            if d:
                topics.add(d["topic"])
    return topics


def trigger_manage(action, name=None, device=None, topic=None, contains=None, equals=None,
                   scenario=None, cooldown=None, once=None):
    """Правила «когда в топике появится X, запусти сценарий»: add, list, remove, enable, disable."""
    a = str(action or "").lower()
    with memory.lock():
        trig = memory.load().setdefault("triggers", [])
        if a == "list":
            return {"ok": True, "rules": [
                {"name": t["name"], "topic": t["topic"], "when": t.get("equals") or t.get("contains"),
                 "scenario": t["scenario"], "enabled": t.get("enabled", True),
                 "fired": t.get("fired", 0), "cooldown_s": t.get("cooldown")} for t in trig]}
        if not name or not str(name).strip():
            return {"ok": False, "error": "Нужно имя правила."}
        name = str(name).strip()[:40]
        cur = next((t for t in trig if memory._norm(t["name"]) == memory._norm(name)), None)
        if a in ("remove", "enable", "disable"):
            if not cur:
                return {"ok": False, "error": f"Нет правила «{name}»."}
            if a == "remove":
                trig.remove(cur)
            else:
                cur["enabled"] = a == "enable"
            memory.mark_dirty()
            return {"ok": True, a: cur["name"]}
        if a != "add":
            return {"ok": False, "error": "action: add, list, remove, enable, disable."}
        if cur:
            return {"ok": False, "error": f"Правило «{cur['name']}» уже есть. Сначала remove."}
        ref = device or topic
        if not ref:
            return {"ok": False, "error": "Нужен device или topic, за которым следить."}
        dn, d = memory.find_device(str(ref))
        tp = d["topic"] if d else str(ref).strip()
        if not tp or "#" in tp or "+" in tp:
            return {"ok": False, "error": "Топик должен быть конкретным, без # и +."}
        if contains is None and equals is None:
            return {"ok": False, "error": "Нужно contains или equals: что должно появиться в топике."}
        k, s = _find_scenario(scenario or "")
        if not s:
            return {"ok": False, "error": f"Нет сценария «{scenario}». Сначала составь и сохрани его."}
        plan, errs = _build(s.get("title", k), s["steps"])
        if plan and tp in _written_topics(plan["steps"]):
            return {"ok": False, "error": "Сценарий пишет в тот же топик, за которым следит правило: получится петля."}
        cd = _num(cooldown)
        rule = {"name": name, "topic": tp, "device": dn,
                "contains": None if contains is None else str(contains),
                "equals": None if equals is None else str(equals),
                "scenario": k, "cooldown": max(MIN_COOLDOWN, cd if cd else 10.0),
                "once": bool(once), "enabled": True, "fired": 0, "last": 0.0}
        trig.append(rule)
        memory.mark_dirty()
    return {"ok": True, "rule": name, "watching": tp, "scenario": k,
            "note": "Правило работает, пока запущен сервер. Между срабатываниями пауза " + str(int(rule["cooldown"])) + " с."}


def _on_message(topic, payload, is_echo, retained):
    """Хук брокера: сообщение пришло, проверяем правила. Эхо наших публикаций и retained-сообщения не считаем."""
    if is_echo or retained:
        return
    with memory.lock():
        rules = [dict(t) for t in memory.load().get("triggers", [])
                 if t.get("enabled", True) and t.get("topic") == topic]
    for t in rules:
        if _match({"contains": t.get("contains"), "equals": t.get("equals")}, payload):
            _fire(t)


def _fire(t):
    now = time.time()
    with memory.lock():
        live = next((x for x in memory.load().get("triggers", []) if x.get("name") == t["name"]), None)
        if not live or not live.get("enabled", True) or now - live.get("last", 0) < live.get("cooldown", 10):
            return
        _, s = _find_scenario(live["scenario"])
        if not s:
            return
        live["last"] = now
        live["fired"] = live.get("fired", 0) + 1
        if live.get("once"):
            live["enabled"] = False
        memory.mark_dirty()
        title, raw = s.get("title", live["scenario"]), copy.deepcopy(s["steps"])
    plan, errs = _build(title, raw)
    if not plan:
        print(f"[planner] правило {t['name']}: сценарий не прошёл проверку: {errs[:2]}", flush=True)
        return
    res = _launch(plan, source=f"trigger:{t['name']}", wait=False)
    print(f"[planner] правило {t['name']} -> {res}", flush=True)

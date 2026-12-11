from flask import Flask, render_template, request, jsonify
import requests
import time
import threading
import base64
import re
import os
from dotenv import load_dotenv

load_dotenv()

import keys
import memory
import mqtt_bridge
import agent

app = Flask(__name__)

GROQ_KEYS = keys.split_env("GROQ_API_KEY")
ELEVEN_KEYS = keys.split_env("ELEVENLABS_API_KEY")
VOICE_IDS = keys.split_env("VOICE_ID")

if not GROQ_KEYS or not ELEVEN_KEYS or not VOICE_IDS:
    raise RuntimeError("Не найдены переменные окружения. Проверь файл .env")

client = keys.GroqPool(GROQ_KEYS)
eleven = keys.ElevenPool(ELEVEN_KEYS, VOICE_IDS)
print(f"[keys] Groq: {len(GROQ_KEYS)}, ElevenLabs: {len(ELEVEN_KEYS)}", flush=True)

def generate_audio(text):
    def request_tts(api_key, voice_id):
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
        headers = {
            "Accept": "audio/mpeg",
            "Content-Type": "application/json",
            "xi-api-key": api_key
        }
        data = {
            "text": text,
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {
                "stability": 0.5,
                "similarity_boost": 0.75,
                "style": 0.0,
                "use_speaker_boost": True
            }
        }
        response = requests.post(url, json=data, headers=headers, timeout=60)
        if response.status_code != 200:
            raise keys.TTSError(response.status_code, response.text)
        return response.content

    audio = eleven.call(request_tts)
    return base64.b64encode(audio).decode('utf-8')

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/greet', methods=['GET'])
def greet():
    welcome_text = "Приветствую. Я могу управлять вашим стендом и смотреть, что творится на брокере. Что сделаем?"
    mqtt_bridge.ensure_started()
    try:
        audio_base64 = generate_audio(welcome_text)
        return jsonify({'ai_text': welcome_text, 'audio': audio_base64})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

def _speech_text(tr):
    """Текст только из тех сегментов, где Whisper уверен, что это речь.
    Шум и далёкие звуки Whisper превращает в выдуманный текст, но сам же ставит им
    высокий no_speech_prob / низкий avg_logprob. Такие сегменты выбрасываем."""
    segs = getattr(tr, "segments", None)
    if not segs:
        return (getattr(tr, "text", "") or "").strip()
    good = []
    for s in segs:
        get = (lambda k, d: s.get(k, d)) if isinstance(s, dict) else (lambda k, d: getattr(s, k, d))
        no_speech = get("no_speech_prob", 0.0) or 0.0
        logprob = get("avg_logprob", 0.0) or 0.0
        ratio = get("compression_ratio", 0.0) or 0.0
        if no_speech > 0.6 and logprob < -0.8:
            print(f"[stt] отброшен сегмент (no_speech={no_speech:.2f}, logprob={logprob:.2f}): {get('text', '')!r}", flush=True)
            continue
        if logprob < -1.2 or ratio > 2.4:
            print(f"[stt] отброшен сегмент (logprob={logprob:.2f}, ratio={ratio:.2f}): {get('text', '')!r}", flush=True)
            continue
        good.append((get("text", "") or "").strip())
    return " ".join(t for t in good if t).strip()

_last_text = {"text": "", "ts": 0.0}
_busy = threading.Lock()

def _similar(a, b):
    return bool(a) and a == b

@app.route('/process', methods=['POST'])
def process():
    if 'audio' not in request.files:
        return jsonify({'error': 'Нет аудио файла'}), 400
    
    f = request.files['audio']
    audio_bytes = f.read()
    fname = "audio" + (os.path.splitext(f.filename or "")[1] or ".webm")
    
    try:
        transcription = client.call(lambda c: c.audio.transcriptions.create(
            file=(fname, audio_bytes),
            model="whisper-large-v3-turbo",
            temperature=0,
            response_format="verbose_json"
        ))
        user_text = _speech_text(transcription)
        detected = (getattr(transcription, "language", "") or "").lower()
        if detected not in ("russian", "ru", "english", "en"):
            transcription = client.call(lambda c: c.audio.transcriptions.create(
                file=(fname, audio_bytes),
                model="whisper-large-v3-turbo",
                language="ru",
                temperature=0,
                response_format="verbose_json"
            ))
            user_text = _speech_text(transcription)
    except Exception as e:
        return jsonify({'error': f'Ошибка STT: {str(e)}'}), 500

    # Жесткий фильтр шумов и галлюцинаций
    lower_text = user_text.lower()
    hallucinations = [
        "продолжение следует", "субтитры", "amara.org", "спасибо за просмотр",
        "подпишитесь", "подпишись", "перевод", "озвучено", "редактор", 
        "смотрели", "youtube", "ютуб", "до встречи",
        "thanks for watching", "thank you for watching", "please subscribe", "subtitles by", "like and subscribe"
    ]
    
    has_hallucination = any(bad_phrase in lower_text for bad_phrase in hallucinations)
    words_only = re.sub(r'[^\w\s]', '', user_text).strip()

    if len(words_only) < 2 or has_hallucination or lower_text.strip(' .!?') in ("you", "bye"):
        return jsonify({'status': 'silence'})

    # дубль: та же фраза в течение 4 секунд (эхо микрофона или двойная запись)
    now = time.time()
    norm = re.sub(r'\W+', ' ', lower_text).strip()
    if _similar(norm, _last_text["text"]) and now - _last_text["ts"] < 6:
        return jsonify({'status': 'silence'})
    # режим «зажми и говори»: если перебил, пока шла прошлая фраза, ждём её окончания, а не теряем новую
    if not _busy.acquire(timeout=10):
        return jsonify({'status': 'silence'})
    _last_text["text"], _last_text["ts"] = norm, now

    try:
        ai_text = agent.run_agent(client, user_text)
    except Exception as e:
        return jsonify({'error': f'Ошибка LLM: {str(e)}'}), 500
    finally:
        _busy.release()

    try:
        audio_base64 = generate_audio(ai_text)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    return jsonify({
        'status': 'success',
        'user_text': user_text,
        'ai_text': ai_text,
        'audio': audio_base64
    })

@app.route('/memory', methods=['GET'])
def memory_view():
    return jsonify(memory.snapshot())


# ---------------------------------------------------------------- API визуального конфигуратора

def _body():
    return request.get_json(force=True, silent=True) or {}


def _api(result):
    """ok -> 200 (и сразу сохраняем память на диск), иначе 400 с текстом ошибки."""
    if isinstance(result, dict) and result.get('ok'):
        memory.save_now()
        return jsonify(result)
    return jsonify(result), 400


@app.route('/api/state', methods=['GET'])
def api_state():
    snap = memory.snapshot()
    snap['live'] = mqtt_bridge.live_info()
    snap['now'] = time.time()
    snap['config_types'] = {k: v[0].__name__ for k, v in memory.CONFIG_SCHEMA.items()}
    return jsonify(snap)


@app.route('/api/devices', methods=['POST'])
def api_device_add():
    d = _body()
    return _api(memory.register_device(
        d.get('name'), d.get('topic'), d.get('description', ''), d.get('writable', True),
        d.get('allowed'), d.get('aliases'), d.get('kind', 'sensor'), bool(d.get('overwrite')),
        d.get('patterns'), d.get('hint', '')))


@app.route('/api/devices/<name>', methods=['PATCH'])
def api_device_update(name):
    d = _body()
    fields = {k: d[k] for k in ('topic', 'description', 'writable', 'allowed', 'aliases', 'kind', 'patterns', 'hint') if k in d}
    return _api(memory.update_device(name, **fields))


@app.route('/api/devices/<name>', methods=['DELETE'])
def api_device_delete(name):
    return _api(memory.remove_device(name))


@app.route('/api/devices/<name>/state', methods=['POST'])
def api_device_state(name):
    """Правка запомненного состояния. На само устройство ничего не уходит."""
    d = _body()
    if 'leds' in d:
        return _api(memory.set_state(name, d['leds']))
    return _api(memory.set_state(name, d.get('value', '')))


@app.route('/api/devices/<name>/send', methods=['POST'])
def api_device_send(name):
    """Реальная отправка команды устройству (с той же проверкой допустимых значений, что у агента)."""
    res = mqtt_bridge.send_command(name, _body().get('payload', ''))
    return _api(res)


@app.route('/api/notes', methods=['POST'])
def api_note_add():
    return _api(memory.add_note(_body().get('text')))


@app.route('/api/notes/<int:note_id>', methods=['DELETE'])
def api_note_delete(note_id):
    return _api(memory.remove_note(note_id=note_id))


@app.route('/api/config', methods=['POST'])
def api_config_set():
    d = _body()
    return _api(memory.set_config(d.get('key'), d.get('value')))

@app.route('/alerts', methods=['GET'])
def alerts():
    """Страница опрашивает это, пока бот молчит: если таймер на ESP32 закончился, озвучиваем это."""
    if _busy.locked():
        return jsonify({'status': 'none'})
    items = mqtt_bridge.pop_alerts()
    if not items:
        return jsonify({'status': 'none'})
    texts = []
    for a in items:
        t = a.get('text') or "Таймер закончился."
        if t not in texts:
            texts.append(t)
    text = " ".join(texts[:3])[:400]
    try:
        return jsonify({'status': 'alert', 'ai_text': text, 'audio': generate_audio(text)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/timer', methods=['GET'])
def api_timer():
    """Состояние таймера и моторчика для конфигуратора (с ESP32, без голоса)."""
    return jsonify({'timer': mqtt_bridge.timer_status(2), 'servo': mqtt_bridge.servo_status(2)})


@app.route('/keys/status', methods=['GET'])
def keys_status():
    return jsonify({'groq': client.status(), 'elevenlabs': eleven.status()})

@app.route('/mqtt/status', methods=['GET'])
def mqtt_status():
    return jsonify(mqtt_bridge.device_status())

if __name__ == '__main__':
    app.run(debug=True, port=5000)
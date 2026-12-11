import os
import re
import threading
import time

from groq import Groq


def split_env(name):
    raw = os.getenv(name) or ""
    return [k.strip() for k in re.split(r"[,;\n]+", raw) if k.strip()]


def retry_seconds(text, default=60.0):
    m = re.search(r"try again in ([0-9hms.]+)", text or "")
    if not m:
        return default
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", m.group(1)):
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total or default


def _clamp(seconds):
    return min(max(seconds, 1.0), 6 * 3600.0)


class KeyPool:
    def __init__(self, name, keys):
        self.name = name
        self.keys = list(keys)
        self.until = [0.0] * len(self.keys)
        self.cur = 0
        self.lock = threading.Lock()

    def __len__(self):
        return len(self.keys)

    def _pick(self, tried):
        now = time.time()
        n = len(self.keys)
        with self.lock:
            for i in range(n):
                idx = (self.cur + i) % n
                if idx not in tried and self.until[idx] <= now:
                    self.cur = idx
                    return idx
            if not tried:
                idx = min(range(n), key=lambda j: self.until[j])
                self.cur = idx
                return idx
        return None

    def bench(self, idx, seconds, why):
        seconds = _clamp(seconds)
        with self.lock:
            self.until[idx] = time.time() + seconds
            if self.cur == idx:
                self.cur = (idx + 1) % len(self.keys)
            nxt = self.cur + 1
        print(f"[keys] {self.name} #{idx + 1} из {len(self.keys)}: пауза {int(seconds)} с ({why}), дальше ключ #{nxt}", flush=True)

    def run(self, fn, classify):
        tried = set()
        last = None
        while True:
            idx = self._pick(tried)
            if idx is None:
                break
            tried.add(idx)
            try:
                return fn(idx, self.keys[idx])
            except Exception as exc:
                verdict = classify(exc)
                if verdict is None:
                    raise
                self.bench(idx, verdict[0], verdict[1])
                last = exc
        if last is not None:
            raise last
        raise RuntimeError(f"{self.name}: нет ключей")

    def status(self):
        now = time.time()
        with self.lock:
            return [{"n": i + 1, "paused_s": max(0, int(u - now)), "current": i == self.cur}
                    for i, u in enumerate(self.until)]


def _groq_verdict(exc):
    code = getattr(exc, "status_code", None)
    if code == 429:
        return retry_seconds(str(exc), 60.0), "лимит"
    if code in (401, 403):
        return 3600.0, "ключ отклонён"
    return None


class GroqPool:
    def __init__(self, keys):
        self.pool = KeyPool("Groq", keys)
        self.clients = {}

    def _client(self, idx, key):
        c = self.clients.get(idx)
        if c is None:
            c = Groq(api_key=key, max_retries=0)
            self.clients[idx] = c
        return c

    def call(self, fn):
        return self.pool.run(lambda i, k: fn(self._client(i, k)), _groq_verdict)

    def status(self):
        return self.pool.status()


class TTSError(Exception):
    def __init__(self, status, text):
        super().__init__(f"Ошибка TTS: {text}")
        self.status_code = status
        self.text = text


def _eleven_verdict(exc):
    if not isinstance(exc, TTSError):
        return None
    if "paid_plan_required" in exc.text:
        return None
    if exc.status_code == 429:
        return retry_seconds(exc.text, 20.0), "лимит"
    if exc.status_code in (401, 402, 403):
        return 3600.0, "квота или ключ"
    return None


class ElevenPool:
    def __init__(self, keys, voices):
        self.pool = KeyPool("ElevenLabs", keys)
        self.voices = voices

    def voice_for(self, idx):
        return self.voices[idx] if idx < len(self.voices) else self.voices[0]

    def call(self, fn):
        return self.pool.run(lambda i, k: fn(k, self.voice_for(i)), _eleven_verdict)

    def status(self):
        return self.pool.status()

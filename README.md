# Voice-Controlled ESP32 with an LLM Agent

Talk to your IoT stand. Say "turn on the green and yellow lamps", "set a timer for two minutes, then open the motor", or "show hello on the screen", and an AI agent does it on a real (or simulated) **ESP32** over **MQTT**. It answers you out loud.

Works in **Russian and English**.

## Demo video

[![Smart project on ESP32 from scratch](https://img.youtube.com/vi/FF1OuCUhaYw/maxresdefault.jpg)](https://www.youtube.com/watch?v=FF1OuCUhaYw)

Watch it here: https://www.youtube.com/watch?v=FF1OuCUhaYw

---

## Try it in 1 minute (nothing to install)

The server is already deployed, so you only need a browser:

1. Open **https://voice-mqtt-controller.onrender.com/**
   The free hosting **sleeps when idle**, so the first load can take **30 to 60 seconds**. Just wait.
2. Click **Start** (the button is labelled "Начать").
3. Allow the **microphone** in the browser.
4. **Press and hold** the talk button, say a command, **release**. The agent thinks, acts, and answers with voice.

Try: "what can you do?", "turn on the red lamp", "beep", "set a timer for 30 seconds".

> Without an ESP32 running, the AI still answers, but devices will report as offline. To see the hardware react, start the ESP32 simulator first (see [Run the ESP32 firmware](#2-run-the-esp32-firmware-wokwi-simulator-or-real-board)).

There is also an **Android app** for the same server: https://github.com/ttpu/voice-apk

---

## How it works

```
 You (voice)
     |
     v
 Browser page / Android app
     |  POST /process  (recorded audio)
     v
 Flask server (voice-main, hosted on Render)
     |-- Groq Whisper ........ speech -> text
     |-- Groq LLM agent ...... understands, plans, calls tools
     |-- ElevenLabs .......... text -> spoken answer
     |
     |  MQTT publish / subscribe
     v
 MQTT broker  <---------------------------->  ESP32 (Wokwi or real board)
                                               LEDs, LCD, servo, buzzer,
                                               timer, button
```

1. You hold the button and speak. The page records audio while you hold.
2. On release the audio goes to the server. Whisper turns it into text. Noise and "hallucinated" phrases are filtered out.
3. The **agent** (LLM `gpt-oss-120b` on Groq) decides what to do and calls tools: send a command to a device, read a topic, scan the broker, run a multi-step plan.
4. The command is published to the MQTT broker. The ESP32 is subscribed to its topics and acts.
5. ElevenLabs speaks the answer back. When the ESP32 timer finishes, the page also announces it by itself.

### What is in this repository

| Folder / file | What it is |
|---|---|
| [`voice-main/`](voice-main) | The **server**: Flask app, agent, planner, MQTT bridge, web UI. |
| [`IoT25-Lab1_T/`](IoT25-Lab1_T) | The **ESP32 firmware** (PlatformIO, Arduino framework) and the Wokwi simulator project. |
| `Voice-Controlled ESP32 with an LLM Agent.pptx` | Presentation about the project. |

---

## What you can say

- **Lamps**: "turn on green and yellow", "leave only red", "friend's lamps"
- **LCD screen**: "show hello on the screen" (Cyrillic is shown transliterated, because the LCD has no Cyrillic font)
- **Timer**: "set a timer for two minutes", "pause", "add a minute", "how much is left". When it ends, the ESP32 beeps and the voice tells you
- **Servo motor**: "open the motor for 5 seconds", "turn to 45", "sweep", "slower"
- **Buzzer**: "beep", "siren", "quiet"
- **Chains**: "in 30 seconds open the motor", "open the door for 10 seconds, then siren and blink the lamps" (the agent builds a multi-step plan)
- **Broker tools**: scan active topics, read a topic, publish to a topic
- **Memory**: devices, topics and last states are remembered. "Remember this as *alarm*" saves a plan, "run alarm" starts it
- **Event rules**: "when the button is pressed, run alarm"

Sending to topics that are not registered (someone else's) happens **only after you explicitly say "yes"**.

---

## Run it yourself

You have two parts. Part 1 (server) is needed for the voice. Part 2 (ESP32) is needed to see devices react.

### 1. Run the server locally

**You need:** Python 3.10+ and three kinds of credentials:

| Variable | Where to get it |
|---|---|
| `GROQ_API_KEY` | Free key from https://console.groq.com (speech-to-text and the LLM) |
| `ELEVENLABS_API_KEY` | Key from https://elevenlabs.io (text-to-speech) |
| `VOICE_ID` | The ID of an ElevenLabs voice. Some library voices require a paid plan, so if you get a "paid plan required" error, pick a different voice |
| `MQTT_BROKER`, `MQTT_PORT`, `MQTT_USERNAME`, `MQTT_PASSWORD` | The course MQTT broker. The same values are defined at the top of `IoT25-Lab1_T/src/mqtt_lab.cpp` |

**Steps (Windows PowerShell; on macOS/Linux use `source venv/bin/activate` and `cp`):**

```powershell
git clone https://github.com/ttpu/voice-mqtt-controller.git
cd voice-mqtt-controller\voice-main

python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt

copy .env.example .env
# open .env in a text editor and fill in the values (see the table above)

python app.py
```

Open **http://127.0.0.1:5000**, click **Start**, allow the microphone, hold the button and talk.

Tips:
- `GROQ_API_KEY` and `ELEVENLABS_API_KEY` can each be a **comma-separated list**. When one key hits its limit the server automatically switches to the next. Check status at `/keys/status`.
- The MQTT connection starts when the page loads the greeting (`/greet`), so open the page once after starting the server.
- Never commit `.env`. It is already in `.gitignore`.

### 2. Run the ESP32 firmware (Wokwi simulator or real board)

The firmware lives in `IoT25-Lab1_T/`. By default it is configured for the **Wokwi simulator** (a virtual ESP32 in VS Code), so no hardware is required.

**You need:** [VS Code](https://code.visualstudio.com/) with the **PlatformIO IDE** extension and the **Wokwi Simulator** extension (Wokwi asks you to sign in for a free license on first start).

**Steps:**

1. Open the folder `IoT25-Lab1_T` in VS Code.
2. Build the firmware: click the PlatformIO **Build** (check mark) button, or run `pio run`.
   The build script (`scripts/copy_fw.py`) copies the result to `.pio/build/wokwi/`, which is where `wokwi.toml` expects it.
3. Press **F1**, run **Wokwi: Start Simulator**.
4. The virtual board connects to Wi-Fi (`Wokwi-GUEST`) and the MQTT broker. The LCD shows "MQTT connected".
5. Go back to the voice page and talk. The virtual LEDs, LCD, servo and buzzer react.

**Using a real ESP32 instead:** edit the constants at the top of `src/mqtt_lab.cpp` (`ssid`, `password`, remove the Wokwi `wifi_channel`, and `my_surname`), wire the parts as in the pin table below, and upload with PlatformIO (**Upload** button).

**Hardware / pins** (ESP32 DevKit):

| Part | Pin |
|---|---|
| Red / Green / Blue / Yellow LED | GPIO 26 / 27 / 14 / 12 |
| Push button | GPIO 25 |
| LCD 1602 (I2C): SDA / SCL | GPIO 21 / 22 |
| Servo ("motor") | GPIO 5 |
| Buzzer | GPIO 32 |

### 3. Deploy your own copy to Render (optional)

1. Push this repo to GitHub and create a **Web Service** on https://render.com from it.
2. Set **Root Directory** to `voice-main`.
3. Build command: `pip install -r requirements.txt`
4. Start command: `gunicorn app:app --workers 1 --threads 4 --timeout 120`
   (one worker, because the MQTT connection and device memory live inside the process.)
5. Add the environment variables from the table above in Render's **Environment** tab.

---

## Run it with Claude (AI-assisted setup)

Open **Claude Code** (or any Claude with terminal access) in an empty folder and paste:

```
Clone https://github.com/ttpu/voice-mqtt-controller.git and read README.md.
Help me run the voice server locally: create a virtual environment, install
voice-main/requirements.txt, create voice-main/.env from .env.example and
tell me exactly which keys I still need to fill in and where to get them.
Then start the server and tell me which URL to open. Do not print or commit
my secrets.
```

To also run the ESP32 simulator, add:

```
Then help me run the firmware in IoT25-Lab1_T with PlatformIO and the Wokwi
simulator in VS Code, and fix any build errors.
```

---

## MQTT topics

Everything is under the prefix `ttpu/<my_surname>/`. In this project `my_surname = bahodir`. The ESP32 **subscribes** to commands and **publishes** states.

| Topic | Direction | Payloads |
|---|---|---|
| `ttpu/bahodir/led` | to ESP32 | `redon`, `redoff`, `greenon`, `greenoff`, `blueon`, `blueoff`, `yellowon`, `yellowoff`, `allon`, `alloff` |
| `ttpu/bahodir/lcd` | to ESP32 | any text (scrolls on line 1) |
| `ttpu/bahodir/timer` | to ESP32 | `start <time> [beep\|open\|close\|leds\|none]`, `add <time>`, `pause`, `resume`, `stop`, `status`. Time: `30`, `90s`, `5m`, `1m30`, `1:30` |
| `ttpu/bahodir/timer/state` | from ESP32 | `state=running left=85 total=120 then=open` |
| `ttpu/bahodir/servo` | to ESP32 | `open [sec]`, `close`, `center`, `angle <0-180>`, `sweep`, `stop`, `speed fast\|normal\|slow`, `status` |
| `ttpu/bahodir/servo/state` | from ESP32 | `angle=90 target=90 mode=idle` |
| `ttpu/bahodir/buzzer` | to ESP32 | `beep [N]`, `alarm`, `off` |
| `ttpu/bahodir/button` | from ESP32 | `button pressed` / `not pressed` |
| `time/now` | to ESP32 | clock text, shown on LCD line 2 when the timer is idle |

Pressing the physical button also sends a color command to a classmate's lamp topic (`ttpu/<friend_surname>/led`), cycling through the colors.

## Server endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Web page (voice UI) |
| `GET` | `/greet` | Spoken greeting; also starts the MQTT connection |
| `POST` | `/process` | Upload audio (field `audio`). Returns recognized text, AI answer and spoken reply (base64 audio) |
| `GET` | `/alerts` | Spoken alert when a device event happens (for example, timer finished) |
| `GET` | `/mqtt/status` | Device states and broker connection |
| `GET` | `/memory` | What the agent remembers |
| `GET` | `/keys/status` | API key pool status (no secrets) |
| `GET` | `/api/state`, `/api/timer` | State for the visual configurator |

The **visual configurator** (devices, topics, notes, settings) opens on the web page with **Alt + P**.

---

## Project structure

```
voice-mqtt-controller/
  voice-main/
    app.py            Flask routes, speech-to-text, text-to-speech
    agent.py          LLM agent and its tools
    planner.py        multi-step plans (do / wait / until / say / repeat / parallel)
    mqtt_bridge.py    persistent MQTT connection, publish with validation
    memory.py         devices, topics, states, saved plans (memory.json)
    keys.py           multi-key pools with automatic failover
    templates/        index.html (voice UI), configurator.html
    requirements.txt  Python dependencies
    .env.example      template for your secrets
  IoT25-Lab1_T/
    src/mqtt_lab.cpp  ESP32 firmware
    platformio.ini    PlatformIO config (board esp32dev)
    wokwi.toml        Wokwi simulator config
    diagram.json      virtual wiring for Wokwi
```

---

## Troubleshooting

| Problem | What to do |
|---|---|
| The hosted site does not load or is very slow | It was asleep. Wait up to a minute and reload. |
| `RuntimeError: Не найдены переменные окружения` on start | `.env` is missing or a key is empty. Fill `GROQ_API_KEY`, `ELEVENLABS_API_KEY` and `VOICE_ID`. |
| Browser cannot use the microphone | Allow it in the address bar. Use `http://127.0.0.1:5000` (localhost) or an `https://` address. Plain `http://` on another IP is blocked by browsers. |
| The AI answers, but devices do nothing | The ESP32 is not running. Start the Wokwi simulation (or power the board) and check that `MQTT_*` values match the firmware. |
| "No connection to MQTT broker" / broker error | Check `MQTT_BROKER`, `MQTT_PORT`, `MQTT_USERNAME`, `MQTT_PASSWORD` in `.env`. |
| Error mentioning a paid plan in text-to-speech | The chosen ElevenLabs voice needs a paid plan. Use another `VOICE_ID`. |
| "limit" / pause messages about keys in the server log | A key hit its rate limit. Add more keys separated by commas. |
| It reacts to background noise | The page is hold-to-talk. Release the button when you stop speaking and speak close to the microphone. |
| Wokwi does not start | Run **Build** first so `.pio/build/wokwi/firmware.elf` exists, and make sure you are signed in to Wokwi in VS Code. |
| LCD shows `?` instead of letters | The LCD has no Cyrillic font. Cyrillic is transliterated, and emoji or other symbols become `?`. |

---

## Related

- Android client for this server: https://github.com/ttpu/voice-apk
- Demo video: https://www.youtube.com/watch?v=FF1OuCUhaYw

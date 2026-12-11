#include "Arduino.h"
#include "WiFi.h"
#include "WiFiClient.h"
#include "PubSubClient.h"
#include <Wire.h>
#include <hd44780.h>
#include <hd44780ioClass/hd44780_I2Cexp.h>
#include <ESP32Servo.h>

// Wokwi: виртуальная открытая точка без пароля, канал 6 (так подключается быстрее).
// Для реального железа верни свою сеть (например "A56") и пароль.
// const char* ssid = "iPhone";
// const char* password = "12345678";
const char* ssid = "Wokwi-GUEST";
const char* password = "";
const int wifi_channel = 6;

const char* mqtt_server = "turin.iotserver.uz";
const int mqtt_port = 2890;

const char* mqtt_user = "userTTPU";
const char* mqtt_pass = "mqttpass";

const char* my_surname = "bahodir";
const char* friend_surname = "Qayumjonov";

const int BUTTON_PIN = 25;
const int LED_RED_PIN = 26;
const int LED_GREEN_PIN = 27;
const int LED_BLUE_PIN = 14;
const int LED_YELLOW_PIN = 12;

WiFiClient espClient;
PubSubClient mqttclient(espClient);

unsigned long lastReconnectAttempt = 0;
unsigned long lastButtonEventTime = 0;
int lastButtonState = LOW;
int count_led = 0;

// ---------------------------------------------------------------- LCD 1602 по I2C
const int LCD_SDA_PIN = 21;
const int LCD_SCL_PIN = 22;
const int LCD_COLS = 16;
const int LCD_ROWS = 2;
const unsigned long LCD_SCROLL_MS = 300;  // скорость бегущей строки: меньше = быстрее
const unsigned int LCD_MAX_TEXT = 200;    // символов после транслитерации (буфер MQTT 1024 байта)

hd44780_I2Cexp lcd;
bool lcdOk = false;
String lcdText = " ";          // что бежит по первой строке (с хвостом из пробелов для разрыва)
int lcdPos = 0;
unsigned long lcdLastScroll = 0;

// Кириллица в ПЗУ экрана HD44780 отсутствует, поэтому пишем её транслитом.
static const char* const CYR[32] = {
  "A","B","V","G","D","E","Zh","Z","I","Y","K","L","M","N","O","P",
  "R","S","T","U","F","Kh","Ts","Ch","Sh","Shch","","Y","","E","Yu","Ya"
};

String lcdSafe(const String& in)
{
  String out;
  for (unsigned int i = 0; i < in.length(); i++) {
    uint8_t c = (uint8_t)in[i];
    if (c >= 0x20 && c <= 0x7E) {
      out += (char)c;
    }
    else if ((c == 0xD0 || c == 0xD1) && i + 1 < in.length()) {
      uint8_t d = (uint8_t)in[++i];
      int idx = -1;
      bool upper = false;
      if (c == 0xD0 && d == 0x81) { out += "E"; continue; }   // Ё
      if (c == 0xD1 && d == 0x91) { out += "e"; continue; }   // ё
      if (c == 0xD0 && d >= 0x90 && d <= 0xAF) { idx = d - 0x90; upper = true; }
      else if (c == 0xD0 && d >= 0xB0 && d <= 0xBF) { idx = d - 0xB0; }
      else if (c == 0xD1 && d >= 0x80 && d <= 0x8F) { idx = d - 0x80 + 16; }
      if (idx >= 0) {
        String s = CYR[idx];
        if (!upper && s.length() > 0) s.setCharAt(0, s[0] | 0x20);
        out += s;
      } else {
        out += '?';
      }
    }
    else if (c == '\n' || c == '\r' || c == '\t') {
      out += ' ';
    }
    else if (c >= 0xC0) {
      out += '?';  // другой многобайтовый символ (эмодзи и т.п.), хвостовые байты пропускаем
    }
  }
  return out;
}

void lcdSetText(const String& raw)
{
  String t = lcdSafe(raw);
  t.trim();
  if (t.length() > LCD_MAX_TEXT) t = t.substring(0, LCD_MAX_TEXT);
  if (t.length() == 0) t = " ";
  while ((int)t.length() < LCD_COLS) t += ' ';  // короткий текст тоже «бежит»
  t += "   ";                                    // разрыв между кругами
  lcdText = t;
  lcdPos = 0;
  lcdLastScroll = 0;  // перерисовать сразу
}

void lcdTick()
{
  if (!lcdOk) return;
  unsigned long now = millis();
  if (lcdLastScroll != 0 && now - lcdLastScroll < LCD_SCROLL_MS) return;
  lcdLastScroll = now ? now : 1;

  int n = lcdText.length();
  char row[LCD_COLS + 1];
  for (int i = 0; i < LCD_COLS; i++) row[i] = lcdText[(lcdPos + i) % n];
  row[LCD_COLS] = 0;
  lcd.setCursor(0, 0);
  lcd.print(row);
  lcdPos = (lcdPos + 1) % n;
}

void lcdLine2(const String& s)
{
  if (!lcdOk) return;
  String t = lcdSafe(s);
  while ((int)t.length() < LCD_COLS) t += ' ';
  lcd.setCursor(0, 1);
  lcd.print(t.substring(0, LCD_COLS));
}

// ================================================================= ЗУММЕР / СЕРВО (МОТОРЧИК) / ТАЙМЕР
// Топики (всё в пространстве ttpu/<my_surname>/):
//   timer         <- start <время> [open|close|beep|leds|none], add <время>, pause, resume, stop, status
//   timer/state   -> state=running left=85 total=120 then=open
//   servo         <- open [сек], close, center, angle <0-180>, sweep, stop, speed fast|normal|slow, status
//   servo/state   -> angle=90 target=90 mode=idle
//   buzzer        <- beep [N], alarm, off
// Время: 30, 90s, 5m, 1m30, 1:30 (максимум сутки).
#if __has_include("esp_arduino_version.h")
#include "esp_arduino_version.h"
#endif
#ifndef ESP_ARDUINO_VERSION_MAJOR
#define ESP_ARDUINO_VERSION_MAJOR 2
#endif

const int SERVO_PIN = 5;
const int BUZZER_PIN = 32;
const int SERVO_CLOSED_ANGLE = 0;    // «закрыто»: поправь под свой механизм
const int SERVO_OPEN_ANGLE = 90;     // «открыто»
const int BUZZ_CH = 7;               // LEDC-канал зуммера (нужен только ядру Arduino 2.x)
const long TIMER_MAX_SEC = 86400;

String topicOf(const char* suffix)
{
  return "ttpu/" + String(my_surname) + "/" + suffix;
}

// Отрывает первое слово от строки: takeWord("start 30 open") -> "start", строка станет "30 open".
String takeWord(String& s)
{
  s.trim();
  int sp = s.indexOf(' ');
  String w;
  if (sp < 0) { w = s; s = ""; }
  else { w = s.substring(0, sp); s = s.substring(sp + 1); s.trim(); }
  return w;
}

// ---------------------------------------------------------------- зуммер (без блокировок)
int beepCount = 0;
bool beepOn = false;
unsigned int beepFreq = 2000;
unsigned long beepNext = 0;

void buzzerInit()
{
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcAttach(BUZZER_PIN, 2000, 8);
#else
  ledcSetup(BUZZ_CH, 2000, 8);
  ledcAttachPin(BUZZER_PIN, BUZZ_CH);
#endif
}

void buzzerTone(unsigned int freq)
{
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcWriteTone(BUZZER_PIN, freq);
#else
  ledcWriteTone(BUZZ_CH, freq);
#endif
}

void beepStart(int n, unsigned int freq)
{
  buzzerTone(0);
  beepCount = n;
  beepFreq = freq;
  beepOn = false;
  beepNext = millis();
}

void buzzerOff()
{
  beepCount = 0;
  beepOn = false;
  buzzerTone(0);
}

void buzzerTick()
{
  if (!beepOn && beepCount <= 0) return;
  unsigned long now = millis();
  if ((long)(now - beepNext) < 0) return;
  if (beepOn) {
    buzzerTone(0);
    beepOn = false;
    beepCount--;
    beepNext = now + 150;
  }
  else if (beepCount > 0) {
    buzzerTone(beepFreq);
    beepOn = true;
    beepNext = now + 200;
  }
}

void buzzerCommand(String m)
{
  m.trim();
  m.toLowerCase();
  String cmd = takeWord(m);
  if (cmd == "beep") {
    int n = m.length() ? m.toInt() : 1;
    beepStart(constrain(n, 1, 20), 2000);
  }
  else if (cmd == "alarm") beepStart(15, 2600);
  else if (cmd == "off" || cmd == "stop") buzzerOff();
  else Serial.println("Unknown buzzer command");
}

// ---------------------------------------------------------------- сервопривод (плавное движение)
Servo servo;
int servoAngle = SERVO_CLOSED_ANGLE;
int servoTarget = SERVO_CLOSED_ANGLE;
unsigned long servoStepMs = 12;      // пауза между градусами: меньше = быстрее
unsigned long servoLastStep = 0;
bool servoSweep = false;
bool servoCloseArmed = false;        // open <сек>: сам закроется через указанное время
unsigned long servoCloseAt = 0;

void publishServoState()
{
  if (!mqttclient.connected()) return;
  String s = "angle=" + String(servoAngle) + " target=" + String(servoTarget);
  s += servoSweep ? " mode=sweep" : (servoAngle == servoTarget ? " mode=idle" : " mode=moving");
  mqttclient.publish(topicOf("servo/state").c_str(), s.c_str());
}

void servoInit()
{
  ESP32PWM::allocateTimer(0);
  ESP32PWM::allocateTimer(1);
  servo.setPeriodHertz(50);
  servo.attach(SERVO_PIN, 500, 2400);
  servo.write(servoAngle);
}

void servoGoto(int a)
{
  servoSweep = false;
  servoCloseArmed = false;
  servoTarget = constrain(a, 0, 180);
  publishServoState();
}

void servoTick()
{
  unsigned long now = millis();
  if (servoCloseArmed && (long)(now - servoCloseAt) >= 0) {
    servoGoto(SERVO_CLOSED_ANGLE);
  }
  if (now - servoLastStep < servoStepMs) return;
  servoLastStep = now;
  if (servoSweep && servoAngle == servoTarget) {
    servoTarget = (servoAngle >= 180) ? 0 : 180;
  }
  if (servoAngle != servoTarget) {
    servoAngle += (servoTarget > servoAngle) ? 1 : -1;
    servo.write(servoAngle);
    if (servoAngle == servoTarget && !servoSweep) publishServoState();
  }
}

void servoCommand(String m)
{
  m.trim();
  m.toLowerCase();
  m.replace(':', ' ');
  String cmd = takeWord(m);
  String arg = m;
  if (cmd == "angle" || cmd == "set" || cmd == "goto") {
    if (arg.length() && isDigit(arg[0])) servoGoto(arg.toInt());
    else Serial.println("servo angle: need 0-180");
  }
  else if (cmd == "open") {
    servoGoto(SERVO_OPEN_ANGLE);
    if (arg.length() && isDigit(arg[0])) {
      servoCloseAt = millis() + (unsigned long)constrain(arg.toInt(), 1, 3600) * 1000UL;
      servoCloseArmed = true;
    }
  }
  else if (cmd == "close") servoGoto(SERVO_CLOSED_ANGLE);
  else if (cmd == "center") servoGoto(90);
  else if (cmd == "sweep") { servoSweep = true; servoCloseArmed = false; publishServoState(); }
  else if (cmd == "stop") { servoSweep = false; servoCloseArmed = false; servoTarget = servoAngle; publishServoState(); }
  else if (cmd == "speed") {
    if (arg == "fast") servoStepMs = 4;
    else if (arg == "slow") servoStepMs = 30;
    else servoStepMs = 12;
  }
  else if (cmd == "status") publishServoState();
  else Serial.println("Unknown servo command");
}

// ---------------------------------------------------------------- таймер
enum TimerState { T_IDLE = 0, T_RUN = 1, T_PAUSE = 2, T_DONE = 3 };
const char* const TIMER_NAMES[] = { "idle", "running", "paused", "done" };

TimerState tState = T_IDLE;
unsigned long tEnd = 0;        // millis() конца, пока идёт отсчёт
unsigned long tRemainMs = 0;   // сколько осталось на паузе
unsigned long tTotalMs = 0;
String tThen = "beep";         // что сделать по окончании: beep, open, close, leds, none (через +)
unsigned long tLastPub = 0;
long lastShownSec = -1;

// "30", "90s", "5m", "1m30", "1h", "1:30" -> секунды; -1 если не разобрать
long parseDuration(String s)
{
  s.trim();
  s.toLowerCase();
  if (s.length() == 0) return -1;
  int colon = s.indexOf(':');
  if (colon > 0) {
    return s.substring(0, colon).toInt() * 60L + s.substring(colon + 1).toInt();
  }
  long total = 0, cur = 0;
  bool have = false;
  for (unsigned int i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c >= '0' && c <= '9') { cur = cur * 10 + (c - '0'); have = true; }
    else if (!have) return -1;
    else if (c == 'h') { total += cur * 3600; cur = 0; have = false; }
    else if (c == 'm') { total += cur * 60; cur = 0; have = false; }
    else if (c == 's') { total += cur; cur = 0; have = false; }
    else return -1;
  }
  if (have) total += cur;
  return total;
}

String fmtTime(long sec)
{
  char b[16];
  if (sec >= 3600) snprintf(b, sizeof(b), "%ld:%02ld:%02ld", sec / 3600, (sec / 60) % 60, sec % 60);
  else snprintf(b, sizeof(b), "%02ld:%02ld", sec / 60, sec % 60);
  return String(b);
}

long timerLeftSec()
{
  if (tState == T_RUN) {
    long ms = (long)(tEnd - millis());
    return ms <= 0 ? 0 : (ms + 999) / 1000;
  }
  if (tState == T_PAUSE) return (long)((tRemainMs + 999) / 1000);
  return 0;
}

void publishTimerState(const char* extra = "")
{
  tLastPub = millis();
  if (!mqttclient.connected()) return;
  String s = "state=" + String(TIMER_NAMES[tState]) + " left=" + String(timerLeftSec()) +
             " total=" + String(tTotalMs / 1000) + " then=" + tThen;
  if (extra[0]) s += String(" ") + extra;
  mqttclient.publish(topicOf("timer/state").c_str(), s.c_str());
}

void timerShow()
{
  if (tState == T_RUN) lcdLine2("T " + fmtTime(timerLeftSec()) + " RUN");
  else if (tState == T_PAUSE) lcdLine2("T " + fmtTime(timerLeftSec()) + " PAUSE");
  else if (tState == T_DONE) lcdLine2("TIMER DONE");
}

void timerFinished()
{
  Serial.println("Timer finished, then=" + tThen);
  if (tThen.indexOf("none") < 0) {
    if (tThen.indexOf("open") >= 0) servoGoto(SERVO_OPEN_ANGLE);
    if (tThen.indexOf("close") >= 0) servoGoto(SERVO_CLOSED_ANGLE);
    if (tThen.indexOf("leds") >= 0) {
      digitalWrite(LED_RED_PIN, HIGH);
      digitalWrite(LED_GREEN_PIN, HIGH);
      digitalWrite(LED_BLUE_PIN, HIGH);
      digitalWrite(LED_YELLOW_PIN, HIGH);
    }
    if (tThen.indexOf("beep") >= 0) beepStart(5, 2400);
  }
  lcdSetText("Timer done!");
  timerShow();
}

void timerCommand(String m)
{
  m.trim();
  m.toLowerCase();
  String cmd = takeWord(m);

  if (cmd == "start") {
    String dur = takeWord(m);
    long sec = parseDuration(dur);
    if (sec <= 0 || sec > TIMER_MAX_SEC) {
      publishTimerState("error=bad_duration");
      return;
    }
    m.replace(' ', '+');
    tThen = m.length() ? m : String("beep");
    tTotalMs = (unsigned long)sec * 1000UL;
    tEnd = millis() + tTotalMs;
    tState = T_RUN;
    lastShownSec = -1;
    beepStart(1, 1800);   // короткий писк: таймер принят
    publishTimerState();
  }
  else if (cmd == "add") {
    long sec = parseDuration(takeWord(m));
    if (sec <= 0 || (tState != T_RUN && tState != T_PAUSE)) {
      publishTimerState("error=cannot_add");
      return;
    }
    unsigned long ms = (unsigned long)sec * 1000UL;
    if (tState == T_RUN) tEnd += ms; else tRemainMs += ms;
    tTotalMs += ms;
    lastShownSec = -1;
    publishTimerState();
  }
  else if (cmd == "pause") {
    if (tState == T_RUN) {
      tRemainMs = (long)(tEnd - millis()) > 0 ? (unsigned long)(tEnd - millis()) : 0;
      tState = T_PAUSE;
      timerShow();
    }
    publishTimerState();
  }
  else if (cmd == "resume") {
    if (tState == T_PAUSE) {
      tEnd = millis() + tRemainMs;
      tState = T_RUN;
      lastShownSec = -1;
    }
    publishTimerState();
  }
  else if (cmd == "stop" || cmd == "cancel" || cmd == "reset") {
    tState = T_IDLE;
    tRemainMs = 0;
    tTotalMs = 0;
    buzzerOff();
    lcdLine2("Timer stopped");
    publishTimerState();
  }
  else if (cmd == "status") publishTimerState();
  else Serial.println("Unknown timer command");
}

void timerTick()
{
  if (tState != T_RUN) return;
  unsigned long now = millis();
  if ((long)(tEnd - now) <= 0) {
    tState = T_DONE;
    tRemainMs = 0;
    timerFinished();
    publishTimerState();
    return;
  }
  long sec = timerLeftSec();
  if (sec != lastShownSec) {
    lastShownSec = sec;
    timerShow();
  }
  if (now - tLastPub >= 5000) publishTimerState();
}

void callback(char* topic_raw, byte* payload, unsigned int length)
{
  // PubSubClient хранит topic и payload в одном буфере с исходящими публикациями,
  // а мы публикуем состояние прямо из обработчика: копируем всё заранее.
  String topic_copy = String(topic_raw);
  const char* topic = topic_copy.c_str();
  String message = "";
  for (unsigned int i = 0; i < length; i++) {
    message += (char)payload[i];
  }

  Serial.print("Message arrived [");
  Serial.print(topic);
  Serial.print("] ");
  Serial.println(message);

  String timeTopic = "time/now";
  if (String(topic) == timeTopic) {
    Serial.print("Current Time received: ");
    Serial.println(message);
    if (message.length() >= 8) {
      if (tState == T_IDLE) lcdLine2("Time " + message.substring(message.length() - 8));
    }
  }

  String lcdTopic = "ttpu/" + String(my_surname) + "/lcd";
  if (String(topic) == lcdTopic) {
    Serial.print("LCD text: ");
    Serial.println(lcdSafe(message));
    lcdSetText(message);
  }

  String buttonTopic = "ttpu/" + String(my_surname) + "/button";
  if (String(topic) == buttonTopic) {
    Serial.print("Remote button state received: ");
    Serial.println(message);
  }

  if (topic_copy == topicOf("timer")) timerCommand(message);
  if (topic_copy == topicOf("servo")) servoCommand(message);
  if (topic_copy == topicOf("buzzer")) buzzerCommand(message);

  String ledTopic = "ttpu/" + String(my_surname) + "/led";
  if (String(topic) == ledTopic)
  {
    // Отдельное управление каждым светодиодом (не трогает остальные)
    if (message == "redon") {
      digitalWrite(LED_RED_PIN, HIGH);
      Serial.println("Red LED ON");
    }
    else if (message == "redoff") {
      digitalWrite(LED_RED_PIN, LOW);
      Serial.println("Red LED OFF");
    }
    else if (message == "greenon") {
      digitalWrite(LED_GREEN_PIN, HIGH);
      Serial.println("Green LED ON");
    }
    else if (message == "greenoff") {
      digitalWrite(LED_GREEN_PIN, LOW);
      Serial.println("Green LED OFF");
    }
    else if (message == "blueon") {
      digitalWrite(LED_BLUE_PIN, HIGH);
      Serial.println("Blue LED ON");
    }
    else if (message == "blueoff") {
      digitalWrite(LED_BLUE_PIN, LOW);
      Serial.println("Blue LED OFF");
    }
    else if (message == "yellowon") {
      digitalWrite(LED_YELLOW_PIN, HIGH);
      Serial.println("Yellow LED ON");
    }
    else if (message == "yellowoff") {
      digitalWrite(LED_YELLOW_PIN, LOW);
      Serial.println("Yellow LED OFF");
    }
    // Общие команды
    else if (message == "alloff") {
      digitalWrite(LED_RED_PIN, LOW);
      digitalWrite(LED_GREEN_PIN, LOW);
      digitalWrite(LED_BLUE_PIN, LOW);
      digitalWrite(LED_YELLOW_PIN, LOW);
      Serial.println("All LEDs turned OFF");
    }
    else if (message == "allon") {
      digitalWrite(LED_RED_PIN, HIGH);
      digitalWrite(LED_GREEN_PIN, HIGH);
      digitalWrite(LED_BLUE_PIN, HIGH);
      digitalWrite(LED_YELLOW_PIN, HIGH);
      Serial.println("All LEDs turned ON");
    }
  }
}

bool mqtt_reconnect()
{
  String clientId = "ESP32Client-";
  clientId += WiFi.macAddress();
  // В Wokwi у всех одинаковый MAC: без случайного суффикса клиенты выбивают друг друга с общего брокера
  clientId += "-";
  clientId += String((uint32_t)esp_random(), HEX);
  Serial.print(clientId);

  Serial.print("Connecting to MQTT broker...");
  if (mqttclient.connect(clientId.c_str(), mqtt_user, mqtt_pass))
  {
    Serial.println(" connected!");

    mqttclient.publish("ttpu/led", "Hello from Bahodir and Kamoliddin");

    mqttclient.subscribe("time/now");

    String ledSubTopic = "ttpu/" + String(my_surname) + "/led";
    mqttclient.subscribe(ledSubTopic.c_str());

    String buttonSubTopic = "ttpu/" + String(my_surname) + "/button";
    mqttclient.subscribe(buttonSubTopic.c_str());

    String lcdSubTopic = "ttpu/" + String(my_surname) + "/lcd";
    mqttclient.subscribe(lcdSubTopic.c_str());

    mqttclient.subscribe(topicOf("timer").c_str());
    mqttclient.subscribe(topicOf("servo").c_str());
    mqttclient.subscribe(topicOf("buzzer").c_str());
    publishTimerState();
    publishServoState();

    Serial.println("Subscribed to topics successfully!");
    return true;
  }

  Serial.print(" failed, rc=");
  Serial.println(mqttclient.state());
  return false;
}

bool wifi_reconnect()
{
  WiFi.mode(WIFI_STA);
  WiFi.begin(ssid, password, wifi_channel);

  Serial.print("Connecting to WiFi");
  unsigned long startAttemptTime = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - startAttemptTime < 10000)
  {
    delay(500);
    Serial.print(".");
  }

  if (WiFi.status() == WL_CONNECTED)
  {
    Serial.println();
    Serial.print("Connected! IP Address: ");
    Serial.println(WiFi.localIP());
    return true;
  }

  Serial.println(" failed");
  return false;
}

void setup()
{
  Serial.begin(115200);

  Wire.begin(LCD_SDA_PIN, LCD_SCL_PIN);
  int lcdStatus = lcd.begin(LCD_COLS, LCD_ROWS);
  if (lcdStatus == 0) {
    lcdOk = true;
    lcd.clear();
    lcd.print("Connecting WiFi");
  } else {
    Serial.print("LCD init failed, status=");
    Serial.println(lcdStatus);
  }

  pinMode(BUTTON_PIN, INPUT_PULLDOWN);
  pinMode(LED_RED_PIN, OUTPUT);
  pinMode(LED_GREEN_PIN, OUTPUT);
  pinMode(LED_BLUE_PIN, OUTPUT);
  pinMode(LED_YELLOW_PIN, OUTPUT);
  buzzerInit();
  servoInit();

  while (!wifi_reconnect())
  {
    delay(5000);
  }

  mqttclient.setServer(mqtt_server, mqtt_port);
  mqttclient.setBufferSize(1024);  // по умолчанию 256 байт: русский текст для экрана (2 байта на букву) иначе молча отбрасывается
  mqttclient.setCallback(callback);

  while (!mqtt_reconnect())
  {
    delay(5000);
  }

  if (lcdOk) {
    lcd.clear();
    lcdLine2("MQTT connected");
    lcdSetText(String("Send text to ttpu/") + my_surname + "/lcd");
  }
}

void loop()
{
  servoTick();
  buzzerTick();
  timerTick();
  lcdTick();  // бегущая строка крутится независимо от состояния сети

  if (WiFi.status() != WL_CONNECTED)
  {
    wifi_reconnect();
    return;
  }

  if (!mqttclient.connected())
  {
    unsigned long now = millis();
    if (now - lastReconnectAttempt > 5000)
    {
      lastReconnectAttempt = now;
      if (mqtt_reconnect())
      {
        lastReconnectAttempt = 0;
      }
    }
  }
  else
  {
    mqttclient.loop();

    int currentButtonState = digitalRead(BUTTON_PIN);
    if (currentButtonState != lastButtonState &&
        millis() - lastButtonEventTime >= 60)
    {
      delay(20);
      currentButtonState = digitalRead(BUTTON_PIN);
      if (currentButtonState != lastButtonState)
      {
        String buttonTopic = "ttpu/" + String(my_surname) + "/button";

        if (currentButtonState == HIGH)
        {
          if (mqttclient.publish(buttonTopic.c_str(), "button pressed"))
          {
            Serial.println("Published button state: button pressed");
          }

          // Без команд *only: по кругу сначала alloff, затем включаем один цвет
          const char* colorOn[4] = { "redon", "greenon", "blueon", "yellowon" };
          String ledTopic = "ttpu/" + String(friend_surname) + "/led";
          bool sent = mqttclient.publish(ledTopic.c_str(), "alloff");
          if (sent && count_led < 4)
          {
            sent = mqttclient.publish(ledTopic.c_str(), colorOn[count_led]);
          }
          if (sent)
          {
            Serial.print("Published: alloff");
            if (count_led < 4)
            {
              Serial.print(" + ");
              Serial.print(colorOn[count_led]);
            }
            Serial.println();
            count_led = (count_led + 1) % 5;
          }
        }
        else if (currentButtonState == LOW)
        {
          if (mqttclient.publish(buttonTopic.c_str(), "not pressed"))
          {
            Serial.println("Published button state: not pressed");
          }
        }

        lastButtonState = currentButtonState;
        lastButtonEventTime = millis();
      }
    }
  }

  delay(10);
}

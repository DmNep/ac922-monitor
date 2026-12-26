#!/usr/bin/env python3
"""Узкая веб-морда AC922.

Датчики BMC (OpenBMC), датчики блоков питания и расход жидкости с ESP32.
Дальше сюда же добавятся температуры радиатора.

Запуск: python board.py
Страница: http://127.0.0.1:8765/
Читает BMC по SSH. Кнопки ручного управления вентиляторами пишут
pwm на контроллер max31785a (находится по имени драйвера, не по номеру
hwmon - тот может съехать после перезагрузки BMC).

Настройки: board.local.json (см. board.local.example.json) или переменные
окружения AC922_BMC_SSH и ESP_HOST.
"""

import csv
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = 8765


def load_local_settings():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "board.local.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


LOCAL = load_local_settings()
# имя подключения из ~/.ssh/config (или user@host) для BMC
SSH_HOST = os.environ.get("AC922_BMC_SSH") or LOCAL.get("bmc_ssh") or "bmc"
# адрес ESP32 (прошивка cooling.yaml или flow_only.yaml)
ESP_HOST = os.environ.get("ESP_HOST") or LOCAL.get("esp_host") or "flow-meter.local"
ESP_URL = "http://%s/events" % ESP_HOST
ESP_NAMES = {
    "WiFi signal": "Сигнал Wi-Fi",
    "Flow": "Расход",
    "Radiator in": "Вход радиатора",
    "Radiator out": "Выход радиатора",
    "Air": "Воздух",
    "Fan 1": "Вент. 1",
    "Fan 2": "Вент. 2",
    "Fan 3": "Вент. 3",
    "Fan 4": "Вент. 4",
    "Fan duty": "ШИМ вент.",
}
ESP_SKIP = {"Total volume", "sensor/Total volume"}

# Стадии загрузки хоста - из штатного dbus-свойства BootProgress
# (xyz.openbmc_project.State.Boot.Progress), а не из лога консоли:
# obmc-console.log на этой машине ведёт себя как кольцевой буфер
# (размер не растёт монотонно), поэтому отслеживать "байты с момента
# включения" по нему ненадёжно.
STAGE_LABELS = ["Выкл", "Старт", "Hostboot", "Процессоры", "Память", "Доп. CPU", "PCI", "Загрузка ОС"]
STAGE_ORDER = {
    "Unspecified": 1,
    "MotherboardInit": 2,
    "PrimaryProcInit": 3,
    "BusInit": 3,
    "MemoryInit": 4,
    "SecondaryProcInit": 5,
    "PCIInit": 6,
    "OSStart": 7,
    "OSRunning": 8,
    "SystemInitComplete": 8,
    "OSBootComplete": 8,
    "BootComplete": 8,
}
# Сколько ждать ответ о стадии, с. На занятом BMC замерено около 27 с.
STAGE_TIMEOUT = 60
STAGE_CHECK_SH = """
p=$(busctl get-property org.openbmc.control.Power /org/openbmc/control/power0 org.openbmc.control.Power pgood 2>/dev/null | awk '{print $2}')
b=$(busctl get-property xyz.openbmc_project.State.Host /xyz/openbmc_project/state/host0 xyz.openbmc_project.State.Boot.Progress BootProgress 2>/dev/null)
echo "PGOOD=$p"
echo "BOOT=$b"
mca=$(tail -c 4000 /var/log/obmc-console.log 2>/dev/null | grep -oE 'pu\\.mca:[a-z0-9]+:[a-z0-9]+:[a-z0-9]+:[a-z0-9]+:[a-z0-9]+' | tail -1)
echo "MCA=$mca"
"""

# Свои пороги по температурам блоков питания (temp1..temp3), °C.
# ПРЕДВАРИТЕЛЬНЫЕ: в дежурном режиме было 21-28 °C, под нагрузкой ещё не замеряли.
# После замеров под нагрузкой поменяйте здесь и перезапустите страницу.
PSU_WARN_C = 50   # "внимание" от этого значения
PSU_CRIT_C = 65   # "авария" от этого значения

# Аварийный порог для датчиков контура на ESP32 (вход, выход, воздух), °C.
# ПРЕДВАРИТЕЛЬНЫЙ: при 40 °C прошивка уже даёт вентиляторам 100%.
LOOP_CRIT_C = 45
LOOP_TEMPS = ("sensor/Radiator in", "sensor/Radiator out", "sensor/Air")

# Начала заголовка страницы: по ним ищется окно браузера, чтобы мигать им на панели задач.
TITLE_OK = "AC922 монитор"
TITLE_ALARM = ("⚠ АВАРИЯ AC922", "■ АВАРИЯ AC922")
# python board.py --test-alarm: учебная тревога, чтобы проверить мигание
TEST_ALARM = "--test-alarm" in sys.argv

# Скрипт выполняется на BMC (Python 2.7 + dbus). Печатает JSON-строки в stdout.
REMOTE = r"""
from __future__ import print_function
import glob, json, os, signal, sys
import dbus, gobject
from dbus.mainloop.glib import DBusGMainLoop

DBusGMainLoop(set_as_default=True)
bus = dbus.SystemBus()
mapper = dbus.Interface(
    bus.get_object("xyz.openbmc_project.ObjectMapper", "/xyz/openbmc_project/object_mapper"),
    "xyz.openbmc_project.ObjectMapper",
)

UNITS = {
    "DegreesC": "C",
    "RPMS": "rpm",
    "Volts": "V",
    "Amperes": "A",
    "Watts": "W",
    "Joules": "J",
    "Meters": "m",
    "Percent": "%",
}
GROUP_ORDER = ["temperature", "fan_tach", "power", "voltage", "current"]
cache = {}


def plain(v):
    if isinstance(v, dbus.Boolean):
        return bool(v)
    if isinstance(v, (dbus.Byte, dbus.Int16, dbus.Int32, dbus.Int64,
                      dbus.UInt16, dbus.UInt32, dbus.UInt64)):
        return int(v)
    if isinstance(v, dbus.Double):
        return float(v)
    if isinstance(v, dbus.String):
        return unicode(v).encode("utf-8")
    if isinstance(v, unicode):
        return v.encode("utf-8")
    return v


PARENT = os.getppid()  # the SSH session process that started us
# Keep this script ASCII-only: Python 2.7 gets it on stdin without a coding line.


def send(stream, text):
    # Without the monitor the script must exit, or it stays on the BMC and loads it.
    # The main loop swallows ordinary exceptions and keeps running, hence _exit.
    # alarm: if a write hangs on a dead connection, SIGALRM kills the process.
    signal.alarm(60)
    try:
        stream.write(text)
        stream.flush()
    except (IOError, OSError):
        os._exit(0)
    signal.alarm(0)


def log(text):
    send(sys.stderr, text)


def emit(kind, rows):
    send(sys.stdout, json.dumps({"t": kind, "s": rows}, separators=(",", ":")) + "\n")


def group_of(path):
    parts = path.strip("/").split("/")
    if "sensors" in parts:
        i = parts.index("sensors")
        if i + 1 < len(parts):
            return parts[i + 1]
    return "other"


def scaled(raw, scale):
    return float(raw) * (10 ** int(scale))


def status_of(raw):
    if "Value" not in raw:
        return "unknown"
    v = raw["Value"]
    if "CriticalHigh" in raw and v > raw["CriticalHigh"]:
        return "crit"
    if "CriticalLow" in raw and v < raw["CriticalLow"]:
        return "crit"
    if ("WarningHigh" in raw and "CriticalHigh" in raw
            and raw["WarningHigh"] <= v <= raw["CriticalHigh"]):
        return "warn"
    if ("WarningLow" in raw and "CriticalLow" in raw
            and raw["CriticalLow"] <= v <= raw["WarningLow"]):
        return "warn"
    return "ok"


def row_of(path):
    raw = cache[path]["raw"]
    scale = int(raw.get("Scale", 0))
    unit = UNITS.get(str(raw.get("Unit", "")).split(".")[-1], "")
    group = group_of(path)
    name = path.rstrip("/").split("/")[-1].replace("_", " ")
    for suffix in (" temp", " power", " voltage", " current"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break
    value = None
    if "Value" in raw:
        value = round(scaled(raw["Value"], scale), 4)
    limits = {}
    for key, short in (("WarningLow", "wl"), ("WarningHigh", "wh"),
                       ("CriticalLow", "cl"), ("CriticalHigh", "ch")):
        if key in raw:
            limits[short] = round(scaled(raw[key], scale), 4)
    return {
        "id": path,
        "g": group,
        "go": GROUP_ORDER.index(group) if group in GROUP_ORDER else 9,
        "name": name,
        "value": value,
        "unit": unit,
        "st": status_of(raw),
        "lim": limits,
    }


def read_path(service, path):
    obj = bus.get_object(service, path)
    props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
    got = props.GetAll("", timeout=3)
    raw = {}
    for k, v in got.items():
        raw[str(k)] = plain(v)
    cache[path] = {"service": service, "raw": raw}


# Power supplies (PMBus, kernel driver cffps1), read from sysfs.
# hwmon numbers can change after a BMC reboot, so chips are found by driver name.
# (file prefix, shown name, unit, divider, flag files that mean alarm)
PSU_FIELDS = (
    ("temp1", "temp1", "C", 1000.0, ("alarm",)),
    ("temp2", "temp2", "C", 1000.0, ("alarm",)),
    ("temp3", "temp3", "C", 1000.0, ("alarm",)),
    ("fan1", "fan1", "rpm", 1.0, ("alarm", "fault")),
    ("fan2", "fan2", "rpm", 1.0, ("alarm", "fault")),
    ("power1", "pin", "W", 1000000.0, ("alarm",)),
    ("in1", "vin", "V", 1000.0, ("alarm",)),
    ("curr1", "iout", "A", 1000.0, ("alarm",)),
)


PSU_WARN_C = __PSU_WARN_C__
PSU_CRIT_C = __PSU_CRIT_C__


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (IOError, OSError):
        return None


def psu_rows():
    chips = []
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if read_text(d + "/name") == "cffps1":
            # i2c address such as 3-0068: stable, unlike the hwmon number
            chips.append((os.path.basename(os.path.realpath(d + "/device")), d))
    rows = []
    for addr, d in sorted(chips):
        tag = "psu " + addr[-2:]
        for key, label, unit, div, flags in PSU_FIELDS:
            value = None
            text = read_text(d + "/" + key + "_input")
            if text is not None:
                try:
                    value = round(float(text) / div, 2)
                except ValueError:
                    pass
            # "crit": the PSU's own alarm/fault flag, or our temperature limit
            limits = {}
            if unit == "C":
                limits = {"wh": PSU_WARN_C, "ch": PSU_CRIT_C}
            if any(read_text(d + "/" + key + "_" + s) == "1" for s in flags):
                st = "crit"
            elif value is None:
                st = "unknown"
            elif "ch" in limits and value >= limits["ch"]:
                st = "crit"
            elif "wh" in limits and value >= limits["wh"]:
                st = "warn"
            else:
                st = "ok"
            rows.append({
                "id": "psu/" + addr + "/" + label, "g": "psu", "go": 0.5,
                "name": tag + " " + label, "value": value, "unit": unit,
                "st": st, "lim": limits,
            })
    return rows


def snapshot():
    return [row_of(p) for p in cache] + psu_rows()


def psu_tick():
    rows = psu_rows()
    if rows:
        emit("up", rows)
    return True


def load_all():
    log("scan start\n")
    tree = mapper.GetSubTree("/xyz/openbmc_project/sensors", 0, ["xyz.openbmc_project.Sensor.Value"])
    log("scan paths %d\n" % len(tree))
    fresh = []
    done = 0
    for path, owners in tree.items():
        path = str(path)
        service = str(list(owners.keys())[0])
        if path in cache and cache[path]["service"] == service:
            continue
        try:
            read_path(service, path)
            fresh.append(path)
        except Exception as exc:
            log("read %s: %s\n" % (path, exc))
        done += 1
        if done % 24 == 0:
            log("scan %d\n" % done)
    log("scan done %d\n" % len(cache))
    return fresh


def on_changed(iface, changed, invalidated, path=None):
    path = str(path or "")
    if "/sensors/" not in path or path not in cache:
        return
    raw = cache[path]["raw"]
    if changed:
        for k, v in changed.items():
            raw[str(k)] = plain(v)
    if invalidated:
        for k in invalidated:
            raw.pop(str(k), None)
    emit("up", [row_of(path)])


def rescan():
    fresh = load_all()
    if fresh:
        emit("snap", snapshot())
    return True


def beat():
    if os.getppid() != PARENT:  # the SSH session is gone
        os._exit(0)
    emit("beat", [])
    return True


load_all()
emit("snap", snapshot())
gobject.timeout_add(5000, psu_tick)
bus.add_signal_receiver(
    on_changed,
    dbus_interface="org.freedesktop.DBus.Properties",
    signal_name="PropertiesChanged",
    path_keyword="path",
)
gobject.timeout_add(30000, rescan)
gobject.timeout_add(2000, beat)
gobject.MainLoop().run()
"""

HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AC922 монитор</title>
<link id="icon" rel="icon" href="data:,">
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  html, body { margin: 0; background: #121212; color: #d8d8d8; }
  body { font: 10px/1.15 ui-monospace, Consolas, "Courier New", monospace; }
  header {
    position: sticky; top: 0; z-index: 2;
    background: #121212; border-bottom: 1px solid #2a2a2a;
    padding: 6px 8px 5px;
  }
  h1 { font-size: 12px; font-weight: 600; margin: 0 0 2px; letter-spacing: 0.02em; }
  .meta { color: #8a8a8a; }
  .dot { color: #3ddc84; }
  .dot.off { color: #e35d5d; }
  .dot.alarm { color: #ff2020; animation: dotblink 1s steps(1, end) infinite; }
  @keyframes dotblink { 0% { opacity: 1; } 50% { opacity: 0.15; } }
  #cols { display: flex; align-items: flex-start; gap: 16px; }
  main, aside {
    display: grid;
    column-gap: 4px;
    width: max-content;
    padding: 0 8px 8px;
  }
  main { grid-template-columns: max-content max-content max-content; }
  aside { grid-template-columns: max-content max-content; }
  #psu { grid-template-columns: max-content max-content max-content; }
  .grp {
    grid-column: 1 / -1;
    padding: 7px 0 1px; color: #777; font-size: 10px;
    letter-spacing: 0.06em; text-transform: uppercase;
  }
  .row { display: contents; }
  .name, .val, .st { white-space: nowrap; }
  .val { font-variant-numeric: tabular-nums; text-align: right; }
  .st { color: #6f6f6f; }
  .row.warn { color: #e6b450; }
  .row.warn .st { color: #e6b450; }
  .row.crit { color: #ff7b7b; }
  .row.crit .name, .row.crit .val, .row.crit .st { background: #3a1414; }
  .row.crit .st { color: #ff7b7b; }
  .row.unknown { color: #666; }
  .stagebar { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 5px; }
  .stage-step {
    padding: 2px 7px; border: 1px solid #2a2a2a; border-radius: 3px;
    color: #555; font-size: 10px;
  }
  .stage-step.done { color: #3ddc84; border-color: #1f4330; }
  .stage-step.now {
    color: #121212; background: #3ddc84; border-color: #3ddc84; font-weight: 600;
  }
  #alarm {
    display: none; margin-top: 6px; padding: 5px 8px; border-radius: 3px;
    background: #c62828; color: #fff; font-size: 13px; font-weight: 700;
  }
  #flash {
    display: none; position: fixed; inset: 0; z-index: 10; pointer-events: none;
    background: rgba(255, 0, 0, 0.28); box-shadow: inset 0 0 0 8px #ff2020;
  }
  #power { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 6px; }
  #power button, #ask button {
    font: inherit; padding: 3px 8px; border-radius: 3px; cursor: pointer;
    background: #1a1a1a; color: #d8d8d8; border: 1px solid #3a3a3a;
  }
  #power button:disabled, #ask button:disabled { color: #666; cursor: default; }
  #pwr-up { color: #3ddc84; border-color: #1f4330; }
  #power button.danger, #ask-go.danger { color: #ff7b7b; border-color: #6a2424; }
  #pwr-note { color: #8a8a8a; }
  #ask {
    position: fixed; inset: 0; z-index: 20;
    display: flex; align-items: center; justify-content: center;
    background: rgba(0, 0, 0, 0.55);
  }
  #ask[hidden] { display: none; }
  .ask-box {
    width: min(360px, calc(100% - 24px));
    background: #1c1c1c; border: 1px solid #3a3a3a; border-radius: 4px;
    padding: 12px;
  }
  #ask-text { margin: 0 0 10px; font-size: 12px; line-height: 1.35; }
  body.alarm #alarm { display: block; }
  /* одна вспышка в секунду: чаще небезопасно для людей со светочувствительностью */
  body.alarm #flash { display: block; animation: flash 1s steps(1, end) infinite; }
  @keyframes flash { 0% { opacity: 1; } 50% { opacity: 0; } }
</style>
</head>
<body>
<div id="flash"></div>
<header>
  <h1>AC922</h1>
  <div class="meta"><span id="dot" class="dot off">●</span> <span id="state">подключение</span></div>
  <div id="alarm" role="alert"></div>
  <div id="stage" class="stagebar"></div>
  <div id="mca" class="meta" style="display:none"></div>
  <div id="power">
    <button type="button" id="pwr-up" data-act="up">Power up</button>
    <button type="button" id="pwr-off" class="danger" data-act="off">Power off</button>
    <button type="button" id="pwr-reset" class="danger" data-act="reset">Reset</button>
    <span id="pwr-note"></span>
  </div>
</header>
<div id="ask" hidden>
  <div class="ask-box" role="dialog" aria-modal="true" aria-labelledby="ask-text">
    <p id="ask-text"></p>
    <button type="button" id="ask-go">Продолжить</button>
    <button type="button" id="ask-no">Отмена</button>
  </div>
</div>
<div id="cols">
<main id="list"></main>
<div id="side">
<aside id="esp"></aside>
<aside id="psu"></aside>
</div>
</div>
<script>
const GROUPS = {
  temperature: "Температура",
  psu: "БП · мощность: сейчас/макс.5с",
  fan_tach: "Вентиляторы",
  power: "Мощность · сейчас / макс.5с",
  voltage: "Напряжение",
  current: "Ток",
  other: "Прочее"
};
const ST = { ok: "ок", warn: "внимание", crit: "авария", unknown: "—" };
const nodes = new Map();
let orderKey = "";

function decimals(unit) {
  if (unit === "V" || unit === "A" || unit === "L/min" || unit === "L") return 2;
  if (unit === "C" || unit === "°C") return 1;
  return 0;
}
function fmt(value, unit) {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return Number(value).toFixed(decimals(unit)) + (unit ? " " + unit : "");
}
function fmtPower(s) {
  if (s.max5 == null || Number.isNaN(Number(s.max5))) return fmt(s.value, s.unit);
  const d = decimals(s.unit);
  const cur = s.value == null ? "—" : Number(s.value).toFixed(d);
  const max = Number(s.max5).toFixed(d);
  return cur + " / " + max + (s.unit ? " " + s.unit : "");
}
function natKey(name) {
  return name.split(/(\\d+)/).map((part, i) => (i % 2 ? Number(part) : part));
}
function cmpNat(a, b) {
  const ka = natKey(a), kb = natKey(b);
  const n = Math.max(ka.length, kb.length);
  for (let i = 0; i < n; i++) {
    if (ka[i] === undefined) return -1;
    if (kb[i] === undefined) return 1;
    if (ka[i] < kb[i]) return -1;
    if (ka[i] > kb[i]) return 1;
  }
  return 0;
}
function byOrder(a, b) {
  if (a.go !== b.go) return a.go - b.go;
  return cmpNat(a.name, b.name);
}
function statusFrom(value, lim) {
  lim = lim || {};
  if (value == null || Number.isNaN(value)) return "unknown";
  if (lim.ch != null && value > lim.ch) return "crit";
  if (lim.cl != null && value < lim.cl) return "crit";
  if (lim.wh != null && lim.ch != null && value >= lim.wh && value <= lim.ch) return "warn";
  if (lim.wl != null && lim.cl != null && value >= lim.cl && value <= lim.wl) return "warn";
  return "ok";
}
function collapseCores(list) {
  const groups = new Map();
  const rest = [];
  for (const s of list) {
    const m = /^(p\\d+) core\\d+$/.exec(s.name);
    if (m && s.g === "temperature") {
      if (!groups.has(m[1])) groups.set(m[1], []);
      groups.get(m[1]).push(s);
    } else rest.push(s);
  }
  const out = rest.slice();
  for (const cpu of [...groups.keys()].sort()) {
    const xs = groups.get(cpu).filter(s => s.value != null && !Number.isNaN(Number(s.value)));
    if (!xs.length) continue;
    const avg = xs.reduce((sum, s) => sum + Number(s.value), 0) / xs.length;
    let hot = xs[0];
    for (const s of xs) if (Number(s.value) > Number(hot.value)) hot = s;
    const lim = xs[0].lim || {};
    out.push({
      id: cpu + "-core-all", g: "temperature", go: xs[0].go, name: cpu + " core all",
      value: avg, unit: "C", st: statusFrom(avg, lim), lim
    });
    out.push({
      id: cpu + "-core-max", g: "temperature", go: hot.go, name: cpu + " core max",
      value: Number(hot.value), unit: "C", st: hot.st || "unknown", lim: hot.lim || lim
    });
  }
  return out;
}
function paint(s) {
  const node = nodes.get(s.id);
  if (!node) return;
  node.row.className = "row " + (s.st || "unknown");
  node.val.textContent = s.unit === "W" ? fmtPower(s) : fmt(s.value, s.unit);
  node.st.textContent = ST[s.st] || s.st;
}
function rebuild(list) {
  const root = document.getElementById("list");
  const psuRoot = document.getElementById("psu");  // блоки питания: правая колонка, под ESP32
  root.replaceChildren();
  psuRoot.replaceChildren();
  nodes.clear();
  let group = null;
  for (const s of list) {
    const target = s.g === "psu" ? psuRoot : root;
    if (s.g !== group) {
      group = s.g;
      const h = document.createElement("div");
      h.className = "grp";
      h.textContent = GROUPS[group] || group;
      target.appendChild(h);
    }
    const row = document.createElement("div");
    const name = document.createElement("div");
    name.className = "name";
    name.textContent = s.name;
    const val = document.createElement("div");
    val.className = "val";
    const st = document.createElement("div");
    st.className = "st";
    row.append(name, val, st);
    target.appendChild(row);
    nodes.set(s.id, { row, val, st });
    paint(s);
  }
}
function apply(list) {
  list = collapseCores(list);
  list.sort(byOrder);
  const key = list.map(s => s.id).join("|");
  if (key !== orderKey) {
    orderKey = key;
    rebuild(list);
  } else {
    for (const s of list) paint(s);
  }
  const crit = list.filter(s => s.st === "crit").length;
  const warn = list.filter(s => s.st === "warn").length;
  return { n: list.length, crit, warn };
}
let sensors = new Map();
const espNodes = new Map();
let espKey = "";
function paintLoss(loss) {
  const el = document.getElementById("esp-loss");
  if (!el) return;
  el.textContent = loss == null ? "…" : loss + "%";
  el.style.color = loss == null ? "#8a8a8a" : loss === 0 ? "#3ddc84" : loss < 10 ? "#e6b450" : "#ff7b7b";
}
// Цвет уровня Wi-Fi: от -65 дБм зелёный, от -75 жёлтый, хуже красный; без связи серый.
function paintEspValue(el, s, phase) {
  el.textContent = fmt(s.value, s.unit);
  if (s.st === "crit") { el.style.color = "#ff7b7b"; return; }
  if (s.id !== "sensor/WiFi signal") { el.style.color = ""; return; }
  const v = s.value;
  el.style.color = phase !== "live" || v == null ? "#8a8a8a" : v >= -65 ? "#3ddc84" : v >= -75 ? "#e6b450" : "#ff7b7b";
}
function applyEsp(list, phase, loss) {
  const root = document.getElementById("esp");
  const rows = (list || []).filter(s => s.name !== "Объём").slice().sort((a, b) => (a.ord - b.ord) || cmpNat(a.name, b.name));
  const key = phase + "|" + rows.map(s => s.id).join("|");
  if (key !== espKey) {
    espKey = key;
    root.replaceChildren();
    espNodes.clear();
    const h = document.createElement("div");
    h.className = "grp";
    h.textContent = "ESP32";
    root.appendChild(h);
    const lossRow = document.createElement("div");
    lossRow.className = "row";
    const lossName = document.createElement("div");
    lossName.className = "name";
    lossName.textContent = "Потеря пакетов";
    const lossVal = document.createElement("div");
    lossVal.className = "val";
    lossVal.id = "esp-loss";
    lossRow.append(lossName, lossVal);
    root.appendChild(lossRow);
    if (phase !== "live") {
      const off = document.createElement("div");
      off.className = "grp";
      off.textContent = phase === "connecting" ? "подключение" : "нет связи";
      root.appendChild(off);
    }
    for (const s of rows) {
      const row = document.createElement("div");
      row.className = "row";
      const name = document.createElement("div");
      name.className = "name";
      name.textContent = s.name;
      const val = document.createElement("div");
      val.className = "val";
      row.append(name, val);
      root.appendChild(row);
      espNodes.set(s.id, val);
      paintEspValue(val, s, phase);
    }
  } else {
    for (const s of rows) {
      const val = espNodes.get(s.id);
      if (val) paintEspValue(val, s, phase);
    }
  }
  paintLoss(loss);
  const flow = rows.find(s => s.id === "sensor/Flow");
  flowLpm = flow && flow.value != null && !Number.isNaN(Number(flow.value)) ? Number(flow.value) : null;
}
let flowLpm = null;
const FLOW_MIN = 1.9; // л/мин, нижняя граница 0,5 галлона в минуту
let askTimer = null;
let askAct = "";
let powerBusy = false;
function askText(act) {
  if (act === "off") return "Выключить хост AC922. Система остановится.";
  if (act === "reset") return "Перезагрузить хост AC922 через BMC. Монитор и сама BMC останутся работать.";
  const flow = flowLpm == null ? "расход неизвестен" : "расход " + flowLpm.toFixed(2) + " л/мин";
  let text = "Включить хост AC922. " + flow + ".";
  if (flowLpm == null || flowLpm < FLOW_MIN) text += " Поток воды ниже рабочего.";
  return text;
}
function closeAsk() {
  if (askTimer) clearTimeout(askTimer);
  askTimer = null;
  askAct = "";
  document.getElementById("ask").hidden = true;
}
function openAsk(act) {
  if (powerBusy) return;
  askAct = act;
  document.getElementById("ask-text").textContent = askText(act);
  const go = document.getElementById("ask-go");
  go.className = act === "up" ? "" : "danger";
  go.disabled = act !== "up";
  document.getElementById("ask").hidden = false;
  document.getElementById("ask-no").focus();
  if (act !== "up") askTimer = setTimeout(() => { go.disabled = false; }, 1000);
}
async function sendPower(act) {
  powerBusy = true;
  document.querySelectorAll("#power button").forEach(b => { b.disabled = true; });
  const note = document.getElementById("pwr-note");
  note.textContent = "команда уходит…";
  try {
    const r = await fetch("/api/power", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: act })
    });
    const j = await r.json();
    note.textContent = j.ok ? "команда принята" : (j.msg || "не вышло");
  } catch (e) {
    note.textContent = "нет связи со страницей";
  }
  powerBusy = false;
  document.querySelectorAll("#power button").forEach(b => { b.disabled = false; });
}
document.getElementById("power").addEventListener("click", (ev) => {
  const act = ev.target.getAttribute && ev.target.getAttribute("data-act");
  if (act) openAsk(act);
});
document.getElementById("ask-no").addEventListener("click", closeAsk);
document.getElementById("ask").addEventListener("click", (ev) => {
  if (ev.target.id === "ask") closeAsk();
});
document.getElementById("ask-go").addEventListener("click", () => {
  const act = askAct;
  if (!act || document.getElementById("ask-go").disabled) return;
  closeAsk();
  sendPower(act);
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && !document.getElementById("ask").hidden) closeAsk();
});
let stageKey = "";
function applyStage(stage) {
  if (!stage || !stage.labels) return;
  const key = stage.idx + "|" + stage.labels.join(",");
  if (key !== stageKey) {
    stageKey = key;
    const root = document.getElementById("stage");
    root.replaceChildren();
    stage.labels.forEach((label, i) => {
      const el = document.createElement("span");
      el.className = "stage-step" + (i < stage.idx ? " done" : i === stage.idx ? " now" : "");
      el.textContent = label;
      root.appendChild(el);
    });
    if (stage.idx === null) {
      const note = document.createElement("span");
      note.className = "meta";
      note.textContent = "стадия неизвестна: нет ответа BMC";
      root.appendChild(note);
    }
  }
  const mcaEl = document.getElementById("mca");
  if (stage.mca) {
    mcaEl.textContent = "тренируется: " + stage.mca;
    mcaEl.style.display = "";
  } else {
    mcaEl.style.display = "none";
  }
}
// Тревога по температуре: мигают экран, заголовок и значок вкладки.
const TITLE_OK = "__TITLE_OK__";
const TITLE_ALARM = ["__TITLE_ALARM_0__", "__TITLE_ALARM_1__"];
let alarmTimer = null;
let alarmTick = 0;
function setIcon(color) {
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="15" fill="' + color + '"/></svg>';
  document.getElementById("icon").href = "data:image/svg+xml," + encodeURIComponent(svg);
}
function blinkTab() {
  alarmTick ^= 1;
  document.title = TITLE_ALARM[alarmTick];
  setIcon(alarmTick ? "#ff2020" : "#ffd500");
}
function applyAlarm(list) {
  const on = list.length > 0;
  document.body.classList.toggle("alarm", on);
  if (on && alarmTimer === null) {
    blinkTab();
    alarmTimer = setInterval(blinkTab, 1000);
  } else if (!on && alarmTimer !== null) {
    clearInterval(alarmTimer);
    alarmTimer = null;
    document.title = TITLE_OK;
    applyStatus(stateOn);
  }
}
let headerAlarm = [];
function applyHeaderAlarm(list) {
  headerAlarm = list || [];
  const el = document.getElementById("alarm");
  el.style.display = headerAlarm.length ? "block" : "none";
  el.textContent = headerAlarm.length ? "АВАРИЯ: " + headerAlarm.join(" · ") : "";
  paintDot();
}
// Точка в шапке: нет связи — ровный красный, авария — мигающий красный, иначе зелёный.
let stateOn = true;
function paintDot() {
  const el = document.getElementById("dot");
  if (!stateOn) el.className = "dot off";
  else if (headerAlarm.length) el.className = "dot alarm";
  else el.className = "dot";
}
function applyStatus(on) {
  stateOn = on;
  paintDot();
  if (alarmTimer === null) setIcon(on ? "#3ddc84" : "#e35d5d");
}
function setState(text, on) {
  document.getElementById("state").textContent = text;
  applyStatus(on);
}
function setStatus(text) {
  document.getElementById("state").textContent = text;
  applyStatus(true);
}
const es = new EventSource("/events");
es.onopen = () => setState("канал открыт", true);
es.onerror = () => {
  if (es.readyState === EventSource.CLOSED) setState("нет связи со страницей", false);
};
es.onmessage = (ev) => {
  const msg = JSON.parse(ev.data);
  if (msg.t === "status") {
    if (msg.phase === "connecting" || (msg.ok && sensors.size === 0)) setState("читаю датчики", true);
    else if (!msg.ok) setState("нет связи с BMC", false);
    else setStatus("в эфире");
    return;
  }
  if (msg.esp || msg.espLoss !== undefined) applyEsp(msg.esp || [], msg.espPhase || "live", msg.espLoss);
  applyStage(msg.stage);
  if (msg.alarm) applyHeaderAlarm(msg.alarm);
  if (msg.tempAlarm) applyAlarm(msg.tempAlarm);
  if (msg.t !== "snap" && msg.t !== "frame") return;
  if (!msg.s) return;
  sensors = new Map(msg.s.map(s => [s.id, s]));
  const sum = apply(msg.s);
  const bits = [];
  if (sum.crit) bits.push("авария " + sum.crit);
  if (sum.warn) bits.push("внимание " + sum.warn);
  bits.push("всего " + sum.n);
  if (msg.phase === "down" || msg.ok === false) setState("нет связи с BMC", false);
  else if (msg.phase === "connecting" && sum.n === 0) setState("читаю датчики", true);
  else {
    setStatus("в эфире · " + bits.join(" · "));
  }
};
</script>
</body>
</html>
"""

# Ручные пресеты вентиляторов: базовый PWM (0-255) и подпись в RPM
# (ориентир, реальные обороты зависят от температуры/стадии загрузки -
# смотреть в колонке "Вентиляторы"). Небольшой разброс между каналами -
# чтобы 4 вентилятора не бились в резонанс на одинаковой частоте.
FAN_LEVELS = {
    "quiet": (55, "~1400"),
    "mid": (85, "~2600"),
    "high": (130, "~4250"),
}
FAN_OFFSETS = {1: -6, 2: -2, 3: 2, 4: 6}

FAN_SET_SH = """
for d in /sys/class/hwmon/hwmon*; do
  if [ "$(cat "$d/name" 2>/dev/null)" = "max31785a" ]; then
    %(body)s
    echo OK
    exit 0
  fi
done
echo "ERR: max31785a not found"
"""


# Хост AC922, не BMC и не эта страница. Проверено чтением свойства, без переключения.
POWER_TRANSITION = {
    "up": "xyz.openbmc_project.State.Host.Transition.On",
    "off": "xyz.openbmc_project.State.Host.Transition.Off",
    "reset": "xyz.openbmc_project.State.Host.Transition.Reboot",
}
power_busy = threading.Lock()


def apply_power(action):
    target = POWER_TRANSITION.get(action)
    if not target:
        return False, "неизвестная команда"
    if not power_busy.acquire(blocking=False):
        return False, "команда уже выполняется"
    script = (
        "busctl set-property xyz.openbmc_project.State.Host "
        "/xyz/openbmc_project/state/host0 "
        "xyz.openbmc_project.State.Host RequestedHostTransition s %s "
        "&& echo OK\n" % target
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SSH_HOST, "sh", "-s"],
            input=script.encode("utf-8"),
            capture_output=True,
            timeout=20,
            creationflags=flags,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace").strip()
    except Exception as exc:
        return False, str(exc)
    finally:
        power_busy.release()
    if "OK" in out.splitlines():
        return True, "ok"
    return False, (err or out.strip() or "нет ответа")[:300]


def apply_fan_level(level):
    if level == "auto":
        body = "; ".join('echo 3 > "$d/pwm%d_enable"' % i for i in (1, 2, 3, 4))
    elif level in FAN_LEVELS:
        base, _ = FAN_LEVELS[level]
        parts = []
        for i in (1, 2, 3, 4):
            v = max(0, min(255, base + FAN_OFFSETS[i]))
            parts.append('echo 1 > "$d/pwm%d_enable"; echo %d > "$d/pwm%d"' % (i, v, i))
        body = "; ".join(parts)
    else:
        return False, "неизвестный уровень"
    script = FAN_SET_SH % {"body": body}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        # байты, не text=True: в текстовом режиме Windows подменяет \n на \r\n,
        # а busybox sh на BMC ломается на \r перед ключевыми словами (for..do)
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SSH_HOST, "sh", "-s"],
            input=script.encode("utf-8"), capture_output=True, timeout=10, creationflags=flags,
        )
        out = proc.stdout.decode("utf-8", "replace").strip()
    except Exception as exc:
        return False, str(exc)
    if "OK" in out.splitlines():
        return True, "ok"
    return False, out or "нет ответа"


def with_limits(text):
    return (text.replace("__TITLE_OK__", TITLE_OK)
                .replace("__TITLE_ALARM_0__", TITLE_ALARM[0])
                .replace("__TITLE_ALARM_1__", TITLE_ALARM[1])
                .replace("__PSU_WARN_C__", str(PSU_WARN_C))
                .replace("__PSU_CRIT_C__", str(PSU_CRIT_C)))


REMOTE = with_limits(REMOTE)
HTML = with_limits(HTML)

clients = []
clients_lock = threading.Lock()
state_lock = threading.Lock()
sensors = {}
power_history = {}  # id -> [(ts, value), ...], скользящее окно для max5
bmc_phase = "connecting"  # connecting | live | down
last_line = 0.0
esp_sensors = {}
esp_phase = "connecting"
esp_last = 0.0
esp_pings = []
stage_idx = None  # None: стадия неизвестна
stage_mca = ""
stop = threading.Event()
ESP_ORDER = {name: i for i, name in enumerate((
    "Сигнал Wi-Fi",  # первым: стоит сразу под строкой «Потеря пакетов»
    "Расход", "Вход радиатора", "Выход радиатора", "Воздух",
    "Вент. 1", "Вент. 2", "Вент. 3", "Вент. 4", "ШИМ вент.",
))}
PING_WINDOW = 20


# Вход ниже этого уже не сеть, а пропавшее питание. Живой блок на стенде около 210 В.
PSU_VIN_DEAD = 90
PSU_VIN_LIVE = 150
# Мощность почти ноль при включённом хосте, пока второй блок тянет нагрузку.
PSU_PIN_DEAD = 20
PSU_PIN_LIVE = 50
psu_seen = set()


def is_fan_row(row):
    if row.get("g") == "fan_tach" or row.get("unit") == "rpm":
        return True
    name = row.get("name") or ""
    return name.startswith("Вент.") or name == "ШИМ вент."


def mark_psu_rows():
    """Пометить пропавший блок. Вызывать, уже держа state_lock."""
    by = {}
    for row in sensors.values():
        parts = str(row.get("id") or "").split("/")
        if len(parts) != 3 or parts[0] != "psu":
            continue
        by.setdefault(parts[1], {})[parts[2]] = row
        psu_seen.add(parts[1])
    host_on = stage_idx not in (None, 0)
    for addr, fields in by.items():
        vin = fields.get("vin")
        pin = fields.get("pin")
        others = [a for a in by if a != addr]
        other = by[others[0]] if others else {}
        other_vin = (other.get("vin") or {}).get("value")
        other_pin = (other.get("pin") or {}).get("value")
        vin_dead = vin is not None and isinstance(vin.get("value"), (int, float)) and vin["value"] < PSU_VIN_DEAD
        other_vin_live = isinstance(other_vin, (int, float)) and other_vin >= PSU_VIN_LIVE
        if vin_dead and (other_vin_live or not others):
            vin["st"] = "crit"
        pin_dead = pin is not None and isinstance(pin.get("value"), (int, float)) and pin["value"] < PSU_PIN_DEAD
        other_loaded = isinstance(other_pin, (int, float)) and other_pin >= PSU_PIN_LIVE
        if host_on and pin_dead and other_loaded:
            pin["st"] = "crit"


def header_alarms():
    """Аварии для шапки. Вентиляторы не входят: их датчик шумит, а при выключенном хосте они стоят.

    Вызывать, уже держа state_lock.
    """
    mark_psu_rows()
    found = []
    for row in list(sensors.values()) + list(esp_sensors.values()):
        if row.get("st") != "crit" or is_fan_row(row):
            continue
        name = row.get("name") or row.get("id") or "?"
        value = row.get("value")
        unit = row.get("unit") or ""
        if isinstance(value, (int, float)):
            found.append("%s %s%s" % (name, value, (" " + unit) if unit else ""))
        else:
            found.append(name)
    present = set()
    for row in sensors.values():
        parts = str(row.get("id") or "").split("/")
        if len(parts) == 3 and parts[0] == "psu":
            present.add(parts[1])
    for addr in sorted(psu_seen - present):
        found.append("psu %s пропал" % addr[-2:])
    if TEST_ALARM:
        found.append("УЧЕБНАЯ ТРЕВОГА (проверка)")
    return sorted(found)


def temp_alarms():
    """Температуры в аварии. Вызывать, уже держа state_lock.

    При обрыве связи остаются последние значения: тревога сама не гаснет.
    """
    found = []
    for row in sensors.values():
        if row.get("unit") == "C" and row.get("st") == "crit" and row.get("value") is not None:
            found.append("%s %.1f °C" % (row["name"], row["value"]))
    for sid in LOOP_TEMPS:
        row = esp_sensors.get(sid)
        if row and row.get("st") == "crit":
            found.append("%s %.1f °C" % (row["name"], row["value"]))
    if TEST_ALARM:
        found.append("УЧЕБНАЯ ТРЕВОГА (проверка)")
    return sorted(found)


def find_monitor_windows():
    """Окна Windows, у которых заголовок начинается как у страницы монитора."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found = []
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _):
        if user32.IsWindowVisible(wintypes.HWND(hwnd)):
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(wintypes.HWND(hwnd), buf, 256)
            if buf.value.startswith((TITLE_OK,) + TITLE_ALARM):
                found.append(hwnd)
        return True

    user32.EnumWindows(proc_type(visit), 0)
    return found


def flash_window(hwnd, on):
    """Мигание заголовком окна и значком на панели задач (FlashWindowEx)."""
    import ctypes
    from ctypes import wintypes

    class FLASHWINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND),
                    ("dwFlags", wintypes.DWORD), ("uCount", wintypes.UINT),
                    ("dwTimeout", wintypes.DWORD)]

    # 3 = заголовок и значок, 4 = мигать до отмены; 0 = остановить
    info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 3 | 4 if on else 0, 0, 0)
    ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))


def taskbar_loop():
    if sys.platform != "win32":
        return
    flashing = set()
    while not stop.is_set():
        with state_lock:
            alarm = bool(temp_alarms())
        try:
            if alarm:
                # повторяем: окно могли открыть заново или переключить вкладку
                for hwnd in find_monitor_windows():
                    flash_window(hwnd, True)
                    flashing.add(hwnd)
            elif flashing:
                for hwnd in flashing:
                    flash_window(hwnd, False)
                flashing.clear()
        except Exception as exc:
            print("taskbar:", exc, file=sys.stderr)
        stop.wait(3)
    for hwnd in flashing:
        flash_window(hwnd, False)


def frame_payload():
    """Снимок BMC и ESP32. Вызывать, уже держа state_lock."""
    phase = bmc_phase
    if phase == "live" and last_line and (time.time() - last_line) >= 8:
        phase = "down"
    esp_now = esp_phase
    if esp_now == "live" and (not esp_last or (time.time() - esp_last) >= 8):
        esp_now = "down"
    loss = None
    if esp_pings:
        loss = round(100 * sum(1 for ok in esp_pings if not ok) / len(esp_pings))
    return json.dumps(
        {
            "t": "frame",
            "s": list(sensors.values()),
            "ok": phase == "live",
            "phase": phase,
            "esp": [row for row in esp_sensors.values() if row["name"] != "Объём"],
            "espPhase": esp_now,
            "espLoss": loss,
            "alarm": header_alarms(),
            "tempAlarm": temp_alarms(),
            "stage": {"idx": stage_idx, "labels": STAGE_LABELS, "mca": stage_mca},
        },
        separators=(",", ":"),
    )


def snapshot_json():
    with state_lock:
        return frame_payload()


def broadcast(payload):
    with clients_lock:
        dead = []
        for q in clients:
            try:
                if q.full():
                    q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            if q in clients:
                clients.remove(q)


def publish_status():
    while not stop.is_set():
        with state_lock:
            payload = frame_payload()
        broadcast(payload)
        stop.wait(1)


POWER_MAX_WINDOW_S = 5.0


def track_power_max(row):
    """Для датчиков мощности (W) держим максимум за последние 5 секунд
    и кладём его прямо в row["max5"], чтобы он уехал в payload как есть."""
    if row.get("unit") != "W" or row.get("value") is None:
        return
    try:
        value = float(row["value"])
    except (TypeError, ValueError):
        return
    now = time.time()
    hist = power_history.setdefault(row["id"], [])
    hist.append((now, value))
    cutoff = now - POWER_MAX_WINDOW_S
    while hist and hist[0][0] < cutoff:
        hist.pop(0)
    row["max5"] = max(v for _, v in hist)


def apply_line(line):
    global bmc_phase, last_line
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        return
    kind = msg.get("t")
    with state_lock:
        last_line = time.time()
        bmc_phase = "live"
        if kind == "snap":
            sensors.clear()
            for row in msg.get("s", []):
                track_power_max(row)
                sensors[row["id"]] = row
        elif kind == "up":
            for row in msg.get("s", []):
                track_power_max(row)
                sensors[row["id"]] = row
        else:
            return
        payload = frame_payload()
    broadcast(payload)


def take_esp(obj):
    sid = str(obj.get("id") or "")
    if not sid.startswith("sensor/") or sid in ESP_SKIP or obj.get("name") in ESP_SKIP:
        esp_sensors.pop(sid, None)
        return False
    rec = esp_sensors.get(sid)
    if rec is None:
        raw_name = sid.split("/", 1)[-1]
        rec = {"id": sid, "name": ESP_NAMES.get(raw_name, raw_name), "value": None, "unit": "", "ord": 9}
        esp_sensors[sid] = rec
    if obj.get("name"):
        rec["name"] = ESP_NAMES.get(obj["name"], obj["name"])
        rec["ord"] = ESP_ORDER.get(rec["name"], 9)
    if "value" in obj and obj["value"] is not None:
        rec["value"] = obj["value"]
    if sid in LOOP_TEMPS:
        v = rec["value"]
        rec["st"] = "crit" if isinstance(v, (int, float)) and v >= LOOP_CRIT_C else "ok"
    if obj.get("uom"):
        rec["unit"] = obj["uom"]
    return True


def handle_esp_block(block):
    global esp_phase, esp_last
    event = ""
    data = ""
    for line in block.decode("utf-8", "replace").splitlines():
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data = line.split(":", 1)[1].strip()
    if event != "state" or not data:
        return
    try:
        obj = json.loads(data)
    except json.JSONDecodeError:
        return
    with state_lock:
        if not take_esp(obj):
            return
        esp_phase = "live"
        esp_last = time.time()
        payload = frame_payload()
    broadcast(payload)


def ping_loop():
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    while not stop.is_set():
        try:
            done = subprocess.run(
                ["ping", "-n", "1", "-w", "800", ESP_HOST],
                capture_output=True,
                creationflags=flags,
            )
            ok = done.returncode == 0
        except Exception:
            ok = False
        with state_lock:
            esp_pings.append(ok)
            del esp_pings[:-PING_WINDOW]
        stop.wait(1)


def read_stage(lines, previous):
    """Разбор ответа STAGE_CHECK_SH. Возвращает (номер стадии или None, mca).

    None значит «неизвестно». «Выкл» (0) только если BMC прямо ответил PGOOD=0.
    """
    pgood = None
    boot_name = None
    mca = ""
    for l in lines:
        if l.startswith("PGOOD="):
            pgood = l[len("PGOOD="):].strip()
        elif l.startswith("BOOT="):
            # пример: s "xyz.openbmc_project.State.Boot.Progress.ProgressStages.MotherboardInit"
            boot_name = l.rsplit(".", 1)[-1].rstrip('"').strip()
        elif l.startswith("MCA="):
            mca = l[len("MCA="):].strip()
    if pgood == "0":
        return 0, ""
    if pgood != "1":
        return None, ""
    # питание есть, а стадия не прочиталась: держим прошлую, только если хост был включён
    return STAGE_ORDER.get(boot_name, previous or None), mca


def stage_loop():
    global stage_idx, stage_mca
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    while not stop.is_set():
        try:
            proc = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SSH_HOST, "sh", "-s"],
                input=STAGE_CHECK_SH.encode("utf-8"), capture_output=True,
                timeout=STAGE_TIMEOUT, creationflags=flags,
            )
            out_lines = proc.stdout.decode("utf-8", "replace").splitlines()
        except Exception as exc:
            print("stage:", type(exc).__name__, file=sys.stderr)
            out_lines = []
        with state_lock:
            stage_idx, stage_mca = read_stage(out_lines, stage_idx)
            payload = frame_payload()
        broadcast(payload)
        stop.wait(4)


def esp_loop():
    global esp_phase
    while not stop.is_set():
        try:
            req = urllib.request.Request(ESP_URL)
            with urllib.request.urlopen(req, timeout=8) as resp:
                try:
                    resp.fp.raw._sock.settimeout(20)
                except Exception:
                    pass
                buf = b""
                while not stop.is_set():
                    chunk = resp.read(2048)
                    if not chunk:
                        break
                    buf += chunk.replace(b"\r\n", b"\n")
                    while b"\n\n" in buf:
                        block, buf = buf.split(b"\n\n", 1)
                        handle_esp_block(block)
        except Exception as exc:
            with state_lock:
                esp_phase = "down"
            print("esp:", exc, file=sys.stderr)
        if stop.is_set():
            break
        stop.wait(2)


def drain_stderr(pipe):
    for line in pipe:
        text = line.rstrip()
        if text:
            print("bmc:", text, file=sys.stderr)


_job = None  # держим описатель открытым, пока жив монитор


def tie_to_monitor(proc):
    """Windows сама не закрывает дочерний ssh. Job Object закроет его вместе с монитором,
    даже если монитор остановили принудительно."""
    global _job
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("Basic", BASIC), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    if _job is None:
        job = k32.CreateJobObjectW(None, None)
        info = EXTENDED()
        info.Basic.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not job or not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            print("job: ошибка", ctypes.get_last_error(), file=sys.stderr)
            return
        _job = job
    if not k32.AssignProcessToJobObject(_job, int(proc._handle)):
        print("job: ошибка", ctypes.get_last_error(), file=sys.stderr)


def bmc_loop():
    global bmc_ok
    while not stop.is_set():
        proc = subprocess.Popen(
            [
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",
                SSH_HOST, "python", "-u", "-",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        tie_to_monitor(proc)
        threading.Thread(target=drain_stderr, args=(proc.stderr,), daemon=True).start()
        with state_lock:
            bmc_phase = "connecting"
        print("BMC: читаю датчики", flush=True)
        try:
            proc.stdin.write(REMOTE)
            proc.stdin.close()
            for line in proc.stdout:
                if stop.is_set():
                    break
                apply_line(line)
        except Exception as exc:
            print("bmc:", exc, file=sys.stderr)
        finally:
            with state_lock:
                bmc_phase = "down"
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        if stop.is_set():
            break
        print("BMC: связь оборвалась, повтор через 2 с", flush=True)
        stop.wait(2)


class BoardServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        if self.path not in ("/api/fan", "/api/power"):
            self.send_error(404)
            return
        # Команду принимаем только от своей страницы. Чужой сайт не может послать
        # application/json без разрешения (мы его не даём), а проверка Host
        # закрывает подмену адреса через DNS.
        own = ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if self.headers.get("Host") not in own or kind != "application/json":
            self.close_connection = True  # тело запроса не читаем
            self.send_error(403)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            body = {}
        if self.path == "/api/power":
            ok, msg = apply_power(str(body.get("action") or ""))
        else:
            ok, msg = apply_fan_level(str(body.get("level") or ""))
        resp = json.dumps({"ok": ok, "msg": msg}).encode("utf-8")
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)

    def do_GET(self):
        if self.path.startswith("/events"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = queue.Queue(maxsize=1)
            q.put(snapshot_json())
            with clients_lock:
                clients.append(q)
            try:
                while not stop.is_set():
                    try:
                        payload = q.get(timeout=15)
                    except queue.Empty:
                        payload = None
                    if payload:
                        self.wfile.write(f"data: {payload}\n\n".encode())
                    else:
                        self.wfile.write(b":\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            finally:
                with clients_lock:
                    if q in clients:
                        clients.remove(q)
            return
        if self.path != "/":
            self.send_error(404)
            return
        body = HTML.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# Журнал для разбора за дни и недели: одна строка в LOG_EVERY секунд, файл на сутки.
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
LOG_EVERY = 10
LOG_COLUMNS = (
    "time", "stage",
    "psu_input_w", "bmc_total_w", "gpu_w",
    "water_in_c", "water_out_c", "air_c", "flow_lpm", "loop_heat_w",
    "fan_duty_pct", "fan1_rpm", "fan2_rpm", "fan3_rpm", "fan4_rpm",
    "ambient_c", "cpu_core_max_c", "gpu_core_max_c", "gpu_mem_max_c", "dimm_max_c",
    "vrm_max_c", "pcie_c", "psu_temp_max_c", "server_fan_avg_rpm",
)


def log_row():
    """Строка журнала или None, если данных нет. Вызывать, уже держа state_lock.

    Старые значения после обрыва связи не пишутся: ячейка остаётся пустой.
    """
    now = time.time()
    bmc_ok_now = bmc_phase == "live" and now - last_line < 8
    esp_ok_now = esp_phase == "live" and now - esp_last < 8
    if not (bmc_ok_now or esp_ok_now):
        return None
    row = dict.fromkeys(LOG_COLUMNS, "")
    row["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if stage_idx is not None:
        row["stage"] = stage_idx  # 0 выключен ... 7 загрузка ОС и дальше
    if bmc_ok_now:
        rows = [r for r in sensors.values() if isinstance(r.get("value"), (int, float))]

        def pick(unit, pattern):
            return [r["value"] for r in rows
                    if r.get("unit") == unit and re.fullmatch(pattern, r.get("name", ""))]

        for column, unit, pattern, func in (
            ("psu_input_w", "W", r"psu \w+ pin", sum),
            ("bmc_total_w", "W", r"total", max),
            ("gpu_w", "W", r"p\d+ gpu\d+", sum),
            ("ambient_c", "C", r"ambient", max),
            ("cpu_core_max_c", "C", r"p\d+ core\d+", max),
            ("gpu_core_max_c", "C", r"gpu\d+ core", max),
            ("gpu_mem_max_c", "C", r"gpu\d+ mem", max),
            ("dimm_max_c", "C", r"dimm\d+", max),
            ("vrm_max_c", "C", r"p\d+ (vcs|vdd|vddr|vdn)", max),
            ("pcie_c", "C", r"pcie", max),
            ("psu_temp_max_c", "C", r"psu \w+ temp\d", max),
            ("server_fan_avg_rpm", "rpm", r"fan\d+ \d+", lambda v: sum(v) / len(v)),
        ):
            values = pick(unit, pattern)
            if values:
                row[column] = round(func(values), 1)
    if esp_ok_now:
        for column, name in (
            ("water_in_c", "Radiator in"), ("water_out_c", "Radiator out"), ("air_c", "Air"),
            ("flow_lpm", "Flow"), ("fan_duty_pct", "Fan duty"),
            ("fan1_rpm", "Fan 1"), ("fan2_rpm", "Fan 2"), ("fan3_rpm", "Fan 3"), ("fan4_rpm", "Fan 4"),
        ):
            value = (esp_sensors.get("sensor/" + name) or {}).get("value")
            if isinstance(value, (int, float)) and value == value:  # не NaN
                row[column] = round(value, 2)
        t_in, t_out, flow = row["water_in_c"], row["water_out_c"], row["flow_lpm"]
        if "" not in (t_in, t_out, flow):
            # вода: 1 л ~ 1 кг, 4180 Дж/(кг*K). Погрешность датчиков сильно влияет на малую разницу.
            row["loop_heat_w"] = round(flow / 60 * 4180 * (t_in - t_out))
    return row


def log_loop():
    pending = []  # если файл занят (открыт в Excel), строки ждут здесь
    complained = False
    while not stop.wait(LOG_EVERY):
        with state_lock:
            row = log_row()
        if row:
            pending.append(row)
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            while pending:
                day = pending[0]["time"][:10]
                batch = [r for r in pending if r["time"][:10] == day]
                path = os.path.join(LOG_DIR, "ac922-%s.csv" % day)
                with open(path, "a", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=LOG_COLUMNS)
                    if f.tell() == 0:
                        writer.writeheader()
                    writer.writerows(batch)
                del pending[:len(batch)]
            complained = False
        except OSError as exc:
            if not complained:
                print("log:", exc, file=sys.stderr)
                complained = True
            del pending[:-8640]  # не больше суток в памяти


def main():
    threading.Thread(target=bmc_loop, daemon=True).start()
    threading.Thread(target=stage_loop, daemon=True).start()
    threading.Thread(target=esp_loop, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()
    threading.Thread(target=publish_status, daemon=True).start()
    threading.Thread(target=taskbar_loop, daemon=True).start()
    server = BoardServer((HOST, PORT), Handler)
    threading.Thread(target=log_loop, daemon=True).start()
    print(f"http://{HOST}:{PORT}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop.set()
        server.shutdown()


if __name__ == "__main__":
    main()

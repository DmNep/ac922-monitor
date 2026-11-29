#!/usr/bin/env python3
"""Узкая веб-морда AC922.

Датчики BMC (OpenBMC), датчики блоков питания и расход жидкости с ESP32.
Дальше сюда же добавятся температуры радиатора.

Запуск: python board.py
Страница: http://127.0.0.1:8765/
Читает BMC по SSH, ничего на сервере не меняет.

Настройки: board.local.json (см. board.local.example.json) или переменные
окружения AC922_BMC_SSH и ESP_HOST.
"""

import json
import os
import queue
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

# Свои пороги по температурам блоков питания (temp1..temp3), °C.
# ПРЕДВАРИТЕЛЬНЫЕ: в дежурном режиме было 21-28 °C, под нагрузкой ещё не замеряли.
# После замеров под нагрузкой поменяйте здесь и перезапустите страницу.
PSU_WARN_C = 50   # "внимание" от этого значения
PSU_CRIT_C = 65   # "авария" от этого значения

# Скрипт выполняется на BMC (Python 2.7 + dbus). Печатает JSON-строки в stdout.
REMOTE = r"""
from __future__ import print_function
import glob, json, os, sys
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


def emit(kind, rows):
    sys.stdout.write(json.dumps({"t": kind, "s": rows}, separators=(",", ":")) + "\n")
    sys.stdout.flush()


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
    sys.stderr.write("scan start\n")
    sys.stderr.flush()
    tree = mapper.GetSubTree("/xyz/openbmc_project/sensors", 0, ["xyz.openbmc_project.Sensor.Value"])
    sys.stderr.write("scan paths %d\n" % len(tree))
    sys.stderr.flush()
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
            sys.stderr.write("read %s: %s\n" % (path, exc))
            sys.stderr.flush()
        done += 1
        if done % 24 == 0:
            sys.stderr.write("scan %d\n" % done)
            sys.stderr.flush()
    sys.stderr.write("scan done %d\n" % len(cache))
    sys.stderr.flush()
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
<title>AC922</title>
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
</style>
</head>
<body>
<header>
  <h1>AC922</h1>
  <div class="meta"><span id="dot" class="dot off">●</span> <span id="state">подключение</span></div>
</header>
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
  psu: "БП · пороги __PSU_WARN_C__/__PSU_CRIT_C__ °C",
  fan_tach: "Вентиляторы",
  power: "Мощность",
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
  node.val.textContent = fmt(s.value, s.unit);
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
  if (s.id !== "sensor/WiFi signal") return;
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
}
function setState(text, on) {
  document.getElementById("state").textContent = text;
  document.getElementById("dot").className = on ? "dot" : "dot off";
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
    else document.getElementById("dot").className = "dot";
    return;
  }
  if (msg.esp || msg.espLoss !== undefined) applyEsp(msg.esp || [], msg.espPhase || "live", msg.espLoss);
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
    document.getElementById("state").textContent = "в эфире · " + bits.join(" · ");
    document.getElementById("dot").className = "dot";
  }
};
</script>
</body>
</html>
"""

def with_limits(text):
    return (text.replace("__PSU_WARN_C__", str(PSU_WARN_C))
                .replace("__PSU_CRIT_C__", str(PSU_CRIT_C)))


REMOTE = with_limits(REMOTE)
HTML = with_limits(HTML)

clients = []
clients_lock = threading.Lock()
state_lock = threading.Lock()
sensors = {}
bmc_phase = "connecting"  # connecting | live | down
last_line = 0.0
esp_sensors = {}
esp_phase = "connecting"
esp_last = 0.0
esp_pings = []
stop = threading.Event()
ESP_ORDER = {name: i for i, name in enumerate((
    "Сигнал Wi-Fi",  # первым: стоит сразу под строкой «Потеря пакетов»
    "Расход", "Вход радиатора", "Выход радиатора", "Воздух",
    "Вент. 1", "Вент. 2", "Вент. 3", "Вент. 4", "ШИМ вент.",
))}
PING_WINDOW = 20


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
                sensors[row["id"]] = row
        elif kind == "up":
            for row in msg.get("s", []):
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


def main():
    threading.Thread(target=bmc_loop, daemon=True).start()
    threading.Thread(target=esp_loop, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()
    threading.Thread(target=publish_status, daemon=True).start()
    server = BoardServer((HOST, PORT), Handler)
    print(f"http://{HOST}:{PORT}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop.set()
        server.shutdown()


if __name__ == "__main__":
    main()

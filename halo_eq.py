#!/usr/bin/env python3
"""Halo EQ: Linux PEQ app for TANCHJIM DSP dongles (KT Micro, USB 31b2), e.g. BUNNY DSP.

Device protocol from jeromeof/devicePEQ (ktmicroUsbHidHandler.js). Preset API from the
official TANCHJIM Android app (angelapi.tanchjim.com); browsing needs no login.
"""
import bisect
import cmath
import glob
import html
import json
import math
import os
import re
import select
import shutil
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

API = "https://angelapi.tanchjim.com/api/v1/eqManage/"
# USB product name -> preset list name on TANCHJIM's server (DeviceBaseInfo in the official app)
MODELS = {"TANCHJIM-DSP S": "DSP S", "TANCHJIM-ONE DSP": "ONE", "TANCHJIM TANYA DSP": "TANYA",
          "TANCHJIM-ZERO DSP": "ZERO", "TANCHJIM-ZERO ULTIMA DSP": "ZERO ULTIMA", "TANCHJIM-EA FORCE": "EA FORCE",
          "TANCHJIM-FOLA": "FOLA", "FISSION-Rational HiFi Edition": "FISSION", "TANCHJIM-STARGATE II": "STARGATE II",
          "TANCHJIM-FISSION  DSP": "FISSION", "TANCHJIM FISSION": "FISSION", "TANCHJIM-ORIGIN AT": "ORIGIN AT",
          "TANCHJIM-SPACE": "SPACE", "TANCHJIM-LUNA": "LUNA", "TANCHJIM-LUNA AT": "LUNA AT",
          "TANCHJIM BUNNY DSP": "BUNNY", "TANCHJIM-DSP M": "DSP M", "TANCHJIM-SPACE II": "SPACE II",
          "TANCHJIM-SPACE PRO": "SPACE PRO", "TANCHJIM-SPACE PRO AT": "SPACE PRO AT", "TANCHJIM-OLA II DSP": "OLA II",
          "TANCHJIM-RITA DSP": "RITA DSP", "TANCHJIM-PINTO DSP": "PINTO DSP", "BUNNY FOR GAMING": "BUNNY",
          "TANCHJIM-RITA AT DSP": "RITA AT DSP"}
# writes only where devicePEQ confirms this register layout; anything else is read-only
VERIFIED = ("TANCHJIM BUNNY DSP", "TANCHJIM-ONE DSP", "TANCHJIM FISSION", "TANCHJIM-FISSION  DSP")
BANDS = 5
TYPE_CODE = {"PEAKING": 0, "LOW_SHELF": 3, "HIGH_SHELF": 4, "LOW_PASS": 1}
CODE_TYPE = {v: k for k, v in TYPE_CODE.items()}
TYPE_LABEL = {"PEAKING": "PK", "LOW_SHELF": "LS", "HIGH_SHELF": "HS", "LOW_PASS": "LP"}
LP_BAND = 4  # the official app only ever puts a low-pass on the last band (DSPCommand.getTypeCQGain)
# iirStrFormat spellings on TANCHJIM's server
FORMAT = {"PEAKING": "PEAKING", "LOW_SHELF": "LOW_SHELF", "LOWSHELF": "LOW_SHELF", "HIGH_SHELF": "HIGH_SHELF",
          "HIGHSHELF": "HIGH_SHELF", "LOWPASS": "LOW_PASS", "LOW_PASS": "LOW_PASS"}
GAME_PLATFORMS = {"Phone": 1, "PC": 2, "Switch": 3}
FILES = "https://cosgz.tanchjim.com/"  # where AutoEQ measurement and target curves live
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "halo-eq"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "halo-eq"
CACHE = CACHE_DIR / "curves"
CURVE_LIST = CACHE_DIR / "curve-list.json"  # so the IEM graph works when the server is down
# many community presets only have Chinese names; this keyless endpoint translates them to English
TRANSLATE = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=en&dt=t"
TCACHE = CACHE_DIR / "translations.json"
SETTINGS = CONFIG_DIR / "settings.json"
CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
STORE = CONFIG_DIR / "presets.json"
FAVS = CONFIG_DIR / "favorites.json"
OLD_STORE = Path.home() / ".config/bunnyeq/presets.json"  # name before the rebrand
FS = 48000
FLAT = [["PEAKING", f, 0.0, 1.0] for f in (60, 250, 1000, 4000, 12000)]
GRID_F = [20 * 1000 ** (i / 300) for i in range(301)]  # graph x points, 20 Hz..20 kHz log-spaced

# --- device (HID report 0x4B: reg 0 0 0 cmd 0 d0 d1 d2 d3) ---
REPORT, READ, WRITE, COMMIT = 0x4B, 0x52, 0x57, 0x53
BAND_REG, PREAMP_REG, SLOT_REG, MIC_REG = 0x26, 0x66, 0x24, 0x65
SLOT_ON, SLOT_OFF = 0x03, 0x02
UDEV_RULE_PATH = Path("/etc/udev/rules.d/70-ktmicro-dsp.rules")
UDEV_RULE = ("# Let the logged-in user talk to KT Micro DSP dongles (TANCHJIM BUNNY DSP etc.) over hidraw.\n"
             'KERNEL=="hidraw*", ATTRS{idVendor}=="31b2", TAG+="uaccess"\n')
UDEV_CMD = (f"echo 'KERNEL==\"hidraw*\", ATTRS{{idVendor}}==\"31b2\", TAG+=\"uaccess\"' | "
            f"sudo tee {UDEV_RULE_PATH} >/dev/null && "
            "sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw")


class Unsafe(Exception):
    pass


def packet(reg, cmd, data=b""):
    return bytes([REPORT, reg, 0, 0, 0, cmd, 0]) + data.ljust(4, b"\0")


def allowed(i, t):
    return t in TYPE_CODE and (t != "LOW_PASS" or i == LP_BAND)


def clamp(bands, preamp):
    """Round to what the device stores and keep every value in the safe range."""
    c = lambda v, lo, hi: max(lo, min(hi, v))  # noqa: E731
    return ([[t if allowed(i, t) else "PEAKING", round(c(f, 20, 20000)), round(c(g, -12, 12), 1), round(c(q, 0.1, 10), 3)]
             for i, (t, f, g, q) in enumerate(bands)], round(c(preamp, -12, 0)))


def sane(bands, preamp):
    return all(allowed(i, b[0]) for i, b in enumerate(bands)) and (bands, preamp) == clamp(bands, preamp)


def has_ktmicro_hidraw():
    """Cheap sysfs check used for hotplug polling without opening /dev/hidraw."""
    for d in glob.glob("/sys/class/hidraw/hidraw*"):
        try:
            if "HID_ID=0003:000031B2:" in Path(d, "device/uevent").read_text():
                return True
        except OSError:
            continue
    return False


class Device:
    def __init__(self, bunny_serial=None):
        self.fd = None
        for d in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
            try:
                uevent = dict(line.split("=", 1) for line in Path(d, "device/uevent").read_text().splitlines()
                              if "=" in line)
            except OSError:
                continue  # unplugged while scanning
            hid_id = uevent.get("HID_ID", "")
            if hid_id.startswith("0003:000031B2:"):
                self.name = uevent.get("HID_NAME", "")
                self.serial = uevent.get("HID_UNIQ", "")
                self.bunny = hid_id == "0003:000031B2:00001112" and self.name.endswith("TANCHJIM BUNNY DSP")
                if bunny_serial is not None and (not self.bunny or self.serial != bunny_serial):
                    continue
                # HID_NAME is "<manufacturer> <product>"; endswith keeps SPACE from matching SPACE PRO
                self.readonly = None if self.name.endswith(VERIFIED) else \
                    f"{self.name} is not a confirmed model, so the app only reads from it"
                self.abbr = next((a for k, a in MODELS.items() if self.name.endswith(k)), None)
                self.path = "/dev/" + os.path.basename(d)
                self.fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
                return
        raise OSError("TANCHJIM DSP not plugged in")

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def send(self, reg, cmd, data=b""):
        os.write(self.fd, packet(reg, cmd, data))

    def ask(self, reg, cmd, data=b""):
        try:  # drop stale replies (band writes are not always ACKed)
            while os.read(self.fd, 64):
                pass
        except BlockingIOError:
            pass
        self.send(reg, cmd, data)
        deadline = time.monotonic() + 1.0
        while (remaining := deadline - time.monotonic()) > 0 and select.select([self.fd], [], [], remaining)[0]:
            r = os.read(self.fd, 64)
            if not r:
                raise OSError("TANCHJIM DSP disconnected")
            if len(r) >= 11 and r[0] == REPORT and r[1] == reg and r[5] == cmd:
                return r[1:]
        raise TimeoutError(f"device did not answer (reg 0x{reg:02x})")

    def read(self):
        bands = []
        for i in range(BANDS):
            gain, freq = struct.unpack("<hH", self.ask(BAND_REG + 2 * i, READ)[6:10])
            q, t = struct.unpack("<HB", self.ask(BAND_REG + 2 * i + 1, READ)[6:9])
            bands.append([CODE_TYPE.get(t, f"unknown type {t}"), freq, gain / 10, q / 1000])
        preamp = struct.unpack("b", self.ask(PREAMP_REG, READ)[6:7])[0]
        return bands, preamp

    def enabled(self):
        return self.ask(SLOT_REG, READ, bytes([SLOT_ON]))[6] != SLOT_OFF

    def set_enabled(self, on):
        self.ask(SLOT_REG, WRITE, bytes([SLOT_ON if on else SLOT_OFF]))

    def write(self, bands, preamp):
        if self.readonly:
            raise Unsafe(self.readonly)
        bands, preamp = clamp(bands, preamp)
        if not self.enabled():
            self.set_enabled(True)
        for i, (t, f, g, q) in enumerate(bands):
            self.send(BAND_REG + 2 * i, WRITE, struct.pack("<hH", round(g * 10), f))
            self.send(BAND_REG + 2 * i + 1, WRITE, struct.pack("<HB", round(q * 1000), TYPE_CODE[t]))
        self.send(PREAMP_REG, WRITE, struct.pack("b", preamp))
        got = self.read()
        if got != (bands, preamp) or not self.enabled():
            raise Unsafe(f"Device read back different values, so nothing was saved to its memory.\n"
                         f"The dongle goes silent with unsaved changes: unplug and replug it to restore the saved EQ.\n"
                         f"Sent: {bands} preamp {preamp}\nGot: {got[0]} preamp {got[1]}")
        self.save()

    def save(self):
        self.send(0, COMMIT)  # saves to the dongle's flash; callers only get here after a matching read-back
        self.close()  # the dongle re-enumerates after saving, so this handle is dead

    def mic(self):
        return struct.unpack("b", self.ask(MIC_REG, READ)[6:7])[0] // 2  # stored as dB x 2, app shows whole dB

    def set_mic(self, db):
        if self.readonly:
            raise Unsafe(self.readonly)
        db = round(max(-15, min(15, db)))  # official app's slider range
        self.send(MIC_REG, WRITE, struct.pack("b", db * 2))
        if self.mic() != db:
            raise Unsafe("Device read back a different mic gain, so nothing was saved.\n"
                         "Unplug and replug the dongle to restore the saved settings.")
        self.save()


# --- filter math (RBJ cookbook biquads) ---
def biquad(t, f, g, q):
    A = 10 ** (g / 40)
    w = 2 * math.pi * f / FS
    c, a = math.cos(w), math.sin(w) / (2 * q)
    if t == "PEAKING":
        return (1 + a * A, -2 * c, 1 - a * A), (1 + a / A, -2 * c, 1 - a / A)
    if t == "LOW_PASS":  # gain does nothing here
        return ((1 - c) / 2, 1 - c, (1 - c) / 2), (1 + a, -2 * c, 1 - a)
    s = 2 * math.sqrt(A) * a
    if t == "LOW_SHELF":
        return ((A * ((A + 1) - (A - 1) * c + s), 2 * A * ((A - 1) - (A + 1) * c), A * ((A + 1) - (A - 1) * c - s)),
                ((A + 1) + (A - 1) * c + s, -2 * ((A - 1) + (A + 1) * c), (A + 1) + (A - 1) * c - s))
    return ((A * ((A + 1) + (A - 1) * c + s), -2 * A * ((A - 1) + (A + 1) * c), A * ((A + 1) + (A - 1) * c - s)),
            ((A + 1) - (A - 1) * c + s, 2 * ((A - 1) - (A + 1) * c), (A + 1) - (A - 1) * c - s))


GRID_Z = [cmath.exp(-2j * math.pi * f / FS) for f in GRID_F]
GRID_PHI = [math.sin(math.pi * f / FS) ** 2 for f in GRID_F]
SPARK_F = [20 * 1000 ** (i / 48) for i in range(49)]
SPARK_PHI = [math.sin(math.pi * f / FS) ** 2 for f in SPARK_F]


def _grid_eval(bands, phis):
    """Exact RBJ magnitude response over a precomputed sin^2(w/2) grid (zero complex overhead)."""
    terms = []
    for band in bands:
        (b0, b1, b2), (a0, a1, a2) = biquad(*band)
        bs = (b0 + b1 + b2) * 0.5
        as_ = (a0 + a1 + a2) * 0.5
        terms.append((bs * bs, 4.0 * b0 * b2, b1 * (b0 + b2),
                      as_ * as_, 4.0 * a0 * a2, a1 * (a0 + a2)))
    log10 = math.log10
    out = []
    for p in phis:
        om = 1.0 - p
        num_prod, den_prod = 1.0, 1.0
        for b_dc, b_4, b_m, a_dc, a_4, a_m in terms:
            n = b_dc - p * (b_4 * om + b_m)
            d = a_dc - p * (a_4 * om + a_m)
            num_prod *= n if n > 1e-30 else 1e-30
            den_prod *= d if d > 1e-30 else 1e-30
        out.append(10.0 * log10(num_prod / den_prod))
    return out


def response_grid(bands):
    """dB at every GRID_F point; coefficients computed once per band, not per point."""
    return _grid_eval(bands, GRID_PHI)


def sparkline_grid(bands):
    """Compact 49-point response curve for preset card sparklines."""
    return _grid_eval(bands, SPARK_PHI)


def response(bands, preamp, f):
    z = cmath.exp(-2j * math.pi * f / FS)
    db = preamp
    for band in bands:
        b, a = biquad(*band)
        db += 20 * math.log10(abs((b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)))
    return db


def suggested_preamp(bands):
    """Recommended integer preamp (in -12..0 dB) to prevent clipping from boosted bands."""
    peak = max(0.0, max(response_grid(bands)))
    return max(-12, min(0, math.floor(-peak))), peak


# --- presets ---
def parse_code(code, types=""):
    """App share format: 'gain freq q' per band, space separated."""
    v = [float(s) for s in code.split()]
    types = [FORMAT.get(t.upper(), "PEAKING") for t in types.split()]
    bands = [[types[i] if i < len(types) and allowed(i, types[i]) else "PEAKING", v[3 * i + 1], v[3 * i], v[3 * i + 2]]
             for i in range(min(len(v) // 3, BANDS))]
    return bands + [list(b) for b in FLAT[len(bands):]]


def to_code(bands):
    return " ".join(f"{g:g} {f:g} {q:g}" for _, f, g, q in bands)


APO_TYPES = {"PK": "PEAKING", "PEQ": "PEAKING", "LS": "LOW_SHELF", "LSC": "LOW_SHELF", "LSQ": "LOW_SHELF",
             "HS": "HIGH_SHELF", "HSC": "HIGH_SHELF", "HSQ": "HIGH_SHELF"}
APO_FILTER = re.compile(r"Filter\s*\d*\s*:\s*ON\s+(\w+)\s+Fc\s+([\d.]+)\s*Hz(?:\s+Gain\s+([-\d.]+)\s*dB)?(?:\s+Q\s+([\d.]+))?", re.I)


def parse_apo(text):
    """Equalizer APO / AutoEQ ParametricEQ.txt -> (bands, preamp, dropped filter count)."""
    found = APO_FILTER.findall(text)
    filters = [[APO_TYPES[t.upper()], float(f), float(g or 0), float(q or 0.707)] for t, f, g, q in found
               if t.upper() in APO_TYPES]
    if not filters:
        raise ValueError("no PK/LS/HS filters found")
    # the dongle has 5 bands: keep the 5 strongest, in frequency order
    keep = sorted(sorted(filters, key=lambda b: -abs(b[2]))[:BANDS], key=lambda b: b[1])
    pre = re.search(r"Preamp:\s*([-\d.]+)", text, re.I)
    return keep + [list(b) for b in FLAT[len(keep):]], float(pre.group(1)) if pre else 0.0, len(found) - len(keep)


def to_apo(bands, preamp):
    kind = {"PEAKING": "PK", "LOW_SHELF": "LSC", "HIGH_SHELF": "HSC"}
    return f"Preamp: {preamp:g} dB\n" + "".join(
        f"Filter {i + 1}: ON LPQ Fc {f:g} Hz Q {q:g}\n" if t == "LOW_PASS" else
        f"Filter {i + 1}: ON {kind[t]} Fc {f:g} Hz Gain {g:g} dB Q {q:g}\n" for i, (t, f, g, q) in enumerate(bands))


def from_api(x):
    return {"name": x.get("eqNameEn") or x.get("eqName") or "?",
            "author": (x.get("member") or {}).get("name") or "",
            "detail": x.get("eqDetailEn") or x.get("eqDetail") or "",
            "likes": x.get("likeCnt") or 0, "downloads": x.get("downloadCnt") or 0,
            "bands": parse_code(x["eqData"], x.get("iirStrFormat") or ""), "preamp": x.get("preamp") or 0}


def parse_curve(text):
    """Measurement/target file ('freq dB' per line) -> dB at GRID_F, 1/12-octave smoothed, 0 dB at 1 kHz."""
    pts = sorted(tuple(map(float, ln.replace(",", " ").split()[:2])) for ln in text.splitlines()
                 if re.match(r"\s*[\d.]+[\s,]+-?[\d.]+", ln))
    fs = [f for f, _ in pts]
    out = []
    for f in GRID_F:
        lo, hi = bisect.bisect_left(fs, f / 2 ** (1 / 24)), bisect.bisect_right(fs, f * 2 ** (1 / 24))
        if hi > lo:
            out.append(sum(d for _, d in pts[lo:hi]) / (hi - lo))
        else:  # sparse file: nearest point on a log scale
            i = bisect.bisect_left(fs, f)
            j = min((k for k in (i - 1, i) if 0 <= k < len(fs)), key=lambda k: abs(math.log(fs[k] / f)))
            out.append(pts[j][1])
    ref = out[min(range(len(GRID_F)), key=lambda i: abs(GRID_F[i] - 1000))]
    return [d - ref for d in out]


def from_autoeq(d, name):
    kind = lambda t: "LOW_SHELF" if "low" in t.lower() else "HIGH_SHELF" if "high" in t.lower() else "PEAKING"  # noqa: E731
    bands = [[kind(f["type"]), f["fc"], f["gain"], f["q"]] for f in d["filters"]][:BANDS]
    return {"name": name, "detail": "Generated by TANCHJIM AutoEQ.",
            "bands": bands + [list(b) for b in FLAT[len(bands):]], "preamp": d.get("preamp") or 0}


def from_game(x):
    return {"name": x.get("gameNameEn") or x.get("gameNameZh") or "?",
            "detail": x.get("gameDetailEn") or x.get("gameDetailZh") or "",
            "bands": parse_code(x["gameEqData"], x.get("iirStrFormat") or ""), "preamp": 0}


def selftest():
    assert packet(0x26, WRITE, struct.pack("<hH", -30, 1000)) == bytes([0x4B, 0x26, 0, 0, 0, 0x57, 0, 0xE2, 0xFF, 0xE8, 0x03])
    assert abs(response([["PEAKING", 1000, 6.0, 1.0]], 0, 1000) - 6.0) < 0.01
    assert abs(response([["LOW_SHELF", 100, -4.0, 0.7]], 0, 20) + 4.0) < 0.3
    assert abs(response([["HIGH_SHELF", 8000, 3.0, 0.7]], 0, 20) - 0.0) < 0.1
    p = from_api({"eqData": "-4 30 0.3 -6 200 0.5", "iirStrFormat": "LOW_SHELF PEAKING", "eqName": "x"})
    assert p["bands"][0] == ["LOW_SHELF", 30.0, -4.0, 0.3] and len(p["bands"]) == BANDS
    assert parse_code(to_code(p["bands"]))[1] == p["bands"][1]
    assert clamp([["PEAKING", 5, 30.0, 0.0]], 4) == ([["PEAKING", 20, 12.0, 0.1]], 0)
    assert clamp([["PEAKING", 1000, 3.0, 0.7074]], 0)[0][0][3] == 0.707
    assert sane(*clamp(p["bands"], -3)) and not sane([["PEAKING", 0, 0.0, 0.0]], 0)
    assert not sane([["unknown type 7", 100, 0.0, 1.0]], 0)
    pre, peak = suggested_preamp([["PEAKING", 1000, 6.0, 1.0]] + FLAT[1:])
    assert pre == -6 and abs(peak - 6.0) < 0.05
    assert suggested_preamp(FLAT) == (0, 0.0)
    apo = "Preamp: -6.4 dB\nFilter 1: ON LSC Fc 105 Hz Gain 5.5 dB Q 0.70\nFilter 2: ON PK Fc 30 Hz Gain -1 dB Q 1\n" + \
        "".join(f"Filter {i}: ON PK Fc {i * 1000} Hz Gain {i} dB Q 1.5\n" for i in range(3, 9)) + "Filter 9: ON LP Fc 18000 Hz\n"
    bands, pre, dropped = parse_apo(apo)
    assert pre == -6.4 and dropped == 4 and bands[0] == ["LOW_SHELF", 105.0, 5.5, 0.7] and [b[2] for b in bands[1:]] == [5, 6, 7, 8]
    assert parse_apo(to_apo(bands, -6))[:2] == (bands, -6.0)
    g = from_game({"gameNameEn": "Valorant", "gameEqData": "-4 30 0.3 -6 200 0.5 -3 1400 0.7 -6.5 4300 0.6 0.6 8000 0.9",
                   "iirStrFormat": "PEAKING PEAKING PEAKING PEAKING LOWPASS"})
    assert g["bands"][4] == ["LOW_PASS", 8000.0, 0.6, 0.9] and sane(*clamp(g["bands"], 0))
    assert clamp([["LOW_PASS", 100, 0, 1]] * 2, 0)[0][0][0] == "PEAKING"  # LP only allowed on band 5
    assert not sane([["LOW_PASS", 100, 0.0, 1.0]] + [["PEAKING", 100, 0.0, 1.0]] * 4, 0)
    c = parse_curve("10 0\n1000 5\n2000 8\n20000 2\n")
    assert len(c) == len(GRID_F) and abs(c[150]) < 1e-9 and c[-1] == -3 and c[0] == -5  # 0 dB at 1 kHz
    a = from_autoeq({"preamp": -5.8, "filters": [{"type": "Peaking", "fc": 588, "gain": 3.1, "q": 2.58}]}, "x")
    assert a["bands"][0] == ["PEAKING", 588, 3.1, 2.58] and len(a["bands"]) == BANDS
    bs = [["PEAKING", 1000, 6.0, 1.0], ["LOW_PASS", 9000, 0, 0.8]]
    assert all(abs(a - response(bs, 0, f)) < 1e-9 for a, f in zip(response_grid(bs), GRID_F))
    assert abs(response([["LOW_PASS", 8000, 0, 0.707]], 0, 100)) < 0.01 and response([["LOW_PASS", 8000, 0, 0.707]], 0, 16000) < -10
    rules_file = Path(__file__).resolve().with_name("70-ktmicro-dsp.rules")
    if rules_file.is_file():
        assert rules_file.read_text() == UDEV_RULE
    print("ok")


def probe():
    """Read-only report for owners of other TANCHJIM devices to send back."""
    for d in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            uevent = Path(d, "device/uevent").read_text()
        except OSError:
            continue
        if "31B2" in uevent or "TANCHJIM" in uevent.upper():
            print(os.path.basename(d), *re.findall(r"HID_(?:ID|NAME)=.*", uevent))
            try:
                print("  descriptor:", Path(d, "device/report_descriptor").read_bytes().hex(" "))
            except OSError:
                pass
    try:
        dev = Device()
    except PermissionError:
        return print("KT Micro read test skipped: no permission on /dev/hidraw.\n"
                     "Run install.sh or grant USB access with:\n  " + UDEV_CMD)
    except OSError as e:
        return print("KT Micro read test skipped:", e)
    try:
        print("model:", dev.name, "| preset list:", dev.abbr, "| writes allowed:", not dev.readonly)
        for reg in [SLOT_REG] + [BAND_REG + i for i in range(2 * BANDS)] + [PREAMP_REG, MIC_REG]:
            try:
                print(f"  reg 0x{reg:02x}:", dev.ask(reg, READ, bytes([SLOT_ON]) if reg == SLOT_REG else b"").hex(" "))
            except TimeoutError as e:
                print(f"  reg 0x{reg:02x}:", e)
    finally:
        dev.close()


def remove(lst, row):
    """Remove one row (None: all) without Qt selecting a neighbour, which would load it over the editor."""
    lst.blockSignals(True)
    lst.clear() if row is None else lst.takeItem(row)
    lst.blockSignals(False)


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return [] if default is None else default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False))


def usage():
    print("Halo EQ — Linux PEQ app for TANCHJIM DSP dongles\n"
          "Usage: halo-eq [--probe | --selftest | --help]\n"
          "  --probe     Print read-only HID diagnostics for your connected dongle\n"
          "  --selftest  Run built-in math, parser and safety checks")


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        usage()
        sys.exit()
    if "--selftest" in sys.argv:
        selftest()
        sys.exit()
    if "--probe" in sys.argv:
        probe()
        sys.exit()

# --- UI ---
from urllib.parse import urlencode  # noqa: E402

try:
    from PySide6.QtCore import (QElapsedTimer, QEvent, QIODevice, QLockFile, QPoint, QPointF, QProcess,  # noqa: E402
                                QRectF, QSaveFile, QSize, Qt, QTimer, QUrl, Signal)
    from PySide6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QKeySequence, QLinearGradient,  # noqa: E402
                               QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF, QShortcut)
    from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest  # noqa: E402
    from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QApplication, QComboBox, QDoubleSpinBox,  # noqa: E402
                                   QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                                   QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPushButton,
                                   QSizePolicy, QSpinBox, QSplitter, QStackedWidget, QStyle, QStyledItemDelegate,
                                   QStyleOptionButton, QToolButton, QVBoxLayout, QWidget)
except ModuleNotFoundError as e:
    if e.name and e.name.startswith("PySide6"):
        sys.exit("PySide6 is required for the Halo EQ GUI.\n"
                 "Run install.sh (see README.md) to install Halo EQ and its dependencies.\n"
                 "CLI commands (--probe, --selftest) work without PySide6.")
    raise

try:
    from preview.pipewire import PipeWirePreview, bunny_sink, controls, graph_snapshot  # noqa: E402
except ImportError:
    PipeWirePreview = bunny_sink = controls = graph_snapshot = None

PREVIEW_BACKUP = SETTINGS.with_name("preview-restore.json")
QUICK_TARGETS = ("TANCHJIM", "HARMAN2019", "HARMAN2024-BETA", "5128 DF", "JM1 5128", "ISO11904-1 DF")


def flat_baseline(bands, preamp):
    return preamp == 0 and all(t != "LOW_PASS" and g == 0 for t, _, g, _ in bands)


def store_preview_backup(path, serial, bands, preamp):
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = QSaveFile(str(path))
    data = json.dumps({"serial": serial, "bands": bands, "preamp": preamp}, indent=2).encode()
    if not backup.open(QIODevice.WriteOnly) or backup.write(data) != len(data) or not backup.commit():
        raise OSError(f"Could not save the hardware EQ backup at {path}")


def find_icon():
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    for path in (Path(__file__).resolve().with_name("icon.svg"),
                 data_home / "icons/hicolor/scalable/apps/halo-eq.svg",
                 Path("/usr/share/icons/hicolor/scalable/apps/halo-eq.svg")):
        if path.is_file():
            return QIcon(str(path))
    return QIcon.fromTheme("halo-eq")


FMIN, FMAX = 20, 20000
COLORS = ["#e8585a", "#f0a030", "#4cb860", "#3c9be8", "#b070e0"]
ROLE_META = Qt.UserRole + 1
ROLE_FAV = Qt.UserRole + 2


def format_hz(f):
    if f >= 1000:
        s = f"{f / 1000:.2f}".rstrip("0").rstrip(".")
        return f"{s} kHz"
    return f"{round(f)} Hz"


def clean_preset(p):
    """Strip internal UI caches (like sparklines) before writing JSON to disk."""
    return {k: v for k, v in p.items() if not k.startswith("_")}


def preset_key(p):
    return (p.get("name", ""), p.get("author", ""), tuple(tuple(b) for b in p.get("bands", [])))


def preset_sparkline(p):
    spark = p.get("_spark")
    if spark is None:
        spark = sparkline_grid(p["bands"])
        p["_spark"] = spark
    return spark


def is_headless():
    app = QApplication.instance()
    return app is None or app.platformName() == "offscreen"


def widget_frame_ms(widget):
    scr = widget.screen() if widget else None
    if scr is None and QApplication.instance():
        scr = QApplication.primaryScreen()
    hz = scr.refreshRate() if scr else 60.0
    if hz < 30.0 or hz > 360.0:
        hz = 60.0
    return max(4, round(1000.0 / hz))


def mix_color(a, b, t):
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
        round(a.alpha() + (b.alpha() - a.alpha()) * t),
    )


def kde_theme(pal):
    """Derive a crisp, harmonious color set directly from the active KDE/Qt QPalette."""
    window = pal.color(QPalette.Window)
    base = pal.color(QPalette.Base)
    button = pal.color(QPalette.Button)
    alt = pal.color(QPalette.AlternateBase)
    text = pal.color(QPalette.Text)
    hl = pal.color(QPalette.Highlight)
    hl_text = pal.color(QPalette.HighlightedText)
    link = pal.color(QPalette.Link)
    dark = base.lightness() < 128

    # Derive primary foreground accent from system Link/Highlight with guaranteed contrast
    src = link if link.saturation() >= 40 else hl
    h, s, l, _ = src.getHsl()
    if s < 35:
        accent = QColor("#4aa8f5") if dark else QColor("#2474c4")
    else:
        if dark and l < 150:
            l = 165
        elif not dark and l > 118:
            l = 102
        accent = QColor.fromHsl(h, min(235, max(s, 95)), l)

    # Pick a high-contrast complementary AutoEQ Target curve color so it never blends with EQ curve
    ah = accent.hue()
    if 15 <= ah <= 75:
        target_c = QColor("#5cc8ff") if dark else QColor("#0284c7")
    else:
        target_c = QColor("#f0b429") if dark else QColor("#c68300")

    card_bg = mix_color(window, button, 0.55) if dark else mix_color(base, window, 0.12)
    card_hover = mix_color(card_bg, text, 0.06)
    track_bg = mix_color(base, window, 0.35) if dark else mix_color(window, text, 0.06)
    border = QColor(text)
    border.setAlpha(30 if dark else 34)
    border_strong = QColor(text)
    border_strong.setAlpha(58 if dark else 64)
    muted = QColor(text)
    muted.setAlpha(150)
    faint = QColor(text)
    faint.setAlpha(95)

    return {
        "dark": dark,
        "window": window,
        "base": base,
        "button": button,
        "alt": alt,
        "text": text,
        "muted": muted,
        "faint": faint,
        "border": border,
        "border_strong": border_strong,
        "hl": hl,
        "hl_text": hl_text,
        "accent": accent,
        "target": target_c,
        "card_bg": card_bg,
        "card_hover": card_hover,
        "track_bg": track_bg,
        "key": (window.rgb(), base.rgb(), hl.rgb(), link.rgb(), text.rgb()),
    }


def make_search_icon(color, size=14):
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    pen = QPen(color, 1.5, Qt.SolidLine, Qt.RoundCap)
    p.setPen(pen)
    p.drawEllipse(QRectF(2.2, 2.2, 7.2, 7.2))
    p.drawLine(QPointF(8.5, 8.5), QPointF(12.2, 12.2))
    p.end()
    return QIcon(pm)


class ToggleSwitch(QAbstractButton):
    """Smooth KDE-palette pill switch compatible with QCheckBox API (checked/toggled/blockSignals)."""

    def __init__(self, text="", checked=False, toolTip="", parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setText(text)
        if toolTip:
            self.setToolTip(toolTip)
        self.setCursor(Qt.PointingHandCursor)
        self._pos = 1.0 if checked else 0.0
        self._hover = 0.0
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._step)
        self.setChecked(checked)
        self.toggled.connect(self._kick)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setMinimumSize(self.sizeHint())

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.FontChange, QEvent.StyleChange):
            self.setMinimumSize(self.sizeHint())
            self.updateGeometry()

    def setChecked(self, checked):
        super().setChecked(checked)
        if is_headless() or not self.isVisible():
            self._pos = 1.0 if checked else 0.0
            self.update()
        else:
            self._kick()

    def _kick(self, *_):
        if is_headless():
            self._pos = 1.0 if self.isChecked() else 0.0
            self.update()
            return
        if not self._timer.isActive():
            self._clock.start()
            self._timer.start(widget_frame_ms(self))

    def _step(self):
        dt = min(0.05, max(0.001, self._clock.restart() / 1000.0))
        t_pos = 1.0 if self.isChecked() else 0.0
        t_hov = 1.0 if (self.underMouse() and self.isEnabled()) else 0.0
        k = 1.0 - math.exp(-22.0 * dt)
        self._pos += (t_pos - self._pos) * k
        self._hover += (t_hov - self._hover) * k
        if abs(t_pos - self._pos) < 0.004 and abs(t_hov - self._hover) < 0.004:
            self._pos, self._hover = t_pos, t_hov
            self._timer.stop()
        self.update()

    def enterEvent(self, e):
        super().enterEvent(e)
        self._kick()

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self._kick()

    def sizeHint(self):
        fm = self.fontMetrics()
        t = self.text()
        tw = (max(fm.horizontalAdvance(t), fm.boundingRect(t).width()) + 16) if t else 2
        return QSize(34 + tw, max(22, fm.height() + 4))

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = kde_theme(self.palette())
        enabled = self.isEnabled()
        tw, th_h = 32.0, 18.0
        y0 = (self.height() - th_h) * 0.5
        track = QRectF(1.0, y0, tw, th_h)

        off_c = mix_color(th["button"], th["text"], 0.14 if th["dark"] else 0.18)
        on_c = QColor(th["hl"])
        if self._hover > 0.01:
            on_c = mix_color(on_c, th["accent"], 0.22 * self._hover)
            off_c = mix_color(off_c, th["text"], 0.08 * self._hover)
        fill = mix_color(off_c, on_c, self._pos)
        if not enabled:
            fill.setAlpha(115)

        bd = mix_color(th["border_strong"], th["accent"], self._pos * 0.65)
        if not enabled:
            bd.setAlpha(50)
        p.setPen(QPen(bd, 1.0))
        p.setBrush(fill)
        p.drawRoundedRect(track, th_h * 0.5, th_h * 0.5)

        pad = 2.5
        diam = th_h - pad * 2.0
        tx = track.left() + pad + (tw - diam - pad * 2.0) * self._pos
        knob_c = QColor(th["hl_text"]) if self._pos > 0.4 else mix_color(th["text"], QColor("#ffffff"), 0.4)
        if not enabled:
            knob_c.setAlpha(135)
        p.setPen(Qt.NoPen)
        p.setBrush(knob_c)
        p.drawEllipse(QRectF(tx, track.top() + pad, diam, diam))

        if self.text():
            tc = QColor(th["text"])
            if not enabled:
                tc.setAlpha(110)
            p.setPen(tc)
            p.setFont(self.font())
            p.drawText(QRectF(tw + 8.0, 0, max(10.0, self.width() - tw - 6.0), self.height()),
                       Qt.AlignLeft | Qt.AlignVCenter, self.text())


class SegmentedBar(QWidget):
    """KDE-native segmented switcher with a silky sliding active indicator pill."""
    changed = Signal(int)

    def __init__(self, items, compact=False, parent=None):
        super().__init__(parent)
        self._items = [{"key": k, "label": lbl, "tip": tip, "badge": ""} for k, lbl, tip in items]
        self._idx = 0
        self._hover = -1
        self._compact = compact
        self._rects = []
        self._pill_x = 0.0
        self._pill_w = 0.0
        self._inited = False
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._step)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._recompute_rects()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._recompute_rects()
            self.updateGeometry()

    def count(self):
        return len(self._items)

    def currentIndex(self):
        return self._idx

    def currentKey(self):
        return self._items[self._idx]["key"]

    def setBadge(self, idx, badge):
        if 0 <= idx < len(self._items) and self._items[idx]["badge"] != badge:
            self._items[idx]["badge"] = badge
            self._recompute_rects()
            self.updateGeometry()
            self._snap_or_kick()
            self.update()

    def setCurrentIndex(self, idx, emit=False, animate=True):
        if not (0 <= idx < len(self._items)):
            return
        changed = idx != self._idx
        self._idx = idx
        if not animate or is_headless() or not self.isVisible() or not self._inited:
            self._snap_pill()
        else:
            self._kick()
        self.update()
        if emit and changed:
            self.changed.emit(idx)

    def _display_text(self, it):
        return f"{it['label']} {it['badge']}" if it["badge"] else it["label"]

    def _recompute_rects(self):
        pad_x = 10 if self._compact else 13
        h = 26 if self._compact else 30
        f = QFont(self.font())
        f.setWeight(QFont.DemiBold)
        fm = QFontMetrics(f, self)
        x = 3.0
        rects = []
        for it in self._items:
            txt = self._display_text(it)
            tw = max(fm.horizontalAdvance(txt), fm.boundingRect(txt).width())
            w = max(36, tw + pad_x * 2)
            rects.append(QRectF(x, 3.0, w, h - 6.0))
            x += w + 2.0
        self._rects = rects
        self._total_w = math.ceil(x + 1.0)
        self._total_h = h
        if not self._inited and rects:
            self._snap_pill()

    def _snap_pill(self):
        if 0 <= self._idx < len(self._rects):
            r = self._rects[self._idx]
            self._pill_x, self._pill_w = r.left(), r.width()
            self._inited = True

    def _snap_or_kick(self):
        if is_headless() or not self.isVisible() or not self._inited:
            self._snap_pill()
        else:
            self._kick()

    def _kick(self):
        if is_headless():
            self._snap_pill()
            self.update()
            return
        if not self._timer.isActive():
            self._clock.start()
            self._timer.start(widget_frame_ms(self))

    def _step(self):
        if not (0 <= self._idx < len(self._rects)):
            self._timer.stop()
            return
        dt = min(0.05, max(0.001, self._clock.restart() / 1000.0))
        r = self._rects[self._idx]
        k = 1.0 - math.exp(-24.0 * dt)
        self._pill_x += (r.left() - self._pill_x) * k
        self._pill_w += (r.width() - self._pill_w) * k
        if abs(r.left() - self._pill_x) < 0.35 and abs(r.width() - self._pill_w) < 0.35:
            self._pill_x, self._pill_w = r.left(), r.width()
            self._timer.stop()
        self.update()

    def sizeHint(self):
        return QSize(self._total_w, self._total_h)

    def minimumSizeHint(self):
        return self.sizeHint()

    def _hit(self, pos):
        for i, r in enumerate(self._rects):
            if r.adjusted(-1, -3, 1, 3).contains(pos):
                return i
        return -1

    def mouseMoveEvent(self, e):
        h = self._hit(e.position())
        if h != self._hover:
            self._hover = h
            self.setToolTip(self._items[h]["tip"] if 0 <= h < len(self._items) else "")
            self.update()

    def leaveEvent(self, _):
        if self._hover != -1:
            self._hover = -1
            self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            i = self._hit(e.position())
            if i != -1:
                self.setCurrentIndex(i, emit=True, animate=True)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = kde_theme(self.palette())
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rad = 7.0 if self._compact else 8.0

        p.setPen(QPen(th["border"], 1.0))
        p.setBrush(th["track_bg"])
        p.drawRoundedRect(outer, rad, rad)

        # Hover subtle cell highlight
        if 0 <= self._hover < len(self._rects) and self._hover != self._idx:
            hc = QColor(th["text"])
            hc.setAlpha(14)
            p.setPen(Qt.NoPen)
            p.setBrush(hc)
            p.drawRoundedRect(self._rects[self._hover], rad - 2.0, rad - 2.0)

        # Sliding active pill
        if self._inited and self._rects:
            pr = QRectF(self._pill_x, self._rects[0].top(), self._pill_w, self._rects[0].height())
            pill_bg = mix_color(th["button"], th["hl"], 0.24 if th["dark"] else 0.16)
            pill_bd = mix_color(th["border_strong"], th["accent"], 0.55)
            p.setPen(QPen(pill_bd, 1.0))
            p.setBrush(pill_bg)
            p.drawRoundedRect(pr, rad - 2.0, rad - 2.0)
            # Subtle KDE accent underline inside active pill
            bar_w = min(pr.width() - 14.0, 26.0)
            if bar_w > 6.0:
                bx = pr.center().x() - bar_w * 0.5
                p.setPen(Qt.NoPen)
                p.setBrush(th["accent"])
                p.drawRoundedRect(QRectF(bx, pr.bottom() - 2.1, bar_w, 1.8), 0.9, 0.9)

        f_norm = QFont(self.font())
        f_act = QFont(self.font())
        f_act.setWeight(QFont.DemiBold)
        for i, (it, r) in enumerate(zip(self._items, self._rects)):
            active = (i == self._idx)
            p.setFont(f_act if active else f_norm)
            p.setPen(th["text"] if active else th["muted"])
            p.drawText(r, Qt.AlignCenter, self._display_text(it))


class BandFader(QWidget):
    """Vertical -12..+12 dB smooth fader: 1:1 drag, smooth spring glide on preset switch, double-click to zero."""
    valueChangedLive = Signal(float)
    dragFinished = Signal()

    def __init__(self, color_hex, parent=None):
        super().__init__(parent)
        self._color = QColor(color_hex)
        self._val = 0.0
        self._disp = 0.0
        self._dragging = False
        self._drag_origin_y = 0.0
        self._drag_origin_val = 0.0
        self._hover = 0.0
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._step)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedWidth(28)
        self.setMinimumHeight(82)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self.setToolTip("Drag to adjust gain · Shift-drag for fine control · Double-click to reset to 0 dB")

    def setValue(self, val, animate=True):
        val = max(-12.0, min(12.0, float(val)))
        self._val = val
        if not animate or self._dragging or is_headless() or not self.isVisible():
            self._disp = val
            self.update()
        else:
            self._kick()

    def _kick(self):
        if is_headless():
            self._disp = self._val
            self.update()
            return
        if not self._timer.isActive():
            self._clock.start()
            self._timer.start(widget_frame_ms(self))

    def _step(self):
        dt = min(0.05, max(0.001, self._clock.restart() / 1000.0))
        k = 1.0 - math.exp(-22.0 * dt)
        t_hov = 1.0 if ((self.underMouse() or self._dragging) and self.isEnabled()) else 0.0
        self._disp += (self._val - self._disp) * k
        self._hover += (t_hov - self._hover) * k
        if abs(self._val - self._disp) < 0.02 and abs(t_hov - self._hover) < 0.01:
            self._disp, self._hover = self._val, t_hov
            self._timer.stop()
        self.update()

    def _track_bounds(self):
        pad = 9.0
        return pad, max(pad + 10.0, self.height() - pad)

    def _val_to_y(self, v):
        top, bot = self._track_bounds()
        return top + (12.0 - v) / 24.0 * (bot - top)

    def _y_to_val(self, y):
        top, bot = self._track_bounds()
        frac = max(0.0, min(1.0, (y - top) / max(1.0, bot - top)))
        return round((12.0 - 24.0 * frac) * 10.0) / 10.0

    def enterEvent(self, e):
        super().enterEvent(e)
        self._kick()

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self._kick()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton or not self.isEnabled():
            return
        self._dragging = True
        self._drag_origin_y = e.position().y()
        if e.modifiers() & Qt.ShiftModifier:
            self._drag_origin_val = self._val
        else:
            v = self._y_to_val(e.position().y())
            self._drag_origin_val = v
            self._val = self._disp = v
            self.valueChangedLive.emit(v)
        self.update()

    def mouseMoveEvent(self, e):
        if not self._dragging or not self.isEnabled():
            return
        if e.modifiers() & Qt.ShiftModifier:
            top, bot = self._track_bounds()
            dy = e.position().y() - self._drag_origin_y
            dv = -dy / max(1.0, bot - top) * 24.0 * 0.25
            v = round(max(-12.0, min(12.0, self._drag_origin_val + dv)) * 10.0) / 10.0
        else:
            v = self._y_to_val(e.position().y())
            self._drag_origin_y = e.position().y()
            self._drag_origin_val = v
        if v != self._val:
            self._val = self._disp = v
            self.valueChangedLive.emit(v)
            self.update()

    def mouseReleaseEvent(self, e):
        if self._dragging and e.button() == Qt.LeftButton:
            self._dragging = False
            self._kick()
            self.dragFinished.emit()

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton and self.isEnabled():
            self._val = 0.0
            self._kick()
            self.valueChangedLive.emit(0.0)
            self.dragFinished.emit()

    def wheelEvent(self, e):
        if not self.isEnabled():
            return
        step = 0.1 if (e.modifiers() & Qt.ShiftModifier) else 0.5
        delta = step if e.angleDelta().y() > 0 else -step
        v = round(max(-12.0, min(12.0, self._val + delta)) * 10.0) / 10.0
        if v != self._val:
            self._val = v
            self._kick()
            self.valueChangedLive.emit(v)
            self.dragFinished.emit()
        e.accept()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = kde_theme(self.palette())
        enabled = self.isEnabled()
        cx = self.width() * 0.5
        top, bot = self._track_bounds()
        cy = (top + bot) * 0.5

        # Center 0 dB tick marks
        tick_c = QColor(th["text"])
        tick_c.setAlpha(60 if enabled else 28)
        p.setPen(QPen(tick_c, 1.0))
        p.drawLine(QPointF(cx - 8.5, cy), QPointF(cx - 4.0, cy))
        p.drawLine(QPointF(cx + 4.0, cy), QPointF(cx + 8.5, cy))

        # Track groove
        groove_c = mix_color(th["base"], th["text"], 0.16 if th["dark"] else 0.14)
        if not enabled:
            groove_c.setAlpha(90)
        p.setPen(Qt.NoPen)
        p.setBrush(groove_c)
        p.drawRoundedRect(QRectF(cx - 2.0, top, 4.0, bot - top), 2.0, 2.0)

        # Active colored fill from 0 dB to current gain
        vy = self._val_to_y(self._disp if enabled else 0.0)
        if enabled and abs(vy - cy) > 0.5:
            fc = QColor(self._color)
            fc.setAlpha(220)
            p.setBrush(fc)
            p.drawRoundedRect(QRectF(cx - 2.0, min(cy, vy), 4.0, abs(vy - cy)), 2.0, 2.0)

        # Thumb + subtle hover halo
        if enabled and self._hover > 0.01:
            halo = QColor(self._color)
            halo.setAlpha(round(65 * self._hover))
            p.setBrush(halo)
            hr = 8.5 + 2.0 * self._hover
            p.drawEllipse(QPointF(cx, vy), hr, hr)

        rad = 5.4 + 0.9 * self._hover
        thumb_fill = QColor(self._color) if enabled else mix_color(th["button"], th["text"], 0.2)
        thumb_ring = QColor("#ffffff") if enabled else th["border"]
        p.setPen(QPen(thumb_ring, 1.5))
        p.setBrush(thumb_fill)
        p.drawEllipse(QPointF(cx, vy), rad, rad)


class PreampFader(QWidget):
    """Compact horizontal -12..0 dB preamp slider with clipping tint and smooth preset glide."""
    valueChangedLive = Signal(float)
    dragFinished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._val = 0.0
        self._disp = 0.0
        self._clip = False
        self._dragging = False
        self._hover = 0.0
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._step)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(96, 24)
        self.setToolTip("Drag to adjust preamp (-12..0 dB) · Double-click to reset to 0 dB")

    def setClipping(self, clip):
        if clip != self._clip:
            self._clip = clip
            self.update()

    def setValue(self, val, animate=True):
        val = max(-12.0, min(0.0, float(val)))
        self._val = val
        if not animate or self._dragging or is_headless() or not self.isVisible():
            self._disp = val
            self.update()
        else:
            self._kick()

    def _kick(self):
        if is_headless():
            self._disp = self._val
            self.update()
            return
        if not self._timer.isActive():
            self._clock.start()
            self._timer.start(widget_frame_ms(self))

    def _step(self):
        dt = min(0.05, max(0.001, self._clock.restart() / 1000.0))
        k = 1.0 - math.exp(-22.0 * dt)
        t_hov = 1.0 if (self.underMouse() or self._dragging) else 0.0
        self._disp += (self._val - self._disp) * k
        self._hover += (t_hov - self._hover) * k
        if abs(self._val - self._disp) < 0.02 and abs(t_hov - self._hover) < 0.01:
            self._disp, self._hover = self._val, t_hov
            self._timer.stop()
        self.update()

    def _x_to_val(self, x):
        pad = 8.0
        frac = max(0.0, min(1.0, (x - pad) / max(1.0, self.width() - pad * 2.0)))
        return float(round(-12.0 + 12.0 * frac))

    def _val_to_x(self, v):
        pad = 8.0
        return pad + (v + 12.0) / 12.0 * (self.width() - pad * 2.0)

    def enterEvent(self, e):
        super().enterEvent(e)
        self._kick()

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self._kick()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._dragging = True
            v = self._x_to_val(e.position().x())
            self._val = self._disp = v
            self.valueChangedLive.emit(v)
            self.update()

    def mouseMoveEvent(self, e):
        if self._dragging:
            v = self._x_to_val(e.position().x())
            if v != self._val:
                self._val = self._disp = v
                self.valueChangedLive.emit(v)
                self.update()

    def mouseReleaseEvent(self, e):
        if self._dragging and e.button() == Qt.LeftButton:
            self._dragging = False
            self._kick()
            self.dragFinished.emit()

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._val = 0.0
            self._kick()
            self.valueChangedLive.emit(0.0)
            self.dragFinished.emit()

    def wheelEvent(self, e):
        delta = 1.0 if e.angleDelta().y() > 0 else -1.0
        v = max(-12.0, min(0.0, round(self._val + delta)))
        if v != self._val:
            self._val = v
            self._kick()
            self.valueChangedLive.emit(v)
            self.dragFinished.emit()
        e.accept()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = kde_theme(self.palette())
        cy = self.height() * 0.5
        pad = 8.0
        w = self.width() - pad * 2.0

        groove = mix_color(th["base"], th["text"], 0.16)
        p.setPen(Qt.NoPen)
        p.setBrush(groove)
        p.drawRoundedRect(QRectF(pad, cy - 2.0, w, 4.0), 2.0, 2.0)

        vx = self._val_to_x(self._disp)
        accent = QColor("#f0a030") if self._clip else th["accent"]
        p.setBrush(accent)
        p.drawRoundedRect(QRectF(pad, cy - 2.0, max(0.0, vx - pad), 4.0), 2.0, 2.0)

        if self._hover > 0.01:
            halo = QColor(accent)
            halo.setAlpha(round(58 * self._hover))
            p.setBrush(halo)
            p.drawEllipse(QPointF(vx, cy), 8.0 + 1.5 * self._hover, 8.0 + 1.5 * self._hover)

        rad = 5.2 + 0.8 * self._hover
        p.setPen(QPen(QColor("#ffffff"), 1.4))
        p.setBrush(accent)
        p.drawEllipse(QPointF(vx, cy), rad, rad)


class BandCard(QFrame):
    """KDE-native rounded card for one PEQ band with fader + native spinboxes + hover link to Graph."""
    hoveredChanged = Signal(int, bool)

    def __init__(self, idx, parent=None):
        super().__init__(parent)
        self.idx = idx
        self._color = QColor(COLORS[idx])
        self._highlighted = False
        self._hl_alpha = 0.0
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._step)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 9)
        outer.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self.badge = QLabel(f"<b>{idx + 1}</b>")
        self.badge.setAlignment(Qt.AlignCenter)
        self.badge.setFixedSize(20, 20)
        self.badge.setStyleSheet(
            f"background-color: {COLORS[idx]}; color: #ffffff; border-radius: 10px; font-size: 11px;")
        self.type_box = QComboBox()
        for key, label in TYPE_LABEL.items():
            if allowed(idx, key):
                self.type_box.addItem(label, key)
        hdr.addWidget(self.badge)
        hdr.addWidget(self.type_box, 1)
        outer.addLayout(hdr)

        body = QHBoxLayout()
        body.setSpacing(8)
        self.fader = BandFader(COLORS[idx])
        body.addWidget(self.fader)

        form = QGridLayout()
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(5)
        self.freq_box = QDoubleSpinBox(decimals=0, minimum=20, maximum=20000, singleStep=10)
        self.gain_box = QDoubleSpinBox(decimals=1, minimum=-12, maximum=12, singleStep=0.5)
        self.q_box = QDoubleSpinBox(decimals=3, minimum=0.1, maximum=10, singleStep=0.05)
        self._field_labels = []
        for row_i, (lbl_txt, spin) in enumerate((("Hz", self.freq_box), ("dB", self.gain_box), ("Q", self.q_box))):
            lbl = QLabel(lbl_txt)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self._field_labels.append(lbl)
            form.addWidget(lbl, row_i, 0)
            form.addWidget(spin, row_i, 1)
        form.setColumnStretch(1, 1)
        body.addLayout(form, 1)
        outer.addLayout(body, 1)

    def setHighlighted(self, on):
        if on != self._highlighted:
            self._highlighted = on
            if is_headless() or not self.isVisible():
                self._hl_alpha = 1.0 if on else 0.0
                self.update()
            elif not self._timer.isActive():
                self._clock.start()
                self._timer.start(widget_frame_ms(self))

    def _step(self):
        dt = min(0.05, max(0.001, self._clock.restart() / 1000.0))
        target = 1.0 if self._highlighted else 0.0
        self._hl_alpha += (target - self._hl_alpha) * (1.0 - math.exp(-18.0 * dt))
        if abs(target - self._hl_alpha) < 0.01:
            self._hl_alpha = target
            self._timer.stop()
        self.update()

    def enterEvent(self, e):
        super().enterEvent(e)
        self.hoveredChanged.emit(self.idx, True)

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self.hoveredChanged.emit(self.idx, False)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = kde_theme(self.palette())
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = mix_color(th["card_bg"], self._color, 0.06 * self._hl_alpha)
        bd = mix_color(th["border"], self._color, 0.65 * self._hl_alpha)
        p.setPen(QPen(bd, 1.2 if self._hl_alpha > 0.2 else 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(r, 8.0, 8.0)


class _CrossfadeOverlay(QWidget):
    def __init__(self, parent, pixmap):
        super().__init__(parent)
        self._pm = pixmap
        self._alpha = 1.0
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setGeometry(parent.rect())
        self.show()
        self.raise_()

    def setAlpha(self, a):
        self._alpha = max(0.0, min(1.0, a))
        self.update()

    def paintEvent(self, _):
        if self._pm.isNull() or self._alpha <= 0.005:
            return
        p = QPainter(self)
        p.setOpacity(self._alpha)
        p.drawPixmap(0, 0, self._pm)


class AnimatedStack(QStackedWidget):
    """Lightweight 140ms native crossfade stack with zero QGraphicsEffect overhead when settled."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._overlay = None
        self._elapsed = 0.0
        self._dur = 0.11
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._step)

    def _clear_overlay(self):
        self._timer.stop()
        if self._overlay is not None:
            self._overlay.hide()
            self._overlay.deleteLater()
            self._overlay = None

    def setCurrentIndex(self, idx):
        if idx == self.currentIndex():
            return
        if is_headless() or not self.isVisible() or self.currentWidget() is None:
            self._clear_overlay()
            super().setCurrentIndex(idx)
            return
        self._clear_overlay()
        old_w = self.currentWidget()
        dpr = self.devicePixelRatioF()
        snap = QPixmap(max(1, round(self.width() * dpr)), max(1, round(self.height() * dpr)))
        snap.setDevicePixelRatio(dpr)
        snap.fill(self.palette().color(QPalette.Window))
        old_w.render(snap)
        super().setCurrentIndex(idx)
        self._overlay = _CrossfadeOverlay(self, snap)
        self._elapsed = 0.0
        self._clock.start()
        self._timer.start(widget_frame_ms(self))

    def _step(self):
        self._elapsed += min(0.05, max(0.001, self._clock.restart() / 1000.0))
        t = min(1.0, self._elapsed / self._dur)
        ease = 1.0 - (1.0 - t) ** 3
        if self._overlay is not None:
            self._overlay.setAlpha(1.0 - ease)
        if t >= 1.0:
            self._clear_overlay()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._overlay is not None:
            self._clear_overlay()


class PresetCardDelegate(QStyledItemDelegate):
    """High-FPS native KDE preset card delegate with cached miniature EQ sparkline."""
    PAD_X, PAD_Y = 10, 8

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        pal = QApplication.palette() if QApplication.instance() else option.palette
        th = kde_theme(pal)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        rect = QRectF(option.rect).adjusted(0.5, 0.5, -0.5, -0.5)

        if selected:
            bg = mix_color(th["card_bg"], th["hl"], 0.34 if th["dark"] else 0.22)
            bd = th["accent"]
            bd_w = 1.4
        elif hovered:
            bg = th["card_hover"]
            bd = th["border_strong"]
            bd_w = 1.0
        else:
            bg = th["card_bg"]
            bd = th["border"]
            bd_w = 1.0
        bg.setAlpha(255)

        painter.setPen(QPen(bd, bd_w))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 8.0, 8.0)

        p = index.data(Qt.UserRole)
        title = index.data(Qt.DisplayRole) or ""
        meta = index.data(ROLE_META) or ""
        is_fav = bool(index.data(ROLE_FAV))

        inner = rect.adjusted(self.PAD_X, self.PAD_Y, -self.PAD_X, -self.PAD_Y)
        spark_w = 64.0
        spark_gap = 8.0
        text_w = max(40.0, inner.width() - spark_w - spark_gap)

        # Draw miniature EQ sparkline on right side of card
        if p and "bands" in p:
            sr = QRectF(inner.right() - spark_w, inner.top() + 5.0, spark_w, max(24.0, inner.height() - 10.0))
            self._paint_sparkline(painter, sr, preset_sparkline(p), th, selected)

        # Title row (with optional gold star if favorited)
        tf = QFont(option.font)
        tf.setWeight(QFont.DemiBold if selected else QFont.Medium)
        tfm = QFontMetrics(tf)
        painter.setFont(tf)

        star_w = 0.0
        if is_fav:
            star_w = tfm.horizontalAdvance("★ ")
            painter.setPen(QColor("#f0b429"))
            painter.drawText(QRectF(inner.left(), inner.top(), star_w + 2, tfm.height()),
                             Qt.AlignLeft | Qt.AlignVCenter, "★")

        painter.setPen(th["text"])
        elided_title = tfm.elidedText(title, Qt.ElideRight, int(max(20.0, text_w - star_w)))
        painter.drawText(QRectF(inner.left() + star_w, inner.top(), max(20.0, text_w - star_w), tfm.height()),
                         Qt.AlignLeft | Qt.AlignVCenter, elided_title)

        # Secondary metadata row
        if meta:
            mf = QFont(option.font)
            mf.setPointSizeF(max(7.5, option.font.pointSizeF() * 0.85))
            mfm = QFontMetrics(mf)
            painter.setFont(mf)
            painter.setPen(th["muted"])
            meta_y = inner.bottom() - mfm.height() + 1
            painter.drawText(QRectF(inner.left(), meta_y, text_w, mfm.height()),
                             Qt.AlignLeft | Qt.AlignBottom, mfm.elidedText(meta, Qt.ElideRight, int(text_w)))

        painter.restore()

    def _paint_sparkline(self, painter, sr, dbs, th, selected):
        mid_y = sr.center().y()
        zero_c = QColor(th["text"])
        zero_c.setAlpha(32)
        painter.setPen(QPen(zero_c, 1.0))
        painter.drawLine(QPointF(sr.left(), mid_y), QPointF(sr.right(), mid_y))

        m = max(6.0, min(14.0, max(abs(d) for d in dbs) * 1.25))
        step = sr.width() / max(1, len(dbs) - 1)
        ky = (sr.height() * 0.44) / m
        pts = [QPointF(sr.left() + i * step, mid_y - max(-m, min(m, db)) * ky) for i, db in enumerate(dbs)]

        path = QPainterPath()
        path.moveTo(pts[0])
        for pt in pts[1:]:
            path.lineTo(pt)

        fill = QPainterPath(path)
        fill.lineTo(QPointF(sr.right(), mid_y))
        fill.lineTo(QPointF(sr.left(), mid_y))
        fill.closeSubpath()
        fc = QColor(th["accent"])
        fc.setAlpha(46 if selected else 26)
        painter.fillPath(fill, fc)

        stroke = QColor(th["accent"])
        stroke.setAlpha(245 if selected else 185)
        painter.setPen(QPen(stroke, 1.55 if selected else 1.35))
        painter.drawPath(path)

    def sizeHint(self, option, index):
        w = option.widget
        if w is not None and hasattr(w, "_card_size"):
            return w._card_size
        return QSize(240, 62)


class PresetGrid(QListWidget):
    """Responsive multi-column card grid (keeps QListWidget API for compatibility with tests)."""

    def __init__(self, delegate, parent=None):
        super().__init__(parent)
        self._card_size = QSize(248, 60)
        self._gap = 8
        self.setViewMode(QListWidget.IconMode)
        self.setResizeMode(QListWidget.Adjust)
        self.setMovement(QListWidget.Static)
        self.setWrapping(True)
        self.setDragEnabled(False)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.NoFrame)
        self.setItemDelegate(delegate)
        self.verticalScrollBar().setSingleStep(20)
        self.sync_palette()
        self._update_grid()

    def sync_palette(self):
        """Use an opaque Window-colored viewport (avoids Qt6 transparent QListView scroll flicker)."""
        pal = QApplication.palette() if QApplication.instance() else self.palette()
        p = QPalette(pal)
        win = pal.color(QPalette.Window)
        p.setColor(QPalette.Base, win)
        p.setColor(QPalette.Window, win)
        self.setPalette(p)
        self.setAutoFillBackground(True)
        self.viewport().setPalette(p)
        self.viewport().setAutoFillBackground(True)

    def _update_grid(self):
        # Compute columns from widget width minus scrollbar extent so scrollbar show/hide never ping-pongs layout
        sb_w = max(14, self.style().pixelMetric(QStyle.PM_ScrollBarExtent))
        avail = max(220, self.width() - sb_w - 12)
        cols = max(1, min(5, avail // 250))
        card_w = max(190, (avail - self._gap * cols) // cols)
        card_h = 60
        new_card = QSize(card_w, card_h)
        new_grid = QSize(card_w + self._gap, card_h + self._gap)
        if new_card != self._card_size or self.gridSize() != new_grid:
            self._card_size = new_card
            self.setGridSize(new_grid)
            self.scheduleDelayedItemsLayout()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._update_grid()

    def showEvent(self, e):
        super().showEvent(e)
        self._update_grid()


class Graph(QWidget):
    """High-FPS native QPainter EQ graph with spring physics, sticky AutoEQ curve morphing, and Y-axis zoom."""
    MARGIN_L, MARGIN_R, MARGIN_T, MARGIN_B = 42, 14, 12, 24
    SPRING_K = 460.0
    SPRING_C = 38.0

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.drag, self.hover, self.ext_hover = None, None, None
        self._drag_start_pos = None
        self._drag_start_lf = 0.0
        self._drag_start_g = 0.0

        # Animated EQ band states (log-freq, linear gain, log-Q, smooth type blend)
        self._anim = []
        for t, f, g, q in FLAT:
            self._anim.append({
                "lf": math.log(f), "g": g, "lq": math.log(q),
                "v_lf": 0.0, "v_g": 0.0, "v_lq": 0.0,
                "t_lf": math.log(f), "t_g": g, "t_lq": math.log(q),
                "cur_t": t, "prev_t": t, "t_blend": 1.0,
            })

        # Smooth AutoEQ sticky & morphing curves + Y-axis zoom
        self.iem = None
        self.dbmax = 15.0
        self._target_dbmax = 15.0
        self._cur_iem = None
        self._tgt_iem = None
        self._iem_alpha = 0.0
        self._iem_name = ""
        self._iem_loading = False
        self._cur_target = None
        self._tgt_target = None
        self._target_alpha = 0.0
        self._target_name = "Target"
        self._target_loading = False

        # Smooth hover focus per band + live preview shimmer phase
        self._focus = [0.0] * BANDS
        self._live_phase = 0.0

        # Static grid & dongle curve caches
        self._grid_cache = None
        self._grid_key = None
        self._last_key = None
        self._last_grid = None

        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._tick)

        self.setMinimumSize(640, 250)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)

    def _kick(self):
        if is_headless():
            self._snap_all()
            self.update()
            return
        if not self._timer.isActive():
            self._clock.start()
            self._timer.start(widget_frame_ms(self))

    def sync_targets(self, instant=False):
        """Push current Window band values & AutoEQ curve targets into the animation engine."""
        bands = self.win.bands()
        for i, (t, f, g, q) in enumerate(bands):
            st = self._anim[i]
            lf = math.log(max(FMIN, min(FMAX, f)))
            lq = math.log(max(0.1, min(10.0, q)))
            if t != st["cur_t"]:
                if instant or is_headless():
                    st["prev_t"], st["cur_t"], st["t_blend"] = t, t, 1.0
                else:
                    st["prev_t"], st["cur_t"], st["t_blend"] = st["cur_t"], t, 0.0
            st["t_lf"], st["t_g"], st["t_lq"] = lf, g, lq
            if instant or is_headless() or not self.isVisible():
                st["lf"], st["g"], st["lq"] = lf, g, lq
                st["v_lf"] = st["v_g"] = st["v_lq"] = 0.0
                st["prev_t"], st["t_blend"] = t, 1.0

        iem_curve, target_curve, meta = self.win.iem_curves_state()
        self._iem_name = meta["iem_name"]
        self._iem_loading = meta["iem_loading"]
        self._target_name = meta["target_name"]
        self._target_loading = meta["target_loading"]

        if iem_curve is not None:
            self._tgt_iem = iem_curve
            if self._cur_iem is None or instant or is_headless() or not self.isVisible():
                self._cur_iem = list(iem_curve)
            self._target_dbmax = 24.0
        else:
            self._tgt_iem = None
            self._target_dbmax = 15.0

        if target_curve is not None:
            self._tgt_target = target_curve
            if self._cur_target is None or instant or is_headless() or not self.isVisible():
                self._cur_target = list(target_curve)
        else:
            self._tgt_target = None

        if instant or is_headless() or not self.isVisible():
            self._snap_curves()
            self.update()
        else:
            self._kick()

    def _snap_curves(self):
        self.dbmax = self._target_dbmax
        self._iem_alpha = 1.0 if self._tgt_iem is not None else 0.0
        if self._tgt_iem is not None:
            self._cur_iem = list(self._tgt_iem)
        else:
            self._cur_iem = None
        self._target_alpha = 1.0 if self._tgt_target is not None else 0.0
        if self._tgt_target is not None:
            self._cur_target = list(self._tgt_target)
        else:
            self._cur_target = None
        self.iem = self._cur_iem if self._iem_alpha > 0.01 else None

    def _snap_all(self):
        for st in self._anim:
            st["lf"], st["g"], st["lq"] = st["t_lf"], st["t_g"], st["t_lq"]
            st["v_lf"] = st["v_g"] = st["v_lq"] = 0.0
            st["prev_t"], st["t_blend"] = st["cur_t"], 1.0
        self._snap_curves()
        active = self._active_focus_idx()
        self._focus = [1.0 if i == active else 0.0 for i in range(BANDS)]

    def set_external_hover(self, idx):
        if idx != self.ext_hover:
            self.ext_hover = idx
            self._kick()

    def _active_focus_idx(self):
        if self.drag is not None:
            return self.drag
        if self.hover is not None:
            return self.hover
        return self.ext_hover

    def _tick(self):
        dt = min(0.04, max(0.001, self._clock.restart() / 1000.0))
        moving = False
        k, c = self.SPRING_K, self.SPRING_C

        # Sub-step spring physics cleanly for unconditional stability even if a frame stalls
        sub_n = 2 if dt > 0.018 else 1
        sdt = dt / sub_n
        for st in self._anim:
            for _ in range(sub_n):
                for key, vkey, tkey in (("lf", "v_lf", "t_lf"), ("g", "v_g", "t_g"), ("lq", "v_lq", "t_lq")):
                    disp = st[key] - st[tkey]
                    acc = -k * disp - c * st[vkey]
                    st[vkey] += acc * sdt
                    st[key] += st[vkey] * sdt
            if (abs(st["lf"] - st["t_lf"]) < 0.0004 and abs(st["v_lf"]) < 0.002 and
                    abs(st["g"] - st["t_g"]) < 0.008 and abs(st["v_g"]) < 0.02 and
                    abs(st["lq"] - st["t_lq"]) < 0.0008 and abs(st["v_lq"]) < 0.003):
                st["lf"], st["g"], st["lq"] = st["t_lf"], st["t_g"], st["t_lq"]
                st["v_lf"] = st["v_g"] = st["v_lq"] = 0.0
            else:
                moving = True
            if st["t_blend"] < 1.0:
                st["t_blend"] = min(1.0, st["t_blend"] + dt / 0.14)
                if st["t_blend"] >= 1.0:
                    st["prev_t"] = st["cur_t"]
                else:
                    moving = True

        # Smooth Y-axis zoom
        if abs(self.dbmax - self._target_dbmax) > 0.015:
            self.dbmax += (self._target_dbmax - self.dbmax) * (1.0 - math.exp(-12.0 * dt))
            moving = True
        else:
            self.dbmax = self._target_dbmax

        # Smooth IEM & Target curve alpha + point-by-point morphing
        morph_k = 1.0 - math.exp(-13.0 * dt)
        alpha_k = 1.0 - math.exp(-14.0 * dt)

        t_ia = 1.0 if self._tgt_iem is not None else 0.0
        if abs(t_ia - self._iem_alpha) > 0.008:
            self._iem_alpha += (t_ia - self._iem_alpha) * alpha_k
            moving = True
        else:
            self._iem_alpha = t_ia
            if t_ia == 0.0:
                self._cur_iem = None

        if self._tgt_iem is not None and self._cur_iem is not None:
            max_diff = 0.0
            cur, tgt = self._cur_iem, self._tgt_iem
            for i in range(len(cur)):
                d = tgt[i] - cur[i]
                if abs(d) > max_diff:
                    max_diff = abs(d)
                cur[i] += d * morph_k
            if max_diff > 0.012:
                moving = True
            else:
                self._cur_iem = list(tgt)
        self.iem = self._cur_iem if (self._cur_iem is not None and self._iem_alpha > 0.01) else None

        t_ta = 1.0 if self._tgt_target is not None else 0.0
        if abs(t_ta - self._target_alpha) > 0.008:
            self._target_alpha += (t_ta - self._target_alpha) * alpha_k
            moving = True
        else:
            self._target_alpha = t_ta
            if t_ta == 0.0:
                self._cur_target = None

        if self._tgt_target is not None and self._cur_target is not None:
            max_diff = 0.0
            cur, tgt = self._cur_target, self._tgt_target
            for i in range(len(cur)):
                d = tgt[i] - cur[i]
                if abs(d) > max_diff:
                    max_diff = abs(d)
                cur[i] += d * morph_k
            if max_diff > 0.012:
                moving = True
            else:
                self._cur_target = list(tgt)

        # Smooth per-band focus / bell glow
        active = self._active_focus_idx()
        fk = 1.0 - math.exp(-18.0 * dt)
        for i in range(BANDS):
            tf = 1.0 if i == active else 0.0
            if abs(tf - self._focus[i]) > 0.008:
                self._focus[i] += (tf - self._focus[i]) * fk
                moving = True
            else:
                self._focus[i] = tf

        # Subtle live preview shimmer phase (only runs while Live Preview is active)
        if self.win.is_live_preview_active():
            self._live_phase = (self._live_phase + dt * 2.1) % (2.0 * math.pi)
            moving = True

        if not moving:
            self._timer.stop()
        self.update()

    def _animated_band_tuple(self, i):
        st = self._anim[i]
        return [st["cur_t"], math.exp(st["lf"]), st["g"], math.exp(st["lq"])]

    def _animated_bands(self):
        return [self._animated_band_tuple(i) for i in range(BANDS)]

    def _animated_eq_grid(self):
        """Response grid of animated bands, blending smoothly across filter type changes."""
        if all(st["t_blend"] >= 0.999 or st["prev_t"] == st["cur_t"] for st in self._anim):
            return response_grid(self._animated_bands())
        total = [0.0] * len(GRID_F)
        for i, st in enumerate(self._anim):
            f, g, q = math.exp(st["lf"]), st["g"], math.exp(st["lq"])
            g_new = response_grid([[st["cur_t"], f, g, q]])
            if st["t_blend"] < 0.999 and st["prev_t"] != st["cur_t"]:
                g_old = response_grid([[st["prev_t"], f, g, q]])
                b = st["t_blend"]
                ob = 1.0 - b
                for j in range(len(total)):
                    total[j] += ob * g_old[j] + b * g_new[j]
            else:
                for j in range(len(total)):
                    total[j] += g_new[j]
        return total

    def plot_rect(self):
        return QRectF(self.MARGIN_L, self.MARGIN_T,
                      max(1, self.width() - self.MARGIN_L - self.MARGIN_R),
                      max(1, self.height() - self.MARGIN_T - self.MARGIN_B))

    def fx(self, f):
        r = self.plot_rect()
        return r.left() + r.width() * math.log(max(FMIN, min(FMAX, f)) / FMIN) / math.log(FMAX / FMIN)

    def fy(self, db):
        r = self.plot_rect()
        return r.top() + r.height() * (self.dbmax - db) / (2.0 * self.dbmax)

    def base(self, f):
        if not self._cur_iem or self._iem_alpha <= 0.01:
            return 0.0
        i = round((len(GRID_F) - 1) * math.log(max(FMIN, min(FMAX, f)) / GRID_F[0]) / math.log(GRID_F[-1] / GRID_F[0]))
        return self._cur_iem[max(0, min(len(GRID_F) - 1, i))] * self._iem_alpha

    def offset(self, i, f, bands=None):
        bs = self.win.bands() if bands is None else bands
        return self.base(f) + response([b for j, b in enumerate(bs) if j != i], 0, f)

    def handles(self, bands=None):
        bs = self._animated_bands() if bands is None else bands
        coeffs = [biquad(*b) for b in bs]
        pts = []
        for i, (t, f, g, _) in enumerate(bs):
            z = cmath.exp(-2j * math.pi * f / FS)
            z2 = z * z
            if t == "LOW_PASS":
                y_db = self.base(f) + sum(
                    20.0 * math.log10(max(1e-15, abs((b[0] + b[1] * z + b[2] * z2) / (a[0] + a[1] * z + a[2] * z2))))
                    for b, a in coeffs)
            else:
                other = sum(
                    20.0 * math.log10(max(1e-15, abs((b[0] + b[1] * z + b[2] * z2) / (a[0] + a[1] * z + a[2] * z2))))
                    for j, (b, a) in enumerate(coeffs) if j != i)
                y_db = g + self.base(f) + other
            y_db = max(-self.dbmax, min(self.dbmax, y_db))
            pts.append(QPointF(self.fx(f), self.fy(y_db)))
        return pts

    def line_points(self, dbs):
        r = self.plot_rect()
        m = self.dbmax
        step = r.width() / (len(GRID_F) - 1)
        ky = r.height() / (2.0 * m)
        mid = r.top() + r.height() * 0.5
        return [QPointF(r.left() + i * step, mid - max(-m, min(m, db)) * ky) for i, db in enumerate(dbs)]

    def _draw_static_grid(self, p, th, dbmax):
        r = self.plot_rect()
        bg = th["base"]
        text = th["text"]
        muted = QColor(text)
        muted.setAlpha(150)
        grid = QColor(text)
        grid.setAlpha(28 if th["dark"] else 32)
        border = th["border_strong"]

        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8.0, 8.0)

        axis_font = QFont(self.font())
        axis_font.setPointSizeF(max(7.5, self.font().pointSizeF() * 0.85))
        p.setFont(axis_font)
        fm = QFontMetrics(axis_font)

        for f, lbl in ((20, "20"), (50, "50"), (100, "100"), (200, "200"), (500, "500"),
                       (1000, "1k"), (2000, "2k"), (5000, "5k"), (10000, "10k"), (20000, "20k")):
            x = self.fx(f)
            p.setPen(QPen(grid, 1.0))
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            p.setPen(muted)
            w = fm.horizontalAdvance(lbl)
            lx = max(r.left(), min(x - w * 0.5, r.right() - w))
            p.drawText(QPointF(lx, self.height() - 6), lbl)

        step_db = 6 if dbmax >= 19.5 else 3
        max_tick = int(dbmax)
        for db in range(-max_tick, max_tick + 1, step_db):
            if abs(db) >= dbmax - 0.8:
                continue
            y = r.top() + r.height() * (dbmax - db) / (2.0 * dbmax)
            if db == 0:
                zc = QColor(text)
                zc.setAlpha(105)
                p.setPen(QPen(zc, 1.0))
            else:
                p.setPen(QPen(grid, 1.0))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.setPen(muted)
            p.drawText(QRectF(2, y - 7, self.MARGIN_L - 8, 14), Qt.AlignRight | Qt.AlignVCenter, f"{db:+d}")

    def _paint_grid_cached(self, p, th):
        settled = abs(self.dbmax - self._target_dbmax) < 0.02
        if not settled:
            self._draw_static_grid(p, th, self.dbmax)
            return
        dpr = self.devicePixelRatioF()
        key = (self.width(), self.height(), round(dpr, 2), round(self.dbmax, 2), th["key"], self.font().pointSizeF())
        if self._grid_cache is None or self._grid_key != key:
            pm = QPixmap(max(1, round(self.width() * dpr)), max(1, round(self.height() * dpr)))
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.transparent)
            gp = QPainter(pm)
            gp.setRenderHint(QPainter.Antialiasing)
            self._draw_static_grid(gp, th, self.dbmax)
            gp.end()
            self._grid_cache = pm
            self._grid_key = key
        p.drawPixmap(0, 0, self._grid_cache)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = kde_theme(self.palette())
        r = self.plot_rect()
        bg = th["base"]
        text = th["text"]
        accent = th["accent"]

        # 1. Background & grid (cached when settled, dynamic during Y-axis zoom)
        self._paint_grid_cached(p, th)

        # 2. Animated curves
        if self._cur_iem is not None and self._iem_alpha > 0.01:
            ia = self._iem_alpha
            base = [v * ia for v in self._cur_iem]
        else:
            base = [0.0] * len(GRID_F)

        anim_bands = self._animated_bands()
        eq_grid = self._animated_eq_grid()
        total = [a + b for a, b in zip(base, eq_grid)]
        base_pts = self.line_points(base)
        total_pts = self.line_points(total)
        live_on = self.win.is_live_preview_active()

        p.save()
        p.setClipRect(r)

        # Translucent boost/cut fill between stock base curve and EQ curve
        fill_path = QPainterPath()
        fill_path.moveTo(total_pts[0])
        for pt in total_pts[1:]:
            fill_path.lineTo(pt)
        for pt in reversed(base_pts):
            fill_path.lineTo(pt)
        fill_path.closeSubpath()
        grad = QLinearGradient(0, r.top(), 0, r.bottom())
        pulse = (0.5 + 0.5 * math.sin(self._live_phase)) if live_on else 0.0
        c_top = QColor(accent)
        c_top.setAlpha(round((46 if th["dark"] else 38) + 18 * pulse))
        c_bot = QColor(accent)
        c_bot.setAlpha(round((14 if th["dark"] else 10) + 10 * pulse))
        grad.setColorAt(0.0, c_top)
        grad.setColorAt(1.0, c_bot)
        p.fillPath(fill_path, grad)

        # Smooth individual band bell curves for focused/hovered bands
        for i in range(BANDS):
            fl = self._focus[i]
            if fl <= 0.01:
                continue
            single = [a + b for a, b in zip(base, response_grid([anim_bands[i]]))]
            s_pts = self.line_points(single)
            bell_fill = QPainterPath()
            bell_fill.moveTo(s_pts[0])
            for pt in s_pts[1:]:
                bell_fill.lineTo(pt)
            for pt in reversed(base_pts):
                bell_fill.lineTo(pt)
            bell_fill.closeSubpath()
            bf_c = QColor(COLORS[i])
            bf_c.setAlpha(round(28 * fl))
            p.fillPath(bell_fill, bf_c)
            bc = QColor(COLORS[i])
            bc.setAlpha(round(165 * fl))
            p.setPen(QPen(bc, 1.5, Qt.DashLine))
            p.drawPolyline(QPolygonF(s_pts))

        legend = []
        # Stock IEM measurement curve
        if self._cur_iem is not None and self._iem_alpha > 0.02:
            soft = QColor(text)
            soft.setAlpha(round(120 * self._iem_alpha))
            p.setPen(QPen(soft, 1.45, Qt.DashLine))
            p.drawPolyline(QPolygonF(base_pts))
            lbl = f"Stock {self._iem_name}" + ("…" if self._iem_loading else "")
            legend.append((soft, Qt.DashLine, lbl))

        # AutoEQ Target curve (high-contrast complementary color)
        if self._cur_target is not None and self._target_alpha > 0.02:
            tc = QColor(th["target"])
            tc.setAlpha(round(230 * self._target_alpha))
            p.setPen(QPen(tc, 1.65, Qt.DashLine))
            p.drawPolyline(QPolygonF(self.line_points(self._cur_target)))
            tlbl = f"Target: {self._target_name}" + ("…" if self._target_loading else "")
            legend.append((tc, Qt.DashLine, tlbl))

        # Saved-on-dongle reference curve (cached so it isn't recomputed every frame)
        if self.win.last:
            lkey = tuple(tuple(b) for b in self.win.last[0])
            if lkey != self._last_key:
                self._last_key = lkey
                self._last_grid = response_grid(self.win.last[0])
            dongle_c = QColor(text)
            dongle_c.setAlpha(135)
            p.setPen(QPen(dongle_c, 1.5, Qt.DotLine))
            p.drawPolyline(QPolygonF(self.line_points([a + b for a, b in zip(base, self._last_grid)])))
            legend.append((dongle_c, Qt.DotLine, "On dongle"))

        # Subtle outer glow behind active EQ curve when Live Preview is running
        if live_on:
            glow = QColor(accent)
            glow.setAlpha(round(45 + 32 * pulse))
            p.setPen(QPen(glow, 6.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPolyline(QPolygonF(total_pts))

        p.setPen(QPen(accent, 2.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline(QPolygonF(total_pts))
        if legend or live_on:
            eq_lbl = ("With EQ" if self._iem_alpha > 0.3 else "EQ curve") + (" · LIVE" if live_on else "")
            legend.append((accent, Qt.SolidLine, eq_lbl))

        p.restore()

        if legend:
            self.draw_legend(p, r, legend, bg, text)

        # 3. Animated band dots
        handles = self.handles(anim_bands)
        dot_font = QFont(self.font())
        dot_font.setBold(True)
        dot_font.setPointSizeF(max(7.5, self.font().pointSizeF() * 0.85))
        p.setFont(dot_font)
        for i, h in enumerate(handles):
            fl = self._focus[i]
            if fl > 0.01:
                halo = QColor(COLORS[i])
                halo.setAlpha(round(82 * fl))
                p.setPen(Qt.NoPen)
                p.setBrush(halo)
                hr = 12.0 + 4.5 * fl
                p.drawEllipse(h, hr, hr)
            rad = 9.0 + 2.2 * fl
            p.setPen(QPen(QColor("#ffffff"), 1.4 + 0.6 * fl))
            p.setBrush(QColor(COLORS[i]))
            p.drawEllipse(h, rad, rad)
            p.setPen(QColor("#ffffff"))
            p.drawText(QRectF(h.x() - rad, h.y() - rad, rad * 2, rad * 2), Qt.AlignCenter, str(i + 1))

        # 4. Live floating readout pill
        focus = self._active_focus_idx()
        if focus is not None:
            t, f, g, q = self.win.bands()[focus]
            if t == "LOW_PASS":
                txt = f"Band {focus + 1} · {TYPE_LABEL[t]} · {format_hz(f)} · Q {q:.3f}"
            else:
                txt = f"Band {focus + 1} · {TYPE_LABEL[t]} · {format_hz(f)} · {g:+.1f} dB · Q {q:.3f}"
            self.draw_readout(p, r, handles[focus], txt, COLORS[focus], bg, text)

    def draw_legend(self, p, r, legend, bg, text):
        lf = QFont(self.font())
        lf.setPointSizeF(max(7.5, self.font().pointSizeF() * 0.84))
        p.setFont(lf)
        fm = QFontMetrics(lf)
        pad_x, pad_y, swatch, gap, item_gap = 9, 4, 18, 6, 12
        total_w = pad_x * 2 + sum(swatch + gap + fm.horizontalAdvance(lbl) for _, _, lbl in legend) + item_gap * (len(legend) - 1)
        box = QRectF(r.left() + 8, r.top() + 6, total_w, fm.height() + pad_y * 2)
        pill_bg = QColor(bg)
        pill_bg.setAlpha(220)
        pill_bd = QColor(text)
        pill_bd.setAlpha(36)
        p.setPen(QPen(pill_bd, 1.0))
        p.setBrush(pill_bg)
        p.drawRoundedRect(box, 6.0, 6.0)
        x = box.left() + pad_x
        cy = box.center().y()
        for color, style, lbl in legend:
            pen = QPen(color, 2.0, style)
            if style == Qt.DotLine:
                pen.setDashPattern([1.2, 2.2])
            p.setPen(pen)
            p.drawLine(QPointF(x, cy), QPointF(x + swatch, cy))
            x += swatch + gap
            p.setPen(text)
            w = fm.horizontalAdvance(lbl)
            p.drawText(QRectF(x, box.top(), w + 2, box.height()), Qt.AlignLeft | Qt.AlignVCenter, lbl)
            x += w + item_gap

    def draw_readout(self, p, r, anchor, text_str, accent, bg, text):
        rf = QFont(self.font())
        rf.setPointSizeF(max(7.5, self.font().pointSizeF() * 0.86))
        p.setFont(rf)
        fm = QFontMetrics(rf)
        w = fm.horizontalAdvance(text_str) + 16
        h = fm.height() + 8
        x = max(r.left() + 6, min(anchor.x() - w * 0.5, r.right() - w - 6))
        y = anchor.y() - h - 16
        if y < r.top() + 34:
            y = min(r.bottom() - h - 6, anchor.y() + 18)
        box = QRectF(x, y, w, h)
        pill_bg = QColor(bg)
        pill_bg.setAlpha(235)
        p.setPen(QPen(QColor(accent), 1.35))
        p.setBrush(pill_bg)
        p.drawRoundedRect(box, 6.0, 6.0)
        p.setPen(text)
        p.drawText(box, Qt.AlignCenter, text_str)

    def nearest(self, pos):
        hs = self.handles()
        d = [(h - pos).manhattanLength() for h in hs]
        return d.index(min(d)) if d and min(d) < 26 else None

    def set_hover(self, idx):
        if idx != self.hover:
            self.hover = idx
            self.setCursor(Qt.OpenHandCursor if idx is not None else Qt.ArrowCursor)
            self.win.highlight_row(self.drag if self.drag is not None else self.hover)
            self._kick()

    def leaveEvent(self, _):
        if self.drag is None:
            self.set_hover(None)

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        self.drag = self.nearest(e.position())
        if self.drag is not None:
            self._drag_start_pos = e.position()
            _, f, g, _ = self.win.bands()[self.drag]
            self._drag_start_lf = math.log(max(FMIN, min(FMAX, f)))
            self._drag_start_g = g
            self.setCursor(Qt.ClosedHandCursor)
            self.win.highlight_row(self.drag)
            self._kick()

    def mouseDoubleClickEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        idx = self.nearest(e.position())
        if idx is not None:
            row = self.win.rows[idx]
            if row[0].currentData() != "LOW_PASS":
                row[2].setValue(0.0)

    def mouseReleaseEvent(self, _):
        if self.drag is not None:
            self.drag = None
            self.win.push_history()
            self.setCursor(Qt.OpenHandCursor if self.hover is not None else Qt.ArrowCursor)
            self.win.highlight_row(self.hover)
            self._kick()

    def mouseMoveEvent(self, e):
        if self.drag is None:
            self.set_hover(self.nearest(e.position()))
            return
        r = self.plot_rect()
        row = self.win.rows[self.drag]
        fine = bool(e.modifiers() & Qt.ShiftModifier)
        if fine and self._drag_start_pos is not None:
            dx = (e.position().x() - self._drag_start_pos.x()) / max(1.0, r.width())
            dy = (e.position().y() - self._drag_start_pos.y()) / max(1.0, r.height())
            lf = self._drag_start_lf + dx * math.log(FMAX / FMIN) * 0.25
            freq = max(FMIN, min(FMAX, math.exp(lf)))
            gain = max(-12.0, min(12.0, self._drag_start_g - dy * 2.0 * self.dbmax * 0.25))
        else:
            x = (e.position().x() - r.left()) / max(1.0, r.width())
            db = self.dbmax - 2.0 * self.dbmax * (e.position().y() - r.top()) / max(1.0, r.height())
            freq = FMIN * (FMAX / FMIN) ** max(0.0, min(1.0, x))
            gain = db - self.offset(self.drag, freq)
            self._drag_start_pos = e.position()
            self._drag_start_lf = math.log(max(FMIN, min(FMAX, freq)))
            self._drag_start_g = max(-12.0, min(12.0, gain))

        row[1].blockSignals(True)
        row[1].setValue(freq)
        row[1].blockSignals(False)
        if row[0].currentData() != "LOW_PASS":
            row[2].blockSignals(True)
            row[2].setValue(gain)
            row[2].blockSignals(False)
        self.win.edited(record=False, instant=True)

    def wheelEvent(self, e):
        i = self.nearest(e.position())
        if i is not None:
            q = self.win.rows[i][3]
            factor = 1.03 if (e.modifiers() & Qt.ShiftModifier) else 1.1
            q.setValue(q.value() * factor ** (e.angleDelta().y() / 120.0))
            e.accept()


class _SearchLineEdit(QLineEdit):
    """Native QLineEdit where Escape clears the active query immediately."""

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape and self.text():
            self.clear()
            e.accept()
            return
        super().keyPressEvent(e)


class CompactButton(QPushButton):
    """Native QPushButton without Breeze's 80px minimum width (avoids stylesheet centering/arrow bugs)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.FontChange, QEvent.StyleChange):
            self.updateGeometry()

    def sizeHint(self):
        base = super().sizeHint()
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        st = self.style()
        fm = self.fontMetrics()
        txt = self.text().replace("&", "")
        tw = fm.horizontalAdvance(txt) if txt else 0
        icon_w = (opt.iconSize.width() + 4) if not opt.icon.isNull() else 0
        menu_w = (st.pixelMetric(QStyle.PM_MenuButtonIndicator, opt, self) + 8) if self.menu() else 0
        margin = max(6, st.pixelMetric(QStyle.PM_ButtonMargin, opt, self))
        frame = max(2, st.pixelMetric(QStyle.PM_DefaultFrameWidth, opt, self))
        pad_x = max(22, (margin + frame) * 2 + 6)
        natural_w = tw + icon_w + menu_w + pad_x
        w = natural_w if base.width() <= 92 else max(natural_w, base.width())
        return QSize(w, base.height())

    def minimumSizeHint(self):
        return self.sizeHint()


class ElidedLabel(QLabel):
    """Single-line label that elides cleanly instead of forcing layouts wide or crushing neighbors."""

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        self._full_text = text
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumWidth(0)
        super().setText(text)

    def setText(self, text):
        self._full_text = text
        self._update_elide()
        self.updateGeometry()

    def fullText(self):
        return self._full_text

    def sizeHint(self):
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self._full_text) + 4, max(super().sizeHint().height(), fm.height()))

    def minimumSizeHint(self):
        return QSize(0, self.fontMetrics().height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._update_elide()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._update_elide()
            self.updateGeometry()

    def _update_elide(self):
        avail = self.contentsRect().width()
        if avail <= 0:
            super().setText(self._full_text)
            return
        super().setText(self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, avail))


class BottomControlBar(QWidget):
    """Persistent bottom bar: stays a single row when wide, wraps cleanly into two rows when narrow."""

    def __init__(self, preamp_group, preview_group, status_lbl, mic_group, actions_group, make_sep, parent=None):
        super().__init__(parent)
        self._preamp = preamp_group
        self._preview = preview_group
        self._status = status_lbl
        self._mic = mic_group
        self._actions = actions_group
        self._sep1 = make_sep()
        self._sep2 = make_sep()
        self._sep3 = make_sep()
        self._spacing = 6
        self._wrapped = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        self._row1 = QHBoxLayout()
        self._row1.setContentsMargins(0, 0, 0, 0)
        self._row1.setSpacing(self._spacing)
        self._row1.addWidget(self._preamp)
        self._row1.addWidget(self._sep1)
        self._row1.addWidget(self._preview, 1)
        self._row1.addWidget(self._sep2)
        self._row1.addWidget(self._mic)
        self._row1.addWidget(self._sep3)
        self._row1.addWidget(self._actions)
        outer.addLayout(self._row1)

        self._row2_box = QWidget()
        self._row2 = QHBoxLayout(self._row2_box)
        self._row2.setContentsMargins(0, 0, 0, 0)
        self._row2.setSpacing(self._spacing)
        self._row2_box.hide()
        outer.addWidget(self._row2_box)

        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def _single_row_width(self):
        status_need = min(self._status.sizeHint().width(), 120)
        preview_w = self._preview.minimumSizeHint().width() + status_need
        sep_w = max(2, self._sep1.sizeHint().width())
        return (self._preamp.sizeHint().width()
                + preview_w
                + self._mic.sizeHint().width()
                + self._actions.sizeHint().width()
                + sep_w * 3
                + self._spacing * 6 + 8)

    def minimumSizeHint(self):
        sep_w = max(2, self._sep1.sizeHint().width())
        r1 = self._preamp.sizeHint().width() + sep_w + self._preview.minimumSizeHint().width() + self._spacing * 2 + 40
        r2 = self._mic.sizeHint().width() + self._actions.sizeHint().width() + self._spacing * 2
        return QSize(max(r1, r2), super().minimumSizeHint().height())

    def _set_wrapped(self, wrapped):
        if wrapped == self._wrapped:
            return
        self._wrapped = wrapped
        if wrapped:
            for w in (self._sep2, self._mic, self._sep3, self._actions):
                self._row1.removeWidget(w)
            self._sep2.hide()
            self._sep3.hide()
            self._row2.addWidget(self._mic)
            self._row2.addStretch(1)
            self._row2.addWidget(self._actions)
            self._row2_box.show()
        else:
            while self._row2.count():
                item = self._row2.takeAt(0)
                if item.widget() is not None:
                    item.widget().setParent(self)
            self._row2_box.hide()
            self._row1.addWidget(self._sep2)
            self._row1.addWidget(self._mic)
            self._row1.addWidget(self._sep3)
            self._row1.addWidget(self._actions)
            self._sep2.show()
            self._sep3.show()
        self.updateGeometry()

    def refresh(self):
        w = self.width()
        if w <= 0:
            return
        need = self._single_row_width()
        if self._wrapped:
            if w >= need + 16:
                self._set_wrapped(False)
        elif w < need:
            self._set_wrapped(True)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.refresh()

    def showEvent(self, e):
        super().showEvent(e)
        self.refresh()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.FontChange, QEvent.StyleChange):
            self.refresh()


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Halo EQ")
        self.dev, self.last, self.backed_up = None, None, False
        self.perm_needed, self.perm_proc = False, None
        self.miclast = None
        self.abbr, self.devname = "BUNNY", "TANCHJIM BUNNY DSP"

        self.preview = PipeWirePreview(self) if PipeWirePreview else None
        if self.preview:
            self.preview.ready.connect(self.preview_ready)
            self.preview.failed.connect(self.preview_failed)
            self.preview.routing.connect(self.preview_routing)
        self.preview_update = QTimer(self, interval=25, singleShot=True)
        self.preview_update.timeout.connect(self.update_preview)
        self.dsp_check = QTimer(self, interval=500)
        self.dsp_check.timeout.connect(self.verify_restart)
        self.preview_lock = QLockFile(str(PREVIEW_BACKUP.with_suffix(".lock")))
        self.pending_dsp = None
        self.closing = False
        self.direct_playback = False
        self.preview_serial = None

        self.net = QNetworkAccessManager(self)
        self.page, self.sort, self.search = 1, 1, ""
        self.comm_page, self.comm_loading, self.comm_has_more, self.comm_gen = 0, False, True, 0
        self.remote_search_page, self.remote_search_loading, self.remote_search_more = 0, False, False
        self.search_gen = 0
        self.remote_hits = []
        self.history, self.hist_idx, self.replaying = [], -1, False
        self.settings = read_json(SETTINGS, {})
        self.curves = {}
        self._sticky_iem = None
        self._sticky_iem_name = ""
        self._sticky_target = None
        self._sticky_target_name = "Target"
        self._pending_curves = set()
        self.current = None
        self.tr = read_json(TCACHE, {})

        # --- Build KDE-native Full-Width Studio Layout ---
        root = QWidget()
        root_l = QVBoxLayout(root)
        root_l.setContentsMargins(10, 8, 10, 6)
        root_l.setSpacing(8)

        # 1. Compact Header Bar
        header = QHBoxLayout()
        header.setSpacing(8)
        self.title = QLabel("<b>Flat</b>")
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.star = QPushButton("☆ Favorite", toolTip="Add or remove this preset in the ★ Favorites tab")
        self.star.clicked.connect(self.toggle_fav)

        self.undo_btn = QToolButton(text="↶", toolTip="Undo (Ctrl+Z)")
        self.undo_btn.setEnabled(False)
        self.undo_btn.clicked.connect(self.undo)
        self.redo_btn = QToolButton(text="↷", toolTip="Redo (Ctrl+Y)")
        self.redo_btn.setEnabled(False)
        self.redo_btn.clicked.connect(self.redo)

        self.eq_only_btn = QPushButton("EQ only", checkable=True, checked=bool(self.settings.get("eq_only", False)),
                                       toolTip="Show the pure EQ curve (±15 dB) without the IEM response overlay")
        self.eq_only_btn.toggled.connect(lambda _: self.graph.sync_targets(instant=False))

        self.dev_badge = QLabel()
        self.dev_badge.setContentsMargins(6, 0, 6, 0)

        self.applybtn = QPushButton("Apply to dongle",
                                    toolTip="Save this EQ on the dongle. It beeps and reconnects briefly.")
        self.applybtn.clicked.connect(self.apply)
        self.applybtn.setMinimumHeight(30)
        af = QFont(self.applybtn.font())
        af.setBold(True)
        self.applybtn.setFont(af)

        header.addWidget(self.title, 1)
        header.addWidget(self.star)
        header.addWidget(self.undo_btn)
        header.addWidget(self.redo_btn)
        header.addWidget(self.eq_only_btn)
        header.addWidget(self.dev_badge)
        header.addWidget(self.applybtn)
        root_l.addLayout(header)

        # USB Permission Banner (only shown if hidraw permission is missing)
        self.perm_banner = QFrame()
        self.perm_banner.setFrameShape(QFrame.StyledPanel)
        pbl = QHBoxLayout(self.perm_banner)
        pbl.setContentsMargins(10, 6, 10, 6)
        perm_lbl = QLabel("<b>USB permission needed</b> — allow your user to access the TANCHJIM dongle.")
        perm_lbl.setWordWrap(True)
        self.perm_btn = QPushButton("Grant USB access…")
        self.perm_btn.clicked.connect(self.grant_usb_access)
        pbl.addWidget(perm_lbl, 1)
        pbl.addWidget(self.perm_btn)
        self.perm_banner.hide()
        root_l.addWidget(self.perm_banner)

        # 2. Vertical Splitter: Full-Width Hero Graph on top, Spacious Deck below
        self.graph = Graph(self)
        self.graph.setToolTip("Drag a numbered dot for freq/gain · Shift-drag for fine adjust · Scroll for Q · Double-click to zero")

        deck_box = QWidget()
        deck_l = QVBoxLayout(deck_box)
        deck_l.setContentsMargins(0, 2, 0, 0)
        deck_l.setSpacing(6)

        # Deck Header: Segmented Switcher + Contextual Right Controls
        deck_hdr = QHBoxLayout()
        deck_hdr.setSpacing(10)
        self.deck_bar = SegmentedBar([
            ("bands", "EQ Bands", "5-band parametric EQ faders and values (Ctrl+1)"),
            ("presets", "Presets", "Browse Official, Community, Game, Favorite, and local presets (Ctrl+2)"),
            ("autoeq", "AutoEQ", "Compare your IEM against target curves and generate 5-band AutoEQ (Ctrl+3)"),
        ])
        self.deck_bar.changed.connect(self.on_deck_changed)
        deck_hdr.addWidget(self.deck_bar)

        self.deck_hint = ElidedLabel("Drag dots on graph · Shift-drag for fine adjust · Scroll dot for Q · Double-click to zero")
        self.deck_hint.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.deck_hint.setToolTip(self.deck_hint.fullText())
        self.deck_spacer = QWidget()
        self.deck_spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.trbox = ToggleSwitch("Translate EN", checked=self.settings.get("translate", True),
                                  toolTip="Translate Chinese preset names and descriptions to English")
        self.trbox.toggled.connect(self.set_translate)
        self.preset_tip = QLabel("Double-click card to apply")

        deck_hdr.addWidget(self.deck_hint, 1)
        deck_hdr.addWidget(self.deck_spacer, 1)
        deck_hdr.addWidget(self.trbox)
        deck_hdr.addWidget(self.preset_tip)
        deck_l.addLayout(deck_hdr)

        self.deck_stack = AnimatedStack()
        deck_l.addWidget(self.deck_stack, 1)

        # --- Deck Page 0: 5 Side-by-Side Band Cards ---
        bands_page = QWidget()
        bands_l = QHBoxLayout(bands_page)
        bands_l.setContentsMargins(0, 2, 0, 0)
        bands_l.setSpacing(8)
        self.rows = []
        self.band_cards = []
        for i in range(BANDS):
            card = BandCard(i)
            card.hoveredChanged.connect(self.on_card_hover)
            card.type_box.currentIndexChanged.connect(lambda _, idx=i: self.on_band_type(idx))
            card.freq_box.valueChanged.connect(lambda _: self.edited())
            card.gain_box.valueChanged.connect(lambda val, idx=i: self.on_gain_spin(idx, val))
            card.q_box.valueChanged.connect(lambda _: self.edited())
            card.fader.valueChangedLive.connect(lambda val, idx=i: self.on_fader_live(idx, val))
            card.fader.dragFinished.connect(self.push_history)
            bands_l.addWidget(card, 1)
            self.band_cards.append(card)
            self.rows.append((card.type_box, card.freq_box, card.gain_box, card.q_box))
        self.deck_stack.addWidget(bands_page)

        # --- Deck Page 1: Modern Full-Width Presets Browser + Instant Hybrid Search ---
        presets_page = QWidget()
        pl = QVBoxLayout(presets_page)
        pl.setContentsMargins(0, 2, 0, 0)
        pl.setSpacing(6)

        pbar = QHBoxLayout()
        pbar.setSpacing(8)
        self.preset_bar = SegmentedBar([
            ("official", "Official", "Official TANCHJIM presets for this model"),
            ("community", "Community", "Community presets shared on TANCHJIM's server"),
            ("games", "Games", "Game-specific EQ presets"),
            ("favs", "★", "Your starred favorite presets"),
            ("mine", "Mine", "Presets saved locally on this computer"),
        ], compact=True)
        self.preset_bar.changed.connect(self.on_preset_tab_changed)
        pbar.addWidget(self.preset_bar)

        self.searchbox = _SearchLineEdit(placeholderText="Search presets… (Ctrl+K)")
        self.searchbox.setClearButtonEnabled(True)
        self._search_action = self.searchbox.addAction(
            make_search_icon(kde_theme(self.palette())["muted"]), QLineEdit.LeadingPosition)
        self.searchbox.setMinimumWidth(180)
        self.searchbox.textChanged.connect(self.on_search_changed)
        self.searchbox.returnPressed.connect(self.trigger_remote_search_now)
        self.remote_search_timer = QTimer(self, interval=180, singleShot=True)
        self.remote_search_timer.timeout.connect(self._fire_remote_search)
        pbar.addWidget(self.searchbox, 1)

        self.search_status = QLabel("")
        pbar.addWidget(self.search_status)

        # Context controls per preset category
        self.sortbox = QComboBox()
        self.sortbox.addItems(["Newest", "Most downloaded", "Most liked"])
        self.sortbox.setCurrentIndex(1)
        self.sortbox.currentIndexChanged.connect(lambda i: self.fetch_community(sort=i))
        pbar.addWidget(self.sortbox)

        self.platform = QComboBox()
        self.platform.addItems(GAME_PLATFORMS)
        self.platform.setCurrentText("PC")
        self.platform.currentTextChanged.connect(self.fetch_games)
        self.platform.hide()
        pbar.addWidget(self.platform)

        self.mine_tools = QWidget()
        mtl = QHBoxLayout(self.mine_tools)
        mtl.setContentsMargins(0, 0, 0, 0)
        mtl.setSpacing(4)
        for label, fn in (("Rename", self.rename_mine), ("Import…", self.import_apo),
                          ("Export…", self.export_apo), ("Delete", self.delete_mine)):
            b = CompactButton(label)
            b.clicked.connect(fn)
            mtl.addWidget(b)
        self.mine_tools.hide()
        pbar.addWidget(self.mine_tools)

        pl.addLayout(pbar)

        self.delegate = PresetCardDelegate(self)
        self.official = PresetGrid(self.delegate)
        self.community = PresetGrid(self.delegate)
        self.games = PresetGrid(self.delegate)
        self.favs = PresetGrid(self.delegate)
        self.mine = PresetGrid(self.delegate)
        self.preset_lists = [self.official, self.community, self.games, self.favs, self.mine]
        self.raw_items = {lst: [] for lst in self.preset_lists}

        self.preset_stack = AnimatedStack()
        for lst in self.preset_lists:
            lst.currentItemChanged.connect(lambda it, _: it and self.select_preset(it))
            lst.itemClicked.connect(lambda _: self.compare.setChecked(False))
            lst.itemDoubleClicked.connect(self.double_click_preset)
            self.preset_stack.addWidget(lst)

        # Automatic infinite scroll on Community (no clunky "Load more" button)
        self.community.verticalScrollBar().valueChanged.connect(self._on_community_scroll)
        pl.addWidget(self.preset_stack, 1)
        self.deck_stack.addWidget(presets_page)

        # --- Deck Page 2: Clean Horizontal AutoEQ Studio ---
        autoeq_page = QWidget()
        al = QVBoxLayout(autoeq_page)
        al.setContentsMargins(2, 6, 2, 2)
        al.setSpacing(10)

        arow = QHBoxLayout()
        arow.setSpacing(10)
        arow.addWidget(QLabel("<b>Your IEM</b>"))
        self.iembox = QComboBox()
        self.iembox.setMaxVisibleItems(18)
        self.iembox.currentIndexChanged.connect(self.fetch_curves)
        arow.addWidget(self.iembox, 2)

        arow.addWidget(QLabel("<b>Target curve</b>"))
        self.targetbox = QComboBox()
        self.targetbox.setMaxVisibleItems(18)
        self.targetbox.currentIndexChanged.connect(self.on_target_changed)
        arow.addWidget(self.targetbox, 2)

        self.gen_btn = QPushButton("Generate AutoEQ")
        self.gen_btn.setMinimumHeight(30)
        self.gen_btn.clicked.connect(self.generate)
        arow.addWidget(self.gen_btn)
        al.addLayout(arow)

        chips_row = QHBoxLayout()
        chips_row.setSpacing(6)
        self.quick_lbl = QLabel("Quick targets:")
        chips_row.addWidget(self.quick_lbl)
        self.target_chips = {}
        for name in QUICK_TARGETS:
            btn = QPushButton(name, checkable=True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _=False, n=name: self.pick_quick_target(n))
            chips_row.addWidget(btn)
            self.target_chips[name] = btn
        chips_row.addStretch(1)
        al.addLayout(chips_row)

        self.autoeq_info = QLabel(
            "Pick your IEM and target curve. TANCHJIM's AutoEQ computes 5 gentle PEQ bands (20 Hz–10 kHz) "
            "matching your IEM toward the dashed target curve above.")
        self.autoeq_info.setWordWrap(True)
        al.addWidget(self.autoeq_info)
        al.addStretch(1)
        self.deck_stack.addWidget(autoeq_page)

        self.vsplit = QSplitter(Qt.Vertical)
        self.vsplit.setHandleWidth(6)
        self.vsplit.setChildrenCollapsible(False)
        self.vsplit.addWidget(self.graph)
        self.vsplit.addWidget(deck_box)
        saved_vsplit = self.settings.get("vsplitter")
        self.vsplit.setSizes(saved_vsplit if isinstance(saved_vsplit, list) and len(saved_vsplit) == 2 else [365, 255])
        root_l.addWidget(self.vsplit, 1)

        # 3. Persistent Responsive Bottom Control Strip (1 row when wide, 2 clean rows when narrow)
        sep_line = QFrame()
        sep_line.setFrameShape(QFrame.HLine)
        sep_line.setFrameShadow(QFrame.Sunken)
        root_l.addWidget(sep_line)

        def _group():
            box = QWidget()
            lay = QHBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(6)
            return box, lay

        preamp_box, preamp_l = _group()
        preamp_l.addWidget(QLabel("Preamp"))
        self.preamp_fader = PreampFader()
        self.preamp_fader.valueChangedLive.connect(self.on_preamp_fader_live)
        self.preamp_fader.dragFinished.connect(self.push_history)
        preamp_l.addWidget(self.preamp_fader)

        self.preamp = QDoubleSpinBox(decimals=0, minimum=-12, maximum=0, suffix=" dB",
                                     toolTip="Lowers overall volume so boosted bands don't clip")
        self.preamp.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.preamp.valueChanged.connect(self.on_preamp_spin)
        preamp_l.addWidget(self.preamp)

        self.auto_pre_btn = CompactButton("Auto", toolTip="Set preamp automatically to prevent clipping from boosted bands")
        self.auto_pre_btn.clicked.connect(self.auto_preamp)
        preamp_l.addWidget(self.auto_pre_btn)

        self.peak_lbl = QLabel("")
        self.peak_lbl.hide()
        preamp_l.addWidget(self.peak_lbl)

        preview_box, preview_l = _group()
        self.preview_toggle = ToggleSwitch(
            "Live Preview", checked=False,
            toolTip="Audition EQ live through PipeWire on the Bunny DSP without saving")
        self.preview_toggle.toggled.connect(self.toggle_preview)
        self.compare = CompactButton("A/B: Stock", checkable=True, enabled=False,
                                     toolTip="Compare the preview with the flat DSP baseline")
        self.compare.toggled.connect(self.update_preview)
        self.restore_btn = CompactButton("Restore DSP", visible=PREVIEW_BACKUP.exists(),
                                         toolTip="Restore the backed-up hardware EQ to the Bunny DSP")
        self.restore_btn.clicked.connect(self.restore_baseline)
        init_status = "Preview off" if self.preview else "Preview unavailable"
        self.preview_status = ElidedLabel(init_status)
        self.preview_status.setToolTip(init_status)
        preview_l.addWidget(self.preview_toggle)
        preview_l.addWidget(self.compare)
        preview_l.addWidget(self.restore_btn)
        preview_l.addWidget(self.preview_status, 1)

        mic_box, mic_l = _group()
        mic_l.addWidget(QLabel("Mic"))
        self.micgain = QSpinBox(minimum=-15, maximum=15, suffix=" dB", enabled=False)
        self.micgain.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.micbtn = CompactButton("Set", enabled=False, toolTip="Save mic gain on the dongle (causes brief reconnect)")
        self.micbtn.clicked.connect(self.set_mic)
        mic_l.addWidget(self.micgain)
        mic_l.addWidget(self.micbtn)

        actions_box, actions_l = _group()
        flat_btn = CompactButton("Flat", toolTip="Reset all 5 bands and preamp to 0 dB (Ctrl+Z to undo)")
        flat_btn.clicked.connect(self.reset_flat)
        self.load_btn = CompactButton("Reload", toolTip="Reload the EQ currently saved on the dongle")
        self.load_btn.clicked.connect(self.read_device)
        save_btn = CompactButton("Save", toolTip="Save this EQ into the Mine tab")
        save_btn.clicked.connect(self.save_mine)

        share_btn = CompactButton("Share ▾", toolTip="Copy, paste, import, or export EQ presets")
        share_menu = QMenu(share_btn)
        share_menu.addAction("Copy TANCHJIM share code", self.copy_code)
        share_menu.addAction("Copy Equalizer APO text", self.copy_apo)
        share_menu.addAction("Paste share code or APO", self.paste_code)
        share_menu.addSeparator()
        share_menu.addAction("Import Equalizer APO file…", self.import_apo)
        share_menu.addAction("Export Equalizer APO file…", self.export_apo)

        def _open_share():
            mh = share_menu.sizeHint().height()
            below = share_btn.mapToGlobal(QPoint(0, share_btn.height()))
            scr = share_btn.screen()
            if scr and below.y() + mh > scr.availableGeometry().bottom():
                share_menu.popup(share_btn.mapToGlobal(QPoint(0, -mh)))
            else:
                share_menu.popup(below)

        share_btn.clicked.connect(_open_share)

        self._bar_btns = [self.auto_pre_btn, self.compare, self.restore_btn, self.micbtn,
                          flat_btn, self.load_btn, save_btn, share_btn]
        for w in (flat_btn, self.load_btn, save_btn, share_btn):
            actions_l.addWidget(w)

        self.bottom_bar = BottomControlBar(
            preamp_box, preview_box, self.preview_status, mic_box, actions_box, self._vsep)
        root_l.addWidget(self.bottom_bar)

        self.setCentralWidget(root)
        self.setMinimumSize(860, 560)
        saved_geo = self.settings.get("size")
        if isinstance(saved_geo, list) and len(saved_geo) == 2:
            self.resize(max(860, int(saved_geo[0])), max(560, int(saved_geo[1])))
        else:
            self.resize(1180, 730)

        # Shortcuts
        QShortcut(QKeySequence.Undo, self, self.undo)
        QShortcut(QKeySequence.Redo, self, self.redo)
        QShortcut(QKeySequence("Ctrl+Shift+Z"), self, self.redo)
        QShortcut(QKeySequence("Ctrl+1"), self, lambda: self.deck_bar.setCurrentIndex(0, emit=True))
        QShortcut(QKeySequence("Ctrl+2"), self, lambda: self.deck_bar.setCurrentIndex(1, emit=True))
        QShortcut(QKeySequence("Ctrl+3"), self, lambda: self.deck_bar.setCurrentIndex(2, emit=True))
        QShortcut(QKeySequence("Ctrl+K"), self, self.focus_search)
        QShortcut(QKeySequence("Ctrl+F"), self, self.focus_search)

        # Hotplug auto-detect
        self.hotplug = QTimer(self, interval=2500)
        self.hotplug.timeout.connect(self.poll_hotplug)
        self.hotplug.start()

        # Restore last deck tab (default Presets or EQ Bands)
        init_deck = int(self.settings.get("deck_tab", 0))
        init_deck = init_deck if 0 <= init_deck <= 2 else 0
        self.deck_bar.setCurrentIndex(init_deck, emit=False, animate=False)
        self.deck_stack.setCurrentIndex(init_deck)
        self._sync_deck_chrome(init_deck)
        self.preset_bar.setCurrentIndex(1, emit=False, animate=False)  # Community default
        self.preset_stack.setCurrentIndex(1)
        self._sync_preset_chrome(1)

        self._apply_theme_styles()
        self.update_dev_badge()
        self.set_bands(FLAT, 0, record=True, instant=True)
        self.load_mine()
        self.fill(self.favs, read_json(FAVS), raw=True)
        self._update_badges()
        self.connect_device(quiet=True)
        self.preview_widgets()
        self.fetch_presets()
        self.fetch_games(self.platform.currentText())
        if CURVE_LIST.exists():
            self.fill_autoeq(read_json(CURVE_LIST, {}), save=False)
        self.post("getEqFileList", {"page": 1, "pageSize": 200}, self.fill_autoeq, device=False)

    @staticmethod
    def _vsep():
        s = QFrame()
        s.setFrameShape(QFrame.VLine)
        s.setFrameShadow(QFrame.Sunken)
        return s

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange):
            self._apply_theme_styles()
            self.graph._grid_cache = None
            self.graph.update()

    def _apply_theme_styles(self):
        th = kde_theme(self.palette())
        for lst in self.preset_lists:
            lst.sync_palette()
        self._search_action.setIcon(make_search_icon(th["muted"]))
        muted_css = f"color: rgba({th['text'].red()},{th['text'].green()},{th['text'].blue()},168);"
        for lbl in (self.deck_hint, self.preset_tip, self.search_status, self.quick_lbl,
                    self.autoeq_info, self.preview_status):
            lbl.setStyleSheet(muted_css)
        for card in self.band_cards:
            for lbl in card._field_labels:
                lbl.setStyleSheet(muted_css)
        chip_qss = (
            f"QPushButton {{ background: {th['card_bg'].name()}; color: {th['text'].name()}; "
            f"border: 1px solid rgba({th['text'].red()},{th['text'].green()},{th['text'].blue()},42); "
            f"border-radius: 11px; padding: 3px 11px; font-size: 11px; }}"
            f"QPushButton:hover {{ border-color: {th['accent'].name()}; }}"
            f"QPushButton:checked {{ background: {th['hl'].name()}; color: {th['hl_text'].name()}; "
            f"border-color: {th['accent'].name()}; font-weight: bold; }}"
        )
        for btn in self.target_chips.values():
            btn.setStyleSheet(chip_qss)
        self.style_apply_btn(self.last is not None and clamp(self.bands(), self.preamp.value()) != self.last)

    def _sync_deck_chrome(self, idx):
        self.deck_hint.setVisible(idx == 0)
        self.deck_spacer.setVisible(idx != 0)
        self.trbox.setVisible(idx == 1)
        self.preset_tip.setVisible(idx == 1)

    def on_deck_changed(self, idx):
        self.deck_stack.setCurrentIndex(idx)
        self._sync_deck_chrome(idx)
        self.graph.sync_targets(instant=False)

    def _sync_preset_chrome(self, idx):
        names = ("Official", "Community", "Games", "Favorites", "Mine")
        self.searchbox.setPlaceholderText(f"Search {names[idx]}… (Ctrl+K)")
        self.sortbox.setVisible(idx == 1)
        self.platform.setVisible(idx == 2)
        self.mine_tools.setVisible(idx == 4)

    def on_preset_tab_changed(self, idx):
        self.preset_stack.setCurrentIndex(idx)
        self._sync_preset_chrome(idx)
        self._apply_search_filter(self.preset_lists[idx])
        if idx == 1 and self.searchbox.text().strip():
            self.remote_search_timer.start()

    def focus_search(self):
        if self.deck_bar.currentIndex() != 1:
            self.deck_bar.setCurrentIndex(1, emit=True)
        self.searchbox.setFocus()
        self.searchbox.selectAll()

    def is_live_preview_active(self):
        return bool(self.preview and self.preview.node is not None and
                    self.preview_toggle.isChecked() and not self.compare.isChecked())

    # --- Editor & Visual Feedback ---
    def style_apply_btn(self, dirty):
        th = kde_theme(self.palette())
        if dirty:
            hl = th["hl"]
            hov = hl.lighter(114) if th["dark"] else hl.darker(108)
            prs = hl.darker(112)
            self.applybtn.setText("Apply to dongle ●")
            self.applybtn.setStyleSheet(
                f"QPushButton {{ background-color: {hl.name()}; color: {th['hl_text'].name()}; font-weight: bold; "
                f"border: 1px solid {th['accent'].name()}; border-radius: 5px; padding: 5px 14px; }}"
                f"QPushButton:hover {{ background-color: {hov.name()}; }}"
                f"QPushButton:pressed {{ background-color: {prs.name()}; }}")
        else:
            self.applybtn.setText("Apply to dongle")
            self.applybtn.setStyleSheet("")

    def update_dev_badge(self):
        if self.dev:
            short = self.dev.name.replace("KTMicro ", "").replace("TANCHJIM ", "").strip() or self.dev.name
            ro = " (read-only)" if self.dev.readonly else ""
            color = "#f0a030" if self.dev.readonly else "#4cb860"
            self.dev_badge.setText(f"<span style='color:{color}'>●</span> {html.escape(short)}{ro}")
            self.dev_badge.setToolTip(f"{self.dev.name} ({self.dev.path})" + (f"\n{self.dev.readonly}" if self.dev.readonly else ""))
        elif self.perm_needed:
            self.dev_badge.setText("<span style='color:#f0a030'>●</span> USB permission needed")
            self.dev_badge.setToolTip("Click 'Grant USB access…' to install the udev rule")
        else:
            self.dev_badge.setText("<span style='color:#888888'>○</span> No dongle")
            self.dev_badge.setToolTip("Plug in a TANCHJIM KT Micro DSP dongle")

    def highlight_row(self, idx):
        for i, card in enumerate(self.band_cards):
            card.setHighlighted(i == idx)

    def on_card_hover(self, idx, entered):
        self.band_cards[idx].setHighlighted(entered)
        self.graph.set_external_hover(idx if entered else None)

    def on_fader_live(self, idx, val):
        g = self.rows[idx][2]
        g.blockSignals(True)
        g.setValue(val)
        g.blockSignals(False)
        self.edited(record=False, instant=True)

    def on_gain_spin(self, idx, val):
        self.band_cards[idx].fader.setValue(val, animate=True)
        self.edited()

    def on_preamp_fader_live(self, val):
        self.preamp.blockSignals(True)
        self.preamp.setValue(val)
        self.preamp.blockSignals(False)
        self.edited(record=False, instant=True)

    def on_preamp_spin(self, val):
        self.preamp_fader.setValue(val, animate=True)
        self.edited()

    def sync_lp_state(self, idx):
        t, _, g, _ = self.rows[idx]
        is_lp = t.currentData() == "LOW_PASS"
        g.setEnabled(not is_lp)
        self.band_cards[idx].fader.setEnabled(not is_lp)
        g.setToolTip("Low-pass filter does not use gain" if is_lp else "")

    def on_band_type(self, idx):
        self.sync_lp_state(idx)
        self.edited()

    def _update_undo_btns(self):
        self.undo_btn.setEnabled(self.hist_idx > 0)
        self.redo_btn.setEnabled(self.hist_idx + 1 < len(self.history))

    def push_history(self):
        if self.replaying:
            return
        snap = (self.bands(), self.preamp.value())
        if self.history and self.hist_idx >= 0 and self.history[self.hist_idx] == snap:
            return
        del self.history[self.hist_idx + 1:]
        self.history.append(snap)
        if len(self.history) > 80:
            self.history.pop(0)
        self.hist_idx = len(self.history) - 1
        self._update_undo_btns()

    def undo(self):
        if self.hist_idx <= 0:
            return
        self.hist_idx -= 1
        self.replaying = True
        self.set_bands(*self.history[self.hist_idx], record=False, instant=False)
        self.replaying = False
        self._update_undo_btns()
        self.statusBar().showMessage("Undid edit", 2000)

    def redo(self):
        if self.hist_idx + 1 >= len(self.history):
            return
        self.hist_idx += 1
        self.replaying = True
        self.set_bands(*self.history[self.hist_idx], record=False, instant=False)
        self.replaying = False
        self._update_undo_btns()
        self.statusBar().showMessage("Redid edit", 2000)

    def edited(self, record=True, instant=False):
        bands = self.bands()
        pre = self.preamp.value()
        dirty = self.last is not None and clamp(bands, pre) != self.last
        self.setWindowTitle("Halo EQ — unsaved changes" if dirty else "Halo EQ")
        self.style_apply_btn(dirty)
        rec, peak = suggested_preamp(bands)
        clip = peak + pre > 0.15
        self.preamp_fader.setClipping(clip)
        if clip:
            self.peak_lbl.setText(f"<span style='color:#f0a030'>+{peak:.1f} dB (try {rec} dB)</span>")
            self.peak_lbl.setToolTip(f"Boosted bands peak at +{peak:.1f} dB with {pre:g} dB preamp — may clip")
            self.peak_lbl.show()
        elif peak > 0.15:
            self.peak_lbl.setText(f"<span style='color:#888888'>+{peak:.1f} dB</span>")
            self.peak_lbl.setToolTip("Headroom is sufficient for the current EQ peak")
            self.peak_lbl.show()
        else:
            self.peak_lbl.setText("")
            self.peak_lbl.setToolTip("")
            self.peak_lbl.hide()
        self.bottom_bar.refresh()
        self.auto_pre_btn.setEnabled(round(pre) != rec)
        for i, (_, _, g, _) in enumerate(bands):
            if not self.band_cards[i].fader._dragging:
                self.band_cards[i].fader.setValue(g, animate=not instant)
        if not self.preamp_fader._dragging:
            self.preamp_fader.setValue(pre, animate=not instant)
        if record:
            self.push_history()
        self.graph.sync_targets(instant=instant)
        if self.preview and self.preview.node is not None:
            if not self.preview_update.isActive():
                self.preview_update.start()

    def auto_preamp(self):
        rec, _ = suggested_preamp(self.bands())
        self.preamp.setValue(rec)

    def reset_flat(self):
        self.current = None
        self.star.setText("☆ Favorite")
        self.title.setText("<b>Flat</b>")
        self.title.setToolTip("")
        self.set_bands(FLAT, 0)

    def bands(self):
        return [[t.currentData(), f.value(), g.value(), q.value()] for t, f, g, q in self.rows]

    def set_bands(self, bands, preamp, record=True, instant=False):
        for i, ((t, f, g, q), (bt, bf, bg, bq)) in enumerate(zip(self.rows, bands)):
            for w in (t, f, g, q):
                w.blockSignals(True)
            t.setCurrentIndex(max(0, t.findData(bt)))
            f.setValue(bf)
            g.setValue(bg)
            q.setValue(bq)
            for w in (t, f, g, q):
                w.blockSignals(False)
            self.sync_lp_state(i)
            self.band_cards[i].fader.setValue(bg, animate=not instant)
        self.preamp.blockSignals(True)
        self.preamp.setValue(preamp)
        self.preamp.blockSignals(False)
        self.preamp_fader.setValue(preamp, animate=not instant)
        self.edited(record=record, instant=instant)

    def load(self, p):
        self.current = p
        self.star.setText("★ Favorite" if self.fav_index(p) is not None else "☆ Favorite")
        self.set_bands(p["bands"], p["preamp"])
        self.show_title(p)

    def show_title(self, p):
        name = html.escape(self.t(p["name"]))
        by = f" <span style='opacity:0.7'>by {html.escape(p['author'])}</span>" if p.get("author") else ""
        detail = self.t(p.get("detail", "")).strip()
        short_d = f" — <span style='opacity:0.65'>{html.escape(detail[:90])}{'…' if len(detail) > 90 else ''}</span>" if detail else ""
        self.title.setText(f"<b>{name}</b>{by}{short_d}")
        tip_parts = [self.t(p["name"]) + (f" — by {p['author']}" if p.get("author") else "")]
        if detail:
            tip_parts.append(detail)
        self.title.setToolTip("\n\n".join(tip_parts))

    # --- Network ---
    def post(self, endpoint, body, done, device=True):
        if device:
            body = {"deviceName": self.abbr, "eqPointNum": BANDS, "currentDeviceName": self.devname, **body}
        req = QNetworkRequest(QUrl(API + endpoint))
        req.setHeader(QNetworkRequest.ContentTypeHeader, "application/json")
        reply = self.net.post(req, json.dumps(body).encode())

        def finished():
            reply.deleteLater()
            try:
                if reply.error() != QNetworkReply.NoError:
                    raise OSError(reply.errorString())
                data = json.loads(bytes(reply.readAll()))
                if data.get("code") != 0:
                    raise OSError(data.get("msg"))
                done(data["data"])
            except (OSError, ValueError, KeyError) as e:
                self.statusBar().showMessage(f"TANCHJIM server: {e}")
        reply.finished.connect(finished)

    def fetch_presets(self):
        self.post("getTanchjimEqList", {"page": 1, "pageSize": 50, "sortType": 0},
                  lambda d: self.fill(self.official, d["content"], clear=True))
        self.fetch_community(page=1)

    def fetch_games(self, platform):
        self.post("getEqGameListByType", {"page": 1, "pageSize": 100, "deviceType": GAME_PLATFORMS[platform]},
                  lambda d: self.fill(self.games, [from_game(x) for x in d["content"]], clear=True, raw=True))

    # --- AutoEQ (Sticky Curves + Quick Target Chips) ---
    def fill_autoeq(self, d, save=True):
        if save:
            write_json(CURVE_LIST, d)
        defaults = ((self.iembox, "test_curve", self.settings.get("iem") or self.abbr),
                    (self.targetbox, "target", self.settings.get("target") or "TANCHJIM"))
        for box, cat, default in defaults:
            keep = box.currentText() or default
            box.blockSignals(True)
            box.clear()
            for x in sorted((x for x in d.get("content", []) if x["category"] == cat), key=lambda x: x["nickname"]):
                box.addItem(x["nickname"], x)
            box.setCurrentIndex(max(0, box.findText(keep)))
            box.blockSignals(False)
        self._sync_target_chips()
        self.fetch_curves()

    def _sync_target_chips(self):
        cur = self.targetbox.currentText()
        for name, btn in self.target_chips.items():
            exists = self.targetbox.findText(name) >= 0
            btn.setVisible(exists)
            btn.blockSignals(True)
            btn.setChecked(name == cur)
            btn.blockSignals(False)
        iem_n = self.iembox.currentText() or self.abbr
        tgt_n = cur or "Target"
        self.autoeq_info.setText(
            f"Comparing Stock {iem_n} against {tgt_n} — click Generate AutoEQ to compute 5 gentle PEQ bands (20 Hz–10 kHz).")

    def pick_quick_target(self, name):
        idx = self.targetbox.findText(name)
        if idx >= 0:
            self.targetbox.setCurrentIndex(idx)
        self._sync_target_chips()

    def on_target_changed(self, _):
        self._sync_target_chips()
        self.fetch_curves()

    def iem_curves_state(self):
        """Sticky curves + loading state so switching IEM/Target morphs seamlessly without blanking."""
        if self.eq_only_btn.isChecked():
            return None, None, {"iem_name": "", "iem_loading": False, "target_name": "Target", "target_loading": False}

        iem_x = self.iembox.currentData()
        tgt_x = self.targetbox.currentData()
        show_target = self.deck_bar.currentIndex() == 2

        iem_curve = self.curves.get(iem_x["id"]) if iem_x else None
        iem_loading = False
        if iem_curve is not None:
            self._sticky_iem = iem_curve
            self._sticky_iem_name = iem_x["nickname"]
        elif iem_x and iem_x["id"] in self._pending_curves and self._sticky_iem is not None:
            iem_curve = self._sticky_iem
            iem_loading = True

        tgt_curve = None
        tgt_loading = False
        if show_target:
            tgt_curve = self.curves.get(tgt_x["id"]) if tgt_x else None
            if tgt_curve is not None:
                self._sticky_target = tgt_curve
                self._sticky_target_name = tgt_x["nickname"]
            elif tgt_x and tgt_x["id"] in self._pending_curves and self._sticky_target is not None:
                tgt_curve = self._sticky_target
                tgt_loading = True

        return iem_curve, tgt_curve, {
            "iem_name": (iem_x["nickname"] if iem_x else self._sticky_iem_name) or self.abbr,
            "iem_loading": iem_loading,
            "target_name": (tgt_x["nickname"] if tgt_x else self._sticky_target_name) or "Target",
            "target_loading": tgt_loading,
        }

    def fetch_curves(self):
        for box in (self.iembox, self.targetbox):
            x = box.currentData()
            if not x or x["id"] in self.curves or x["id"] in self._pending_curves:
                continue
            cached = CACHE / f"{x['id']}-{x.get('hashVal', '')[:12]}.txt"
            if cached.exists():
                self.curves[x["id"]] = parse_curve(cached.read_text())
                continue
            self._pending_curves.add(x["id"])
            reply = self.net.get(QNetworkRequest(QUrl(FILES + x["fileUrl"])))

            def done(reply=reply, x=x, cached=cached):
                reply.deleteLater()
                self._pending_curves.discard(x["id"])
                if reply.error() != QNetworkReply.NoError:
                    self.statusBar().showMessage(f"Could not download {x['nickname']} curve: {reply.errorString()}")
                    self.graph.sync_targets(instant=False)
                    return
                text = bytes(reply.readAll()).decode(errors="replace")
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text(text)
                self.curves[x["id"]] = parse_curve(text)
                self.graph.sync_targets(instant=False)
            reply.finished.connect(done)
        self._sync_target_chips()
        self.graph.sync_targets(instant=False)

    def generate(self):
        iem, target = self.iembox.currentData(), self.targetbox.currentData()
        if not iem or not target:
            return
        self.gen_btn.setEnabled(False)
        self.gen_btn.setText("Generating…")
        self.statusBar().showMessage("Asking TANCHJIM's AutoEQ server…")
        body = {"selectId": iem["id"], "targetId": target["id"], "eq_range": {"low": 20, "high": 10000}, "fs": 44100,
                "config": "10_PEAKING", "preamp": 0, "max_filters": BANDS, "gain_range": {"low": -8, "high": 8},
                "q_range": {"low": 0.3, "high": 5}, "treble_gain_k": 0.2}

        def on_done(d):
            self.gen_btn.setEnabled(True)
            self.gen_btn.setText("Generate AutoEQ")
            self.load(from_autoeq(d, f"AutoEQ: {iem['nickname']} → {target['nickname']}"))
            self.statusBar().showMessage("AutoEQ ready — inspect the curve, then Apply", 5000)

        def post_gen():
            req = QNetworkRequest(QUrl(API + "autoEq"))
            req.setHeader(QNetworkRequest.ContentTypeHeader, "application/json")
            payload = {"deviceName": self.abbr, "eqPointNum": BANDS, "currentDeviceName": self.devname, **body}
            reply = self.net.post(req, json.dumps(payload).encode())

            def finished():
                reply.deleteLater()
                self.gen_btn.setEnabled(True)
                self.gen_btn.setText("Generate AutoEQ")
                try:
                    if reply.error() != QNetworkReply.NoError:
                        raise OSError(reply.errorString())
                    data = json.loads(bytes(reply.readAll()))
                    if data.get("code") != 0:
                        raise OSError(data.get("msg"))
                    on_done(data["data"])
                except (OSError, ValueError, KeyError) as e:
                    self.statusBar().showMessage(f"TANCHJIM AutoEQ: {e}")
            reply.finished.connect(finished)
        post_gen()

    # --- Community Fetching, Automatic Infinite Scroll & Instant Hybrid Search ---
    def fetch_community(self, page=1, sort=None, search=None):
        if sort is not None and sort != self.sort:
            self.sort = sort
            page = 1
        if search is not None:
            self.search = search
        self.page = page
        if page == 1:
            self.comm_gen += 1
            self.comm_has_more = True
            self.comm_page = 0
        gen = self.comm_gen
        self.comm_loading = True
        self._update_search_status()
        body = {"page": page, "pageSize": 30, "sortType": self.sort}

        def done(d):
            if gen != self.comm_gen:
                return
            self.comm_loading = False
            items = d.get("content", [])
            self.comm_page = page
            self.comm_has_more = len(items) >= 30
            self.fill(self.community, items, clear=(page == 1))
            # Quietly prefetch page 2 so 60 top Community presets are ready for 0 ms instant search
            if page == 1 and self.comm_has_more and not self.searchbox.text().strip():
                self.fetch_community(page=2)

        self.post("getExcellentEqList", body, done)

    def _on_community_scroll(self, val):
        sb = self.community.verticalScrollBar()
        if sb.maximum() <= 0 or val < sb.maximum() - 180:
            return
        q = self.searchbox.text().strip()
        if q:
            if not self.remote_search_loading and self.remote_search_more:
                self._fetch_remote_search_page(q, self.remote_search_page + 1, self.search_gen)
        else:
            if not self.comm_loading and self.comm_has_more:
                self.fetch_community(page=self.comm_page + 1)

    def on_search_changed(self, text):
        q = text.strip()
        self.search_gen += 1
        self.remote_hits = []
        self.remote_search_page = 0
        self.remote_search_more = False
        self.remote_search_loading = False
        self.remote_search_timer.stop()

        active_lst = self.preset_lists[self.preset_bar.currentIndex()]
        self._apply_search_filter(active_lst)
        if active_lst is self.community and q:
            self.remote_search_timer.start()

    def trigger_remote_search_now(self):
        q = self.searchbox.text().strip()
        if q and self.preset_bar.currentIndex() == 1:
            self.remote_search_timer.stop()
            self._fire_remote_search()

    def _fire_remote_search(self):
        q = self.searchbox.text().strip()
        if not q or self.preset_bar.currentIndex() != 1:
            return
        self._fetch_remote_search_page(q, 1, self.search_gen)

    def _fetch_remote_search_page(self, q, page, gen):
        self.remote_search_loading = True
        self._update_search_status()
        body = {"page": page, "pageSize": 30, "sortType": self.sort, "searchValue": q, "currentIndex": 1}

        def done(d):
            if gen != self.search_gen:
                return
            self.remote_search_loading = False
            self.remote_search_page = page
            raw_list = d.get("content", [])
            self.remote_search_more = len(raw_list) >= 30
            parsed = [from_api(x) for x in raw_list
                      if x.get("deviceName") == self.abbr and x.get("eqPointNum") == BANDS]
            if page == 1:
                self.remote_hits = parsed
            else:
                seen = {preset_key(p) for p in self.remote_hits}
                self.remote_hits.extend(p for p in parsed if preset_key(p) not in seen)
            self._apply_search_filter(self.community)
            self._translate_presets(self.remote_hits)

        self.post("searchEqList", body, done)

    def _score_preset(self, p, terms):
        en_name = self.t(p["name"]).lower()
        raw_name = p["name"].lower()
        author = (p.get("author") or "").lower()
        en_det = self.t(p.get("detail", "")).lower()
        raw_det = (p.get("detail") or "").lower()
        hay = f"{en_name} {raw_name} {author} {en_det} {raw_det}"
        if not all(term in hay for term in terms):
            return None
        first = terms[0]
        if en_name.startswith(first) or raw_name.startswith(first):
            return 0
        if all(term in en_name or term in raw_name for term in terms):
            return 1
        if any(term in author for term in terms):
            return 2
        return 3

    def _apply_search_filter(self, lst):
        q = self.searchbox.text().strip()
        src = self.raw_items.get(lst, [])
        if not q:
            visible = list(src)
        else:
            terms = q.lower().split()
            scored = []
            seen = set()
            for idx, p in enumerate(src):
                sc = self._score_preset(p, terms)
                if sc is not None:
                    seen.add(preset_key(p))
                    scored.append((sc, idx, p))
            scored.sort(key=lambda x: (x[0], x[1]))
            visible = [p for _, _, p in scored]
            if lst is self.community and self.remote_hits:
                for p in self.remote_hits:
                    k = preset_key(p)
                    if k not in seen:
                        seen.add(k)
                        visible.append(p)

        cur_key = preset_key(self.current) if self.current else None
        lst.setUpdatesEnabled(False)
        remove(lst, None)
        sel_item = None
        for p in visible:
            it = QListWidgetItem()
            it.setData(Qt.UserRole, p)
            self.label(it)
            lst.addItem(it)
            if cur_key is not None and preset_key(p) == cur_key:
                sel_item = it
        if sel_item is not None:
            lst.blockSignals(True)
            lst.setCurrentItem(sel_item)
            lst.blockSignals(False)
        lst.setUpdatesEnabled(True)
        self._update_search_status()

    def _update_search_status(self):
        idx = self.preset_bar.currentIndex()
        lst = self.preset_lists[idx]
        q = self.searchbox.text().strip()
        n = lst.count()
        if q:
            if lst is self.community and self.remote_search_loading:
                self.search_status.setText(f"{n} local · searching…")
            else:
                self.search_status.setText(f"{n} {'match' if n == 1 else 'matches'}")
        elif lst is self.community and self.comm_loading:
            self.search_status.setText(f"{n} · loading…")
        else:
            self.search_status.setText(f"{n} presets" if n else "")

    def _update_badges(self):
        fc = len(self.raw_items[self.favs])
        mc = len(self.raw_items[self.mine])
        self.preset_bar.setBadge(3, str(fc) if fc else "")
        self.preset_bar.setBadge(4, str(mc) if mc else "")

    def fill(self, lst, items, clear=False, raw=False):
        parsed = []
        for x in items:
            if not raw and (x.get("deviceName") != self.abbr or x.get("eqPointNum") != BANDS):
                continue
            parsed.append(x if raw else from_api(x))

        if clear:
            self.raw_items[lst] = parsed
        else:
            existing = self.raw_items[lst]
            seen = {preset_key(p) for p in existing}
            for p in parsed:
                k = preset_key(p)
                if k not in seen:
                    seen.add(k)
                    existing.append(p)

        q = self.searchbox.text().strip()
        if q and lst is self.preset_lists[self.preset_bar.currentIndex()]:
            self._apply_search_filter(lst)
        else:
            if clear:
                remove(lst, None)
                to_add = self.raw_items[lst]
            else:
                to_add = parsed
            lst.setUpdatesEnabled(False)
            for p in to_add:
                it = QListWidgetItem()
                it.setData(Qt.UserRole, p)
                self.label(it)
                lst.addItem(it)
            lst.setUpdatesEnabled(True)
            self._update_search_status()

        self._update_badges()
        self._translate_presets(parsed)

    # --- Translation ---
    def t(self, text):
        return self.tr.get(text, text) if self.trbox.isChecked() else text

    def set_translate(self, on):
        self.settings["translate"] = on
        write_json(SETTINGS, self.settings)
        self.relabel()
        for lst in (self.official, self.community, self.favs, self.mine):
            self._translate_presets(self.raw_items[lst])

    def relabel(self):
        for lst in self.preset_lists:
            lst.setUpdatesEnabled(False)
            lst.blockSignals(True)
            for i in range(lst.count()):
                self.label(lst.item(i))
            lst.blockSignals(False)
            lst.setUpdatesEnabled(True)
            lst.viewport().update()
        if self.searchbox.text().strip():
            self._apply_search_filter(self.preset_lists[self.preset_bar.currentIndex()])
        if self.current:
            self.show_title(self.current)

    def label(self, it):
        p = it.data(Qt.UserRole)
        title = self.t(p["name"])
        if p.get("author"):
            meta = f"{p['author']}  ⤓ {p['downloads']}  ♥ {p['likes']}"
        elif p.get("detail"):
            meta = self.t(p["detail"]).replace("\n", " ")
        else:
            pre = p.get("preamp", 0)
            meta = f"Preamp {pre:+g} dB" if pre else "Local preset"
        is_fav = self.fav_index(p) is not None
        original = f"{p['name']}\n{p.get('detail', '')}" if CJK.search(p["name"] + p.get("detail", "")) else ""
        tip = "\n\n".join(x for x in (self.t(p.get("detail", "")), original) if x)
        if it.text() != title:
            it.setText(title)
        if it.data(ROLE_META) != meta:
            it.setData(ROLE_META, meta)
        if it.data(ROLE_FAV) != is_fav:
            it.setData(ROLE_FAV, is_fav)
        if it.toolTip() != tip:
            it.setToolTip(tip)

    def _translate_presets(self, presets):
        if not self.trbox.isChecked() or not presets:
            return
        todo = sorted({x for p in presets for x in (p["name"], p.get("detail", ""))
                       if x and CJK.search(x) and x not in self.tr})
        while todo:
            chunk = []
            while todo and sum(map(len, chunk)) < 3000:
                chunk.append(todo.pop())
            req = QNetworkRequest(QUrl(TRANSLATE))
            req.setHeader(QNetworkRequest.ContentTypeHeader, "application/x-www-form-urlencoded")
            reply = self.net.post(req, urlencode({"q": "\n".join(c.replace("\n", " ") for c in chunk)}).encode())

            def done(reply=reply, chunk=chunk):
                reply.deleteLater()
                try:
                    lines = "".join(seg[0] for seg in json.loads(bytes(reply.readAll()))[0]).split("\n")
                except (ValueError, TypeError, IndexError):
                    return
                if len(lines) != len(chunk):
                    return
                self.tr.update(zip(chunk, (ln.strip() for ln in lines)))
                write_json(TCACHE, self.tr)
                self.relabel()
            reply.finished.connect(done)

    # --- Favorites ---
    def fav_index(self, p):
        key = (p["name"], p["bands"])
        return next((i for i, f in enumerate(self.raw_items[self.favs])
                     if (f["name"], f["bands"]) == key), None)

    def toggle_fav(self):
        if not self.current:
            return
        i = self.fav_index(self.current)
        if i is None:
            self.fill(self.favs, [clean_preset(self.current)], raw=True)
        else:
            self.raw_items[self.favs].pop(i)
            self._apply_search_filter(self.favs)
            self._update_badges()
        write_json(FAVS, [clean_preset(p) for p in self.raw_items[self.favs]])
        self.star.setText("★ Favorite" if i is None else "☆ Favorite")
        self.relabel()

    # --- My Presets ---
    def load_mine(self):
        if OLD_STORE.exists() and not STORE.exists():
            STORE.parent.mkdir(parents=True, exist_ok=True)
            OLD_STORE.rename(STORE)
        self.fill(self.mine, read_json(STORE), clear=True, raw=True)

    def store_mine(self):
        write_json(STORE, [clean_preset(p) for p in self.raw_items[self.mine]])
        self._update_badges()

    def backup(self, bands, pre):
        if any((m["bands"], m["preamp"]) == (bands, pre) for m in self.raw_items[self.mine]):
            return
        name = f"Device backup {datetime.now():%Y-%m-%d %H:%M}"
        self.fill(self.mine, [{"name": name, "detail": self.dev.name, "bands": bands, "preamp": pre}], raw=True)
        self.store_mine()

    def save_mine(self):
        default_name = self.current["name"] if self.current and self.current.get("name") not in ("On device", "Pasted") else ""
        name, ok = QInputDialog.getText(self, "Save preset", "Name:", text=default_name)
        if ok and name.strip():
            name = name.strip()
            preset = {"name": name, "bands": self.bands(), "preamp": self.preamp.value()}
            existing = next((i for i, m in enumerate(self.raw_items[self.mine]) if m["name"] == name), None)
            if existing is not None:
                ans = QMessageBox.question(self, "Overwrite preset?", f'Replace existing preset "{name}"?',
                                           QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
                if ans == QMessageBox.Yes:
                    self.raw_items[self.mine][existing] = preset
                    self._apply_search_filter(self.mine)
                else:
                    self.fill(self.mine, [preset], raw=True)
            else:
                self.fill(self.mine, [preset], raw=True)
            self.store_mine()
            self.deck_bar.setCurrentIndex(1, emit=True)
            self.preset_bar.setCurrentIndex(4, emit=True)

    def rename_mine(self):
        it = self.mine.currentItem()
        if it is None:
            return
        old_p = it.data(Qt.UserRole)
        name, ok = QInputDialog.getText(self, "Rename preset", "New name:", text=old_p["name"])
        if ok and name.strip():
            new_p = dict(old_p)
            new_p["name"] = name.strip()
            for idx, m in enumerate(self.raw_items[self.mine]):
                if m is old_p or preset_key(m) == preset_key(old_p):
                    self.raw_items[self.mine][idx] = new_p
                    break
            it.setData(Qt.UserRole, new_p)
            self.label(it)
            self.store_mine()
            if self.current is not None and self.current.get("bands") == new_p["bands"]:
                self.current = new_p
                self.show_title(new_p)

    def delete_mine(self):
        it = self.mine.currentItem()
        if it is None:
            return
        old_p = it.data(Qt.UserRole)
        name = old_p["name"]
        if QMessageBox.question(self, "Delete preset", f'Delete "{name}"?',
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
            self.raw_items[self.mine] = [m for m in self.raw_items[self.mine]
                                         if m is not old_p and preset_key(m) != preset_key(old_p)]
            self._apply_search_filter(self.mine)
            self.store_mine()

    def copy_code(self):
        QApplication.clipboard().setText(to_code(self.bands()))
        self.statusBar().showMessage("TANCHJIM share code copied", 3000)

    def copy_apo(self):
        QApplication.clipboard().setText(to_apo(*clamp(self.bands(), self.preamp.value())))
        self.statusBar().showMessage("Equalizer APO text copied", 3000)

    def paste_code(self):
        text = QApplication.clipboard().text()
        try:
            if "filter" in text.lower():
                self.load_apo("Pasted", text)
            else:
                self.load({"name": "Pasted", "bands": parse_code(text), "preamp": 0})
        except (ValueError, IndexError):
            self.statusBar().showMessage("Clipboard is not a preset code or Equalizer APO text", 4000)

    def load_apo(self, name, text):
        bands, pre, dropped = parse_apo(text)
        note = f"Dropped {dropped} weaker or unsupported filters (the dongle has {BANDS} bands)." if dropped else ""
        self.load({"name": name, "bands": bands, "preamp": pre, "detail": note})

    def import_apo(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import Equalizer APO / AutoEQ", str(Path.home()), "Text (*.txt);;All files (*)")
        if path:
            try:
                self.load_apo(Path(path).stem, Path(path).read_text(errors="replace"))
            except (OSError, ValueError) as e:
                QMessageBox.warning(self, "Halo EQ", f"Could not import {path}: {e}")

    def export_apo(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export Equalizer APO", str(Path.home() / "ParametricEQ.txt"), "Text (*.txt)")
        if path:
            Path(path).write_text(to_apo(*clamp(self.bands(), self.preamp.value())))
            self.statusBar().showMessage(f"Exported {path}", 4000)

    # --- Live Preview ---
    def select_preset(self, item):
        self.load(item.data(Qt.UserRole))
        self.compare.setChecked(False)

    def double_click_preset(self, item):
        self.select_preset(item)
        self.apply()

    def lock_preview(self):
        PREVIEW_BACKUP.parent.mkdir(parents=True, exist_ok=True)
        if not self.preview_lock.isLocked() and not self.preview_lock.tryLock(0):
            raise RuntimeError("Another Halo EQ window is managing the preview or DSP.")

    def preview_widgets(self):
        busy = self.pending_dsp is not None
        previewing = self.preview_toggle.isChecked()
        has_mod = self.preview is not None
        self.preview_toggle.setEnabled(has_mod and not busy and (previewing or not PREVIEW_BACKUP.exists()))
        self.compare.setEnabled(has_mod and self.preview.node is not None and not busy)
        self.restore_btn.setVisible(PREVIEW_BACKUP.exists() and not previewing)
        self.restore_btn.setEnabled(not busy)
        self.applybtn.setEnabled(not busy and (not previewing or (has_mod and self.preview.node is not None)))
        self.load_btn.setEnabled(not busy)
        mic_ok = self.dev is not None and self.miclast is not None and not self.dev.readonly
        mic_enabled = mic_ok and not (busy or previewing or PREVIEW_BACKUP.exists())
        self.micgain.setEnabled(mic_enabled)
        self.micbtn.setEnabled(mic_enabled)
        self.bottom_bar.refresh()
        self.graph._kick()

    def preview_off(self):
        self.preview_update.stop()
        if self.preview:
            self.preview.stop()
        self.preview_serial = None
        self.preview_toggle.blockSignals(True)
        self.preview_toggle.setChecked(False)
        self.preview_toggle.blockSignals(False)
        self.compare.setChecked(False)
        status = "Preview off" if self.preview else "Preview unavailable"
        self.preview_status.setText(status)
        self.preview_status.setToolTip(status)
        self.preview_widgets()

    def preview_failed(self, message, restore=True):
        self.disconnect_device()
        self.preview_off()
        self.statusBar().showMessage(message)
        if restore and PREVIEW_BACKUP.exists():
            self.restore_baseline(automatic=True)
        else:
            self.preview_lock.unlock()

    def toggle_preview(self, on):
        if not self.preview:
            return
        if not on:
            self.preview_off()
            self.restore_baseline(automatic=True)
            return
        try:
            self.lock_preview()
            self.preview_widgets()
            self.preview.check_dependencies()
            if PREVIEW_BACKUP.exists():
                raise RuntimeError("Restore the previous DSP backup before starting a new preview.")
            dev = self.connect_device(quiet=True, keep_editor=True)
            if dev is None or not dev.bunny or not dev.serial:
                raise RuntimeError("Connect the original TANCHJIM BUNNY DSP (31b2:1112).")
            if dev.readonly:
                raise Unsafe(dev.readonly)
            bunny_sink(graph_snapshot(), dev.serial)
            bands, preamp = dev.read()
            if not sane(bands, preamp):
                raise Unsafe("The Bunny returned unexpected EQ values.")
            if dev.enabled() and not flat_baseline(bands, preamp):
                choice = QMessageBox.question(
                    self, "Prepare the Bunny for Live Preview",
                    "Save a flat hardware EQ and back up the current EQ first? "
                    "The Bunny will restart now and again when its previous EQ is restored. "
                    "Preset changes during the preview use software only.",
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
                if choice != QMessageBox.Yes:
                    self.preview_off()
                    self.preview_lock.unlock()
                    return
                if dev.read() != (bands, preamp) or not dev.enabled():
                    raise Unsafe("The hardware EQ changed. Start Live Preview again.")
                store_preview_backup(PREVIEW_BACKUP, dev.serial, bands, preamp)
                self.commit_preview_dsp(dev, (FLAT, 0), "start")
            else:
                self.start_preview(dev.serial)
        except (OSError, RuntimeError, Unsafe) as error:
            self.preview_failed(str(error), restore=False)

    def start_preview(self, serial):
        sink = bunny_sink(graph_snapshot(), serial)
        self.direct_playback = False
        self.preview_serial = serial
        self.preview_status.setText("Connecting preview…")
        self.preview_status.setToolTip("Connecting preview…")
        self.preview.start(sink, self.preview_controls())
        self.preview_widgets()

    def preview_controls(self):
        if self.compare.isChecked():
            return controls(FLAT, 0)
        bands, preamp = clamp(self.bands(), self.preamp.value())
        peak = max(0.0, max(response_grid(bands)))
        effective = min(preamp, -peak - 0.5) if peak > 0 else preamp
        return controls(bands, effective)

    def update_preview(self):
        if self.preview and self.preview.temp is not None:
            self.preview.set_controls(self.preview_controls())
            self.preview_routing(self.direct_playback)
        self.graph._kick()

    def preview_ready(self):
        self.preview_widgets()
        self.update_preview()

    def preview_routing(self, direct):
        self.direct_playback = direct
        if self.compare.isChecked():
            status = "A · Stock"
        else:
            attenuation = self.preamp.value() - self.preview_controls()["preamp"]
            status = "B · Software EQ"
            if attenuation > 0.05:
                status += f" (-{attenuation:.1f} dB headroom)"
        if direct:
            status += " · Direct stream active"
        self.compare.setText("A/B: Preview" if self.compare.isChecked() else "A/B: Stock")
        self.preview_status.setText(status)
        self.preview_status.setToolTip(status)
        self.bottom_bar.refresh()

    def preview_backup(self):
        data = read_json(PREVIEW_BACKUP, {})
        if (not isinstance(data, dict) or not isinstance(data.get("serial"), str)
                or not data["serial"] or not isinstance(data.get("bands"), list)
                or len(data["bands"]) != BANDS):
            raise Unsafe(f"Could not read the DSP backup at {PREVIEW_BACKUP}.")
        target = data["bands"], data.get("preamp")
        try:
            valid = sane(*target)
        except (IndexError, TypeError, ValueError):
            valid = False
        if not valid:
            raise Unsafe(f"The DSP backup contains invalid values. See {PREVIEW_BACKUP}.")
        return data["serial"], target

    def restore_baseline(self, automatic=False):
        if not PREVIEW_BACKUP.exists():
            self.preview_lock.unlock()
            return
        try:
            self.lock_preview()
            serial, target = self.preview_backup()
            with_device = Device(bunny_serial=serial)
            try:
                current = with_device.read()
                if current == target and with_device.enabled():
                    PREVIEW_BACKUP.unlink()
                elif current == (FLAT, 0) and with_device.enabled():
                    self.commit_preview_dsp(with_device, target, "restore")
                    return
                else:
                    raise Unsafe("The Bunny EQ changed outside the preview. The original backup is still saved.")
            finally:
                with_device.close()
        except (OSError, RuntimeError, Unsafe) as error:
            message = f"Restore pending: {error}"
            self.statusBar().showMessage(message)
            if not automatic:
                QMessageBox.warning(self, "DSP backup", message)
        self.preview_lock.unlock()
        self.preview_widgets()

    def commit_preview_dsp(self, dev, target, action):
        serial = dev.serial
        try:
            dev.write(*target)
        finally:
            self.disconnect_device()
        self.last = None
        self.pending_dsp = (serial, target, action, time.monotonic() + 8)
        self.dsp_check.start(1000)
        self.preview_widgets()
        self.statusBar().showMessage("DSP saved. Waiting for the Bunny to reconnect and verify…")

    def verify_restart(self):
        serial, target, action, deadline = self.pending_dsp
        elapsed = time.monotonic() >= deadline
        try:
            dev = Device(bunny_serial=serial)
            try:
                if not dev.enabled() or dev.read() != target:
                    raise Unsafe("The restarted DSP did not return the expected EQ.")
                if action == "start":
                    bunny_sink(graph_snapshot(), serial)
            finally:
                dev.close()
        except (OSError, RuntimeError, Unsafe) as error:
            if not elapsed:
                return
            self.finish_restart()
            msg = f"DSP verification pending: {error}"
            self.preview_failed(msg, restore=False)
            if self.closing:
                self.closing = False
                QMessageBox.warning(self, "Halo EQ", msg)
        else:
            self.finish_restart()
            self.last = target
            if action == "start" and not self.closing:
                try:
                    self.start_preview(serial)
                except (OSError, RuntimeError) as error:
                    self.preview_failed(str(error))
            elif action == "start":
                self.preview_off()
                self.restore_baseline(automatic=True)
            else:
                try:
                    PREVIEW_BACKUP.unlink(missing_ok=True)
                except OSError as error:
                    QMessageBox.warning(self, "DSP backup", f"DSP verified, but the backup could not be cleared. {error}")
                self.preview_lock.unlock()
                self.statusBar().showMessage("DSP EQ verified after reconnect.", 4000)
                self.connect_device(quiet=True, keep_editor=True)
            self.edited(record=False)
            self.preview_widgets()
        if self.closing and self.pending_dsp is None:
            self.close()

    def finish_restart(self):
        self.dsp_check.stop()
        self.pending_dsp = None

    # --- Device ---
    def disconnect_device(self):
        if self.dev is not None:
            self.dev.close()
        self.dev = None
        self.update_dev_badge()
        self.preview_widgets()

    def poll_hotplug(self):
        if self.pending_dsp is not None or self.preview_toggle.isChecked():
            return
        if self.dev is None and not self.perm_needed and has_ktmicro_hidraw():
            self.connect_device(quiet=True, keep_editor=self.current is not None)
        elif self.dev is not None and not Path(self.dev.path).exists():
            self.disconnect_device()
            self.statusBar().showMessage("Dongle disconnected", 4000)

    def connect_device(self, quiet=False, keep_editor=False):
        if self.dev:
            return self.dev
        try:
            self.dev = Device()
            bands, pre = self.dev.read()
            mode = " — unconfirmed model, read-only" if self.dev.readonly else ""
            if sane(bands, pre):
                self.last = (bands, pre)
                if not self.backed_up:
                    self.backed_up = self.backup(bands, pre) or True
                if not keep_editor:
                    self.load({"name": "On device", "bands": bands, "preamp": pre})
            else:
                self.dev.readonly = (f"The device reported EQ values that make no sense ({bands}, preamp {pre}), "
                                     "so its memory layout may differ. Writing is blocked; run halo-eq --probe and report.")
                mode = " — unexpected EQ values, read-only (run halo-eq --probe and report)"
            try:
                self.miclast = self.dev.mic()
                self.micgain.setValue(self.miclast)
            except TimeoutError:
                self.miclast = None
            self.perm_needed = False
            self.perm_banner.hide()
            self.update_dev_badge()
            self.preview_widgets()
            self.statusBar().showMessage(f"Connected: {self.dev.name}{mode}", 4000)
            self.edited(record=False)
            if self.dev.abbr and (self.abbr, self.devname) != (self.dev.abbr, self.dev.name):
                self.abbr, self.devname = self.dev.abbr, self.dev.name
                if not quiet:
                    self.fetch_presets()
        except PermissionError:
            self.disconnect_device()
            self.perm_needed = True
            self.perm_banner.show()
            self.update_dev_badge()
            self.statusBar().showMessage("No permission on /dev/hidraw — click 'Grant USB access…' to install the udev rule")
            if not quiet:
                box = QMessageBox(QMessageBox.Warning, "Halo EQ — USB permission needed",
                                  "Halo EQ cannot talk to your TANCHJIM dongle yet because Linux restricts /dev/hidraw.\n\n"
                                  f"Click \"Grant USB access…\" to install {UDEV_RULE_PATH} (one-time setup).",
                                  parent=self)
                grant = box.addButton("Grant USB access…", QMessageBox.AcceptRole)
                box.addButton(QMessageBox.Cancel)
                box.exec()
                if box.clickedButton() is grant:
                    self.grant_usb_access()
            return None
        except (OSError, TimeoutError) as e:
            self.disconnect_device()
            self.perm_needed = False
            self.perm_banner.hide()
            self.update_dev_badge()
            self.statusBar().showMessage(f"Device: {e}")
        if not self.dev and not quiet:
            QMessageBox.warning(self, "Halo EQ", self.statusBar().currentMessage())
        return self.dev

    def grant_usb_access(self):
        if self.perm_proc and self.perm_proc.state() != QProcess.NotRunning:
            return
        pkexec = shutil.which("pkexec")
        if not pkexec:
            return self.show_udev_manual("PolicyKit (pkexec) was not found on this system.")
        script = ("PATH=/usr/sbin:/sbin:$PATH; "
                  f"mkdir -p {UDEV_RULE_PATH.parent} && "
                  f"printf '%s' \"$1\" > {UDEV_RULE_PATH} && "
                  f"chmod 644 {UDEV_RULE_PATH} && "
                  "udevadm control --reload-rules && "
                  "udevadm trigger --subsystem-match=hidraw && "
                  "(udevadm settle --timeout=5 || true)")
        self.perm_btn.setEnabled(False)
        self.perm_btn.setText("Waiting for authorization…")
        self.statusBar().showMessage("Requesting administrator permission to install udev rule…")
        proc = QProcess(self)
        self.perm_proc = proc

        def finished(code, _status):
            err = bytes(proc.readAllStandardError()).decode(errors="replace").strip()
            self.perm_btn.setEnabled(True)
            self.perm_btn.setText("Grant USB access…")
            self.perm_proc = None
            proc.deleteLater()
            if code == 0:
                self.statusBar().showMessage("USB rule installed — connecting to dongle…")
                if not self.connect_device(quiet=True, keep_editor=self.current is not None) and self.perm_needed:
                    QMessageBox.information(
                        self, "Halo EQ",
                        f"Installed {UDEV_RULE_PATH}, but Linux has not updated the open device yet.\n"
                        "Unplug and replug your dongle, then click \"Reload\".")
            elif code in (126, 127):
                self.statusBar().showMessage("USB permission setup cancelled", 4000)
            else:
                self.show_udev_manual(err or f"pkexec exited with status {code}.")

        def on_error(err):
            if err == QProcess.FailedToStart:
                self.perm_btn.setEnabled(True)
                self.perm_btn.setText("Grant USB access…")
                self.perm_proc = None
                proc.deleteLater()
                self.show_udev_manual(proc.errorString())

        proc.finished.connect(finished)
        proc.errorOccurred.connect(on_error)
        proc.start(pkexec, ["sh", "-c", script, "halo-eq-udev", UDEV_RULE])

    def show_udev_manual(self, detail):
        box = QMessageBox(QMessageBox.Information, "Halo EQ — manual USB setup",
                          f"{detail}\n\nRun this once in a terminal, then reconnect:\n\n{UDEV_CMD}", parent=self)
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        copy = box.addButton("Copy command", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() is copy:
            QApplication.clipboard().setText(UDEV_CMD)
            self.statusBar().showMessage("Command copied to clipboard", 4000)

    def on_device(self, fn):
        if not self.connect_device(keep_editor=True):
            return
        try:
            fn(self.dev)
        except Unsafe as e:
            QMessageBox.warning(self, "Halo EQ — blocked for safety", str(e))
        except (OSError, TimeoutError) as e:
            self.disconnect_device()
            QMessageBox.warning(self, "Halo EQ", f"Device error: {e}")
        except RuntimeError as e:
            QMessageBox.warning(self, "Halo EQ", str(e))

    def read_device(self):
        if self.pending_dsp is not None:
            return

        def go(d):
            bands, pre = d.read()
            self.load({"name": "On device", "bands": bands, "preamp": pre})
        self.on_device(go)

    def apply(self):
        if self.pending_dsp is not None or (self.preview_toggle.isChecked() and (not self.preview or self.preview.node is None)):
            return
        target = clamp(self.bands(), self.preamp.value())

        def go(d):
            self.lock_preview()
            try:
                if d.readonly:
                    raise Unsafe(d.readonly)
                previewing = self.preview_toggle.isChecked()
                preview_serial = self.preview_serial
                if preview_serial is not None and (not d.bunny or d.serial != preview_serial):
                    raise Unsafe("Reconnect the previewed Bunny before saving its EQ.")
                has_backup = PREVIEW_BACKUP.exists()
                if has_backup:
                    serial, _ = self.preview_backup()
                    if not d.bunny or d.serial != serial or not previewing:
                        raise Unsafe("Restore the pending DSP backup before saving a new preset.")
                already_saved = d.read() == target and d.enabled()
                if already_saved and not has_backup:
                    self.preview_off()
                    return self.statusBar().showMessage("Device already has this EQ, nothing written", 4000)
                if previewing or has_backup:
                    message = ("Keep the flat EQ on the Bunny and end this preview?" if already_saved else
                               "Permanently save this EQ to the dongle? It will beep and briefly interrupt playback.")
                    if QMessageBox.question(self, "Apply to dongle", message,
                                            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
                        return
                    if self.dev is not d or self.pending_dsp is not None or self.preview_serial != preview_serial:
                        raise Unsafe("The device or preview changed while the save dialog was open.")
                    if already_saved and (d.read() != target or not d.enabled()):
                        raise Unsafe("The hardware EQ changed while the save dialog was open.")
                self.preview_off()
                if already_saved:
                    PREVIEW_BACKUP.unlink(missing_ok=True)
                    self.preview_widgets()
                    self.statusBar().showMessage("Flat EQ kept on the dongle.", 4000)
                elif previewing and d.bunny and d.serial:
                    self.commit_preview_dsp(d, target, "save")
                else:
                    d.write(*target)
                    self.last = target
                    self.saved("Applied, verified by read-back, saved")
            finally:
                if self.pending_dsp is None and not self.preview_toggle.isChecked():
                    self.preview_lock.unlock()
        self.on_device(go)

    def set_mic(self):
        if self.pending_dsp is not None or self.preview_toggle.isChecked() or PREVIEW_BACKUP.exists():
            return
        db = self.micgain.value()

        def go(d):
            if db == self.miclast:
                return self.statusBar().showMessage("Device already has this mic gain, nothing written", 4000)
            d.set_mic(db)
            self.miclast = db
            self.saved(f"Mic gain {db:+d} dB verified and saved")
        self.on_device(go)

    def saved(self, msg):
        self.disconnect_device()
        self.edited(record=False)
        QTimer.singleShot(2500, lambda: self.connect_device(quiet=True, keep_editor=True))
        self.statusBar().showMessage(msg + " — dongle is restarting…")

    def closeEvent(self, event):
        self.closing = True
        if self.pending_dsp is None:
            was_previewing = self.preview_toggle.isChecked()
            self.preview_off()
            if was_previewing:
                self.restore_baseline(automatic=True)
        if self.pending_dsp is not None:
            event.ignore()
            return
        self.hotplug.stop()
        self.preview_lock.unlock()
        self.disconnect_device()
        self.settings.update({
            "translate": self.trbox.isChecked(),
            "eq_only": self.eq_only_btn.isChecked(),
            "size": [self.width(), self.height()],
            "vsplitter": self.vsplit.sizes(),
            "deck_tab": self.deck_bar.currentIndex(),
            "iem": self.iembox.currentText(),
            "target": self.targetbox.currentText(),
        })
        write_json(SETTINGS, self.settings)
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName("Halo EQ")
    app.setDesktopFileName("halo-eq")
    app.setWindowIcon(find_icon())
    w = Window()
    w.show()
    sys.exit(app.exec())

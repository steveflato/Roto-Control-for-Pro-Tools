#!/usr/bin/env python3
"""Two-way bridge: Melbourne Instruments ROTO-CONTROL <-> Pro Tools.

    ROTO  <-- SysEx API + CCs on ch 16 -->  bridge  <-- HUI (virtual ports) -->  Pro Tools
                                              ^------ PTSL (names, colours) ------'

Run  `./run.sh`            the bridge
     `./run.sh calibrate`  one-time 0 dB / pan calibration
     `./run.sh ports`      list MIDI ports
     add `--monitor` to print all MIDI in both directions
"""
import argparse
import ctypes
import json
import os
import queue
import re
import select
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

CONFIG_PATH = Path(__file__).with_name("config.json")
DEFAULT_CONFIG = {
    "roto_port": "roto",        # part of the Roto's MIDI port name
    "virtual_port": "PT Bridge HUI",
    "select_on_touch": True,    # touching a knob selects that track in Pro Tools
    "ptsl": True,               # full names + colours from the Pro Tools scripting API
    "db_points": [],            # [[dB, HUI fader position], ...] from `calibrate`
    "vpot_travel": 200,         # V-Pot ticks for a full sweep, from `calibrate`
    "fine_travel": 0,           # the same in fine mode; 0 = Pro Tools shows no pan numbers
    "balance": True,            # one knob moves both pans of a stereo track
    "default_key": False,       # Pro Tools centres a pan on DEFAULT + V-SEL
}

# ---------------------------------------------------------------- HUI constants
# (zone, port) pairs
STRIP_TOUCH, STRIP_SELECT, STRIP_MUTE, STRIP_SOLO, STRIP_VSEL, STRIP_REC = 0, 1, 2, 3, 5, 7
FINE = (0x08, 4)                # CMD / ALT / FINE: strips show dB and pan numbers
DEFAULT = (0x0C, 1)             # + SELECT = fader to 0 dB, + V-SEL = pan to centre
BANK_LEFT, BANK_RIGHT = (0x0A, 1), (0x0A, 3)
FLIP = (0x0C, 3)                # the HUI's SHIFT key: Pro Tools' sends-on-faders
SENDS = ["A", "B", "C", "D", "E"]
ASSIGN = {"pan": (0x0B, 2), "A": (0x0B, 7), "B": (0x0B, 6), "C": (0x0B, 5),
          "D": (0x0B, 4), "E": (0x0B, 3)}
ASSIGN["panR"] = ASSIGN["pan"]  # PAN toggles between left (lit) and right pans (flashing)
PANS = ("pan", "panR")
REWIND, FFWD, STOP, PLAY, RECORD = [(0x0E, p) for p in (1, 2, 3, 4, 5)]
RTZ, LOOP, QUICKPUNCH = (0x0F, 0), (0x0F, 3), (0x0F, 4)
PUNCH_IN, PUNCH_OUT = (0x10, 2), (0x10, 3)
HUI_HEADER = [0xF0, 0x00, 0x00, 0x66, 0x05, 0x00]
FLIP_STRIP = 8                  # the SELECT-ASSIGN 4-character display

# --------------------------------------------------------------- ROTO constants
ROTO_HEADER = [0xF0, 0x00, 0x22, 0x03, 0x02]
GENERAL, PLUGIN, MIX = 0x0A, 0x0B, 0x0C
# The Roto draws its Ableton screens for us: that DAW type has the plain,
# fully documented CC map and pages tracks on its own.
DAW_TYPE = 0x01
CC = 0xB0 | 15
KNOB, KNOB_LSB, BUTTON, TRANSPORT, TOUCH, UNITY_CC, METER = 12, 44, 20, 28, 52, 64, 65
KNOB_MAX = 16383
ROTO_UNITY = 0.85               # where the Roto's 0 dB detent sits (Live's 0 dB)
# Transport screen buttons 1-8, in the order the Roto labels them:
# PLAY, STOP, RECORD, SESSION REC, LOOP, PUNCH IN, PUNCH OUT, RE-ENABLE AUTO
TRANSPORT_MAP = [PLAY, STOP, RECORD, QUICKPUNCH, LOOP, PUNCH_IN, PUNCH_OUT, RTZ]

PALETTE = [int(x, 16) for x in """
FF94A0 FFA527 D39925 FFF477 C6FB00 1BFF2D 26FFA2 5FFFDF 90C5F6 5780DB 97A7F6 E06CDB
ED539A FFFFF6 FF3634 FF6C02 9E6248 FFF032 8CFF63 3FC300 00BFA8 19E9F6 10A4E5 007DB9
8D6CDB BD77BF FF39CC D8D0C8 EC6856 FFA36F DBAD6D F6FFA7 DAE492 C1D06F A1C488 DCFDD9
D4F1EF C0C1DA D4BBDB B498DC EDDCD9 AFA9A3 EE9286 BE8252 9E8366 C6BA65 ACBE00 81B04A
8DC2B3 A1B3BD 8AA5BF 8893C4 AB95AE C69FB7 C37190 7F7B76 B53331 AF512F 764F3E E3C300
8A961D 569F2F 0A9C88 24637F 1B2F90 30529C 654BA6 A94BA6 D32E6A 3E3C39 101010 FF0000
00FF00 FFFF00 0000F6 FF00F6 00FFF6 840000 848000 008000 00807B 00007B 84007B""".split()]
DEFAULT_COLOUR = 22


def log(text):
    print(time.strftime("%H:%M:%S "), text, flush=True)


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def nearest_colour(rgb):
    def dist(c):
        return sum(((c >> s & 255) - (rgb >> s & 255)) ** 2 for s in (16, 8, 0))
    return min(range(len(PALETTE)), key=lambda i: dist(PALETTE[i]))


def parse_colour(text):
    """PTSL colours are hex strings, '#aarrggbb' or '#rrggbb'."""
    digits = re.sub(r"[^0-9a-fA-F]", "", (text or "").removeprefix("0x"))
    return nearest_colour(int(digits[-6:], 16)) if len(digits) >= 6 else DEFAULT_COLOUR


def name13(text):
    raw = [ord(c) if 32 <= ord(c) < 127 else 63 for c in text[:12]]
    return raw + [0] * (13 - len(raw))


def two(n):
    return [n >> 7 & 0x7F, n & 0x7F]


def parse_number(text):
    """The number on a 4-character strip, or None."""
    m = re.search(r"[-+]?\d+(\.\d*)?|[-+]?\.\d+", text)
    return float(m.group()) if m else None


def parse_pan(text, right):
    """'<45', 'L45', '45>', '-45', '0'... -> -100..100. `right` settles unsigned text."""
    digits = re.search(r"\d+", text)
    if not digits or int(digits.group()) > 100:
        return None
    n, up = int(digits.group()), text.upper()
    if "<" in up or "-" in up or "L" in up:
        return -n
    if ">" in up or "+" in up or "R" in up:
        return n
    return n if right else -n


def spread(p, width):
    """Balance -1..1 of a stereo pair `width` apart (200 = hard left/right) -> its
    left and right pans, -100..100. At full width one side stays put and the other
    comes in, as on a balance knob; narrower pairs move together until one hits the end."""
    middle = p * (100 + abs(width) / 2)
    return clamp(middle - width / 2, -100, 100), clamp(middle + width / 2, -100, 100)


def gather(left, right, width=200):
    """The reverse: (balance, width). `width` is the last one known, needed once a side
    is at the end and hides it."""
    low, high = min(left, right), max(left, right)
    if low <= -99.5 and high >= 99.5:
        return 0.0, 200 if right >= left else -200
    if low > -99.5 and high < 99.5:
        width = right - left
        return (left + right) / 2 / (100 + abs(width) / 2), width
    for half in (abs(width) / 2, 100):
        middle = low + half if high >= 99.5 else high - half
        if abs(middle) + half >= 99.5:
            break
    size = 2 * half
    return clamp(middle / (100 + half), -1, 1), size if width >= 0 else -size


# ------------------------------------------------------- matching strips to names
def looks_like(short, full):
    """Could `short` (a 4-character HUI strip) be Pro Tools' abbreviation of `full`?"""
    a, b = (re.sub(r"[^a-z0-9]", "", s.lower()) for s in (short, full))
    if not a:
        return short.strip() == full.strip()[:4].strip()
    if not b or a[0] != b[0]:
        return False
    rest = iter(b)
    return all(ch in rest for ch in a)


def match_strips(strips, tracks, expected):
    """Line 8 strip texts up with the session's ordered track list, which can also
    hold tracks the Mix window doesn't show. Returns 8 track indexes (None = no
    match): most strips matched, then fewest tracks jumped over, then nearest to
    `expected`."""
    used = [i for i in range(8) if strips[i].strip()]
    names = [t[0] for t in tracks]
    ends = []                       # (score, strip, track, previous end)
    for i in used:
        fresh = []
        for j, name in enumerate(names):
            if not looks_like(strips[i], name):
                continue
            score, before = -0.00001 * abs(j - i - expected), None
            for end in ends:
                if end[2] < j:
                    chained = end[0] - 0.001 * (j - end[2] - 1)
                    if before is None or chained > score:
                        score, before = chained, end
            fresh.append((score + 1, i, j, before))
        ends += fresh
    found, end = [None] * 8, max(ends, key=lambda e: e[0], default=None)
    while end:
        found[end[1]] = end[2]
        end = end[3]
    matched = sum(j is not None for j in found)
    return found if matched * 2 >= len(used) and matched else [None] * 8


def shorten(name, size=12):
    """Fit a track name on the Roto's 12-character display, keeping the start of
    every word and the ending (that's where 'L', 'DI' or a number usually is)."""
    name = re.sub(r"[\s_]+", " ", name).strip()
    name = re.sub(r" ?([-|:/]) ?", r"\1", name)
    if len(name) <= size:
        return name
    words = name.split(" ")

    def length():
        return len(" ".join(words))
    # Drop vowels, longest word first, from the end of the word backwards
    while length() > size:
        for w in sorted(range(len(words)), key=lambda i: -len(words[i])):
            spots = [i for i, c in enumerate(words[w]) if c in "aeiouAEIOU" and i > 0]
            if len(words[w]) > 3 and spots:
                words[w] = words[w][:spots[-1]] + words[w][spots[-1] + 1:]
                break
        else:
            break
    if length() > size:             # then close up the words and trim the longest
        words = [w[:1].upper() + w[1:] for w in words]
        while sum(map(len, words)) > size:
            w = max(range(len(words)), key=lambda i: len(words[i]))
            if len(words[w]) <= 2:
                break
            words[w] = words[w][:-1]
        return "".join(words)[:size]
    return " ".join(words)


# --------------------------------------------------------------- HUI surface state
class Hui:
    """What a physical HUI would be showing, plus the messages it would send."""

    def __init__(self, send, clock):
        self.send, self.clock = send, clock
        self.fader = [None] * 8     # 0..16383
        self.ring = [None] * 8      # raw V-Pot display byte
        self.led = {}
        self.text = [""] * 9
        self.text_at = [0.0] * 9
        self.meter = [0] * 16       # 0..12
        self.meter_at = 0.0
        self.last_ping = None
        self.flip_led_at = None
        self.pan_off_at = None      # PAN's light going off: it's flashing
        self._msb = [0] * 8
        self._zone = 0

    def feed(self, m):
        if m[0] == 0xF0:
            if m[:6] == HUI_HEADER and len(m) > 7 and m[6] == 0x10:
                body = m[7:-1]
                for i in range(0, len(body) - 4, 5):
                    if body[i] < 9:
                        self.text[body[i]] = "".join(
                            chr(c) if 32 <= c < 127 else " " for c in body[i + 1:i + 5])
                        self.text_at[body[i]] = self.clock()
            return
        status, data = m[0], m[1:]
        for i in range(0, len(data) - 1, 2):    # (tolerates running status)
            a, b = data[i], data[i + 1]
            if status == 0x90 and a == 0 and b == 0:
                self.last_ping = self.clock()
                self.send([0x90, 0, 0x7F])
            elif status == 0xA0 and a < 8:
                self.meter[a * 2 + (b >> 4 & 1)] = min(b & 15, 12)
                self.meter_at = self.clock()
            elif status == 0xB0:
                self._control(a, b)

    def _control(self, a, b):
        if a < 8:
            self._msb[a] = b
        elif 0x20 <= a < 0x28:
            self.fader[a - 0x20] = self._msb[a - 0x20] << 7 | b
        elif 0x10 <= a < 0x18:
            self.ring[a - 0x10] = b
        elif a == 0x0C:
            self._zone = b
        elif a == 0x2C and b >> 4 in (0, 4):
            key = (self._zone, b & 15)
            self.led[key] = b >> 4 == 4
            if key == ASSIGN["pan"] and not self.led[key]:
                self.pan_off_at = self.clock()
            if key == FLIP and self.led[key]:
                self.flip_led_at = self.clock()

    def switch(self, key, down):
        self.send([0xB0, 0x0F, key[0]])
        self.send([0xB0, 0x2F, (0x40 if down else 0) | key[1]])

    def press(self, key):
        self.switch(key, True)
        self.switch(key, False)

    def reset(self, strip, port):
        """DEFAULT + SELECT (fader to 0 dB) or DEFAULT + V-SEL (pan to centre)."""
        self.switch(DEFAULT, True)
        self.press((strip, port))
        self.switch(DEFAULT, False)

    def move_fader(self, strip, value):
        self.send([0xB0, strip, value >> 7])
        self.send([0xB0, 0x20 | strip, value & 0x7F])

    def turn(self, strip, ticks):
        """Relative V-Pot turn; clockwise is 0x40 + n, anticlockwise is n."""
        while ticks:                # small steps only: Pro Tools bends large ones
            n = clamp(ticks, -2, 2)
            self.send([0xB0, 0x40 | strip, 0x40 | n if n > 0 else -n])
            ticks -= n


def ring_position(raw):
    """V-Pot display -> 0..1 (one of 11 LEDs), or None when dark."""
    led = (raw or 0) & 15
    return (led - 1) / 10 if 1 <= led <= 11 else None


# ------------------------------------------------------------------- fader taper
class Taper:
    """Pro Tools fader travel <-> Roto knob travel, so 0 dB lands on the detent."""

    def __init__(self, points):
        self.points = sorted((p, db) for db, p in points)
        self.unity = next((p for p, db in self.points if db == 0), None)
        if self.unity is not None and not 0 < self.unity < KNOB_MAX:
            self.unity = None

    def to_roto(self, hui):
        if self.unity is None:
            return hui
        r = ROTO_UNITY * KNOB_MAX
        if hui <= self.unity:
            return round(hui / self.unity * r)
        return round(r + (hui - self.unity) / (KNOB_MAX - self.unity) * (KNOB_MAX - r))

    def to_hui(self, knob):
        if self.unity is None:
            return knob
        r = ROTO_UNITY * KNOB_MAX
        if knob <= r:
            return round(knob / r * self.unity)
        return round(self.unity + (knob - r) / (KNOB_MAX - r) * (KNOB_MAX - self.unity))

    def text(self, hui):
        """dB, interpolated between calibrated points; None outside them."""
        if hui == 0:
            return "-inf dB"
        for (p0, d0), (p1, d1) in zip(self.points, self.points[1:]):
            if p0 <= hui <= p1 and p1 > p0:
                return "%.1f dB" % (d0 + (hui - p0) / (p1 - p0) * (d1 - d0) + 0.0)
        return None


# ------------------------------------------------------------------------- bridge
class Bridge:
    def __init__(self, roto_send, pt_send, config=None, clock=time.monotonic, names=None):
        self.cfg = {**DEFAULT_CONFIG, **(config or {})}
        self.roto_send, self.clock, self.names = roto_send, clock, names
        self.hui = Hui(pt_send, clock)
        self.taper = Taper(self.cfg["db_points"])
        self.connected = False      # the Roto finished its handshake
        self.pt_online = False
        self.mode = None            # "all", "focus" or "plugin"
        self.knob_mode = self.button_mode = self.send_index = 0
        self.focus_page = 0
        self.focus_slot = 0
        self.first = 0              # the Roto's first track index
        self.assign = None          # what Pro Tools' V-Pots control
        self.flip = False           # sends are on the faders
        self.flash_seen = False     # Pro Tools has been seen flashing PAN
        self.flip_reports = False   # Pro Tools has been seen reporting flip
        self.assign_at = 0.0
        self.jobs = []              # (time, generation, function)
        self.gen = 0
        self.knob_msb = [0] * 8
        self.held = [False] * 8
        self.moved_at = [-9.0] * 8
        self.soft_touch = [False] * 8   # moved without a touch message
        self.touching = [None] * 8      # the strip whose fader this knob holds
        self.vpot = {}              # (assign, strip) -> best known 0..1 position
        self.vpot_goal = {}
        self.vpot_at = -9.0
        self.right_ok = None        # does PAN really switch to the right pans? (None = untested)
        self.pan_checked = True
        self.finishing = set()      # stereo strips turned from the Roto, not settled yet
        self.balance = {}           # strip -> (balance -1..1, width) of a stereo track
        self.exact = {}             # (assign, strip) -> pan -100..100 as Pro Tools displayed it
        self.trim = None            # a pan being fine-tuned (see start_trim)
        self.value_text = [set() for _ in range(8)]     # numbers seen on a strip: not names
        self.calibrating = False    # names stay as they are meanwhile
        self.rings = {}             # (assign, strip) -> last settled ring byte
        self.track_names = {}       # track index -> 4-character name
        self.new_names = {}         # strip -> (text, since) not accepted as a name yet
        self.match_key = self.match = None
        self.quiet_text_until = 0.0
        self.forget()

    # --- output helpers
    def sysex(self, group, cmd, data=()):
        self.roto_send(ROTO_HEADER + [group, cmd] + list(data) + [0xF7])

    def cc(self, number, value):
        self.roto_send([CC, number, value])

    def later(self, delay, fn):
        self.jobs.append((self.clock() + delay, self.gen, fn))

    def forget(self):
        """The Roto's screen is unknown: send everything again."""
        self.shown_knob = [None] * 8
        self.shown_button = [None] * 8
        self.shown_meter = [None] * 16
        self.shown_tracks = self.shown_selected = self.shown_transport = None
        self.shown_states = None
        self.shown_popup = [None] * 8
        self.next_popup = {}
        self.meter_sent = 0.0
        self.knobs_from = self.clock() + 0.15

    # --- Pro Tools side
    def on_pt(self, m):
        self.hui.feed(list(m))

    def flip_evidence(self):
        h = self.hui
        return "FLIP" in h.text[FLIP_STRIP].upper() or (
            h.flip_led_at is not None and h.flip_led_at > self.assign_at + 0.15)

    def set_assign(self, assign, flip=False, tries=2):
        """Put pan or a send on the V-Pots, or (flip) a send on the faders."""
        h, now = self.hui, self.clock()
        if assign == self.assign and flip == self.flip:
            return
        if self.assign == "panR" and assign == "pan" and not flip:
            self.swap_pan()
            return
        self.end_trim()
        toggle = flip != self.flip
        if toggle and not flip:
            h.press(FLIP)
        # (Pressing PAN when it is already lit would switch to the right pan)
        if assign != self.assign and not (assign == "pan" and h.led.get(ASSIGN["pan"])):
            h.press(ASSIGN[assign])
        if toggle and flip:
            h.press(FLIP)
        self.assign, self.flip, self.assign_at = assign, flip, now
        self.vpot_goal.clear()
        self.knobs_from = now + 0.25
        h.flip_led_at = h.pan_off_at = None
        self.pan_checked = assign != "pan"
        self.gen += 1
        self.later(0.8, lambda: self.check_flip(tries))

    def check_flip(self, tries):
        """FLIP is a toggle: if Pro Tools reports the other state, press it again."""
        seen = self.flip_evidence()
        if seen and self.flip:
            self.flip_reports = True
        if self.flip_reports and seen != self.flip and tries > 0:
            log("flip was out of step with Pro Tools, correcting")
            self.hui.press(FLIP)
            self.assign_at = self.clock()
            self.hui.flip_led_at = None
            self.later(0.8, lambda: self.check_flip(tries - 1))

    # --- left and right pans of stereo tracks share the V-Pot: PAN switches sides
    def swap_pan(self):
        self.end_trim()
        self.hui.press(ASSIGN["pan"])
        self.assign = "pan" if self.assign == "panR" else "panR"
        self.assign_at, self.pan_checked, self.hui.pan_off_at = self.clock(), False, None

    def check_pan_side(self):
        """The PAN light flashes for the right side. Press again if that disagrees."""
        now, h = self.clock(), self.hui
        if self.pan_checked or self.assign not in PANS or self.flip or now - self.assign_at < 1.0:
            return
        self.pan_checked = True
        right = h.pan_off_at is not None and h.pan_off_at > self.assign_at + 0.2
        if self.assign == "panR" and self.right_ok is None:
            differs = any(self.stereo(s) and self.rings.get(("pan", s)) != self.rings.get(("panR", s))
                          for s in range(8))
            self.right_ok = right or differs
            log("right pans: %s" % ("found" if self.right_ok else
                                    "Pro Tools doesn't offer them here, so stereo tracks use the left pan only"))
        elif self.right_ok and right != (self.assign == "panR") and (right or self.flash_seen):
            log("pan side was out of step with Pro Tools, correcting")
            h.press(ASSIGN["pan"])
            self.assign_at, self.pan_checked, h.pan_off_at = now, False, None
            for known in (self.vpot, self.rings, self.exact, self.vpot_goal):
                for key in [k for k in known if k[0] in PANS]:
                    del known[key]
            self.balance.clear()
        self.flash_seen = self.flash_seen or right

    def stereo(self, strip):
        if not self.cfg["balance"] or self.right_ok is False or not self.names:
            return False
        index = self.matched()[strip]
        return index is not None and self.names.tracks[index][0] in self.names.stereo

    def drive_pans(self):
        """Works through both sides' moves, and looks at the right side now and then."""
        if self.calibrating or self.trim or self.flip or self.assign not in PANS:
            return
        now, since = self.clock(), self.clock() - self.assign_at
        other = "pan" if self.assign == "panR" else "panR"
        here = any(k[0] == self.assign for k in self.vpot_goal)
        there = [k for k in self.vpot_goal if k[0] == other]
        if there and since > 0.3 and (not here or since > 0.6):
            self.swap_pan()
            for assign, strip in there:
                self.turn_to(assign, strip, self.vpot_goal[(assign, strip)])
            return
        if here or there or any(self.held) or now - self.vpot_at < 0.5:
            return
        shown = [t[1] for t in map(self.target, range(8)) if t and t[0] == "balance"]
        if self.assign == "panR":
            if since > (1.1 if self.right_ok is None else 0.5):
                self.swap_pan()
        elif shown and since > 0.4 and (since > 2.5 or any(("panR", s) not in self.rings for s in shown)):
            self.swap_pan()

    def read_balance(self):
        """Balance of each stereo strip from its two pans, left alone while they
        still agree with it (HUI's 11 steps would make the motor twitch)."""
        if self.trim or self.vpot_goal:
            return
        for strip in range(8):
            sides = [self.vpot.get((a, strip)) for a in PANS]
            if None in sides or not self.stereo(strip):
                self.balance.pop(strip, None)
                continue
            left, right = (v * 200 - 100 for v in sides)
            old = self.balance.get(strip)
            if old:
                l0, r0 = spread(*old)
                if abs(l0 - left) < 1.5 and abs(r0 - right) < 1.5:
                    continue
            self.balance[strip] = gather(left, right, old[1] if old else 200)
        for strip in self.finishing:        # both sides have arrived: show the final value
            for slot in range(8):
                if self.target(slot) == ("balance", strip):
                    self.show_value(slot, ("balance", strip))
        self.finishing.clear()

    def balance_to(self, strip, p):
        width = self.balance.get(strip, (0, 200))[1]
        self.balance[strip] = (p, width)
        self.finishing.add(strip)
        for assign, pan in zip(PANS, spread(p, width)):
            key, goal = (assign, strip), (pan + 100) / 200
            here = self.vpot.get(key)
            if here is None or abs(here - goal) > 0.003 or key in self.vpot_goal:
                self.vpot_goal[key] = goal
                self.turn_to(assign, strip, goal)

    def scan_focus(self):
        """HUI shows one V-Pot assignment at a time: step through the sends once
        so all the focus knobs can take up their positions."""
        steps = SENDS + ["pan"]

        def step(i):
            if self.mode != "focus" or any(self.held):
                return
            self.set_assign(steps[i])
            if i + 1 < len(steps):
                self.later(0.2, lambda: step(i + 1))
        step(0)

    # --- which control a Roto knob is
    def slot_strip(self):
        for s in range(8):
            if self.hui.led.get((s, STRIP_SELECT)):
                return s
        return self.focus_slot

    def target(self, slot):
        """("fader", strip), ("vpot", strip, assign), ("balance", strip) or None."""
        if self.mode == "all":
            if self.knob_mode == 1:
                return ("balance", slot) if self.stereo(slot) else ("vpot", slot, "pan")
            if self.knob_mode == 2 and self.send_index >= len(SENDS):
                return None
            return "fader", slot
        if self.mode == "focus" and self.focus_page == 0 and slot < 2 + len(SENDS):
            strip = self.slot_strip()
            if slot == 0:
                return "fader", strip
            if slot == 1 and self.stereo(strip):
                return "balance", strip
            return "vpot", strip, "pan" if slot == 1 else SENDS[slot - 2]
        return None

    def value(self, target):
        """Pro Tools' value as a Roto knob position, or None if not known yet."""
        if target[0] == "fader":
            hui = self.hui.fader[target[1]]
            return None if hui is None else self.taper.to_roto(hui)
        if target[0] == "balance":
            state = self.balance.get(target[1])
            return None if state is None else round((state[0] + 1) / 2 * KNOB_MAX)
        raw = self.rings.get((target[2], target[1]))
        if raw is None:
            return None
        pos = ring_position(raw)
        if pos is None:
            return 0
        return round(self.vpot.get((target[2], target[1]), pos) * KNOB_MAX)

    # --- Roto side
    def on_roto(self, m):
        m = list(m)
        if m[:5] == ROTO_HEADER and len(m) >= 8:
            self.on_sysex(m[5], m[6], m[7:-1])
        elif m[0] == CC and len(m) == 3:
            self.on_cc(m[1], m[2])

    def on_sysex(self, group, cmd, d):
        if group == GENERAL:
            if cmd == 0x02:                                     # PING DAW
                self.sysex(GENERAL, 0x03, [DAW_TYPE])
            elif cmd == 0x0C:                                   # connected
                if not self.connected:
                    log("Roto-Control connected")
                self.connected = True
                self.forget()
                self.sysex(MIX, 0x0B, [90, 122])                # meter yellow / red
                self.update()
            elif cmd == 0x06 and len(d) >= 2:                   # page of tracks
                self.go_to(d[0] << 7 | d[1])
            elif cmd == 0x09 and len(d) >= 2:                   # track selected
                self.select(d[0] << 7 | d[1])
            elif cmd == 0x0A:                                   # transport screen
                self.shown_transport = None
        elif group == PLUGIN and cmd == 0x01:
            self.enter("plugin")
            self.sysex(PLUGIN, 0x02, [0])                       # no plug-ins (yet)
            self.sysex(PLUGIN, 0x06)
        elif group == MIX:
            if cmd == 0x01 and len(d) >= 4:
                self.knob_mode, self.button_mode, self.send_index = d[1], d[2], d[3]
                self.enter("all")
                self.send_names(self.send_index - self.send_index % 8)
                if self.knob_mode == 2 and self.send_index < len(SENDS):
                    self.set_assign(SENDS[self.send_index], flip=True)
                else:
                    self.set_assign("pan")
            elif cmd == 0x02 and d:
                self.focus_page = d[0] // 8
                self.enter("focus")
                self.send_names(0 if not self.focus_page else 6)
                if self.focus_page == 0:
                    self.scan_focus()
            elif cmd == 0x05:
                self.forget()
            elif cmd == 0x07 and d:
                self.send_names(d[0] - d[0] % 8)

    def enter(self, mode):
        self.release_all()
        self.end_trim()
        self.gen += 1               # drops scheduled steps of the old mode
        self.mode = mode
        self.forget()

    def send_names(self, first):
        data = [first]
        for i in range(first, first + 8):
            data += name13("Send " + SENDS[i] if i < len(SENDS) else "")
        self.sysex(MIX, 0x08, data)
        self.sysex(MIX, 0x03, [len(SENDS)])

    def go_to(self, first):
        pages = (first - self.first) // 8
        self.release_all()
        self.end_trim()
        self.exact.clear()
        for seen in self.value_text:
            seen.clear()
        flipped = self.assign if self.flip else None
        if flipped:                 # the strips only show track names out of flip
            self.set_assign("pan")
        for _ in range(abs(pages)):
            self.hui.press(BANK_RIGHT if pages > 0 else BANK_LEFT)
        self.first = first
        self.vpot.clear()
        self.rings.clear()
        self.balance.clear()
        self.vpot_goal.clear()
        self.assign_at = self.clock()
        self.quiet_text_until = 0.0
        self.forget()
        self.knobs_from = self.clock() + 0.25
        if flipped:
            self.knobs_from += 0.35
            self.later(0.35, lambda: self.set_assign(flipped, flip=True))

    def select(self, index):
        slot = index - self.first
        if not 0 <= slot < 8:
            return
        changed = slot != self.focus_slot
        self.focus_slot = slot
        if self.mode == "focus" and changed:
            self.scan_focus()
        if not self.cfg["select_on_touch"] or self.hui.led.get((slot, STRIP_SELECT)):
            return
        track = self.matched()[slot]
        if track is not None:
            self.names.select(self.names.tracks[track][0])
        elif self.hui.text[slot].strip():
            self.hui.press((slot, STRIP_SELECT))

    def on_cc(self, n, v):
        now = self.clock()
        if KNOB <= n < KNOB + 8:
            self.knob_msb[n - KNOB] = v
        elif KNOB_LSB <= n < KNOB_LSB + 8:
            slot = n - KNOB_LSB
            if not self.held[slot]:
                self.soft_touch[slot] = True
                self.touch(slot, True)
            self.moved_at[slot] = now
            self.knob_moved(slot, self.knob_msb[slot] << 7 | v)
        elif BUTTON <= n < BUTTON + 8:
            slot = n - BUTTON
            port = {0: STRIP_MUTE, 1: STRIP_SOLO, 2: STRIP_REC}.get(self.button_mode)
            if v and self.mode == "all" and port:
                self.hui.press((slot, port))
            # The Roto flipped its own light; show Pro Tools' once it answers
            self.later(0.3, lambda: self.shown_button.__setitem__(slot, None))
        elif TRANSPORT <= n < TRANSPORT + 8:
            if v:
                self.hui.press(TRANSPORT_MAP[n - TRANSPORT])
        elif n in (TRANSPORT + 8, TRANSPORT + 9):               # arrows: hold
            self.hui.switch(REWIND if n == TRANSPORT + 8 else FFWD, v > 0)
        elif TOUCH <= n < TOUCH + 8:
            self.soft_touch[n - TOUCH] = False
            self.touch(n - TOUCH, v > 0)
        elif n == UNITY_CC and v < 8 and self.taper.unity is not None:
            target = self.target(v)
            if target and target[0] == "fader":
                self.hui.move_fader(target[1], self.taper.unity)
                self.hui.fader[target[1]] = self.taper.unity
                self.shown_knob[v] = round(ROTO_UNITY * KNOB_MAX)
                self.popup(v, "0.0 dB")

    def touch(self, slot, down):
        if down == self.held[slot]:
            return
        self.held[slot] = down
        self.quiet_text_until = self.clock() + 1.5
        target = self.target(slot)
        if down and target:
            if target[0] == "fader":
                self.touching[slot] = target[1]
                self.hui.switch((target[1], STRIP_TOUCH), True)
            else:
                if target[0] == "balance":
                    if self.assign not in PANS:
                        self.set_assign("pan")
                elif self.mode == "focus":
                    self.set_assign(target[2])
            self.show_value(slot, target)
        elif not down and self.touching[slot] is not None:
            self.hui.switch((self.touching[slot], STRIP_TOUCH), False)
            self.touching[slot] = None

    def release_all(self):
        for slot in range(8):
            if self.held[slot]:
                self.touch(slot, False)

    def knob_moved(self, slot, value):
        target = self.target(slot)
        self.shown_knob[slot] = value
        self.quiet_text_until = self.clock() + 1.5
        if not target:
            return
        if target[0] == "fader":
            hui = self.taper.to_hui(value)
            self.hui.move_fader(target[1], hui)
            self.hui.fader[target[1]] = hui
        elif target[0] == "balance":
            p = value / KNOB_MAX * 2 - 1
            self.balance_to(target[1], 0.0 if abs(p) < 0.004 else p)
        else:
            self.turn_to(target[2], target[1], value / KNOB_MAX)
        self.show_value(slot, target)

    # --- V-Pots: HUI takes relative turns and reports one of 11 LEDs, so the
    # bridge keeps an estimate, and pulls it back in line whenever the LED
    # Pro Tools lights disagrees with it.
    def turn_to(self, assign, strip, goal):
        if assign != self.assign:
            if assign in PANS and self.assign in PANS:
                self.vpot_goal[(assign, strip)] = goal      # drive_pans gets to it
            return
        self.end_trim()
        key, travel = (assign, strip), self.cfg["vpot_travel"]
        here = self.vpot.get(key)
        if here is None:
            pos = ring_position(self.rings.get(key))
            here = goal if pos is None else pos
        ticks = round((goal - here) * travel)
        self.vpot[key] = clamp(here + ticks / travel, 0.0, 1.0)
        self.vpot_goal[key] = goal
        if ticks and (goal <= 0.002 or goal >= 0.998):
            ticks += 12 if goal > 0.5 else -12      # make sure the end is reached
        if ticks:
            self.exact.pop(key, None)
            self.hui.turn(strip, ticks)
            self.vpot_at = self.clock()

    # --- exact pan: once a turn has settled, hold the HUI's FINE key for a moment.
    # Pro Tools then prints the real pan on the strip, and the bridge nudges until
    # it matches the knob. (Brief on purpose: Pro Tools treats FINE as Command.)
    def start_trim(self, assign, strip, goal):
        h, target = self.hui, round(goal * 200 - 100)
        if abs(target) <= 1 and self.cfg["default_key"] and not self.stereo(strip):
            h.reset(strip, STRIP_VSEL)
            self.settled_at(assign, strip, 0)
            log("pan %d: centred" % (strip + 1))
        elif abs(target) >= 100:
            self.settled_at(assign, strip, 100 if target > 0 else -100)
        elif self.cfg["fine_travel"]:
            h.switch(FINE, True)
            self.trim = {"strip": strip, "assign": assign, "target": target, "sent": self.clock(), "tries": 8, "seen": []}
            h.turn(strip, 1 if target > 0 else -1)

    def settled_at(self, assign, strip, n):
        self.exact[(assign, strip)] = n
        self.vpot[(assign, strip)] = (n + 100) / 200
        self.vpot_at = self.clock()
        for slot in range(8):
            target = self.target(slot)
            if target in (("vpot", strip, assign), ("balance", strip)):
                self.show_value(slot, target)

    def end_trim(self):
        if self.trim:
            self.trim = None
            self.hui.switch(FINE, False)
            self.quiet_text_until = max(self.quiet_text_until, self.clock() + 1.0)

    def run_trim(self):
        t, h, now = self.trim, self.hui, self.clock()
        if not t:
            return
        strip, assign = t["strip"], t["assign"]
        name = "%d%s" % (strip + 1, "" if not self.stereo(strip) else " left" if assign == "pan" else " right")
        answered = h.text_at[strip] > t["sent"] and now - h.text_at[strip] > 0.05
        if not answered and now - t["sent"] < 0.3:
            return
        n = parse_pan(h.text[strip], self.vpot.get((assign, strip), 0.5) >= 0.5)
        t["seen"].append(h.text[strip].strip() if answered else "(no answer)")
        if n is None:
            log("pan %s: aimed for %d, Pro Tools shows %s" % (name, t["target"], t["seen"]))
            self.end_trim()
            return
        self.value_text[strip].add(h.text[strip].strip())
        self.settled_at(assign, strip, n)
        error = t["target"] - n
        if error == 0 or t["tries"] == 0:
            log("pan %s: aimed for %d, Pro Tools shows %s" % (name, t["target"], t["seen"]))
            self.end_trim()
            return
        ticks = round(error * self.cfg["fine_travel"] / 200) or (1 if error > 0 else -1)
        t["tries"] -= 1
        t["sent"] = now
        h.turn(strip, ticks)

    def read_exact_pans(self):
        """Pans the scripting API reports, when they agree with HUI's own LED."""
        if not self.names or self.trim or self.vpot_goal:
            return
        pans, at = self.names.pans
        if at <= self.vpot_at + 0.3:
            return
        for strip, index in enumerate(self.matched()):
            for assign in PANS if index is not None else ():
                pos = pans.get((self.names.tracks[index][0], assign))
                led = ring_position(self.rings.get((assign, strip)))
                if pos is not None and led is not None and abs(pos - led) <= 0.06:
                    self.vpot[(assign, strip)] = pos
                    self.exact[(assign, strip)] = round(pos * 200 - 100)

    def settle_vpots(self):
        now = self.clock()
        if self.trim:
            return
        if self.assign is None or self.flip or now - self.vpot_at < 0.12:
            return
        if now - self.assign_at < (0.25 if self.assign in PANS else 0.12):
            return
        for strip in range(8):
            raw, key = self.hui.ring[strip], (self.assign, strip)
            if raw is None:
                continue
            pos = ring_position(raw)
            if raw != self.rings.get(key) and self.assign in PANS and now - self.vpot_at > 0.5:
                self.exact.pop(key, None)         # moved in Pro Tools
            self.rings[key] = raw
            if pos is not None:
                here = self.vpot.setdefault(key, pos)
                if abs(here - pos) > 0.0501:        # else the estimate is finer than the LED
                    mine = key in self.vpot_goal
                    self.vpot[key] = clamp(here, max(0.0, pos - 0.05), min(1.0, pos + 0.05)) if mine else pos
        for (assign, strip), goal in list(self.vpot_goal.items()):
            if assign != self.assign:
                continue
            before = self.vpot_at
            self.turn_to(assign, strip, goal)
            if self.vpot_at == before:
                self.vpot_goal.pop((assign, strip), None)
                if assign in PANS:
                    self.start_trim(assign, strip, goal)
                    if self.trim:
                        return

    # --- value text above the knobs
    def popup(self, slot, text):
        if text is not None:
            self.next_popup[slot] = text
            self.send_popups()

    def send_popups(self):
        """At most ~16 a second per knob, and always the last one."""
        now = self.clock()
        for slot, text in list(self.next_popup.items()):
            last = self.shown_popup[slot]
            if last and now - last[1] < 0.06:
                continue
            del self.next_popup[slot]
            if last and last[0] == text and now - last[1] < 0.5:
                continue
            self.shown_popup[slot] = (text, now)
            self.sysex(GENERAL, 0x18, [0, slot] + name13(text))

    def show_value(self, slot, target):
        if target[0] == "fader":
            hui = self.hui.fader[target[1]]
            self.popup(slot, None if hui is None else self.taper.text(hui))
        elif target[0] == "balance":
            state = self.balance.get(target[1])
            if state:
                n = round(state[0] * 100)
                moving = self.trim or any(k[1] == target[1] for k in self.vpot_goal)
                self.popup(slot, ("~" if moving or not self.cfg["fine_travel"] else "")
                           + ("C" if n == 0 else "%d %s" % (abs(n), "R" if n > 0 else "L")))
        else:
            pos = self.vpot.get((target[2], target[1]))
            if pos is None:
                return
            if target[2] == "pan":
                exact = self.exact.get((target[2], target[1]))
                n = round((pos - 0.5) * 200) if exact is None else exact
                text = "C" if abs(n) < (2 if exact is None else 1) else "%d %s" % (abs(n), "R" if n > 0 else "L")
                self.popup(slot, text if exact is not None else "~" + text)
            else:
                self.popup(slot, "~%d%%" % round(pos * 100))

    # --- names
    def matched(self):
        if not (self.names and self.names.tracks):
            return [None] * 8
        strips = [self.track_names.get(self.first + s, "") for s in range(8)]
        tracks = self.names.tracks
        key = (strips, [t[0] for t in tracks], self.first)
        if key != self.match_key:
            self.match_key, self.match = key, match_strips(strips, tracks, self.first)
            lost = [t for s, t in enumerate(strips) if t and self.match[s] is None]
            if lost:
                log("no full name for %s among: %s" % (", ".join(lost), " | ".join(key[1][:60])))
        return self.match

    def read_names(self):
        if self.calibrating:
            return
        # In flip the strips show send names, and values while a knob moves
        if not self.flip and not self.trim and self.clock() >= max(self.quiet_text_until, self.assign_at + 0.1):
            for s in range(8):
                text = self.hui.text[s].strip()
                old = self.track_names.get(self.first + s)
                if text in self.value_text[s] or text == old:
                    self.new_names.pop(s, None)
                    continue
                # Pro Tools briefly shows other things here (track types, "????")
                if old and self.new_names.setdefault(s, (text, self.clock()))[0] != text:
                    self.new_names[s] = (text, self.clock())
                if not old or self.clock() - self.new_names[s][1] > 1.5:
                    self.track_names[self.first + s] = text
                    self.new_names.pop(s, None)

    def tracks(self):
        """(count, [(name, colour) or None] * 8)"""
        out = []
        for s, index in enumerate(self.matched()):
            short = self.track_names.get(self.first + s, "")
            if index is not None:
                out.append((shorten(self.names.tracks[index][0]), self.names.tracks[index][1]))
            else:
                out.append((short, DEFAULT_COLOUR) if short else None)
        if self.names:              # exact pans are only worth asking for when shown
            pan_shown = self.mode == "focus" or (self.mode == "all" and self.knob_mode == 1)
            self.names.want_pans = [self.names.tracks[i][0] for i in self.matched()
                                    if i is not None] if pan_shown else []
        used = max((s + 1 for s in range(8) if out[s]), default=0)
        if self.names and self.names.tracks:
            count = max(len(self.names.tracks), self.first + used)
        else:       # HUI never says how many tracks there are: allow one more page
            count = self.first + (16 if used == 8 else used)
        return count, out

    # --- everything the Roto shows, sent when it changes
    def update(self):
        if not self.connected:
            return
        now, h = self.clock(), self.hui
        state = [int(bool(h.led.get(k))) for k in TRANSPORT_MAP]
        state[1] = 0
        if state != self.shown_transport:
            self.shown_transport = state
            self.sysex(GENERAL, 0x0B, state)
        if self.mode is None:
            return
        tracks = self.tracks()
        if tracks != self.shown_tracks:
            self.shown_tracks, self.shown_selected = tracks, None
            log("tracks from %d of %d: %s" % (
                self.first + 1, tracks[0], ", ".join(t[0] if t else "-" for t in tracks[1])))
            count, strips = tracks
            self.sysex(GENERAL, 0x04, two(count))
            self.sysex(GENERAL, 0x05, two(self.first))
            for s, track in enumerate(strips):
                if track:
                    self.sysex(GENERAL, 0x07, two(self.first + s) + name13(track[0]) + [track[1], 0])
                else:
                    self.sysex(GENERAL, 0x12, two(self.first + s))
            self.sysex(GENERAL, 0x08)
        strip = self.slot_strip()
        selected = (self.first + strip, tracks[1][strip])
        if selected != self.shown_selected and selected[1]:
            if self.mode == "focus" and self.shown_selected and selected[0] != self.shown_selected[0]:
                self.focus_slot = strip
                self.later(0.05, self.scan_focus)
                self.shown_knob = [None] * 8
            self.shown_selected = selected
            self.sysex(MIX, 0x04, two(selected[0]) + name13(selected[1][0]) + [selected[1][1], 0])
        if self.mode == "plugin":
            return
        self.update_knobs(now, tracks[1])
        if self.mode == "all":
            port = {0: STRIP_MUTE, 1: STRIP_SOLO, 2: STRIP_REC}.get(self.button_mode)
            for s in range(8):
                on = bool(port and h.led.get((s, port)))
                if on != self.shown_button[s]:
                    self.shown_button[s] = on
                    self.cc(BUTTON + s, 127 if on else 0)
        self.update_meters(now, tracks[1])

    def update_knobs(self, now, strips):
        if now < self.knobs_from:
            return
        for slot in range(8):
            if self.held[slot]:
                continue                    # never fight the hand on the knob
            target = self.target(slot)
            if target is None or (self.mode == "all" and not strips[slot]):
                if self.mode != "all":
                    continue
                value = 0
            else:
                value = self.value(target)
            shown = self.shown_knob[slot]
            if value is None or (shown is not None and abs(value - shown) <= (24 if value else 0)):
                continue
            if target and target[0] != "fader" and (
                    self.trim or any(k[1] == target[1] for k in self.vpot_goal)):
                continue
            self.shown_knob[slot] = value
            self.cc(KNOB + slot, value >> 7)
            self.cc(KNOB_LSB + slot, value & 0x7F)

    def update_meters(self, now, strips):
        if now - self.meter_sent < 1 / 12:
            return
        self.meter_sent = now
        h = self.hui
        live = now - h.meter_at < 2.0
        focus = self.slot_strip()
        states = []
        for slot in range(8):
            strip = slot if self.mode == "all" else focus if slot == 0 else None
            states.append(int(strip is not None and strips[strip] is not None))
            for side in (0, 1):
                level = h.meter[strip * 2 + side] if live and strip is not None else 0
                value, i = round(level * 127 / 12), slot * 2 + side
                if value != self.shown_meter[i]:
                    self.shown_meter[i] = value
                    self.cc(METER + i, value)
        if states != self.shown_states:
            self.shown_states = states
            self.sysex(MIX, 0x0C, states)

    def tick(self):
        now = self.clock()
        due = [j for j in self.jobs if j[0] <= now]
        self.jobs = [j for j in self.jobs if j[0] > now]
        for _, gen, fn in due:
            if gen == self.gen:
                fn()
        online = self.hui.last_ping is not None and now - self.hui.last_ping < 5
        if online != self.pt_online:
            self.pt_online = online
            log("Pro Tools " + ("connected" if online else "went away"))
            if online:
                self.assign, self.flip = None, False
                self.forget()
                want = SENDS[self.send_index] if (
                    self.mode == "all" and self.knob_mode == 2 and self.send_index < 5) else None
                self.later(0.7, lambda: self.set_assign(want or "pan", flip=bool(want)))
        for slot in range(8):
            if self.soft_touch[slot] and self.held[slot] and now - self.moved_at[slot] > 0.4:
                self.soft_touch[slot] = False
                self.touch(slot, False)
        self.run_trim()
        self.settle_vpots()
        self.check_pan_side()
        self.read_exact_pans()
        self.read_balance()
        self.drive_pans()
        self.read_names()
        self.send_popups()
        self.update()


# -------------------------------------------------- names and colours through PTSL
CONTROL_INFO, BREAKPOINTS = 0, 0         # command numbers, filled in from ptsl


class SessionNames(threading.Thread):
    """Polls Pro Tools' scripting API. Optional: without it the 4-letter HUI names show."""

    def __init__(self):
        super().__init__(daemon=True)
        self.tracks = []            # [(name, colour index)] in session order
        self.pans = ({}, -9.0)      # ({name: 0..1}, when they were read)
        self.want_pans = False
        self.todo = queue.Queue()
        self.no_pans = self.pans_seen = False
        self.pan_misses = 0
        self.mono, self.stereo = set(), set()

    def read_pans(self, engine):
        """Exact pans (newer Pro Tools only), for tracks whose pan isn't automated."""
        found, at, problem = {}, time.monotonic(), None
        wanted = [(n, "pan", "SChannel_Mono" if n in self.mono else "SChannel_Left") for n in self.want_pans]
        wanted += [(n, "panR", "SChannel_Right") for n in self.want_pans if n in self.stereo]
        for name, side, channel in wanted:
            pan = {"section": "TSId_MainOut", "control_type": "TCType_Pan",
                   "pan": {"pan_space": "PSpace_Stereo", "parameter": "PCParameter_Pan",
                           "channel": channel}}
            try:
                info = engine.client.run_command(CONTROL_INFO, {"track_names": [name], "control_id": pan})
                info = ((info or {}).get("control_info") or [{}])[0]
                low, high = info.get("min_value", 0), info.get("max_value", 0)
                points = (engine.client.run_command(
                    BREAKPOINTS, {"track_name": name, "control_id": pan}) or {}).get("breakpoints") or []
                if len(points) == 1 and high > low:
                    found[(name, side)] = clamp((points[0].get("value", 0) - low) / (high - low), 0.0, 1.0)
                else:
                    problem = "%s: range %s..%s, %d points" % (name, low, high, len(points))
            except Exception as e:
                problem = "%s: %s" % (name, " ".join(str(e).split())[:200] or type(e).__name__)
        self.pans = (found, at)
        if found and not self.pans_seen:
            self.pans_seen = True
            log("exact pans from the scripting API: %s" % found)
        elif not found and self.want_pans:
            self.pan_misses += 1
            if self.pan_misses == 3 and not self.pans_seen:
                self.no_pans = True
                log("no exact pan from the scripting API (%s)" % problem)

    def select(self, name):
        self.todo.put(name)

    def run(self):
        try:
            import ptsl
            from ptsl import PTSL_pb2 as pt
        except Exception as e:
            log("full track names off (%s)" % e)
            return
        global CONTROL_INFO, BREAKPOINTS
        CONTROL_INFO, BREAKPOINTS = pt.CId_GetTrackControlInfo, pt.CId_GetTrackControlBreakpoints
        told = False
        while True:
            engine = None
            try:
                socket.create_connection(("localhost", 31416), 1).close()   # is Pro Tools up?
                engine = ptsl.Engine(company_name="Flato", application_name="Roto Bridge")
                first = True
                while True:
                    shown = (pt.TAState_Unknown, pt.TAState_None)
                    listed = engine.track_list()
                    self.mono = {t.name for t in listed if t.format == pt.TF_Mono}
                    self.stereo = {t.name for t in listed if t.format == pt.TF_Stereo}
                    self.tracks = [(t.name, parse_colour(t.color)) for t in listed
                                   if t.track_attributes.is_hidden in shown]
                    if first:
                        log("full track names and colours on (%d tracks, %d shown)" % (
                            len(listed), len(self.tracks)))
                    first = told = False
                    if self.want_pans and not self.no_pans:
                        self.read_pans(engine)
                    try:
                        engine.select_tracks_by_name([self.todo.get(timeout=1.5)])
                    except queue.Empty:
                        pass
            except Exception as e:
                self.tracks = []
                if not told:
                    log("no session from the scripting API yet (%s)" % type(e).__name__)
                    told = True
            finally:
                if engine:
                    try:
                        engine.close()
                    except Exception:
                        pass
            time.sleep(5)


# --------------------------------------------------------------------- MIDI ports
class MacMidi:
    """Two CoreMIDI chores python-rtmidi leaves out: pumping the run loop so
    replugged devices are noticed, and fixed IDs so Pro Tools keeps recognising
    the virtual ports after a restart."""

    def __init__(self):
        self.cf = self.cm = None
        if sys.platform != "darwin":
            return
        base = "/System/Library/Frameworks/%s.framework/%s"
        cf = ctypes.CDLL(base % ("CoreFoundation", "CoreFoundation"))
        cm = ctypes.CDLL(base % ("CoreMIDI", "CoreMIDI"))
        cf.CFRunLoopRunInMode.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_bool]
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        for kind in ("Source", "Destination"):
            getattr(cm, "MIDIGetNumberOf%ss" % kind).restype = ctypes.c_ulong
            get = getattr(cm, "MIDIGet" + kind)
            get.argtypes, get.restype = [ctypes.c_ulong], ctypes.c_uint32
        cm.MIDIObjectGetStringProperty.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        cm.MIDIObjectSetIntegerProperty.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int32]
        self.mode = ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode")
        self.cf, self.cm = cf, cm

    def pump(self):
        if self.cf:
            self.cf.CFRunLoopRunInMode(self.mode, 0.0, True)

    def fix_ids(self, name):
        if not self.cm:
            return
        prop_name = ctypes.c_void_p.in_dll(self.cm, "kMIDIPropertyName")
        prop_id = ctypes.c_void_p.in_dll(self.cm, "kMIDIPropertyUniqueID")
        for kind, uid in (("Source", 0x526F746F), ("Destination", 0x526F7470)):
            for i in range(getattr(self.cm, "MIDIGetNumberOf%ss" % kind)()):
                end, ref = getattr(self.cm, "MIDIGet" + kind)(i), ctypes.c_void_p()
                if self.cm.MIDIObjectGetStringProperty(end, prop_name, ctypes.byref(ref)) or not ref:
                    continue
                buf = ctypes.create_string_buffer(256)
                self.cf.CFStringGetCString(ref, buf, 256, 0x08000100)
                self.cf.CFRelease(ref)
                if buf.value.decode("utf-8", "replace") == name:
                    self.cm.MIDIObjectSetIntegerProperty(end, prop_id, uid)


class App:
    def __init__(self, config, monitor=False):
        import fcntl
        self.lock = open(os.path.join(tempfile.gettempdir(), "roto-bridge.lock"), "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("The bridge is already running (look in the menu bar). Quit that one first.")
        import rtmidi
        self.rtmidi, self.cfg, self.monitor = rtmidi, config, monitor
        self.inbox = queue.Queue()
        self.cancelled = False
        self.pumping = True         # (the menu bar app's main loop does it instead)
        self.roto_in = self.roto_out = None
        self.looked = 0.0
        self.mac = MacMidi()
        self.finder = rtmidi.MidiOut()
        self.pt_in, self.pt_out = rtmidi.MidiIn(), rtmidi.MidiOut()
        self.pt_in.open_virtual_port(config["virtual_port"])
        self.pt_out.open_virtual_port(config["virtual_port"])
        self.listen(self.pt_in, "pt")
        self.mac.fix_ids(config["virtual_port"])
        names = SessionNames() if config["ptsl"] else None
        self.bridge = Bridge(lambda m: self.send("roto", m), lambda m: self.send("pt", m), config, names=names)
        if names:
            names.start()

    def listen(self, port, tag):
        port.ignore_types(sysex=False, timing=True, active_sense=True)
        port.set_callback(lambda event, _: self.inbox.put((tag, event[0])))

    def show(self, arrow, m):
        if self.monitor and m[:3] not in ([0x90, 0, 0], [0x90, 0, 0x7F]):
            log(arrow + " " + bytes(m).hex(" "))

    def send(self, to, m):
        self.show("-> " + to, m)
        port = self.roto_out if to == "roto" else self.pt_out
        if port:
            try:
                port.send_message(m)
                if to == "roto" and m[0] == 0xF0:
                    time.sleep(0.005)       # as Melbourne's own Live script: it can drop bursts
            except Exception as e:
                log("send to %s failed: %s" % (to, e))

    def find(self, ports):
        want, own = self.cfg["roto_port"].lower(), self.cfg["virtual_port"].lower()
        return next((i for i, n in enumerate(ports) if want in n.lower() and own not in n.lower()), None)

    def watch_roto(self):
        now = time.monotonic()
        if now - self.looked < 2:
            return
        self.looked = now
        index = self.find(self.finder.get_ports())
        if index is None and self.roto_out:
            log("Roto-Control unplugged")
            self.roto_in.close_port()
            self.roto_out.close_port()
            self.roto_in = self.roto_out = None
            self.bridge.connected, self.bridge.mode = False, None
        elif index is not None and not self.roto_out:
            midi_in, midi_out = self.rtmidi.MidiIn(), self.rtmidi.MidiOut()
            i = self.find(midi_in.get_ports())
            if i is None:
                return
            midi_in.open_port(i)
            midi_out.open_port(index)
            self.listen(midi_in, "roto")
            self.roto_in, self.roto_out = midi_in, midi_out
            log("found " + self.finder.get_ports()[index])
            self.bridge.sysex(GENERAL, 0x01)        # DAW STARTED: the Roto now pings

    def step(self):
        if self.cancelled:
            raise RuntimeError("quitting")
        if self.pumping:
            self.mac.pump()
        self.watch_roto()
        try:
            tag, m = self.inbox.get(timeout=0.005)
            while True:
                self.show("<- " + tag, m)
                (self.bridge.on_roto if tag == "roto" else self.bridge.on_pt)(m)
                tag, m = self.inbox.get_nowait()
        except queue.Empty:
            pass
        self.bridge.tick()

    def close(self):
        self.bridge.release_all()
        self.bridge.end_trim()
        if self.bridge.flip:
            self.bridge.set_assign("pan")           # leave Pro Tools' faders on volume

    # --- calibration
    def ask(self, prompt):
        print("\n" + prompt + "\n> ", end="", flush=True)
        while not select.select([sys.stdin], [], [], 0)[0]:
            self.step()
        return sys.stdin.readline().strip().lower() != "q"

    def wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.step()

    def put_fader(self, value, seconds=0.3):
        self.bridge.hui.move_fader(0, value)
        self.wait(seconds)

    def calibrate(self, ask):
        """Measure track 1's fader and pan. ask(text) -> False to cancel.
        Returns a summary, or None if cancelled."""
        self.bridge.calibrating = True
        try:
            return self.run_calibration(ask)
        finally:
            self.bridge.calibrating = False
            self.bridge.quiet_text_until = time.monotonic() + 1.0
            self.bridge.forget()    # the Roto gets a fresh, complete screen
            # Never leave a modifier or fader held, even on Ctrl-C
            for key in (FINE, DEFAULT, (0, STRIP_TOUCH)):
                self.bridge.hui.switch(key, False)

    def run_calibration(self, ask):
        b, h = self.bridge, self.bridge.hui
        if not b.pt_online:
            return "Pro Tools isn't connected yet. Set up the HUI peripheral first (see the README)."
        if not ask("Calibrate with the first track in the Mix window's current bank?\n\n"
                   "Its fader and pan will move by themselves for up to half a minute. Use a scratch "
                   "session or a spare mono audio track with no automation, and leave the "
                   "mouse and keyboard alone until it finishes."):
            return None
        b.set_assign("pan")
        self.wait(1.0)
        before = h.fader[0]
        lines = []

        # 0 dB: move the fader away, then have Pro Tools reset it
        def away():
            h.switch((0, STRIP_TOUCH), True)
            self.put_fader(4000)
            h.switch((0, STRIP_TOUCH), False)
            h.fader[0] = None
            self.wait(0.4)
        away()
        h.fader[0] = None           # only a position reported from here on counts
        h.reset(0, STRIP_SELECT)
        self.wait(0.6)
        unity = h.fader[0]
        if unity is None or not 6000 < unity < 16000:
            away()
            h.fader[0] = None
            if not ask("Pro Tools didn't reset the fader by itself.\n\nOption-click track 1's fader so it "
                       "reads 0.0 dB, then continue."):
                return None
            self.wait(0.4)
            unity = h.fader[0]
        if unity is None or not 6000 < unity < 16000:
            return "Couldn't read the 0 dB position, so nothing was changed."
        lines.append("0 dB is lined up.")

        # dB readout: with FINE held, the strip shows the fader's level
        points = []
        h.switch(FINE, True)
        h.switch((0, STRIP_TOUCH), True)
        for part in (1.0, 0.5):
            points.append(self.read_db(round(unity + (KNOB_MAX - unity) * part)))
        check = self.read_db(unity)
        for part in (0.95, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1):
            points.append(self.read_db(round(unity * part)))
        self.put_fader(unity if before is None else before)
        h.switch((0, STRIP_TOUCH), False)
        h.switch(FINE, False)
        points = [p for p in points if p] + [[0, unity]]
        points.sort(key=lambda p: p[1])
        rising = all(p[0] < q[0] for p, q in zip(points, points[1:]))
        if check and abs(check[0]) < 0.2 and rising and len(points) >= 7:
            lines.append("dB readout is on.")
        else:
            points = [[0, unity]]
            lines.append("Pro Tools didn't show usable dB values, so there's no dB readout.")

        # pan
        self.wait(0.3)
        travel = self.measure_pan()
        if travel:
            self.cfg["vpot_travel"] = travel
        h.reset(0, STRIP_VSEL)
        self.wait(0.4)
        self.cfg["default_key"] = bool(travel) and ring_position(h.ring[0]) == 0.5
        if not self.cfg["default_key"]:
            h.turn(0, -travel // 2 if travel else 0)
            self.wait(0.4)
        self.cfg["fine_travel"] = self.measure_fine() if travel else 0
        if self.cfg["fine_travel"]:
            lines.append("Pan is exact.")
        elif travel:
            lines.append("Pan speed is measured, but Pro Tools didn't show pan numbers, so pan stays approximate.")
        else:
            lines.append("Pan couldn't be measured, so its old setting stays.")

        self.cfg["db_points"] = points
        b.cfg.update(self.cfg)
        b.taper = Taper(points)
        b.vpot.clear()
        b.exact.clear()
        b.quiet_text_until = time.monotonic() + 1.0
        b.forget()
        CONFIG_PATH.write_text(json.dumps(self.cfg, indent=2) + "\n")
        log("calibrated: %s" % self.cfg)
        return "\n".join(lines)

    def read_db(self, position):
        self.put_fader(position, 0.35)
        text = self.bridge.hui.text[0]
        db = parse_number(text)
        log("  fader %5d  shows %r" % (position, text))
        if text.strip():
            self.bridge.value_text[0].add(text.strip())
        return None if db is None or not -100 < db <= 12.5 else [db, position]

    def measure_pan(self):
        h = self.bridge.hui
        for _ in range(40):
            h.turn(0, -32)
            self.wait(0.02)
        self.wait(0.4)
        if ring_position(h.ring[0]) != 0:
            return None
        for ticks in range(2, 2002, 2):
            h.turn(0, 2)
            self.wait(0.03)
            if ring_position(h.ring[0]) == 1.0:
                return round(ticks / 0.95)      # the last LED covers the top 5%
        return None

    def measure_fine(self):
        """Ticks for a full pan sweep in fine mode, or 0 if no numbers appear."""
        h, seen = self.bridge.hui, []
        h.switch(FINE, True)
        for ticks in (4, 30):
            sent = time.monotonic()
            h.turn(0, ticks)
            self.wait(0.4)
            log("  pan +%d shows %r" % (ticks, h.text[0]))
            seen.append(parse_pan(h.text[0], True) if h.text_at[0] > sent else None)
            self.bridge.value_text[0].add(h.text[0].strip())
        h.switch(FINE, False)
        if None in seen or seen[1] <= seen[0]:
            return 0
        h.turn(0, -1)
        h.reset(0, STRIP_VSEL)
        return round(30 / (seen[1] - seen[0]) * 200)


def load_config():
    config = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        config.update(json.loads(CONFIG_PATH.read_text()))
    return config


def main():
    parser = argparse.ArgumentParser(description="ROTO-CONTROL <-> Pro Tools bridge")
    parser.add_argument("command", nargs="?", default="run", choices=["run", "calibrate", "ports"])
    parser.add_argument("--monitor", action="store_true", help="print all MIDI")
    args = parser.parse_args()
    if args.command == "ports":
        import rtmidi
        print("In: ", *rtmidi.MidiIn().get_ports(), sep="\n  ")
        print("Out:", *rtmidi.MidiOut().get_ports(), sep="\n  ")
        return
    config = load_config()
    app = App(config, args.monitor)
    try:
        if args.command == "calibrate":
            while not app.bridge.pt_online:
                if not app.ask("Waiting for Pro Tools. Once this window says \"Pro Tools connected\", "
                               "press Return (q quits)."):
                    return
            print("\n" + (app.calibrate(lambda text: app.ask(text + "\n\nReturn = go on, q = quit"))
                          or "Cancelled."))
            return
        log('waiting for the Roto-Control and Pro Tools (HUI on "%s")' % config["virtual_port"])
        if not config["db_points"]:
            log("not calibrated: the 0 dB detent won't line up until you run ./run.sh calibrate")
        while True:
            app.step()
    except KeyboardInterrupt:
        print()
    finally:
        app.close()


if __name__ == "__main__":
    main()

"""Tests against a simulated Pro Tools (HUI host) and a simulated Roto-Control."""
import pytest

import roto_protools as rp
from roto_protools import CC, GENERAL, MIX, ROTO_HEADER, Bridge

NAMES = ["Kick", "Snare Top", "Bass DI", "Guitar Left", "Guitar Right", "Piano", "Vox Lead",
         "Vox Double", "Strings", "Verb Return", "Delay"]


STEREO = {"Piano", "Strings", "Verb Return"}


def short(name):
    return (name[0] + "".join(c for c in name[1:] if c not in "aeiou "))[:4].ljust(4)


class FakePT:
    """Enough of Pro Tools' HUI side: faders, pans, sends, flip, banks, LEDs."""

    def __init__(self, travel=150, reports_flip=True, numbers="<>", fine=400, default=True, stereo=False,
                 toggles=True, flashes=True):
        self.right, self.panR, self.clock = False, [1.0] * len(NAMES), 0
        self.is_stereo = [n in STEREO for n in NAMES] if stereo else [False] * len(NAMES)
        self.numbers, self.fine, self.default = numbers, fine, default
        self.down, self.number = set(), [None] * 8
        self.n, self.travel, self.reports_flip = len(NAMES), travel, reports_flip
        self.vol = [8000 + i * 100 for i in range(self.n)]
        self.pan = [0.5] * self.n
        self.sends = {s: [1000 * (i + 1) for i in range(self.n)] for s in rp.SENDS}
        self.on = {k: [False] * self.n for k in (1, 2, 3, 7)}
        self.touched, self.log, self.out = set(), [], []
        self.bank, self.assign, self.flip = 0, "pan", False
        self.toggles, self.flashes = toggles, flashes
        if stereo:
            self.pan = [0.0 if st else 0.5 for st in self.is_stereo]
        self.leds, self.zone, self.msb, self.cache = {}, 0, [0] * 8, {}

    def emit(self, key, *msgs):
        if self.cache.get(key) != msgs:
            self.cache[key] = msgs
            self.out += [list(m) for m in msgs]

    def refresh(self):
        for s in range(8):
            t = self.bank + s
            real = t < self.n
            level = (self.sends[self.assign][t] if self.flip else self.vol[t]) if real else 0
            self.emit(("f", s), [0xB0, s, level >> 7], [0xB0, 0x20 | s, level & 0x60])
            p = (self.pan[t] if self.assign == "pan" or self.flip else self.sends[self.assign][t] / 16383) if real else None
            if self.right and self.assign == "pan" and real:
                p = self.panR[t] if self.is_stereo[t] else None
            self.emit(("r", s), [0xB0, 0x10 | s, 0 if p is None else 1 + round(p * 10)])
            text = self.number[s] if rp.FINE in self.down and self.number[s] else "    " if not real else "Snd%s" % self.assign if self.flip else short(NAMES[t])
            self.emit(("t", s), rp.HUI_HEADER + [0x10, s] + [ord(c) for c in text] + [0xF7])
            for port, state in self.on.items():
                self.led((s, port), real and state[t])
        if self.reports_flip:
            self.emit("sel", rp.HUI_HEADER + [0x10, 8] + [ord(c) for c in ("FLIP" if self.flip else "Pan ")] + [0xF7])
        for name, key in rp.ASSIGN.items():
            if name != "panR":
                lit = name == self.assign
                if name == "pan" and lit and self.right and self.flashes:
                    lit = self.clock % 50 < 25
                self.led(key, lit)
        self.clock += 1

    def show_pan(self, s):
        n = round((self.panR if self.right else self.pan)[self.bank + s] * 200 - 100)
        style = self.numbers
        if style:
            text = {"<>": "<%d" % -n if n < 0 else "%d>" % n if n else ">0<",
                    "LR": "L%d" % -n if n < 0 else "R%d" % n, "+-": "%d" % n}[style]
            self.number[s] = text.rjust(4)[:4]

    def show_db(self, s):
        if self.numbers:
            v = self.vol[self.bank + s]
            db = (v - 12000) / 365 if v >= 12000 else (v - 12000) / 200
            self.number[s] = ("%+.1f" % db)[:4]

    def led(self, key, on):
        self.emit(("l", key), [0xB0, 0x0C, key[0]], [0xB0, 0x2C, (0x40 if on else 0) | key[1]])

    def receive(self, m):
        if m[0] == 0x90:
            assert m == [0x90, 0, 0x7F]
            return
        _, a, b = m
        if a < 8:
            self.msb[a] = b
        elif 0x20 <= a < 0x28:
            s = a - 0x20
            assert s in self.touched, "fader moved without a touch"
            (self.sends[self.assign] if self.flip else self.vol)[self.bank + s] = self.msb[s] << 7 | b
            if not self.flip and rp.FINE in self.down:
                self.show_db(s)
        elif 0x40 <= a < 0x48:
            t = self.bank + a - 0x40
            d = (b - 0x40 if b > 0x40 else -b) / (self.fine if rp.FINE in self.down else self.travel)
            if self.assign == "pan":
                side = self.panR if self.right else self.pan
                if not self.right or self.is_stereo[t]:
                    side[t] = min(1, max(0, side[t] + d))
                if rp.FINE in self.down:
                    self.show_pan(a - 0x40)
            else:
                self.sends[self.assign][t] = round(min(1, max(0, self.sends[self.assign][t] / 16383 + d)) * 16383)
        elif a == 0x0F:
            self.zone = b
        elif a == 0x2F:
            self.switch((self.zone, b & 15), b >= 0x40)

    def switch(self, key, down):
        self.log.append((key, down))
        (self.down.add if down else self.down.discard)(key)
        if key == rp.FINE and not down:
            self.number = [None] * 8
        if down and rp.DEFAULT in self.down and key[0] < 8 and key[1] in (1, 5):
            if self.default and key[1] == 1:
                self.vol[self.bank + key[0]] = 12000
            elif self.default:
                assert not self.is_stereo[self.bank + key[0]], "default would hard-pan a stereo side"
                self.pan[self.bank + key[0]] = 0.5
            return
        if key[0] < 8 and key[1] == 0:
            (self.touched.add if down else self.touched.discard)(key[0])
        elif down:
            if key[0] < 8 and self.bank + key[0] < self.n:
                if key[1] == 1:
                    self.on[1] = [False] * self.n
                    self.on[1][self.bank + key[0]] = True
                else:
                    row = self.on[key[1]]
                    row[self.bank + key[0]] = not row[self.bank + key[0]]
            elif key == rp.BANK_RIGHT and self.bank + 8 < self.n:
                self.bank += 8
            elif key == rp.BANK_LEFT:
                self.bank = max(0, self.bank - 8)
            elif key == rp.FLIP and self.assign != "pan":
                self.flip = not self.flip
            elif key == rp.PLAY:
                self.led(rp.PLAY, True)
            elif key in rp.ASSIGN.values():
                if key == rp.ASSIGN["pan"]:
                    self.right = self.toggles and self.assign == "pan" and not self.right
                self.assign = next(k for k, v in rp.ASSIGN.items() if v == key)


class FakeRoto:
    def __init__(self):
        self.cc, self.tracks, self.popups, self.sysex = {}, {}, {}, []
        self.count = self.selected = self.transport = None

    def receive(self, m):
        assert all(0 <= b < 128 for b in m[1:-1])
        if m[0] == CC:
            self.cc[m[1]] = m[2]
            return
        assert m[:5] == ROTO_HEADER and m[-1] == 0xF7
        group, cmd, d = m[5], m[6], m[7:-1]
        self.sysex.append((group, cmd, d))
        text = lambda b: bytes(b).split(b"\0")[0].decode()
        if (group, cmd) == (GENERAL, 0x04):
            self.count = d[0] << 7 | d[1]
        elif (group, cmd) == (GENERAL, 0x07):
            assert len(d) == 17
            self.tracks[d[0] << 7 | d[1]] = (text(d[2:15]), d[15])
        elif (group, cmd) == (GENERAL, 0x12):
            self.tracks.pop(d[0] << 7 | d[1], None)
        elif (group, cmd) == (GENERAL, 0x18):
            self.popups[d[1]] = text(d[2:])
        elif (group, cmd) == (GENERAL, 0x0B):
            self.transport = d
        elif (group, cmd) == (MIX, 0x04):
            self.selected = text(d[2:15])
        elif (group, cmd) == (MIX, 0x08):
            assert len(d) == 1 + 8 * 13

    def knob(self, i):
        return self.cc[12 + i] << 7 | self.cc[44 + i]


class Names:
    def __init__(self):
        self.tracks = [(n, i) for i, n in enumerate(NAMES)]
        self.selected = []
        self.pans = ({}, -9.0)
        self.stereo = STEREO

    def select(self, name):
        self.selected.append(name)


class Rig:
    def __init__(self, config=None, names=None, **pt):
        self.now, self.pt, self.roto = 100.0, FakePT(**pt), FakeRoto()
        self.b = Bridge(self.roto.receive, self.pt.receive, config, clock=lambda: self.now, names=names)
        self.pinged = 0
        self.run(1.5)

    def run(self, seconds):
        for _ in range(round(seconds / 0.01)):
            self.now += 0.01
            if self.now - self.pinged > 1:
                self.pinged = self.now
                self.pt.out.append([0x90, 0, 0])
            self.pt.refresh()
            out, self.pt.out = self.pt.out, []
            for m in out:
                self.b.on_pt(m)
            self.b.tick()

    def sx(self, group, cmd, *d):
        self.b.on_roto(ROTO_HEADER + [group, cmd, *d, 0xF7])

    def connect(self, knobs=0, buttons=0, send=0):
        self.sx(GENERAL, 0x02)
        assert self.roto.sysex[-1] == (GENERAL, 0x03, [1])
        self.sx(GENERAL, 0x0C)
        self.mix(knobs, buttons, send)

    def mix(self, knobs=0, buttons=0, send=0):
        self.sx(MIX, 0x01, 0, knobs, buttons, send)
        self.run(1.2)

    def turn(self, slot, *values, touch=True):
        if touch:
            self.b.on_roto([CC, 52 + slot, 127])
        for v in values:
            self.b.on_roto([CC, 12 + slot, v >> 7])
            self.b.on_roto([CC, 44 + slot, v & 127])
            self.run(0.02)
        if touch:
            self.b.on_roto([CC, 52 + slot, 0])


def sweep(a, b, n=40):
    return [round(a + (b - a) * i / n) for i in range(1, n + 1)]


def test_silent_until_connected():
    r = Rig()
    assert not r.roto.sysex and not r.roto.cc


def test_volume_both_ways():
    r = Rig()
    r.connect()
    assert abs(r.roto.knob(3) - r.pt.vol[3]) < 32
    r.turn(3, 9000, 12000)
    assert abs(r.pt.vol[3] - 12000) < 2 and not r.pt.touched
    r.pt.vol[3] = 4000                       # automation moves the fader
    r.run(0.3)
    assert abs(r.roto.knob(3) - 4000) < 32


def test_motor_does_not_fight_a_held_knob():
    r = Rig()
    r.connect()
    r.b.on_roto([CC, 52, 127])
    before = r.roto.knob(0)
    r.pt.vol[0] = 1000
    r.run(0.5)
    assert r.roto.knob(0) == before
    r.b.on_roto([CC, 52, 0])
    r.run(0.1)
    assert abs(r.roto.knob(0) - 1000) < 32


def test_move_without_touch_is_wrapped_and_released():
    r = Rig()
    r.connect()
    r.turn(2, 5000, touch=False)
    assert r.pt.touched == {2}
    r.run(0.6)
    assert not r.pt.touched and abs(r.pt.vol[2] - 5000) < 2


@pytest.mark.parametrize("travel", [100, 150, 200, 320])
@pytest.mark.parametrize("goal", [0.0, 0.2, 0.75, 1.0])
def test_pan_converges_even_with_wrong_travel(travel, goal):
    r = Rig(travel=travel)
    r.connect(knobs=1)
    r.turn(1, *sweep(8191, goal * 16383))
    r.run(2)
    assert abs(r.pt.pan[1] - goal) <= (0.0 if goal in (0, 1) and travel <= 200 else 0.11)
    assert not r.b.vpot_goal
    r.pt.pan[1] = 0.5
    r.run(0.5)
    assert abs(r.roto.knob(1) / 16383 - 0.5) <= 0.051


@pytest.mark.parametrize("reports", [True, False])
def test_sends_use_faders_and_return(reports):
    r = Rig(reports_flip=reports)
    r.connect(knobs=2, send=1)
    assert (r.pt.assign, r.pt.flip) == ("B", True)
    assert abs(r.roto.knob(4) - 5000) < 32
    r.turn(4, 7000)
    assert abs(r.pt.sends["B"][4] - 7000) < 2 and r.pt.vol[4] == 8400
    assert r.roto.tracks[4][0] == short(NAMES[4]).strip()
    r.sx(GENERAL, 0x06, 0, 8)
    r.run(1.5)
    assert (r.pt.assign, r.pt.flip, r.pt.bank) == ("B", True, 8)
    assert r.roto.tracks[8][0] == "Strn" and abs(r.roto.knob(1) - 10000) < 32
    r.sx(GENERAL, 0x06, 0, 0)
    r.run(1.5)
    r.mix(2, 0, 3)
    assert (r.pt.assign, r.pt.flip) == ("D", True)
    r.mix(0)
    assert (r.pt.assign, r.pt.flip) == ("pan", False)
    assert abs(r.roto.knob(4) - 8400) < 32


def test_flip_out_of_step_is_corrected():
    r = Rig()
    r.connect(knobs=2, send=0)
    r.mix(0)
    r.pt.assign, r.pt.flip = "A", True      # flipped behind the bridge's back
    r.run(0.5)
    r.mix(2, 0, 0)
    r.run(2)
    assert r.pt.flip


def test_buttons_and_leds():
    r = Rig()
    r.connect(buttons=1)
    r.b.on_roto([CC, 22, 127])
    r.run(0.5)
    assert r.pt.on[3][2] and r.roto.cc[22] == 127
    r.pt.on[3][2] = False
    r.run(0.1)
    assert r.roto.cc[22] == 0
    r.mix(0, 2)
    r.b.on_roto([CC, 20, 127])
    assert r.pt.on[7][0]


def test_paging_and_short_names():
    r = Rig()
    r.connect()
    assert r.roto.count == 16 and r.roto.tracks[0][0] == "Kck"
    r.sx(GENERAL, 0x06, 0, 8)
    r.run(0.6)
    assert r.pt.bank == 8 and r.roto.count == 11
    assert r.roto.tracks[8][0] == "Strn" and 11 not in r.roto.tracks
    assert abs(r.roto.knob(0) - r.pt.vol[8]) < 32 and r.roto.knob(5) == 0
    r.sx(GENERAL, 0x06, 0, 0)
    r.run(0.6)
    assert r.pt.bank == 0


def test_full_names_and_selection():
    names = Names()
    r = Rig(names=names)
    r.connect()
    assert r.roto.tracks[3] == ("Guitar Left", 3) and r.roto.count == 11
    r.sx(GENERAL, 0x09, 0, 6)
    assert names.selected == ["Vox Lead"]
    r.pt.on[1][6] = True
    r.run(0.1)
    assert r.roto.selected == "Vox Lead"
    r.sx(GENERAL, 0x06, 0, 8)
    r.run(0.6)
    assert r.roto.tracks[9][0] == "Verb Return"


def test_selection_without_names_uses_hui():
    r = Rig()
    r.connect()
    r.sx(GENERAL, 0x09, 0, 5)
    r.run(0.1)
    assert r.pt.on[1][5]


def test_focus_mode():
    r = Rig()
    r.connect()
    r.pt.on[1][2] = True
    r.sx(MIX, 0x02, 0)
    r.run(2.5)
    assert r.pt.assign == "pan" and not r.pt.flip
    assert abs(r.roto.knob(0) - r.pt.vol[2]) < 32
    for i, s in enumerate(rp.SENDS):
        assert abs(r.roto.knob(2 + i) - r.pt.sends[s][2]) < 900
    r.turn(4, *sweep(3000, 12000))          # Send C
    r.run(1)
    assert abs(r.pt.sends["C"][2] - 12000) < 1700
    assert r.pt.sends["A"][2] == 3000
    r.turn(0, 11000)
    assert abs(r.pt.vol[2] - 11000) < 2


def test_transport():
    r = Rig()
    r.connect()
    r.b.on_roto([CC, 28, 127])
    r.run(0.1)
    assert r.roto.transport[0] == 1
    r.b.on_roto([CC, 37, 127])
    r.b.on_roto([CC, 37, 0])
    assert r.pt.log[-2:] == [(rp.FFWD, True), (rp.FFWD, False)]


def test_meters():
    r = Rig()
    r.connect()
    r.pt.out += [[0xA0, 2, 0x0C], [0xA0, 2, 0x16]]
    r.run(0.2)
    assert r.roto.cc[65 + 4] == 127 and r.roto.cc[65 + 5] == 64
    r.run(2.5)
    assert r.roto.cc[65 + 4] == 0


def test_calibrated_unity_and_text():
    r = Rig({"db_points": [[0, 12000], [-10, 8000], [12, 16383]]})
    r.connect()
    r.pt.vol[0] = 12000
    r.run(0.2)
    assert abs(r.roto.knob(0) / 16383 - 0.85) < 0.003
    r.b.on_roto([CC, 53, 127])
    r.b.on_roto([CC, 64, 1])
    r.run(0.1)
    assert abs(r.pt.vol[1] - 12000) < 2 and r.roto.popups[1] == "0.0 dB"
    r.turn(1, r.b.taper.to_roto(10000))
    r.run(0.1)
    assert r.roto.popups[1] == "-5.0 dB"
    for v in range(0, 16384, 97):
        assert abs(r.b.taper.to_hui(r.b.taper.to_roto(v)) - v) <= 2


def test_one_odd_strip_does_not_spoil_the_names():
    tracks = [(n, 0) for n in NAMES]
    strips = [short(n) for n in NAMES[:8]]
    strips[0] = "17> "
    assert rp.match_strips(strips, tracks, 0) == [None, 1, 2, 3, 4, 5, 6, 7]


def test_matching():
    tracks = [(n, 0) for n in ["Audio 1", "Audio 2", "Folder", "Audio 3", "Audio 1.dup1"]]
    assert rp.match_strips(["Aud1", "Aud2", "Aud3", "", "", "", "", ""], tracks, 0)[:3] == [0, 1, 3]
    assert rp.match_strips(["Zzz"] + [""] * 7, tracks, 0) == [None] * 8


def test_matching_past_many_unlisted_tracks():
    names = ["USYNTH"] + ["Folder %d" % i for i in range(9)] + ["Click", "Melodyne Main", "x", "y", "z", "q",
             "MIDI Thing", "Omnisphere", "Mix (Stereo)"]
    strips = ["USYN", "Clck", "MldM", "MdIT", "Omns", "M(S)", "", ""]
    got = rp.match_strips(strips, [(n, 0) for n in names], 0)
    assert [names[i] for i in got[:6]] == ["USYNTH", "Click", "Melodyne Main", "MIDI Thing", "Omnisphere", "Mix (Stereo)"]


def test_shorten():
    for name in ["Kick", "Guitar Left Room Mic", "Violin_Harmonics_Take_03", "Verb Return", "ABCDEFGHIJKLMNOPQRS",
                 "Lead Vocal Double L", "Lead Vocal Double R", "Strings - High"]:
        assert 0 < len(rp.shorten(name)) <= 12
    assert rp.shorten("Verb Return") == "Verb Return"
    assert rp.shorten("Lead Vocal Double L") != rp.shorten("Lead Vocal Double R")
    assert rp.shorten("Violin_Harmonics_Take_03").endswith("03")


def test_passing_strip_text_is_not_a_name():
    r = Rig()
    r.connect()
    real = short(NAMES[0])
    for text, hold in (("Inst", 0.8), (real, 0.5)):
        r.b.on_pt(rp.HUI_HEADER + [0x10, 0] + [ord(c) for c in text] + [0xF7])
        r.run(hold)
        assert r.roto.tracks[0][0] == real.strip()


def test_pan_lands_even_if_pro_tools_bends_big_steps():
    r = Rig(FINE)
    r.connect(knobs=1)
    receive = r.pt.receive

    def bent(m):
        assert not (m[0] == 0xB0 and 0x40 <= m[1] < 0x48) or m[2] in (1, 2, 0x41, 0x42)
        receive(m)
    r.b.hui.send = bent
    r.turn(1, 2000, 14000, 5000)
    r.run(3)
    assert abs(r.pt.pan[1] * 16383 - 5000) < 90


def test_colour():
    assert rp.parse_colour("#ffff0000") == 71 and rp.parse_colour("") == rp.DEFAULT_COLOUR
    assert len(rp.PALETTE) == 83


def test_pro_tools_restart():
    r = Rig()
    r.connect(knobs=2, send=0)
    r.pinged = r.now + 6                     # no pings for a while
    r.run(6)
    assert not r.b.pt_online
    r.pt.assign, r.pt.flip = "pan", False
    r.pinged = 0
    r.run(3)
    assert (r.pt.assign, r.pt.flip) == ("A", True)


FINE = {"fine_travel": 400, "default_key": True}


@pytest.mark.parametrize("numbers", ["<>", "LR", "+-"])
@pytest.mark.parametrize("n", [-73, -8, 0, 5, 41, 100])
def test_pan_is_exact_with_fine_mode(numbers, n):
    r = Rig(FINE, numbers=numbers)
    r.connect(knobs=1)
    r.turn(1, *sweep(12000, (n + 100) / 200 * 16383))
    r.run(3)
    assert abs(r.pt.pan[1] * 200 - 100 - n) <= 0.51
    assert r.roto.popups[1] == ("C" if n == 0 else "%d %s" % (abs(n), "R" if n > 0 else "L"))
    assert not r.pt.down                     # no modifier left held
    assert r.roto.tracks[1][0] == short(NAMES[1]).strip()


def test_fine_key_is_released_when_interrupted():
    r = Rig(FINE)
    r.connect(knobs=1)
    r.turn(1, *sweep(8191, 11000), touch=False)
    for _ in range(100):
        r.run(0.01)
        if rp.FINE in r.pt.down:
            break
    assert rp.FINE in r.pt.down
    r.sx(MIX, 0x01, 0, 0, 0, 0)
    assert not r.pt.down


def test_pan_without_numbers_still_works():
    r = Rig(FINE, numbers=None)
    r.connect(knobs=1)
    r.turn(1, *sweep(8191, 13000))
    r.run(2)
    assert abs(r.pt.pan[1] * 16383 - 13000) < 1700 and not r.pt.down


def test_exact_pans_from_scripting_api():
    names = Names()
    r = Rig(names=names)
    r.connect(knobs=1)
    r.pt.pan[2] = 0.32
    r.run(0.5)
    names.pans = ({("Bass DI", "pan"): 0.32, ("Kick", "pan"): 0.9}, r.now)     # the Kick one contradicts HUI
    r.run(0.3)
    assert abs(r.roto.knob(2) / 16383 - 0.32) < 0.002
    assert abs(r.roto.knob(0) / 16383 - 0.5) < 0.06


def make_app(monkeypatch, tmp_path, **pt):
    r = Rig(**pt)
    r.connect()
    app = object.__new__(rp.App)
    app.bridge, app.cfg, app.wait = r.b, dict(rp.DEFAULT_CONFIG), r.run
    monkeypatch.setattr(rp.time, "monotonic", lambda: r.now)
    monkeypatch.setattr(rp, "CONFIG_PATH", tmp_path / "config.json")
    return r, app


def test_calibration_runs_itself(monkeypatch, tmp_path):
    r, app = make_app(monkeypatch, tmp_path)
    before, sent = r.pt.vol[0], len(r.roto.sysex)
    asked = []
    report = app.calibrate(lambda text: asked.append(text) or True)
    assert len(r.roto.sysex) - sent < 10     # no redraws while it runs
    r.run(0.1)
    assert [r.roto.tracks[i][0] for i in range(8)] == [short(n).strip() for n in NAMES[:8]]
    assert len(asked) == 1 and "Pan is exact" in report and "dB readout is on" in report
    cfg = rp.load_config()
    assert [0, 12000] in cfg["db_points"] and len(cfg["db_points"]) == 13
    assert abs(cfg["vpot_travel"] - 150) < 12 and abs(cfg["fine_travel"] - 400) < 60
    assert cfg["default_key"] and not r.pt.down and not r.pt.touched
    assert abs(r.pt.vol[0] - before) < 32
    r.pt.vol[3] = 12000
    r.run(1.5)
    assert abs(r.roto.knob(3) / 16383 - 0.85) < 0.003
    assert r.roto.tracks[0][0] == "Kck"
    r.turn(3, r.b.taper.to_roto(10000))
    r.run(0.2)
    assert r.roto.popups[3] == "-10.0 dB"


def test_calibration_falls_back_to_option_click(monkeypatch, tmp_path):
    r, app = make_app(monkeypatch, tmp_path, default=False, numbers=None)

    def ask(text):
        if "Option-click" in text:
            r.pt.vol[0] = 12000
            r.run(0.2)
        return True
    report = app.calibrate(ask)
    assert "0 dB is lined up" in report and "approximate" in report
    assert rp.load_config()["db_points"] == [[0, 12000]]
    assert not r.pt.down and not r.pt.touched


def test_calibration_cancel_changes_nothing(monkeypatch, tmp_path):
    r, app = make_app(monkeypatch, tmp_path)
    assert app.calibrate(lambda text: False) is None
    assert not (tmp_path / "config.json").exists() and r.pt.vol[0] == 8000


def test_parse():
    assert rp.parse_pan(" >0<", True) == 0 and rp.parse_pan("Kick", True) is None
    assert rp.parse_pan(" 33 ", False) == -33 and rp.parse_number("-12.") == -12


def stereo_rig(**pt):
    r = Rig(FINE, names=Names(), stereo=True, **pt)
    r.connect(knobs=1)
    r.run(3)
    return r


def pans(r, t=5):
    return round(r.pt.pan[t] * 200 - 100), round(r.pt.panR[t] * 200 - 100)


@pytest.mark.parametrize("flashes", [True, False])
@pytest.mark.parametrize("p", [-1.0, -0.6, -0.05, 0.0, 0.3, 0.77, 1.0])
def test_balance(p, flashes):
    r = stereo_rig(flashes=flashes)
    assert abs(r.roto.knob(5) - 8191) < 40
    r.turn(5, *sweep(8191, 3000), *sweep(3000, 14000), *sweep(14000, (p + 1) / 2 * 16383))
    r.run(6)
    left, right = pans(r)
    want = (round(-100 + max(p, 0) * 200), round(100 + min(p, 0) * 200))
    assert abs(left - want[0]) <= 1 and abs(right - want[1]) <= 1
    n = round(p * 100)
    assert r.roto.popups[5] == ("C" if n == 0 else "%d %s" % (abs(n), "R" if n > 0 else "L"))
    assert not r.b.vpot_goal and not r.pt.down
    assert abs(r.b.shown_knob[5] - (p + 1) / 2 * 16383) < 200      # the motor stayed put


def test_balance_does_not_disturb_mono_neighbours():
    r = stereo_rig()
    r.b.on_roto([CC, 52 + 5, 127])
    for v in sweep(8191, 12000):
        r.turn(5, v, touch=False)
        r.turn(1, 16383 - v)
    r.b.on_roto([CC, 52 + 5, 0])
    r.run(6)
    assert abs(r.pt.pan[1] * 16383 - 4383) < 100
    assert abs(pans(r)[0] - (-100 + 200 * (12000 / 16383 * 2 - 1))) <= 1.5 and pans(r)[1] == 100
    assert [r.pt.pan[i] for i in (0, 2, 3, 4)] == [0.5] * 4


def test_balance_follows_pro_tools_on_both_sides():
    r = stereo_rig()
    r.pt.panR[5] = 0.5
    r.run(5)
    assert abs(r.roto.knob(5) / 16383 - 0.25) < 0.04
    r.pt.panR[5], r.pt.pan[5] = 1.0, 0.7
    r.run(5)
    assert abs(r.roto.knob(5) / 16383 - 0.85) < 0.04


def test_narrow_pair_keeps_its_width():
    r = stereo_rig()
    r.pt.pan[5], r.pt.panR[5] = 0.3, 0.7
    r.run(5)
    assert abs(r.roto.knob(5) - 8191) < 400
    r.turn(5, *sweep(8191, 10000))
    r.run(6)
    left, right = pans(r)
    assert abs((right - left) - 80) <= 3 and left > -20


def test_balance_when_pan_key_has_no_right_side():
    r = stereo_rig(toggles=False)
    assert r.b.right_ok is False
    r.turn(5, *sweep(0, 8000))
    r.run(3)
    assert abs(r.pt.pan[5] * 16383 - 8000) < 100 and r.pt.panR[5] == 1.0


def test_pan_side_out_of_step_is_corrected():
    r = stereo_rig()
    r.pt.right = not r.pt.right
    r.run(6)
    r.turn(5, *sweep(8191, 12000))
    r.run(6)
    assert abs(pans(r)[0] + 7) <= 1.5 and pans(r)[1] == 100


def test_balance_in_focus_mode_and_leaving():
    r = stereo_rig()
    r.pt.on[1][5] = True
    r.sx(MIX, 0x02, 0)
    r.run(6)
    r.turn(1, *sweep(8191, 5000))
    r.run(6)
    assert pans(r)[0] == -100 and abs(pans(r)[1] - 22) <= 1.5
    r.turn(4, *sweep(6000, 9000))
    r.run(4)
    assert abs(r.pt.sends["C"][5] - 9000) < 1700
    assert pans(r)[0] == -100 and abs(pans(r)[1] - 22) <= 1.5
    r.mix(2, 0, 1)
    assert (r.pt.assign, r.pt.flip) == ("B", True)


def test_spread_and_gather():
    for width in (200, 120, 0, -200, -60):
        for i in range(-20, 21):
            p, w = rp.gather(*rp.spread(i / 20, width), width)
            assert abs(p - i / 20) < 0.02 or abs(i) == 20

# -*- coding: utf-8 -*-
"""
Electronic Silambam Scoreboard
Kivy single-file app. No database, no external assets.

Controls
--------
  Tap inside a player card ......... +1 touch for that player (only while timer runs,
                                       disabled during the Sudden Death round - sensor only)
  Tap anywhere else ................ pause / resume
  START ............................ start the round (must be pressed for every round;
                                       shows a one-time confirmation popup for Round 1 only)
  End Round ........................ force the current round to end (never locked)
  NEW MATCH ......................... reset everything (never locked)
  SETTINGS .......................... round duration + vibration filter values (saved)
  LOG ............................... live ESP32 / hit log (what was received and why it scored)

Match rules
-----------
  * Rounds 1 & 2 each keep their OWN score and use the Settings round duration.
  * Best of 2 rounds. If a player wins both, the match ends immediately after round 2.
  * If rounds 1-2 are tied 1-1, ROUND 3 "EXTRA ROUND" starts - fixed 30 seconds.
  * If Round 3 also ends tied, ROUND 4 "SUDDEN DEATH" starts - fixed 30 seconds.
    First point wins, and only sensor (ESP32) hits can score.
  * If Sudden Death time runs out with no point, a coin-toss popup appears.

ESP32 protocol (TCP, port 5005), one command per line:
  A:RAW <peak> <ring_ms> <solid 0|1>   copper touch + vibration numbers (vibration decided HERE)
  A:HIT   B:HIT   A:PENALTY   B:PENALTY   (old firmware: score sent directly)
  PING                                 heartbeat, the app answers PONG

Auto discovery (UDP, port 5006): ESP32 broadcasts SILAMBAM_HELLO, the app answers
SILAMBAM_APP. The ESP32 then connects to the phone's IP. No IP typing needed.
"""

import collections
import json
import math
import os
import queue
import socket
import struct
import threading
import time
import wave

from kivy.config import Config

# must be set before the window is created
Config.set('graphics', 'multisamples', '0')
Config.set('input', 'mouse', 'mouse,multitouch_on_demand')
Config.set('kivy', 'exit_on_escape', '0')

from kivy.app import App
from kivy.animation import Animation
from kivy.clock import Clock
from kivy.core.audio import SoundLoader
from kivy.core.window import Window
from kivy.graphics import Color, RoundedRectangle
from kivy.metrics import dp, sp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.label import Label
from kivy.uix.modalview import ModalView
from kivy.uix.scrollview import ScrollView
from kivy.uix.widget import Widget
from kivy.utils import platform

# --------------------------------------------------------------------------- #
#  CONFIG / THEME
# --------------------------------------------------------------------------- #

ROUNDS_PER_MATCH = 2
EXTRA_ROUND_NO = ROUNDS_PER_MATCH + 1
SUDDEN_DEATH_ROUND_NO = ROUNDS_PER_MATCH + 2
TIEBREAK_SECONDS = 30
PENALTY_FLOOR_ZERO = True
TCP_PORT = 5005
DEBOUNCE_SECONDS = 0.25
UI_BLOCK_SECONDS = 0.35        # ignore a second START tap this soon after the first

BG        = (0.043, 0.055, 0.078, 1)
PANEL_BG  = (0.078, 0.094, 0.129, 1)
CARD_BG   = (0.110, 0.133, 0.180, 1)
RED       = (0.847, 0.208, 0.278, 1)
RED_SOFT  = (0.302, 0.098, 0.133, 1)
BLUE      = (0.180, 0.478, 0.902, 1)
BLUE_SOFT = (0.086, 0.157, 0.290, 1)
GOLD      = (0.976, 0.757, 0.243, 1)
GREEN     = (0.133, 0.694, 0.427, 1)
GREY      = (0.322, 0.365, 0.443, 1)
WHITE     = (0.937, 0.953, 0.973, 1)
DIM       = (0.569, 0.611, 0.678, 1)

COLOR_NAME = {'A': 'RED', 'B': 'BLUE'}

IDLE, RUNNING, PAUSED, BREAK, FINISHED = 'idle', 'running', 'paused', 'break', 'finished'

# --------------------------------------------------------------------------- #
#  SETTINGS (vibration values live here, saved to settings.json)
# --------------------------------------------------------------------------- #

DEFAULT_SETTINGS = {
    'round_seconds': 60,
    'vib_filter': 1,        # 1 = use vibration rules, 0 = any solid copper touch scores
    'good_min': 300,        # below = SOFT
    'good_max': 2500,       # above = TOO HARD
    'stick_min': 1500,      # stick clash: strength from ...
    'stick_ring': 50,       # ... and ring time at least this (ms)
    'helmet_min': 150,      # helmet: strength from ...
    'helmet_max': 1400,     # ... up to this
    'helmet_ring': 45,      # ... and ring time at least this (ms)
}

# key, label, step, min, max
SETTING_SPECS = [
    ('round_seconds', 'ROUND SECONDS (rounds 1 & 2)', 5, 5, 3600),
    ('vib_filter', 'VIBRATION FILTER  (1 = on, 0 = off)', 1, 0, 1),
    ('good_min', 'GOOD: minimum strength (soft below)', 50, 0, 4095),
    ('good_max', 'GOOD: maximum strength (hard above)', 100, 0, 4095),
    ('stick_min', 'STICK CLASH: strength from', 100, 0, 4095),
    ('stick_ring', 'STICK CLASH: ring time (ms)', 5, 0, 500),
    ('helmet_min', 'HELMET: strength from', 50, 0, 4095),
    ('helmet_max', 'HELMET: strength up to', 50, 0, 4095),
    ('helmet_ring', 'HELMET: ring time (ms)', 5, 0, 500),
]


def load_settings(folder):
    data = dict(DEFAULT_SETTINGS)
    try:
        with open(os.path.join(folder, 'settings.json')) as f:
            saved = json.load(f)
        for k in DEFAULT_SETTINGS:
            if k in saved:
                data[k] = int(saved[k])
    except Exception as exc:          # noqa: BLE001 - missing file is fine
        print('[settings] using defaults:', exc)
    return data


def save_settings(folder, data):
    try:
        if not os.path.isdir(folder):
            os.makedirs(folder)
        with open(os.path.join(folder, 'settings.json'), 'w') as f:
            json.dump(data, f)
    except Exception as exc:          # noqa: BLE001
        print('[settings] save failed:', exc)


def judge_raw(peak, ring_ms, solid, cfg):
    """Same order as the rules in the ESP32 sketch. Returns (score?, verdict text)."""
    if not solid:
        return False, 'chatter, ignored'
    if not cfg['vib_filter']:
        return True, 'copper touch (vibration filter OFF)'
    if peak < cfg['good_min']:
        return False, 'SOFT, no score'
    if peak > cfg['good_max']:
        return False, 'TOO HARD, no score'
    if peak >= cfg['stick_min'] and ring_ms >= cfg['stick_ring']:
        return False, 'STICK CLASH, blocked'
    if cfg['helmet_min'] <= peak <= cfg['helmet_max'] and ring_ms >= cfg['helmet_ring']:
        return False, 'HELMET / rubber, blocked'
    return True, 'GOOD hit, SCORE'


# --------------------------------------------------------------------------- #
#  ANDROID PERMISSIONS / WIFI
# --------------------------------------------------------------------------- #

ANDROID_PERMISSION_NAMES = (
    'INTERNET',
    'ACCESS_NETWORK_STATE',
    'ACCESS_WIFI_STATE',
    'CHANGE_WIFI_STATE',
    'CHANGE_NETWORK_STATE',
    'WAKE_LOCK',
    'ACCESS_FINE_LOCATION',
    'ACCESS_COARSE_LOCATION',
    'NEARBY_WIFI_DEVICES',
)

_wifi_lock = None


def request_android_permissions(callback=None):
    if platform != 'android':
        return
    try:
        from android.permissions import request_permissions, Permission
        perms = []
        for name in ANDROID_PERMISSION_NAMES:
            perms.append(getattr(Permission, name, 'android.permission.' + name))
        request_permissions(perms, callback)
    except Exception as exc:          # noqa: BLE001
        print('[perm] request failed:', exc)


def acquire_wifi_lock():
    global _wifi_lock
    if platform != 'android' or _wifi_lock is not None:
        return
    try:
        from jnius import autoclass
        PythonActivity = autoclass('org.kivy.android.PythonActivity')
        Context = autoclass('android.content.Context')
        WifiManager = autoclass('android.net.wifi.WifiManager')
        wifi = PythonActivity.mActivity.getSystemService(Context.WIFI_SERVICE)
        _wifi_lock = wifi.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF,
                                         'silambam_wifi_lock')
        _wifi_lock.acquire()
    except Exception as exc:          # noqa: BLE001
        print('[wifi] lock failed:', exc)


def release_wifi_lock():
    global _wifi_lock
    try:
        if _wifi_lock is not None and _wifi_lock.isHeld():
            _wifi_lock.release()
    except Exception as exc:          # noqa: BLE001
        print('[wifi] release failed:', exc)
    _wifi_lock = None


# --------------------------------------------------------------------------- #
#  SOUND SYNTH
# --------------------------------------------------------------------------- #

def _write_wav(path, segments, sample_rate=22050):
    frames = bytearray()
    for freq, ms, vol in segments:
        n = max(1, int(sample_rate * ms / 1000.0))
        for i in range(n):
            if freq <= 0:
                frames += struct.pack('<h', 0)
                continue
            env = 1.0 - (i / float(n))
            env = env * env
            s = vol * env * math.sin(2.0 * math.pi * freq * (i / float(sample_rate)))
            frames += struct.pack('<h', int(max(-1.0, min(1.0, s)) * 32000))
    w = wave.open(path, 'wb')
    try:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(bytes(frames))
    finally:
        w.close()


SOUND_RECIPES = {
    'touch':   [(1180, 90, 0.55)],
    'penalty': [(320, 150, 0.55), (0, 40, 0), (240, 180, 0.55)],
    'timeup':  [(2200, 1600, 0.65)],
}


class Audio(object):
    def __init__(self, folder):
        self.sounds = {}
        try:
            if not os.path.isdir(folder):
                os.makedirs(folder)
            for name, recipe in SOUND_RECIPES.items():
                path = os.path.join(folder, name + '.wav')
                if not os.path.exists(path) or os.path.getsize(path) < 100:
                    _write_wav(path, recipe)
                snd = SoundLoader.load(path)
                if snd:
                    snd.volume = 1.0
                    self.sounds[name] = snd
        except Exception as exc:      # noqa: BLE001
            print('[audio] disabled:', exc)

    def play(self, name):
        snd = self.sounds.get(name)
        if not snd:
            return
        try:
            if snd.state == 'play':
                snd.stop()
            snd.play()
        except Exception as exc:      # noqa: BLE001
            print('[audio] play failed:', exc)


# --------------------------------------------------------------------------- #
#  ESP32 TCP SERVER
# --------------------------------------------------------------------------- #

VALID_COMMANDS = set()
for _p in ('A', 'B'):
    for _c in ('HIT', 'TOUCH', 'PENALTY', 'FOUL'):
        VALID_COMMANDS.add(_p + ':' + _c)


def zones_text(mask):
    zones = [str(i + 1) for i in range(5) if mask & (1 << i)]
    return ('touching zones ' + ','.join(zones)) if zones else 'released'


def _android_interface_ip():
    try:
        from jnius import autoclass
        NetworkInterface = autoclass('java.net.NetworkInterface')
        found = []
        nets = NetworkInterface.getNetworkInterfaces()
        while nets.hasMoreElements():
            ni = nets.nextElement()
            if ni.isLoopback() or not ni.isUp():
                continue
            name = ni.getName()
            addrs = ni.getInetAddresses()
            while addrs.hasMoreElements():
                addr = addrs.nextElement()
                host = addr.getHostAddress()
                if ':' in host or addr.isLoopbackAddress():
                    continue
                found.append((name, host))
        for prefix in ('wlan', 'swlan', 'ap', 'eth'):
            for name, host in found:
                if name.startswith(prefix):
                    return host
        if found:
            return found[0][1]
    except Exception as exc:          # noqa: BLE001
        print('[net] interface scan failed:', exc)
    return None


def get_local_ip():
    if platform == 'android':
        ip = _android_interface_ip()
        if ip:
            return ip
    for target in ('8.8.8.8', '10.255.255.255', '192.168.43.1'):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.4)
            s.connect((target, 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and ip != '0.0.0.0' and not ip.startswith('127.'):
                return ip
        except Exception:             # noqa: BLE001
            pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith('127.'):
            return ip
    except Exception:                 # noqa: BLE001
        pass
    return '0.0.0.0'


class HitServer(threading.Thread):
    """Accepts ESP32 clients, pushes commands into a queue, keeps a log for the LOG screen.
    NOTE: names avoid '_stop' and '_handle' (clash with threading.Thread internals)."""

    def __init__(self, out_queue, port=TCP_PORT):
        threading.Thread.__init__(self)
        self.daemon = True
        self.q = out_queue
        self.port = port
        self.status = 'starting'
        self.clients = 0
        self.rx_hit = 0
        self.rx_raw = 0
        self.zone_mask = {'A': 0, 'B': 0}     # live copper state per player
        self.rx_ping = 0
        self.rx_bad = 0
        self.last_bad = ''
        self._srv = None
        self._stop_evt = threading.Event()
        self._log_lines = collections.deque(maxlen=400)
        self._log_lock = threading.Lock()

    # ---- log shared with the LOG screen ----
    def log(self, msg):
        with self._log_lock:
            self._log_lines.append('%s  %s' % (time.strftime('%H:%M:%S'), msg))

    def log_snapshot(self):
        with self._log_lock:
            return list(self._log_lines)

    def clear_log(self):
        with self._log_lock:
            self._log_lines.clear()

    # ---- server ----
    def run(self):
        srv = None
        for attempt in range(10):
            try:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(('0.0.0.0', self.port))
                srv.listen(8)
                srv.settimeout(1.0)
                self._srv = srv
                self.status = 'listening'
                self.log('server listening on port %d' % self.port)
                break
            except Exception as exc:  # noqa: BLE001
                self.status = 'error: %s' % exc
                try:
                    if srv:
                        srv.close()
                except Exception:     # noqa: BLE001
                    pass
                srv = None
                if self._stop_evt.wait(2.0):
                    return
        if srv is None:
            return

        while not self._stop_evt.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._client_loop, args=(conn, addr))
            t.daemon = True
            t.start()
        try:
            srv.close()
        except Exception:             # noqa: BLE001
            pass

    def _client_loop(self, conn, addr):
        self.clients += 1
        self.log('ESP32 connected from %s' % addr[0])
        buf = b''
        try:
            conn.settimeout(30.0)
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except Exception:         # noqa: BLE001
                pass
            while not self._stop_evt.is_set():
                try:
                    data = conn.recv(256)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf += data.replace(b'\r', b'\n')
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    self._handle_line(conn, line)
                if len(buf) > 40:
                    buf = b''
                elif buf and self._is_complete(buf):
                    self._handle_line(conn, buf)
                    buf = b''
        finally:
            self.clients = max(0, self.clients - 1)
            self.log('ESP32 disconnected (%s)' % addr[0])
            try:
                conn.close()
            except Exception:         # noqa: BLE001
                pass

    @staticmethod
    def _is_complete(raw):
        try:
            text = raw.decode('utf-8', 'ignore').strip().upper()
        except Exception:             # noqa: BLE001
            return False
        return text in VALID_COMMANDS or text == 'PING'

    def _handle_line(self, conn, raw):
        try:
            text = raw.decode('utf-8', 'ignore').strip().upper()
        except Exception:             # noqa: BLE001
            return
        if not text:
            return

        if text == 'PING':
            self.rx_ping += 1
            try:
                conn.sendall(b'PONG\n')
            except Exception:         # noqa: BLE001
                pass
            return

        parts = text.split()
        if len(parts) == 4 and parts[0] in ('A:RAW', 'B:RAW'):
            try:
                peak = int(parts[1])
                ring = int(parts[2])
                solid = parts[3] == '1'
            except ValueError:
                self.rx_bad += 1
                self.last_bad = text
                self.log('BAD line: %s' % text)
                return
            self.rx_raw += 1
            self.q.put(('RAW', parts[0][0], peak, ring, solid))
            return

        if len(parts) == 2 and parts[0] in ('A:MASK', 'B:MASK'):
            try:
                mask = int(parts[1])
            except ValueError:
                return
            key = parts[0][0]
            if mask != self.zone_mask[key]:
                self.zone_mask[key] = mask
                self.log('%s copper: %s' % (key, zones_text(mask)))
            return

        if text in VALID_COMMANDS:
            self.rx_hit += 1
            self.q.put(text)
            self.log('RX %s' % text)
            return

        self.rx_bad += 1
        self.last_bad = text
        self.log('BAD line: %s' % text)

    def stop(self):
        self._stop_evt.set()
        try:
            if self._srv:
                self._srv.close()
        except Exception:             # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
#  AUTO DISCOVERY (UDP): ESP32 shouts SILAMBAM_HELLO, the app answers SILAMBAM_APP
# --------------------------------------------------------------------------- #

DISCOVERY_PORT = 5006
DISCOVERY_REQ = b'SILAMBAM_HELLO'
DISCOVERY_ANS = b'SILAMBAM_APP'


class DiscoveryResponder(threading.Thread):
    """Answers the ESP32 broadcast so the ESP32 learns this phone's IP by itself."""

    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self._stop_evt = threading.Event()
        self.answered = 0

    def run(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('', DISCOVERY_PORT))
            s.settimeout(1.0)
        except Exception as exc:          # noqa: BLE001
            print('[discover] bind failed:', exc)
            return
        while not self._stop_evt.is_set():
            try:
                data, addr = s.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip().startswith(DISCOVERY_REQ):
                try:
                    s.sendto(DISCOVERY_ANS, addr)
                    self.answered += 1
                except OSError:
                    pass
        try:
            s.close()
        except Exception:                 # noqa: BLE001
            pass

    def stop(self):
        self._stop_evt.set()


# --------------------------------------------------------------------------- #
#  SMALL UI HELPERS
# --------------------------------------------------------------------------- #

class Card(BoxLayout):
    def __init__(self, bg=CARD_BG, radius=18, **kw):
        BoxLayout.__init__(self, **kw)
        self.base_bg = bg
        with self.canvas.before:
            self._col = Color(*bg)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(radius)])
        self.bind(pos=self._sync, size=self._sync)

    def _sync(self, *_a):
        self._rect.pos = self.pos
        self._rect.size = self.size

    def flash(self, rgba, back=None):
        Animation.cancel_all(self._col)
        self._col.rgba = rgba
        Animation(rgba=(back or self.base_bg), duration=0.28).start(self._col)


def make_button(text, bg, on_press, font_size=16, bold=True, color=WHITE):
    btn = Button(
        text=text,
        background_normal='',
        background_down='',
        background_color=bg,
        color=color,
        bold=bold,
        font_size=sp(font_size),
    )
    btn.bind(on_release=lambda *_a: on_press())
    return btn


def make_label(text, size, color=WHITE, bold=False, halign='center'):
    lbl = Label(text=text, font_size=sp(size), color=color, bold=bold,
                halign=halign, valign='middle')
    lbl.bind(size=lambda inst, val: setattr(inst, 'text_size', val))
    return lbl


def popup(message, sub='', button_text=None, on_close=None,
          accent=GOLD, sub_size=17, sub_color=DIM, sub_bold=False,
          size_hint=(0.72, 0.64)):
    view = ModalView(size_hint=size_hint, auto_dismiss=False,
                     background_color=(0, 0, 0, 0.75))
    card = Card(bg=PANEL_BG, orientation='vertical', padding=dp(18), spacing=dp(10))
    card.add_widget(make_label(message, 28, accent, bold=True))
    if sub:
        card.add_widget(make_label(sub, sub_size, sub_color, bold=sub_bold))

    fired = {'done': False}

    def close(*_a):
        if fired['done']:
            return
        fired['done'] = True
        view.dismiss()
        if on_close:
            # run after this touch finishes, so the tap cannot leak into the screen below
            Clock.schedule_once(lambda *_b: on_close(), 0)

    if button_text:
        row = BoxLayout(size_hint_y=None, height=dp(52), padding=[dp(40), 0])
        row.add_widget(make_button(button_text, GREEN, close, font_size=20))
        card.add_widget(row)
    view.add_widget(card)
    view.open()
    return view


# --------------------------------------------------------------------------- #
#  PLAYER PANEL
# --------------------------------------------------------------------------- #

class PlayerPanel(Card):

    def __init__(self, key, name, accent, soft, **kw):
        Card.__init__(self, bg=PANEL_BG, orientation='vertical',
                      padding=dp(10), spacing=dp(6), **kw)
        self.key = key
        self.accent = accent
        self.soft = soft

        tag = Card(bg=accent, radius=10, size_hint_y=None, height=dp(34))
        tag.add_widget(make_label('%s  %s' % (key, name), 18, WHITE, bold=True))
        self.add_widget(tag)

        self.score_lbl = make_label('0', 110, WHITE, bold=True)
        self.add_widget(self.score_lbl)

        self.pen_lbl = make_label('PENALTY  0', 16, DIM)
        self.pen_lbl.size_hint_y = None
        self.pen_lbl.height = dp(26)
        self.add_widget(self.pen_lbl)

        btns = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(8))
        self.touch_btn = make_button('TOUCH +1', accent,
                                     lambda: self.app.add_hit(self.key, manual=True))
        self.penalty_btn = make_button('PENALTY -1', GREY,
                                       lambda: self.app.add_penalty(self.key, manual=True))
        btns.add_widget(self.touch_btn)
        btns.add_widget(self.penalty_btn)
        self.add_widget(btns)

    @property
    def app(self):
        return App.get_running_app()

    def update(self, score, penalties):
        self.score_lbl.text = str(score)
        self.pen_lbl.text = 'PENALTY  %d' % penalties

    def set_locked(self, locked):
        for btn in (self.touch_btn, self.penalty_btn):
            btn.disabled = locked
            btn.opacity = 0.35 if locked else 1

    def on_touch_down(self, touch):
        if Card.on_touch_down(self, touch):
            return True
        if self.collide_point(*touch.pos):
            self.app.on_panel_tap(self.key)
            return True
        return False


# --------------------------------------------------------------------------- #
#  ROOT LAYOUT
# --------------------------------------------------------------------------- #

class RootLayout(FloatLayout):
    def on_touch_down(self, touch):
        if FloatLayout.on_touch_down(self, touch):
            return True
        App.get_running_app().on_background_tap()
        return True


# --------------------------------------------------------------------------- #
#  APP
# --------------------------------------------------------------------------- #

class SilambamApp(App):

    title = 'Silambam Scoreboard'

    # ---------------- build ----------------

    def build(self):
        Window.clearcolor = BG
        if platform not in ('android', 'ios'):
            Window.size = (1024, 576)
        try:
            Window.allow_screensaver = False
        except Exception:             # noqa: BLE001
            pass

        self.cfg = load_settings(self.user_data_dir)
        self.state = IDLE
        self.round_no = 1
        self.score = {'A': 0, 'B': 0}
        self.penalties = {'A': 0, 'B': 0}
        self.round_wins = {'A': 0, 'B': 0}
        self.round_history = []
        self._last_score_time = {'A': 0.0, 'B': 0.0}
        self._pause_view = None
        self._match_started_once = False
        self._ui_block_until = 0.0
        self.remaining = float(self._round_duration())

        self.audio = Audio(self.user_data_dir)

        self.cmd_queue = queue.Queue()
        self.server = HitServer(self.cmd_queue, TCP_PORT)
        self.server.start()
        self.discovery = DiscoveryResponder()
        self.discovery.start()

        root = RootLayout()
        body = BoxLayout(orientation='horizontal', spacing=dp(10),
                         padding=dp(10), size_hint=(1, 1))

        self.panel_a = PlayerPanel('A', 'PLAYER A', RED, RED_SOFT, size_hint_x=0.34)
        self.panel_b = PlayerPanel('B', 'PLAYER B', BLUE, BLUE_SOFT, size_hint_x=0.34)
        body.add_widget(self.panel_a)
        body.add_widget(self._build_center())
        body.add_widget(self.panel_b)

        root.add_widget(body)
        self._refresh()

        Clock.schedule_interval(self._tick, 1 / 30.0)
        Clock.schedule_interval(self._drain_queue, 1 / 30.0)
        Clock.schedule_interval(self._net_status, 1.0)
        return root

    def on_start(self):
        request_android_permissions(self._on_permissions_result)
        acquire_wifi_lock()

    def _on_permissions_result(self, permissions, results):
        acquire_wifi_lock()

    def _build_center(self):
        col = Card(bg=PANEL_BG, orientation='vertical', padding=dp(10),
                   spacing=dp(4), size_hint_x=0.32)

        # top row: round name + LOG + SETTINGS
        top = BoxLayout(size_hint_y=None, height=dp(34), spacing=dp(6))
        self.round_lbl = make_label('ROUND 1', 17, GOLD, bold=True)
        self.round_lbl.shorten = True
        top.add_widget(self.round_lbl)
        log_btn = make_button('MONITOR', CARD_BG, self.open_monitor, font_size=11)
        log_btn.size_hint_x = None
        log_btn.width = dp(84)
        top.add_widget(log_btn)
        gear = make_button('SETTINGS', CARD_BG, self.open_settings, font_size=12)
        gear.size_hint_x = None
        gear.width = dp(96)
        top.add_widget(gear)
        col.add_widget(top)

        # clock: fixed-height box, label centred inside it
        time_box = BoxLayout(size_hint_y=None, height=dp(84))
        self.time_lbl = make_label('01:00', 58, WHITE, bold=True)
        time_box.add_widget(self.time_lbl)
        col.add_widget(time_box)

        self.state_lbl = make_label('PRESS START', 14, DIM)
        self.state_lbl.shorten = True
        self.state_lbl.size_hint_y = None
        self.state_lbl.height = dp(22)
        col.add_widget(self.state_lbl)

        self.history_lbl = make_label('', 12, DIM)
        self.history_lbl.size_hint_y = None
        self.history_lbl.height = dp(18)
        col.add_widget(self.history_lbl)

        col.add_widget(Widget(size_hint_y=1))

        self.start_btn = make_button('START', GREEN, self.on_start_button, font_size=22)
        self.start_btn.size_hint_y = None
        self.start_btn.height = dp(48)
        col.add_widget(self.start_btn)

        row = BoxLayout(size_hint_y=None, height=dp(38), spacing=dp(8))
        self.end_round_btn = make_button('End Round', GREY, self.end_round_manual, font_size=15)
        self.new_match_btn = make_button('NEW MATCH', CARD_BG, self.confirm_new_match, font_size=15)
        row.add_widget(self.end_round_btn)
        row.add_widget(self.new_match_btn)
        col.add_widget(row)

        self.net_lbl = make_label('ESP32 server starting...', 12, DIM)
        self.net_lbl.size_hint_y = None
        self.net_lbl.height = dp(16)
        self.net_lbl.shorten = True
        col.add_widget(self.net_lbl)

        self.rx_lbl = make_label('RX: none yet', 12, GOLD)
        self.rx_lbl.size_hint_y = None
        self.rx_lbl.height = dp(16)
        self.rx_lbl.shorten = True
        col.add_widget(self.rx_lbl)
        return col

    # ---------------- round helpers ----------------

    @property
    def is_extra_round(self):
        return self.round_no == EXTRA_ROUND_NO

    @property
    def is_sudden_death(self):
        return self.round_no == SUDDEN_DEATH_ROUND_NO

    def _round_duration(self):
        if self.round_no in (EXTRA_ROUND_NO, SUDDEN_DEATH_ROUND_NO):
            return float(TIEBREAK_SECONDS)
        return float(self.cfg['round_seconds'])

    def _history_text(self):
        lines = []
        total_a = total_b = 0
        for h in self.round_history:
            label = 'EXTRA ROUND' if h['round'] == EXTRA_ROUND_NO else 'ROUND %d' % h['round']
            lines.append('%s   RED %d - %d BLUE' % (label, h['a'], h['b']))
            total_a += h['a']
            total_b += h['b']
        if len(self.round_history) > 1:
            lines.append('')
            lines.append('TOTAL POINTS   RED %d - %d BLUE' % (total_a, total_b))
        return '\n'.join(lines)

    def _refresh_history_strip(self):
        bits = []
        for h in self.round_history:
            tag = 'E' if h['round'] == EXTRA_ROUND_NO else ('R%d' % h['round'])
            bits.append('%s: %d-%d' % (tag, h['a'], h['b']))
        self.history_lbl.text = '   '.join(bits)

    # ---------------- sudden death ----------------

    def _check_sudden_death_result(self):
        if self.is_sudden_death and self.state == RUNNING and self.score['A'] != self.score['B']:
            winner = 'A' if self.score['A'] > self.score['B'] else 'B'
            self._sudden_death_win(winner)

    def _sudden_death_win(self, key, reason='SUDDEN DEATH - first point wins!'):
        self.round_wins[key] += 1
        self.state = FINISHED
        self._refresh()
        label = '%s WINS THE MATCH' % COLOR_NAME[key]
        accent = RED if key == 'A' else BLUE
        body = self._history_text()
        body = (body + '\n\n' + reason) if body else reason
        popup(label, body, button_text='CLOSE', accent=accent,
              sub_size=17, sub_color=WHITE, sub_bold=True)

    def _sudden_death_timeout(self):
        self.state = BREAK
        self.audio.play('timeup')
        self._refresh()
        self._coin_toss()

    def _coin_toss(self):
        view = ModalView(size_hint=(0.64, 0.56), auto_dismiss=False,
                         background_color=(0, 0, 0, 0.75))
        card = Card(bg=PANEL_BG, orientation='vertical', padding=dp(18), spacing=dp(14))
        card.add_widget(make_label('TIME UP - SCORES LEVEL', 22, GOLD, bold=True))
        card.add_widget(make_label('Coin toss - tap the winner', 16, DIM))

        row = BoxLayout(size_hint_y=None, height=dp(64), spacing=dp(12))

        def choose(key):
            view.dismiss()
            Clock.schedule_once(
                lambda *_b: self._sudden_death_win(key, reason='Decided by coin toss'), 0)

        row.add_widget(make_button('PLAYER A', RED, lambda: choose('A'), font_size=20))
        row.add_widget(make_button('PLAYER B', BLUE, lambda: choose('B'), font_size=20))
        card.add_widget(row)
        view.add_widget(card)
        view.open()

    # ---------------- scoring ----------------

    def add_hit(self, key, manual=False):
        if self.state != RUNNING:
            self._blip('Timer is not running')
            return False
        if manual and self.is_sudden_death:
            self._blip('SUDDEN DEATH - sensor scoring only')
            return False
        now = time.time()
        if now - self._last_score_time.get(key, 0.0) < DEBOUNCE_SECONDS:
            return False
        self._last_score_time[key] = now
        self.score[key] += 1
        self.audio.play('touch')
        self._flash(key)
        self._refresh()
        self._check_sudden_death_result()
        return True

    def add_penalty(self, key, manual=False):
        if self.state != RUNNING:
            self._blip('Timer is not running')
            return False
        if manual and self.is_sudden_death:
            self._blip('SUDDEN DEATH - sensor scoring only')
            return False
        now = time.time()
        if now - self._last_score_time.get(key, 0.0) < DEBOUNCE_SECONDS:
            return False
        self._last_score_time[key] = now
        self.penalties[key] += 1
        self.score[key] -= 1
        if PENALTY_FLOOR_ZERO and self.score[key] < 0:
            self.score[key] = 0
        self.audio.play('penalty')
        self._flash(key, penalty=True)
        self._refresh()
        self._check_sudden_death_result()
        return True

    def _flash(self, key, penalty=False):
        panel = self.panel_a if key == 'A' else self.panel_b
        panel.flash(GREY if penalty else panel.soft)

    def _blip(self, msg):
        self.state_lbl.text = msg
        Clock.unschedule(self._restore_state_label)
        Clock.schedule_once(self._restore_state_label, 1.2)

    def _restore_state_label(self, *_a):
        self._refresh()

    # ---------------- touches ----------------

    def on_panel_tap(self, key):
        if self.state == RUNNING:
            self.add_hit(key, manual=True)

    def on_background_tap(self):
        if self.state == RUNNING:
            self.pause()
        elif self.state == PAUSED:
            self.resume()

    # ---------------- match flow ----------------

    def on_start_button(self):
        now = time.time()
        if now < self._ui_block_until:
            return                    # double tap guard
        self._ui_block_until = now + UI_BLOCK_SECONDS

        if self.state == IDLE:
            if self.round_no == 1 and not self._match_started_once:
                self._show_first_start_popup()
            else:
                self.start_round()
        elif self.state == RUNNING:
            self.pause()
        elif self.state == PAUSED:
            self.resume()
        elif self.state == FINISHED:
            self.confirm_new_match()

    def _show_first_start_popup(self):
        def begin():
            self._match_started_once = True
            self._ui_block_until = time.time() + UI_BLOCK_SECONDS
            self.start_round()

        popup('SILAMBAM MATCH', 'Round 1 of %d  -  tap START to begin' % ROUNDS_PER_MATCH,
              button_text='START', on_close=begin, accent=GREEN,
              sub_size=16, sub_color=DIM, size_hint=(0.66, 0.5))

    def start_round(self):
        self.remaining = self._round_duration()
        self.state = RUNNING
        self._refresh()

    def pause(self):
        if self.state != RUNNING:
            return
        self.state = PAUSED
        self._refresh()
        self._pause_view = popup('PAUSED',
                                 'Round %d  -  %s' % (self.round_no, self._clock_text()),
                                 button_text='RESUME',
                                 on_close=self._resume_from_popup)

    def _resume_from_popup(self):
        self._pause_view = None
        if self.state == PAUSED:
            self.state = RUNNING
            self._refresh()

    def resume(self):
        if self.state != PAUSED:
            return
        if self._pause_view:
            view, self._pause_view = self._pause_view, None
            view.dismiss()
        self.state = RUNNING
        self._refresh()

    def end_round_manual(self):
        if self.state in (RUNNING, PAUSED):
            if self._pause_view:
                self._pause_view.dismiss()
                self._pause_view = None
            self._end_round()

    def _end_round(self):
        if self.is_sudden_death:
            self._sudden_death_timeout()
            return

        self.state = BREAK
        self.remaining = 0.0
        self.audio.play('timeup')
        self._refresh()

        a, b = self.score['A'], self.score['B']
        self.round_history.append({'round': self.round_no, 'a': a, 'b': b})
        self._refresh_history_strip()

        if self.round_no <= ROUNDS_PER_MATCH:
            round_winner = 'A' if a > b else ('B' if b > a else None)
            if round_winner:
                self.round_wins[round_winner] += 1

            if self.round_no < ROUNDS_PER_MATCH:
                popup('ROUND %d OVER' % self.round_no, self._history_text(),
                      button_text='NEXT ROUND', on_close=self._prepare_round,
                      accent=GOLD, sub_size=17, sub_color=WHITE, sub_bold=True)
                return

            if self.round_wins['A'] == self.round_wins['B']:
                popup('ROUND %d OVER' % self.round_no,
                      self._history_text() + '\n\nROUNDS LEVEL - EXTRA ROUND NEXT',
                      button_text='NEXT ROUND', on_close=self._prepare_round,
                      accent=GOLD, sub_size=17, sub_color=WHITE, sub_bold=True)
            else:
                self._finish()
            return

        if a != b:
            winner = 'A' if a > b else 'B'
            self.round_wins[winner] += 1
            self._finish()
        else:
            popup('EXTRA ROUND TIED',
                  self._history_text() + '\n\nSUDDEN DEATH NEXT - first point wins',
                  button_text='NEXT ROUND', on_close=self._prepare_round,
                  accent=GOLD, sub_size=17, sub_color=WHITE, sub_bold=True)

    def _prepare_round(self):
        self.round_no += 1
        self.score = {'A': 0, 'B': 0}
        self.penalties = {'A': 0, 'B': 0}
        self.state = IDLE
        self.remaining = self._round_duration()
        self._refresh()

    def _finish(self):
        self.state = FINISHED
        aw, bw = self.round_wins['A'], self.round_wins['B']
        if aw > bw:
            winner, accent = 'RED WINS THE MATCH', RED
        elif bw > aw:
            winner, accent = 'BLUE WINS THE MATCH', BLUE
        else:
            winner, accent = 'MATCH DRAWN', GOLD
        self._refresh()
        body = self._history_text() + '\n\nROUNDS WON   RED %d - %d BLUE' % (aw, bw)
        popup(winner, body, button_text='CLOSE', accent=accent,
              sub_size=17, sub_color=WHITE, sub_bold=True)

    def confirm_new_match(self):
        if self.state in (RUNNING, PAUSED):
            if self._pause_view:
                self._pause_view.dismiss()
                self._pause_view = None
            self.state = PAUSED
            self._refresh()
        popup('START A NEW MATCH?', 'Scores and rounds will be cleared',
              button_text='YES, RESET', on_close=self.new_match)

    def new_match(self):
        if self._pause_view:
            self._pause_view.dismiss()
            self._pause_view = None
        self.state = IDLE
        self.round_no = 1
        self.score = {'A': 0, 'B': 0}
        self.penalties = {'A': 0, 'B': 0}
        self.round_wins = {'A': 0, 'B': 0}
        self.round_history = []
        self._match_started_once = False
        self.remaining = self._round_duration()
        self._refresh_history_strip()
        self._refresh()

    # ---------------- clock ----------------

    def _tick(self, dt):
        if self.state != RUNNING:
            return
        self.remaining -= dt
        if self.remaining <= 0:
            self.remaining = 0.0
            if self.is_sudden_death:
                self._sudden_death_timeout()
            else:
                self._end_round()
            return
        self.time_lbl.text = self._clock_text()

    def _clock_text(self):
        total = int(math.ceil(self.remaining))
        return '%02d:%02d' % (total // 60, total % 60)

    # ---------------- ESP32 queue ----------------

    def _drain_queue(self, _dt):
        handled = 0
        while handled < 20:
            try:
                item = self.cmd_queue.get_nowait()
            except queue.Empty:
                return
            handled += 1

            if isinstance(item, tuple):
                _tag, key, peak, ring, solid = item
                self._handle_raw(key, peak, ring, solid)
                continue

            # old firmware: score already decided on the ESP32
            cmd = item
            key, _, action = cmd.partition(':')
            before = (self.score[key], self.penalties[key])
            if action in ('HIT', 'TOUCH'):
                self.add_hit(key)
            elif action in ('PENALTY', 'FOUL'):
                self.add_penalty(key)
            changed = (self.score[key], self.penalties[key]) != before
            result = 'COUNTED' if changed else 'NOT counted (state=%s)' % self.state
            self.server.log('%s -> %s' % (cmd, result))
            self.rx_lbl.text = 'RX %s  %s' % (cmd, result)

    def _handle_raw(self, key, peak, ring, solid):
        """ESP32 sent the raw touch numbers. The app decides with its own settings."""
        should_score, verdict = judge_raw(peak, ring, solid, self.cfg)
        detail = '%s:RAW peak=%d ring=%dms solid=%d -> %s' % (
            key, peak, ring, 1 if solid else 0, verdict)

        if not should_score:
            self.server.log(detail)
            self.rx_lbl.text = 'RX %s  %s' % (key, verdict)
            return

        counted = self.add_hit(key)
        if counted:
            result = 'COUNTED'
        elif self.state != RUNNING:
            result = 'NOT counted (state=%s)' % self.state
        else:
            result = 'NOT counted (debounce)'
        self.server.log('%s | %s' % (detail, result))
        self.rx_lbl.text = 'RX %s  %s' % (key, result)

    def _net_status(self, _dt):
        s = self.server
        if s.status == 'listening':
            txt = '%s:%d  C:%d P:%d R:%d H:%d' % (
                get_local_ip(), TCP_PORT, s.clients, s.rx_ping, s.rx_raw, s.rx_hit)
            if s.rx_bad:
                txt += ' B:%d' % s.rx_bad
            self.net_lbl.text = txt
            self.net_lbl.color = GREEN if s.clients else DIM
        else:
            self.net_lbl.text = 'ESP32 %s' % s.status
            self.net_lbl.color = GOLD

    # ---------------- LOG screen ----------------

    def open_monitor(self):
        view = ModalView(size_hint=(0.92, 0.88), auto_dismiss=False,
                         background_color=(0, 0, 0, 0.75))
        card = Card(bg=PANEL_BG, orientation='vertical', padding=dp(12), spacing=dp(8))
        card.add_widget(make_label('SERIAL MONITOR  (live, newest at bottom)', 17, GOLD, bold=True))
        status = make_label('', 15, WHITE, bold=True)
        status.size_hint_y = None
        status.height = dp(30)
        card.add_widget(status)

        scroll = ScrollView(do_scroll_x=False)
        text = Label(text='', font_size=sp(13), color=WHITE, halign='left',
                     valign='top', size_hint_y=None, markup=False)
        text.bind(width=lambda inst, w: setattr(inst, 'text_size', (w, None)))
        text.bind(texture_size=lambda inst, ts: setattr(inst, 'height', ts[1]))
        scroll.add_widget(text)
        card.add_widget(scroll)

        state = {'ev': None}

        def refresh(*_a):
            lines = self.server.log_snapshot()
            s = self.server
            status.text = 'A: %s    B: %s' % (zones_text(s.zone_mask['A']),
                                             zones_text(s.zone_mask['B']))
            text.text = '\n'.join(lines) if lines else (
                'no events yet - start the ESP32 and touch the copper')
            scroll.scroll_y = 0

        def clear():
            self.server.clear_log()
            refresh()

        def close():
            if state['ev'] is not None:
                state['ev'].cancel()
            view.dismiss()

        row = BoxLayout(size_hint_y=None, height=dp(50), spacing=dp(10))
        row.add_widget(make_button('CLEAR', GREY, clear, font_size=15))
        row.add_widget(make_button('CLOSE', GREEN, close, font_size=17))
        card.add_widget(row)

        view.add_widget(card)
        view.open()
        refresh()
        state['ev'] = Clock.schedule_interval(refresh, 0.5)

    # ---------------- SETTINGS screen ----------------

    def _apply_round_seconds(self):
        if self.state in (IDLE, FINISHED) or self.remaining > self._round_duration():
            self.remaining = self._round_duration()
        self._refresh()

    def open_settings(self):
        was_running = self.state == RUNNING
        if was_running:
            self.state = PAUSED
            self._refresh()

        view = ModalView(size_hint=(0.9, 0.9), auto_dismiss=False,
                         background_color=(0, 0, 0, 0.75))
        card = Card(bg=PANEL_BG, orientation='vertical', padding=dp(14), spacing=dp(6))
        card.add_widget(make_label('SETTINGS  (saved automatically)', 19, GOLD, bold=True))

        scroll = ScrollView(do_scroll_x=False)
        body = BoxLayout(orientation='vertical', size_hint_y=None, spacing=dp(6))
        body.bind(minimum_height=body.setter('height'))
        value_labels = {}

        def bump(key, step, lo, hi, sign):
            v = max(lo, min(hi, self.cfg[key] + sign * step))
            self.cfg[key] = v
            value_labels[key].text = str(v)
            save_settings(self.user_data_dir, self.cfg)
            if key == 'round_seconds':
                self._apply_round_seconds()

        for key, label, step, lo, hi in SETTING_SPECS:
            row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(6))
            row.add_widget(make_label(label, 13, WHITE, halign='left'))

            minus = make_button('-', CARD_BG,
                                lambda k=key, s=step, l=lo, h=hi: bump(k, s, l, h, -1),
                                font_size=20)
            minus.size_hint_x = None
            minus.width = dp(56)

            val = make_label(str(self.cfg[key]), 18, GOLD, bold=True)
            val.size_hint_x = None
            val.width = dp(72)
            value_labels[key] = val

            plus = make_button('+', CARD_BG,
                               lambda k=key, s=step, l=lo, h=hi: bump(k, s, l, h, 1),
                               font_size=20)
            plus.size_hint_x = None
            plus.width = dp(56)

            row.add_widget(minus)
            row.add_widget(val)
            row.add_widget(plus)
            body.add_widget(row)

        scroll.add_widget(body)
        card.add_widget(scroll)

        def reset():
            self.cfg.update(DEFAULT_SETTINGS)
            for k, lbl in value_labels.items():
                lbl.text = str(self.cfg[k])
            save_settings(self.user_data_dir, self.cfg)
            self._apply_round_seconds()

        def close():
            view.dismiss()
            if was_running:
                self.state = RUNNING
                self._refresh()

        bottom = BoxLayout(size_hint_y=None, height=dp(50), spacing=dp(10))
        bottom.add_widget(make_button('RESET DEFAULTS', GREY, reset, font_size=15))
        bottom.add_widget(make_button('CLOSE', GREEN, close, font_size=17))
        card.add_widget(bottom)

        view.add_widget(card)
        view.open()

    # ---------------- rendering ----------------

    def _refresh(self, *_a):
        self.panel_a.update(self.score['A'], self.penalties['A'])
        self.panel_b.update(self.score['B'], self.penalties['B'])
        manual_locked = (self.state != RUNNING) or self.is_sudden_death
        self.panel_a.set_locked(manual_locked)
        self.panel_b.set_locked(manual_locked)

        if self.round_no <= ROUNDS_PER_MATCH:
            self.round_lbl.text = 'ROUND %d' % self.round_no
        elif self.is_extra_round:
            self.round_lbl.text = 'EXTRA ROUND'
        else:
            self.round_lbl.text = 'SUDDEN DEATH'

        self.time_lbl.text = self._clock_text()

        if self.state == IDLE:
            self.start_btn.text = 'START'
            self.start_btn.background_color = GREEN
            if self.is_extra_round:
                self.state_lbl.text = 'EXTRA ROUND (%ds) - PRESS START' % TIEBREAK_SECONDS
            elif self.is_sudden_death:
                self.state_lbl.text = 'SUDDEN DEATH (%ds) - SENSOR ONLY' % TIEBREAK_SECONDS
            else:
                self.state_lbl.text = 'PRESS START'
            self.time_lbl.color = WHITE
        elif self.state == RUNNING:
            self.start_btn.text = 'PAUSE'
            self.start_btn.background_color = GOLD
            if self.is_sudden_death:
                self.state_lbl.text = 'SUDDEN DEATH - SENSOR SCORING ONLY'
            elif self.is_extra_round:
                self.state_lbl.text = 'EXTRA ROUND - LIVE'
            else:
                self.state_lbl.text = 'LIVE  -  tap a player box to score'
            self.time_lbl.color = GREEN if self.remaining > 10 else RED
        elif self.state == PAUSED:
            self.start_btn.text = 'RESUME'
            self.start_btn.background_color = GREEN
            self.state_lbl.text = 'PAUSED  -  scoring locked'
            self.time_lbl.color = GOLD
        elif self.state == BREAK:
            self.start_btn.text = 'PLEASE WAIT'
            self.start_btn.background_color = GREY
            self.state_lbl.text = 'ROUND OVER'
            self.time_lbl.color = GOLD
        else:
            self.start_btn.text = 'NEW MATCH'
            self.start_btn.background_color = GREEN
            self.state_lbl.text = 'MATCH FINISHED'
            self.time_lbl.color = DIM

    # ---------------- lifecycle ----------------

    def on_pause(self):
        if self.state == RUNNING:
            self.state = PAUSED
            self._refresh()
        return True

    def on_resume(self):
        acquire_wifi_lock()
        return True

    def on_stop(self):
        release_wifi_lock()
        try:
            self.server.stop()
        except Exception:             # noqa: BLE001
            pass
        try:
            self.discovery.stop()
        except Exception:             # noqa: BLE001
            pass


if __name__ == '__main__':
    SilambamApp().run()
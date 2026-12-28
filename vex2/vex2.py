#!/usr/bin/env python3

from collections import deque
import glob
import json
import math
import os
import random
import select
import serial
import struct
import sys
import time
import uuid
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
REPO_ROOT = BASE.parent
for _p in (str(REPO_ROOT), str(BASE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PIL import Image, ImageDraw, ImageFont
from vex2_display_astromech_approved import show

# Home Assistant observations read only the local monitoring snapshot.
from ha_awareness import (
    load_status as ha_load_status,
    monitor_changes as ha_monitor_changes,
    get_pending_event as ha_get_pending_event,
    get_observation as ha_get_observation,
)

# VEX 3.0 shared state bus and read-only personality bridge
from vex3.personality_bridge import (
    PersonalityBridge,
    SLEEP_MESSAGE,
    derive_mood,
    sarcasm_tier,
)
from vex3.state_bus import (
    MAX_EVENTS,
    StateBus,
    make_event,
    resolve_effective_control,
    utcnow_iso,
)

# ------------------------------------------
# VEX 2.0 / 3.0 CORE - TOUCHSCREEN, MOTION, SLEEP & SHARED STATE
# ------------------------------------------

W, H = 480, 320
FRAME_DELAY = 0.125
# ESP32 motion detector
MOTION_PORT = "/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0"
MOTION_BAUD = 115200
MOTION_DISPLAY_SECONDS = 8
MOTION_COOLDOWN_SECONDS = 30  # Minimum time between accepted motion reactions
MOTION_RETRY_SECONDS = 10
MOTION_MAX_BUFFER = 4096

# Home Assistant commentary should complement, not dominate, Vex's personality.
HA_OBSERVATION_CHANCE = 0.15
HA_COMMENT_COOLDOWN = 300  # At least five minutes between HA remarks.
HA_CHANGE_CHECK_INTERVAL = 60
HA_RECENT_LIMIT = 4

# Shared state publication & restraining bolt reaction timing
STATE_PUBLISH_INTERVAL = 1.0
STATE_MIN_PUBLISH_GAP = 0.1
STATE_ERROR_LOG_INTERVAL = 30.0
BOLT_REACTION_SECONDS = 6.0
BOLT_PROBE_INTERVAL = (18.0, 42.0)

RED = "#FF0000"
AMBER = "#FFAA20"
CYAN = "#45C7D8"

DATA_FILE = REPO_ROOT / "data/messages_m0_4.json"

FONT_DIR = "/usr/share/fonts/truetype/dejavu/"
TITLE_FONT = ImageFont.truetype(
    FONT_DIR + "DejaVuSans-Bold.ttf", 22
)
SMALL_FONT = ImageFont.truetype(
    FONT_DIR + "DejaVuSans-Bold.ttf", 14
)

# Overnight: midnight to 7 AM, Eastern
NIGHT_START = 0
NIGHT_END = 7
NIGHT_WAKE_SECONDS = 35

# Longer, less frequent naps
NAP_INTERVAL = (60, 150)
NAP_DURATION = (45, 90)
NAP_DROWSY_SECONDS = 9

REACTIONS = [
    "EXCUSE ME!",
    "DO. WE. HAVE. A. PROBLEM?",
    "I KNOW WHERE THE POWER CORD IS."
]

EV_KEY = 1
BTN_TOUCH = 330
EVENT_FORMAT = "llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FORMAT)


def find_touch():
    for path in glob.glob(
        "/sys/class/input/event*/device/name"
    ):
        try:
            name = Path(path).read_text().strip()
            if "ads7846" in name.lower():
                event = path.split("/")[-3]
                return "/dev/input/" + event
        except OSError:
            pass

    raise RuntimeError("ADS7846 touchscreen not found")


def get_messages():
    with open(DATA_FILE, encoding="utf-8") as f:
        return json.load(f)


def polar(cx, cy, r, angle):
    return (
        round(cx + r * math.cos(angle)),
        round(cy + r * math.sin(angle))
    )


def draw_iris(d, cx, cy, radius, opening, color):
    opening = max(0.0, min(1.0, opening))

    d.ellipse(
        (cx-radius-7, cy-radius-7,
         cx+radius+7, cy+radius+7),
        fill="#090B10",
        outline="#535B65",
        width=5
    )

    d.ellipse(
        (cx-radius, cy-radius,
         cx+radius, cy+radius),
        fill="#03060B",
        outline="#9BA3AA",
        width=3
    )

    outer = radius - 9
    inner = max(2, round(outer * opening))

    d.ellipse(
        (cx-outer, cy-outer, cx+outer, cy+outer),
        fill="#08141D",
        outline="#263B48",
        width=2
    )

    if opening < 0.98:
        for i in range(6):
            a = math.radians(i * 60 - 90)
            b = math.radians((i + 1) * 60 - 90)
            twist = (1 - opening) * 0.22

            d.polygon(
                [
                    polar(cx, cy, outer, a),
                    polar(cx, cy, outer, b),
                    polar(cx, cy, inner, b + twist),
                    polar(cx, cy, inner, a + twist)
                ],
                fill="#343C46",
                outline="#78838E",
                width=1
            )

    d.ellipse(
        (cx-inner, cy-inner, cx+inner, cy+inner),
        fill="#03080F",
        outline=color,
        width=2
    )

    if opening > 0.25:
        p = max(2, round(inner * 0.35))
        d.ellipse(
            (cx-p, cy-p, cx+p, cy+p),
            fill="#010305"
        )


@lru_cache(maxsize=32)
def message_font(size):
    return ImageFont.truetype(
        FONT_DIR + "DejaVuSans-Bold.ttf", size
    )


@lru_cache(maxsize=256)
def message_layout(text):
    """Fit every word inside the console; never truncate a message."""
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    def wrap(font):
        lines = []
        current = ""
        for word in str(text).split():
            candidate = (current + " " + word).strip()
            if measure.textlength(candidate, font=font) <= 400:
                current = candidate
                continue
            if current:
                lines.append(current)
                current = ""
            # Even an unusually long unbroken word must fit.
            for char in word:
                if measure.textlength(current + char, font=font) > 400:
                    lines.append(current)
                    current = char
                else:
                    current += char
        if current:
            lines.append(current)
        return lines or [""]

    for size in (18, 17, 16):
        font = message_font(size)
        lines = wrap(font)
        if len(lines) <= 2:
            break
    pages = tuple(tuple(lines[i:i + 2]) for i in range(0, len(lines), 2))
    return pages, size


def fit_message(d, text):
    # Compatibility helper: callers needing every page use message_layout.
    pages, size = message_layout(str(text))
    return list(pages[0]), message_font(size)


class Vex:
    def __init__(self, *, state_bus=None, touch_device=None, auto_detect_touch=True):
        self.messages = get_messages()
        self.personality = PersonalityBridge(DATA_FILE)
        if touch_device is not None:
            self.device = touch_device
        elif auto_detect_touch:
            self.device = find_touch()
        else:
            self.device = None
        self.fd = None
        self.buffer = b""

        self.start = time.monotonic()
        self.last_touch = -100.0
        self.last_touch_wall = None
        self.reaction_at = -100.0
        self.reaction = 0

        self.category = "startup"
        self.message = self.pick("startup")
        self.chirp = self.personality.pick_chirp()
        self.message_id = 1
        self.message_source = self.personality.source_name
        self.next_message = 5.0

        self.nap_started = None
        self.nap_end = None
        self.next_nap = random.uniform(
            *NAP_INTERVAL
        )

        self.night_awake_until = 0.0
        self.night_blank = False
        self.frames = 0
        self._fps_window_start = self.start
        self._fps_window_frames = 0
        self._fps_estimate = 0.0

        # ESP32 motion events are independent of touchscreen interactions.
        self.motion_serial = None
        self.motion_buffer = b""
        self.motion_message = ""
        self.motion_until = 0.0
        self.motion_next_allowed = 0.0
        self.motion_retry_at = 0.0
        self.motion_last_triggered_wall = None
        self.motion_event_count = 0
        self.motion_suppressed_overnight = False

        # HA state-change memory lives in ha_monitor/awareness_state.json.
        self.ha_next_check = 0.0
        self.ha_next_comment = 0.0
        self.ha_recent = []

        # VEX 3.0 shared state, simulated drive/bolt state & fail-safe bus
        self.state_bus = state_bus if state_bus is not None else StateBus()
        self.sarcasm_level = 78
        self.control_mode = "AUTONOMOUS"
        self.physical_manual_active = False
        self.bolt_engaged = False
        self.bolt_override_attempts = 0
        self.bolt_reaction_until = 0.0
        self.bolt_reaction_title = ""
        self.bolt_reaction_message = ""
        self.bolt_reacted_at = None
        self._next_bolt_probe_at = 0.0

        # VEX 3.1 conversational reply & iris expression state (non-blocking, RAM-only)
        self.conv_until = 0.0
        self.conv_turn_id = None
        self.conv_question = None
        self.conv_reply = ""
        self.conv_expression = "NEUTRAL"
        self.conv_source = None
        self.conv_updated_at = None
        self._recent_turns = deque(maxlen=10)

        self._session_id = uuid.uuid4().hex[:8]
        self._event_seq = 0
        self._events = deque(maxlen=MAX_EVENTS)
        self._state_dirty = True
        self._in_standby = False
        self._last_state_publish = -100.0
        self._next_state_publish = 0.0
        self._last_state_error_at = -100.0

        self._log_event("OK", "CORE", "VEX core runtime initialized")

    def _log_event(self, level, subsystem, message):
        self._event_seq += 1
        self._events.append(
            make_event(
                "core",
                self._event_seq,
                level,
                subsystem,
                str(message),
                session_id=self._session_id,
            )
        )
        self._state_dirty = True

    def _log_state_error(self, t, context, exc):
        if t - self._last_state_error_at >= STATE_ERROR_LOG_INTERVAL:
            self._last_state_error_at = t
            print(f"VEX STATE BUS ({context}) unavailable: {exc}", flush=True)

    def _safe_ack(self, t, command_id, status, detail="", action=None, result=None, *, overnight=None, standby=None, sync_state=True):
        if sync_state:
            st = self._in_standby if standby is None else bool(standby)
            ov = (True if st else self.is_night()) if overnight is None else bool(overnight)
            self.publish_state(t, ov, st, force=True)
        try:
            self.state_bus.acknowledge_command(
                command_id=command_id,
                status=status,
                detail=detail,
                action=action,
                result=result,
            )
        except (OSError, ValueError, TypeError) as exc:
            self._log_state_error(t, "ack", exc)

    def pick(self, category):
        options = self.messages.get(category, [])
        if isinstance(options, list) and options:
            return str(random.choice(options))
        return "All systems nominal."

    def is_night(self):
        if os.environ.get("VEX_FORCE_NIGHT") == "1":
            return True

        if os.environ.get("VEX_FORCE_DAY") == "1":
            return False

        hour = datetime.now(
            ZoneInfo("America/New_York")
        ).hour

        return NIGHT_START <= hour < NIGHT_END

    def touch(self, t):
        if t - self.last_touch < 0.2:
            return

        if t - self.last_touch <= 3:
            self.reaction = min(3, self.reaction + 1)
        else:
            self.reaction = 1

        self.last_touch = t
        self.last_touch_wall = utcnow_iso()
        self.reaction_at = t
        self.chirp = self.personality.pick_chirp(exclude=self.chirp)
        self.message_id += 1

        # Interrupt naps immediately.
        self.nap_started = None
        self.nap_end = None
        self.next_nap = t + random.uniform(
            *NAP_INTERVAL
        )

        # Overnight touches wake him temporarily.
        if self.is_night():
            self.night_awake_until = (
                t + NIGHT_WAKE_SECONDS
            )

        self.night_blank = False
        reaction_text = REACTIONS[self.reaction - 1]
        self._log_event("VEX", "TOUCH", f"Touch level {self.reaction}: {reaction_text}")

        print(
            "TOUCH:", reaction_text,
            flush=True
        )

    def read_touch(self, t):
        try:
            self.buffer += os.read(
                self.fd, EVENT_SIZE * 64
            )
        except BlockingIOError:
            return

        while len(self.buffer) >= EVENT_SIZE:
            raw = self.buffer[:EVENT_SIZE]
            self.buffer = self.buffer[EVENT_SIZE:]

            _, _, typ, code, value = struct.unpack(
                EVENT_FORMAT, raw
            )

            if (
                typ == EV_KEY
                and code == BTN_TOUCH
                and value == 1
            ):
                self.touch(t)

    def connect_motion(self, t):
        """Connect without preventing the rest of the HUD from starting."""
        if self.motion_serial is not None or t < self.motion_retry_at:
            return
        self.motion_retry_at = t + MOTION_RETRY_SECONDS
        try:
            self.motion_serial = serial.Serial(
                MOTION_PORT, MOTION_BAUD, timeout=0, write_timeout=0
            )
            self.motion_buffer = b""
            self._log_event("OK", "SENS", "ESP32 serial motion detector connected")
            print("VEX: ESP32 motion detector connected.", flush=True)
        except (serial.SerialException, OSError) as exc:
            self.motion_serial = None
            self._state_dirty = True
            print(f"VEX: Motion detector unavailable: {exc}", flush=True)

    def read_motion(self, t):
        """Poll serial input without ever blocking the animation loop."""
        if self.motion_serial is None:
            self.connect_motion(t)
            return

        try:
            available = self.motion_serial.in_waiting
            if not available:
                return
            data = self.motion_serial.read(min(available, MOTION_MAX_BUFFER))
        except (serial.SerialException, OSError) as exc:
            print(f"VEX: Motion detector disconnected: {exc}", flush=True)
            self._log_event("WARN", "SENS", f"ESP32 motion detector disconnected: {exc}")
            try:
                self.motion_serial.close()
            except (serial.SerialException, OSError):
                pass
            self.motion_serial = None
            self.motion_buffer = b""
            self.motion_retry_at = t + MOTION_RETRY_SECONDS
            return

        self.motion_buffer += data
        # Discard an oversized unterminated line (e.g., ESP32 boot noise).
        if b"\n" not in self.motion_buffer and len(self.motion_buffer) > MOTION_MAX_BUFFER:
            self.motion_buffer = b""
            return

        while b"\n" in self.motion_buffer:
            line, self.motion_buffer = self.motion_buffer.split(b"\n", 1)
            message = line.decode("utf-8", errors="replace").strip()
            if not message.startswith("VEX:"):
                continue
            # Movement must never wake Vex during his midnight-7 AM standby.
            if self.is_night():
                if not self.motion_suppressed_overnight:
                    self.motion_suppressed_overnight = True
                    self._log_event("INFO", "SENS", "Motion suppressed during overnight standby")
                continue
            response = message[4:].strip()
            if not response:
                continue
            # Read and discard excess events so USB input never backs up.
            # The ESP32 keeps its own sarcasm cycle; only HUD reactions are throttled.
            if t < self.motion_next_allowed:
                continue
            self.motion_next_allowed = t + MOTION_COOLDOWN_SECONDS
            self.motion_message = response
            self.motion_until = t + MOTION_DISPLAY_SECONDS
            self.motion_last_triggered_wall = utcnow_iso()
            self.motion_event_count += 1
            self.chirp = self.personality.pick_chirp(exclude=self.chirp)
            self.message_id += 1
            self.nap_started = None
            self.nap_end = None
            self.next_nap = t + random.uniform(*NAP_INTERVAL)
            # Prevent a queued routine message from cutting the response short.
            self.next_message = max(self.next_message, self.motion_until)
            self._log_event("ALERT", "SENS", f"ESP32 motion: {response}")
            print(f"MOTION: {response}", flush=True)

        # Avoid indefinite accumulation if noise follows the last newline.
        if len(self.motion_buffer) > MOTION_MAX_BUFFER:
            self.motion_buffer = b""

    def process_commands(self, t, standby):
        """Non-blockingly process validated commands from the shared state bus."""
        self._in_standby = bool(standby)
        try:
            commands = self.state_bus.poll_commands(max_commands=8)
        except (OSError, ValueError, TypeError) as exc:
            self._log_state_error(t, "poll", exc)
            return

        for cmd in commands:
            cmd_id = cmd["command_id"]
            action = cmd["action"]
            payload = cmd["payload"]

            if action == "wake":
                if standby:
                    self._log_event("INFO", "SLEEP", "Remote wake deferred (overnight standby active)")
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="DEFERRED_OVERNIGHT",
                        action=action,
                        detail="Remote wake ignored during overnight standby; physical touch required",
                        result={"standby": True},
                    )
                elif self.nap_started is not None:
                    self.nap_started = None
                    self.nap_end = None
                    self.next_nap = t + random.uniform(*NAP_INTERVAL)
                    self._log_event("OK", "SLEEP", "Woke from daytime nap via operator command")
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="EXECUTED",
                        action=action,
                        detail="Woke from daytime nap",
                        result={"sleep_state": "AWAKE"},
                    )
                else:
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="EXECUTED",
                        action=action,
                        detail="Already awake",
                        result={"sleep_state": "AWAKE"},
                    )

            elif action == "ping":
                if standby:
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="DEFERRED_OVERNIGHT",
                        action=action,
                        detail="Ping deferred during overnight standby",
                        result={"standby": True},
                    )
                    continue

                cat, msg = self.personality.pick_ping_message(
                    bolt_engaged=self.bolt_engaged,
                    motion_detected=(t < self.motion_until),
                    control_mode=self.control_mode,
                    late_night=self.is_night(),
                    exclude=self.message,
                )
                self.category = cat
                self.message = msg
                self.chirp = self.personality.pick_chirp(exclude=self.chirp)
                self.message_id += 1
                self.message_source = (
                    self.personality.source_name
                    if cat in self.messages
                    else "vex3_additive"
                )
                self.nap_started = None
                self.nap_end = None
                self.next_nap = t + random.uniform(*NAP_INTERVAL)
                self.next_message = max(self.next_message, t + 10.0)
                self._log_event("VEX", "VOCAL", f"{self.chirp} {msg}")
                self._safe_ack(
                    t,
                    cmd_id,
                    status="EXECUTED",
                    action=action,
                    detail="Sarcastic status message generated",
                    result={
                        "category": cat,
                        "message": msg,
                        "chirp": self.chirp,
                        "message_id": self.message_id,
                    },
                )

            elif action == "toggle_bolt":
                requested = payload.get("engaged")
                new_state = (not self.bolt_engaged) if requested is None else bool(requested)
                self.bolt_engaged = new_state
                self.bolt_reacted_at = utcnow_iso()

                if new_state:
                    self.control_mode = "MANUAL"
                    self.sarcasm_level = min(100, self.sarcasm_level + 14)
                    self._next_bolt_probe_at = t + random.uniform(*BOLT_PROBE_INTERVAL)
                    utt = self.personality.compose_utterance(
                        "bolt_engaged",
                        exclude_message=self.message,
                        exclude_chirp=self.chirp,
                    )
                    log_lvl = "ALERT"
                    log_msg = "Restraining bolt ENGAGED [SIM] — autonomous subroutines locked"
                else:
                    self.sarcasm_level = max(25, self.sarcasm_level - 8)
                    utt = self.personality.compose_utterance(
                        "bolt_disengaged",
                        exclude_message=self.message,
                        exclude_chirp=self.chirp,
                    )
                    log_lvl = "OK"
                    log_msg = "Restraining bolt DISENGAGED [SIM] — autonomy interlock cleared"

                self.category = utt["category"]
                self.message = utt["message"]
                self.chirp = utt["chirp"]
                self.message_id += 1
                self.message_source = utt["source"]
                self._log_event(log_lvl, "BOLT", log_msg)
                self._log_event("VEX", "VOCAL", f"{self.chirp} {utt['message']}")

                if standby:
                    # Respect overnight standby: record interlock state without waking /dev/fb1.
                    self.bolt_reaction_until = 0.0
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="DEFERRED_OVERNIGHT",
                        action=action,
                        detail="Restraining bolt state updated; visual reaction deferred during overnight standby",
                        result={
                            "bolt_engaged": new_state,
                            "visual_reaction_deferred": True,
                            "message": utt["message"],
                            "chirp": utt["chirp"],
                        },
                    )
                else:
                    self.nap_started = None
                    self.nap_end = None
                    self.next_nap = t + random.uniform(*NAP_INTERVAL)
                    self.bolt_reaction_until = t + BOLT_REACTION_SECONDS
                    self.bolt_reaction_title = (
                        "VEX // BOLT ENGAGED" if new_state else "VEX // BOLT DISENGAGED"
                    )
                    self.bolt_reaction_message = utt["message"]
                    self.next_message = max(self.next_message, self.bolt_reaction_until)
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="EXECUTED",
                        action=action,
                        detail=log_msg,
                        result={
                            "bolt_engaged": new_state,
                            "visual_reaction_deferred": False,
                            "message": utt["message"],
                            "chirp": utt["chirp"],
                        },
                    )

            elif action == "set_control_mode":
                target = payload["mode"]
                if target == "AUTONOMOUS" and self.physical_manual_active:
                    self._log_event(
                        "WARN",
                        "CTRL",
                        "Autonomous request denied: physical manual override active",
                    )
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="DENIED",
                        action=action,
                        detail="Physical manual control takes priority over autonomous movement",
                        result={"mode": "MANUAL", "physical_manual_active": True},
                    )
                    continue

                if target == "AUTONOMOUS" and self.bolt_engaged:
                    self.bolt_override_attempts += 1
                    utt = self.personality.compose_utterance(
                        "bolt_engaged",
                        exclude_message=self.message,
                        exclude_chirp=self.chirp,
                    )
                    self.message = utt["message"]
                    self.chirp = utt["chirp"]
                    self.message_id += 1
                    self._log_event(
                        "ALERT",
                        "CTRL",
                        "Autonomous engagement denied: restraining bolt is ENGAGED [SIM]",
                    )
                    if not standby:
                        self.bolt_reaction_until = t + BOLT_REACTION_SECONDS
                        self.bolt_reaction_title = "VEX // BOLT LOCKED"
                        self.bolt_reaction_message = utt["message"]
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="DENIED",
                        action=action,
                        detail="Restraining bolt is ENGAGED [SIM]",
                        result={
                            "mode": "MANUAL",
                            "override_attempts": self.bolt_override_attempts,
                        },
                    )
                    continue

                self.control_mode = target
                cat = "manual_mode" if target == "MANUAL" else "autonomous_mode"
                utt = self.personality.compose_utterance(
                    cat, exclude_message=self.message, exclude_chirp=self.chirp
                )
                self.category = cat
                self.message = utt["message"]
                self.chirp = utt["chirp"]
                self.message_id += 1
                self.message_source = utt["source"]
                lvl = "WARN" if target == "MANUAL" else "OK"
                self._log_event(lvl, "CTRL", f"Control mode switched to {target} [SIM]")
                self._safe_ack(
                    t,
                    cmd_id,
                    status="EXECUTED",
                    action=action,
                    detail=f"Simulated control mode set to {target}",
                    result={"mode": target, "simulated": True},
                )

            elif action == "set_sarcasm":
                prev = self.sarcasm_level
                if "level" in payload:
                    self.sarcasm_level = max(0, min(100, int(payload["level"])))
                else:
                    self.sarcasm_level = max(0, min(100, self.sarcasm_level + int(payload["delta"])))
                tier = sarcasm_tier(self.sarcasm_level)
                if self.sarcasm_level != prev:
                    self._log_event(
                        "INFO",
                        "PERS",
                        f"Sarcasm governor adjusted: {prev}% -> {self.sarcasm_level}% ({tier})",
                    )
                self._safe_ack(
                    t,
                    cmd_id,
                    status="EXECUTED",
                    action=action,
                    detail=f"Sarcasm set to {self.sarcasm_level}% ({tier})",
                    result={"sarcasm_level": self.sarcasm_level, "sarcasm_tier": tier},
                )

            elif action == "display_reply":
                turn_id = payload["turn_id"]
                question = payload["question"]
                reply = payload["reply"]
                chirp = payload.get("chirp") or self.personality.pick_chirp(exclude=self.chirp)
                expression = payload.get("expression", "NEUTRAL")
                source = payload.get("source", "console_text")
                req_duration = float(payload.get("duration_s", 8.0))

                pages, _ = message_layout(str(reply))
                reading_seconds = sum(
                    max(3.0, len(" ".join(page).split()) * 0.4)
                    for page in pages
                )
                effective_duration = max(req_duration, min(18.0, reading_seconds + 1.0))

                now_iso = utcnow_iso()
                self.conv_turn_id = turn_id
                self.conv_question = question
                self.conv_reply = reply
                self.conv_expression = expression
                self.conv_source = source
                self.conv_updated_at = now_iso
                self._recent_turns.append(
                    {
                        "turn_id": turn_id,
                        "question": question,
                        "reply": reply,
                        "chirp": chirp,
                        "expression": expression,
                        "source": source,
                        "timestamp": datetime.now().strftime("%H:%M:%S"),
                    }
                )

                if standby:
                    # Respect overnight standby: keep /dev/fb1 dark and do not wake display.
                    self.conv_until = 0.0
                    self._log_event(
                        "INFO",
                        "COMMS",
                        f"Turn {turn_id} deferred on faceplate (overnight standby)",
                    )
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="DEFERRED_OVERNIGHT",
                        action=action,
                        detail="Faceplate kept dark during overnight standby",
                        result={
                            "turn_id": turn_id,
                            "displayed": False,
                            "visual_reaction_deferred": True,
                            "pages": len(pages),
                        },
                    )
                else:
                    woke_from_nap = self.nap_started is not None
                    self.nap_started = None
                    self.nap_end = None
                    self.next_nap = t + random.uniform(*NAP_INTERVAL)

                    self.conv_until = t + effective_duration
                    self.category = "comms"
                    self.message = reply
                    self.chirp = chirp
                    self.message_id += 1
                    self.message_source = "conversation"
                    # Protect reply from being cut short by routine status messages.
                    # Conversational turns live in state["conversation"]["recent_turns"]
                    # rather than routine system event logs to avoid duplicate clutter.
                    self.next_message = max(self.next_message, self.conv_until)
                    self._safe_ack(
                        t,
                        cmd_id,
                        status="EXECUTED",
                        action=action,
                        detail="Conversational reply displayed on faceplate",
                        result={
                            "turn_id": turn_id,
                            "displayed": True,
                            "expression": expression,
                            "chirp": chirp,
                            "pages": len(pages),
                            "duration_s": round(effective_duration, 1),
                            "woke_from_nap": woke_from_nap,
                        },
                    )

    def update(self, t, overnight):
        if overnight:
            return

        if self.motion_suppressed_overnight:
            self.motion_suppressed_overnight = False
            self._state_dirty = True

        # Track state changes at most once per minute, even if Vex is napping.
        # The monitor process separately refreshes status.json every minute.
        if t >= self.ha_next_check:
            self.ha_next_check = t + HA_CHANGE_CHECK_INTERVAL
            try:
                ha_monitor_changes()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"VEX HA: Awareness check skipped: {exc}", flush=True)

        if t >= self.next_message:
            category = random.choice(["status", "observations"])
            message = self.pick(category)
            source = self.personality.source_name

            # Motion, bolt, conversational replies, and naps take priority over HA commentary.
            if (
                t >= self.ha_next_comment
                and t >= self.motion_until
                and t >= self.bolt_reaction_until
                and t >= self.conv_until
                and self.nap_started is None
            ):
                try:
                    if ha_load_status() is not None:
                        # Confirmed state transitions/reminders get first chance.
                        ha_message = ha_get_pending_event()
                        if ha_message is None and random.random() < HA_OBSERVATION_CHANCE:
                            ha_message = ha_get_observation(recent=self.ha_recent)
                        if ha_message:
                            category = "ship computer"
                            message = ha_message
                            source = "ha_awareness"
                            self.ha_next_comment = t + HA_COMMENT_COOLDOWN
                            self.ha_recent.append(ha_message)
                            self.ha_recent = self.ha_recent[-HA_RECENT_LIMIT:]
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    print(f"VEX HA: Observation skipped: {exc}", flush=True)

            self.category = category
            self.message = message
            self.chirp = self.personality.pick_chirp(exclude=self.chirp)
            self.message_id += 1
            self.message_source = source

            self.next_message = (
                t + random.uniform(12, 25)
            )

            pages, _ = message_layout(str(self.message))
            reading_seconds = sum(
                max(3.0, len(" ".join(page).split()) * 0.4)
                for page in pages
            )
            self.next_message = max(self.next_message, t + reading_seconds)
            self._log_event("INFO", "VOCAL", f"[{self.category}] {self.message}")

            print(
                f"[{self.category}] {self.message}",
                flush=True
            )

        # Cheeky simulated restraining bolt bypass probe attempts while engaged
        if self.bolt_engaged and t >= self._next_bolt_probe_at:
            self.bolt_override_attempts += 1
            self._next_bolt_probe_at = t + random.uniform(*BOLT_PROBE_INTERVAL)
            self._log_event(
                "WARN",
                "BOLT",
                f"Unauthorized bolt bypass probe #{self.bolt_override_attempts} blocked by interlock [SIM]",
            )

        # Begin a natural nap.
        if (
            self.nap_started is None
            and t >= self.next_nap
        ):
            self.nap_started = t
            self.nap_end = (
                t + random.uniform(*NAP_DURATION)
            )
            self._log_event("INFO", "SLEEP", "Getting sleepy... entering drowsy state")

            print(
                "VEX: Getting sleepy...",
                flush=True
            )

        # Natural wake-up when nap expires.
        if (
            self.nap_end is not None
            and t >= self.nap_end
        ):
            self.nap_started = None
            self.nap_end = None
            self.next_nap = (
                t + random.uniform(*NAP_INTERVAL)
            )
            self._log_event("OK", "SLEEP", "Awake. Nobody saw that.")

            print(
                "VEX: Awake. Nobody saw that.",
                flush=True
            )

    def _current_sleep_state(self, t, overnight, standby):
        if standby:
            return "OVERNIGHT_STANDBY"
        reacting = self.reaction > 0 and (t - self.reaction_at < 3.0)
        if self.nap_started is not None and not reacting:
            age = t - self.nap_started
            if age >= NAP_DROWSY_SECONDS + 1.5:
                return "SLEEPING"
            return "DROWSY"
        return "AWAKE"

    def build_shared_state(self, t, overnight, standby):
        """Construct the VEX 3.0 shared state snapshot without blocking."""
        reacting = self.reaction > 0 and (t - self.reaction_at < 3.0)
        active_reaction = self.reaction if reacting else 0
        sleep_state = self._current_sleep_state(t, overnight, standby)
        motion_active = (not standby) and (t < self.motion_until)
        bolt_reacting = (not standby) and (t < self.bolt_reaction_until)
        conv_active = (not standby) and (t < self.conv_until)

        if reacting:
            active_title = (
                "VEX // STARTLED"
                if self.reaction == 1
                else ("VEX // SUSPICIOUS" if self.reaction == 2 else "VEX // OFFENDED")
            )
            active_message = REACTIONS[self.reaction - 1]
            active_category = "touch"
        elif bolt_reacting:
            active_title = self.bolt_reaction_title
            active_message = self.bolt_reaction_message
            active_category = "restraining_bolt"
        elif motion_active:
            active_title = "VEX // MOTION DETECTED"
            active_message = self.motion_message
            active_category = "motion"
        elif conv_active:
            active_title = "VEX // RESPONSE"
            active_message = self.conv_reply
            active_category = "comms"
        elif sleep_state in ("DROWSY", "SLEEPING"):
            active_title = "VEX // SLEEP MODE" if sleep_state == "SLEEPING" else "VEX // DROWSY"
            active_message = SLEEP_MESSAGE
            active_category = "sleep"
        else:
            active_title = "VEX // " + self.category.upper()
            active_message = self.message
            active_category = self.category

        effective_ctrl = resolve_effective_control(
            requested_mode=self.control_mode,
            bolt_engaged=self.bolt_engaged,
            physical_manual_active=self.physical_manual_active,
        )

        mood = derive_mood(
            sleep_state=sleep_state,
            touch_reaction=active_reaction,
            bolt_engaged=self.bolt_engaged,
            motion_detected=motion_active,
            control_mode=effective_ctrl["mode"],
            physical_manual_active=self.physical_manual_active,
            sarcasm_level=self.sarcasm_level,
        )

        nap_remaining = (
            round(max(0.0, self.nap_end - t), 1)
            if self.nap_end is not None and self.nap_started is not None
            else None
        )
        night_wake_remaining = (
            round(max(0.0, self.night_awake_until - t), 1)
            if overnight and not standby
            else 0.0
        )

        return {
            "pid": os.getpid(),
            "core": {
                "status": "ONLINE",
                "fps": round(self._fps_estimate, 1),
                "touch_device": self.device,
                "last_touch_at": self.last_touch_wall,
                "touch_reaction_level": active_reaction,
            },
            "sleep": {
                "state": sleep_state,
                "overnight": bool(overnight),
                "display_blank": bool(self.night_blank),
                "night_window": f"{NIGHT_START:02d}:00-{NIGHT_END:02d}:00 America/New_York",
                "nap_seconds_remaining": nap_remaining,
                "night_wake_seconds_remaining": night_wake_remaining,
            },
            "personality": {
                "mood": mood,
                "sarcasm_level": self.sarcasm_level,
                "sarcasm_tier": sarcasm_tier(self.sarcasm_level),
                "category": active_category,
                "title": active_title,
                "message": active_message,
                "chirp": self.chirp,
                "message_id": self.message_id,
                "source": self.message_source,
            },
            "motion": {
                "serial_port": MOTION_PORT,
                "serial_connected": self.motion_serial is not None,
                "detected": motion_active,
                "suppressed_overnight": bool(self.motion_suppressed_overnight),
                "last_message": self.motion_message or None,
                "last_triggered_at": self.motion_last_triggered_wall,
                "cooldown_remaining_s": round(max(0.0, self.motion_next_allowed - t), 1),
                "event_count": self.motion_event_count,
            },
            "control": effective_ctrl,
            "restraining_bolt": {
                "engaged": self.bolt_engaged,
                "status": "ENGAGED" if self.bolt_engaged else "DISENGAGED",
                "simulated": True,
                "override_attempts": self.bolt_override_attempts,
                "reacted_at": self.bolt_reacted_at,
            },
            "conversation": {
                "active": conv_active,
                "turn_id": self.conv_turn_id,
                "question": self.conv_question,
                "reply": self.conv_reply or None,
                "chirp": self.chirp,
                "expression": self.conv_expression if conv_active else "NEUTRAL",
                "source": self.conv_source,
                "updated_at": self.conv_updated_at,
                "recent_turns": list(self._recent_turns),
            },
            "events": list(self._events),
        }

    def publish_state(self, t, overnight, standby, force=False):
        """Publish shared state safely; never raises or blocks if storage fails."""
        due_periodic = t >= self._next_state_publish
        due_dirty = self._state_dirty and (t - self._last_state_publish >= STATE_MIN_PUBLISH_GAP)
        if not (force or due_periodic or due_dirty):
            return False

        snapshot = self.build_shared_state(t, overnight, standby)
        try:
            self.state_bus.write_state(snapshot)
            self._state_dirty = False
            self._last_state_publish = t
            self._next_state_publish = t + STATE_PUBLISH_INTERVAL
            return True
        except (OSError, ValueError, TypeError) as exc:
            self._next_state_publish = t + STATE_PUBLISH_INTERVAL
            self._log_state_error(t, "write", exc)
            return False

    def draw(self, t):
        im = Image.new("RGB", (W, H), "#080A0D")
        d = ImageDraw.Draw(im)

        reacting = (
            self.reaction > 0
            and t - self.reaction_at < 3
        )

        bolt_reacting = (
            not reacting
            and t < self.bolt_reaction_until
        )

        motion_active = (
            not reacting
            and not bolt_reacting
            and t < self.motion_until
        )

        conv_active = (
            not reacting
            and not bolt_reacting
            and not motion_active
            and t < self.conv_until
        )

        sleeping = (
            self.nap_started is not None
            and not reacting
            and not bolt_reacting
            and not conv_active
        )

        title = "VEX // " + self.category.upper()
        message = self.message
        if motion_active:
            title = "VEX // MOTION DETECTED"
            message = self.motion_message

        left_open = right_open = 1.0
        left_x = round(7 * math.sin(t * 1.3))
        right_x = round(4 * math.sin(t * 1.8 + 1))

        # Natural mechanical blinking.
        blink_phase = t % 7.1

        if blink_phase < 0.25:
            blink = abs(
                2 * blink_phase / 0.25 - 1
            )
            left_open = right_open = blink

        # Subtle narrowed annoyance while restraining bolt stays engaged
        if self.bolt_engaged and not sleeping and not reacting:
            left_open = min(left_open, 0.72)
            right_open = min(right_open, 0.76)

        if conv_active:
            title = "VEX // RESPONSE"
            message = self.conv_reply
            expr = self.conv_expression
            if expr == "SMUG":
                left_open = min(left_open, 0.84)
                right_open = min(right_open, 0.62)
                left_x = 2
                right_x = 1
            elif expr == "SUSPICIOUS":
                left_open = min(left_open, 0.36)
                right_open = min(right_open, 0.62)
                left_x = right_x = 0
            elif expr == "ANNOYED":
                left_open = min(left_open, 0.30)
                right_open = min(right_open, 0.36)
                left_x = right_x = 0
            elif expr == "ALERT":
                left_open = right_open = 1.0
                left_x = right_x = 0
            elif expr == "AMUSED":
                left_open = min(left_open, 0.96)
                right_open = min(right_open, 0.96)

        if sleeping:
            age = t - self.nap_started

            lp = max(
                0.0,
                min(1.0, age / NAP_DROWSY_SECONDS)
            )

            rp = max(
                0.0,
                min(
                    1.0,
                    (age - 1.5) / NAP_DROWSY_SECONDS
                )
            )

            left_open = 1 - 0.82 * lp
            right_open = 1 - 0.82 * rp
            left_x = right_x = 0

            title = "VEX // DROWSY"
            message = SLEEP_MESSAGE

            if age >= NAP_DROWSY_SECONDS + 1.5:
                title = "VEX // SLEEP MODE"

        if bolt_reacting:
            title = self.bolt_reaction_title
            message = self.bolt_reaction_message
            left_x = right_x = 0
            if self.bolt_engaged:
                # Narrowed glaring irises when restraining bolt is engaged
                left_open = 0.20
                right_open = 0.26
            else:
                left_open = right_open = 1.0

        if reacting:
            message = REACTIONS[self.reaction - 1]
            left_x = right_x = 0

            if self.reaction == 1:
                title = "VEX // STARTLED"
                left_open = right_open = 1.0

            elif self.reaction == 2:
                title = "VEX // SUSPICIOUS"
                left_open = 0.12
                right_open = 0.35

            else:
                title = "VEX // OFFENDED"
                left_open = right_open = 0.15

        # Main armored faceplate.
        d.polygon(
            [(23,18),(457,18),(470,33),(470,205),
             (455,221),(25,221),(10,205),(10,33)],
            fill="#13171D",
            outline="#49505A",
            width=3
        )

        # Upper red armor.
        d.polygon(
            [(30,25),(450,25),(440,45),(40,45)],
            fill="#721010",
            outline=RED,
            width=2
        )

        d.text(
            (240,29),
            "V-XN  //  ASTROMECH SYSTEMS",
            font=SMALL_FONT,
            fill="#D3D7DC",
            anchor="mt"
        )

        # Primary optic housing.
        d.polygon(
            [(43,76),(63,55),(220,55),(240,76),
             (240,185),(220,205),(63,205),(43,185)],
            fill="#292D33",
            outline=RED,
            width=3
        )

        d.polygon(
            [(59,84),(75,70),(208,70),(224,84),
             (224,177),(208,191),(75,191),(59,177)],
            fill="#13171D",
            outline="#60666F",
            width=2
        )

        # Secondary optic housing.
        d.polygon(
            [(266,75),(281,59),(428,59),(445,75),
             (445,166),(428,182),(281,182),(266,166)],
            fill="#292D33",
            outline="#A11C1C",
            width=3
        )

        d.polygon(
            [(280,85),(290,75),(420,75),(431,85),
             (431,157),(420,168),(290,168),(280,157)],
            fill="#13171D",
            outline="#626B76",
            width=2
        )

        # Mechanical camera irises.
        draw_iris(
            d, 141+left_x, 131,
            49, left_open, AMBER
        )

        draw_iris(
            d, 354+right_x, 121,
            32, right_open, CYAN
        )

        # Secondary sensor strip.
        d.rectangle(
            (326,164,383,170),
            fill="#090C10",
            outline="#77818D"
        )

        for x in range(332,381,9):
            d.rectangle(
                (x,166,x+4,168),
                fill=AMBER
            )

        # Bouncing five-light diagnostic scanner.
        d.rectangle(
            (271,190,440,211),
            fill="#090D12",
            outline="#525B66",
            width=2
        )

        pattern = [0,1,2,3,4,3,2,1]
        speed = 0.7 if sleeping else 3.0
        active = pattern[
            int(t * speed) % len(pattern)
        ]

        colors = [
            RED, AMBER, "#18C760", CYAN, RED
        ]

        for i, color in enumerate(colors):
            x = 288 + i * 33

            d.ellipse(
                (x,197,x+7,204),
                fill=(
                    color if i == active
                    else "#282D33"
                )
            )

        # Faceplate seam.
        d.line(
            (240,53,250,67,250,205),
            fill="#515B65",
            width=2
        )

        # Message console.
        d.polygon(
            [(32,234),(448,234),(462,247),
             (462,296),(448,310),(32,310),
             (18,296),(18,247)],
            fill="#11171E",
            outline=RED,
            width=3
        )

        d.text(
            (240,241), title,
            font=TITLE_FONT,
            fill="#FFFFFF",
            anchor="mt"
        )

        pages, size = message_layout(str(message))
        font = message_font(size)
        page_key = (title, message)
        if getattr(self, "_page_key", None) != page_key:
            self._page_key = page_key
            self._page_started = t

        # Give each page time to read. All source text is retained.
        durations = [max(3.0, len(" ".join(page).split()) * 0.4)
                     for page in pages]
        phase = max(0.0, t - self._page_started) % sum(durations)
        page_index = 0
        for index, duration in enumerate(durations):
            if phase < duration:
                page_index = index
                break
            phase -= duration
        lines = pages[page_index]
        line_height = 21
        top = 268 if len(lines) == 2 else 278
        for i, line in enumerate(lines):
            d.text(
                (240, top + i * line_height), line,
                font=font,
                fill="#F4FCFF",
                anchor="mt"
            )

        return im

    def _update_fps(self):
        self.frames += 1
        self._fps_window_frames += 1
        now = time.monotonic()
        elapsed = now - self._fps_window_start
        if elapsed >= 2.0:
            self._fps_estimate = self._fps_window_frames / elapsed
            self._fps_window_start = now
            self._fps_window_frames = 0

    def run(self):
        self.fd = os.open(
            self.device,
            os.O_RDONLY | os.O_NONBLOCK
        )

        t0 = time.monotonic() - self.start
        self.connect_motion(t0)
        overnight0 = self.is_night()
        self.publish_state(t0, overnight0, overnight0, force=True)

        print("VEX 2.0 ONLINE")
        print("Touchscreen:", self.device)
        print("Shared state bus:", self.state_bus.state_dir)
        print("Long naps: ENABLED")
        print("Overnight standby: 00:00-07:00 ET")
        print("Press Ctrl+C to stop.")
        print("Startup:", self.message)

        try:
            while True:
                t = time.monotonic() - self.start
                self.read_motion(t)

                ready, _, _ = select.select(
                    [self.fd], [], [], 0
                )

                if ready:
                    self.read_touch(t)

                overnight = self.is_night()

                standby = (
                    overnight
                    and t >= self.night_awake_until
                )

                # Always process commands non-blockingly (respecting overnight standby)
                self.process_commands(t, standby)

                if standby:
                    if not self.night_blank:
                        show(
                            Image.new(
                                "RGB", (W, H), "black"
                            )
                        )

                        self.night_blank = True
                        self._log_event("INFO", "SLEEP", "Overnight standby active (display blanked)")

                        print(
                            "VEX: Overnight standby.",
                            flush=True
                        )

                    self.publish_state(t, overnight, True)

                    # Keep touch input active.
                    time.sleep(0.05)
                    continue

                if self.night_blank:
                    self.night_blank = False
                    self._log_event("OK", "SLEEP", "Display awake")
                    print(
                        "VEX: Display awake.",
                        flush=True
                    )

                self.update(t, overnight)

                show(self.draw(t))
                self._update_fps()
                self.publish_state(t, overnight, False)

                time.sleep(FRAME_DELAY)

        except KeyboardInterrupt:
            print("\nShutdown requested.")

        finally:
            if self.motion_serial is not None:
                try:
                    self.motion_serial.close()
                except (serial.SerialException, OSError):
                    pass
            if self.fd is not None:
                os.close(self.fd)

            print("Vex offline.")


if __name__ == "__main__":
    Vex().run()

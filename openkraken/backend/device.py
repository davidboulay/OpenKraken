"""Thread-safe wrapper around the liquidctl Kraken Z3 driver.

This is the single choke-point for *all* device I/O in OpenKraken.  Every public
method serializes driver access through an internal :class:`threading.RLock`, so
the engine thread, startup, and shutdown can all touch the device safely.

Design notes
------------
* ``liquidctl`` is imported lazily (inside :meth:`KrakenDevice.connect`) so that
  merely importing this module never enumerates USB devices or touches
  ``/dev/hidraw*``.  Only the driver class :class:`KrakenZ3` is referenced, and
  only for ``isinstance`` matching.
* The device on the target machine (``1e71:3012`` "NZXT Kraken 2024 Elite RGB")
  is matched by driver class ``KrakenZ3`` and vendor id ``0x1e71``.
* Status / initialize tuple lists are parsed *by label substring* (case
  insensitive), never by index, because the driver returns them sorted and the
  order is not guaranteed.
* Any driver exception (``OSError``, ``ValueError``, assertion failures, USB
  errors, ...) is caught, logged, and turned into a failure value.  On I/O-style
  errors the device is marked disconnected so the engine can attempt to
  reconnect.
"""

from __future__ import annotations

import errno
import logging
import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

try:  # pyusb is a liquidctl dependency; guarded so importing this module can't fail
    from usb.core import USBError as _USBError

    _USB_ERRORS: tuple[type[BaseException], ...] = (_USBError,)
except Exception:  # pragma: no cover - pyusb absent (hidapi-only environment)
    _USB_ERRORS = ()

logger = logging.getLogger(__name__)

#: Name of the liquidctl driver logger that emits the (otherwise swallowed)
#: LCD bucket-transfer failures we recover from.
_DRIVER_LOGGER_NAME = "liquidctl.driver.kraken3"

#: Total LCD bucket memory (in 1024-byte units), mirroring the driver's
#: ``_LCD_TOTAL_MEMORY``; divided into :data:`_LCD_RING_BUCKETS` slots.
_LCD_TOTAL_MEMORY = 24320

#: Number of LCD buckets the sensor-frame streamer rotates through. Two would be
#: the minimum for flicker-free double-buffering, but a silent HID switch de-sync
#: (the driver's ``_switch_bucket`` can falsely report success on a stale reply)
#: then leaves our "live bucket" pointer one ahead of the firmware's -- and with
#: only two slots the very next frame reuses the bucket actually on screen ->
#: black, nothing logged. Rotating through more buckets and always reusing the
#: OLDEST one means such a de-sync only shows a one-frame-stale image instead of
#: blanking; it self-corrects on the next good switch. The device has 16 buckets
#: and ample memory (each slot here is _LCD_TOTAL_MEMORY/N >> a frame), so 6 is
#: cheap and tolerates a burst of up to N-2 = 4 consecutive de-syncs before the
#: reuse pointer could reach the displayed bucket (the self-heal covers rarer
#: bursts). Slots are packed contiguously, one frame (``data_size``) wide each,
#: so N * data_size must stay under :data:`_LCD_TOTAL_MEMORY` (6 * ~1601 = ~9.6k
#: << 24320 for the 640x640 raw-RGBA frame). See :meth:`set_lcd_sensor_frame`.
_LCD_RING_BUCKETS = 6

#: Consecutive streamed-frame failures (the firmware rejecting bucket delete/setup
#: with status 0x09/0x04 -- a wedged LCD bucket memory) after which we force a full
#: device RECONNECT to recover.  Verified in the field: the in-process liquid->image
#: re-assert does NOT clear this wedge (it persisted through 6 self-heals over an
#: hour), but a fresh ``connect()`` + ``initialize()`` does.  ~4 * the sensor
#: interval (~8 s) before recovery kicks in; small enough to recover fast, large
#: enough not to reconnect on a lone transient hiccup. See
#: :meth:`set_lcd_sensor_frame` / :meth:`_note_lcd_frame_stuck`.
_LCD_FAIL_RECONNECT_THRESHOLD = 4

#: Consecutive HID read desyncs tolerated before giving up on flushes and
#: reconnecting to resync the stream.  Deliberately far above
#: :data:`_LCD_FAIL_RECONNECT_THRESHOLD`: a desync burst is normal while the
#: firmware drains an error storm and clears itself, whereas each reconnect
#: emits an init burst that provokes the next desync.  Sharing one counter with
#: the bucket-wedge escalation turned that into a self-sustaining loop.
_LCD_DESYNC_RECONNECT_THRESHOLD = 15

#: Substring identifying liquidctl's HID request/reply desync assertion
#: ("missing messages (attempts=12, missing=1)").  It reports a crowded read
#: stream on a healthy device, so it is handled by flushing rather than by
#: dropping the connection.
_DESYNC_MARKER = "missing messages"

#: Plain (no-clear) re-upload attempts for transient HID-contention failures
#: before resorting to a bucket clear, and total clear+retry attempts after that.
#: Kept small: each plain retry consumes a fresh bucket, so over-retrying just
#: hastens memory exhaustion (and its clear). The switch guard already keeps a
#: failed frame off-screen, so a skipped frame merely holds the last good image.
_LCD_PLAIN_RETRIES = 2
_LCD_CLEAR_RETRIES = 2

#: How many times to re-issue a ``set_screen`` whose *opening handshake* hit a
#: read desync (:data:`_DESYNC_MARKER`), flushing the stale reports between
#: attempts. Every set_screen -- brightness/orientation/liquid included, not
#: just uploads -- begins by asking the device for its current orientation and
#: brightness and reading until the reply arrives, so a crowded stream loses a
#: one-shot setting outright rather than merely skipping a frame. Measured on a
#: Kraken 2024 Elite: 12/12 calls succeed with exclusive access, and the
#: assertion appears only while another reader holds the node. The flush is what
#: makes retrying worthwhile -- re-issuing without it just re-reads the same
#: desynced queue and fails identically.
_LCD_HANDSHAKE_RETRIES = 3

#: Seconds to wait before each re-sent "show this bucket" command after a GIF
#: upload.  The 2024 Elite (fw 1.2.0) acknowledges a switch sent right after
#: the end of an ~11 MB GIF transfer with a success code but keeps showing the
#: previous screen (the liquid screen after a bucket clear); the same command
#: one second later takes effect (hardware-observed).  The firmware exposes no
#: "ready" signal, so the switch is simply repeated; the second, later repeat
#: is margin for larger files.
_LCD_GIF_SWITCH_REASSERT_DELAYS = (1.0, 1.5)

#: USB product IDs on which the bucket-ring sensor streamer
#: (:meth:`KrakenDevice.set_lcd_sensor_frame`) is known to be stable: it was
#: developed and soak-tested on the Kraken 2024 Elite (1e71:3012).  Every other
#: Z3-class model reported so far -- the Z53/Z63/Z73 (0x3008, issue #8) and a
#: "Kraken 360" on the nzxt_kraken3 kernel driver (issue #9) -- either wedged
#: its LCD bucket memory or desynced the HID stream on every ring frame, while
#: the driver's full per-frame ``set_screen("static")`` upload ran for hours
#: without a single error.  So the ``"auto"`` streaming mode only uses the ring
#: on these products and sends everything else down the static path.  The LCD
#: "Streaming" setting can force either path.
_LCD_RING_STREAM_PRODUCTS = frozenset({0x3012})

#: Held ring frames (HID read desync, or a bucket setup/switch the firmware
#: refused -- not a refused delete, see :meth:`KrakenDevice._note_lcd_frame_stuck`) within the last :data:`_LCD_RING_TROUBLE_WINDOW` ring
#: frames after which ``"auto"`` gives the ring up for the rest of the session
#: and falls back to full static uploads.  Counted over a window, not as a
#: streak: with a second reader on the HID stream (issue #11, the nzxt_kraken3
#: kernel driver) desyncs and refused setups interleave with frames that do
#: land -- some of them garbled -- so a consecutive count never got there.
#: Issue #9's desync on every frame still trips it after 5 frames, below
#: :data:`_LCD_DESYNC_RECONNECT_THRESHOLD` on purpose -- fall back before
#: escalating to a reconnect.
_LCD_RING_TROUBLE_FALLBACK = 5
_LCD_RING_TROUBLE_WINDOW = 20

#: Valid values of :attr:`KrakenDevice.lcd_stream_mode` / ``LcdConfig.sensor_stream``.
LCD_STREAM_MODES = ("auto", "ring", "static")


class _BucketFailureWatcher(logging.Handler):
    """Detects the driver's swallowed LCD bucket-transfer failures.

    The kraken3 driver only *logs* "Failed to setup bucket for data transfer"
    (and "Failed to switch active bucket") and then returns as if the upload
    succeeded -- leaving an empty/garbage bucket on screen.  This handler flips a
    flag the device wrapper checks after each upload so it can clear the buckets
    and retry (see :meth:`KrakenDevice._set_screen`).  The device's bucket memory
    fills after ~30 same-size frames and the driver's own exhaustion-reset is
    unreliable on the 2024 Elite, so sensor mode goes permanently dark without
    this recovery.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.failed = False

    def reset(self) -> None:
        self.failed = False

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if "Failed to setup bucket" in msg or "Failed to switch active bucket" in msg:
            self.failed = True


#: Vendor id for NZXT (all Kraken devices).
_NZXT_VENDOR_ID = 0x1E71

# Exceptions the liquidctl driver can raise from ``set_screen`` that are
# *recoverable* content/validation problems on a healthy, connected device (an
# oversized GIF, a missing/non-image path, an out-of-range value).  These must NOT
# mark the device disconnected (which would cause a spurious reconnect storm), so
# they are caught and turned into a plain ``False`` return.  Pillow's
# ``UnidentifiedImageError`` (raised by ``Image.open`` on a non-image) is added
# when Pillow is importable; it subclasses ``OSError`` but is a validation error,
# not a device-I/O error, so it is matched here *before* the broad ``Exception``
# handler that does disconnect.
_RECOVERABLE_SCREEN_ERRORS: tuple[type[BaseException], ...] = (
    AssertionError,
    FileNotFoundError,
    ValueError,
)
try:  # pragma: no cover - Pillow is a backend dependency but guard anyway
    from PIL import UnidentifiedImageError as _UnidentifiedImageError

    _RECOVERABLE_SCREEN_ERRORS = _RECOVERABLE_SCREEN_ERRORS + (_UnidentifiedImageError,)
except Exception:  # pragma: no cover - Pillow missing/old
    pass

# Status / initialize label fragments (lower-cased substring matches).
_LBL_LIQUID_TEMP = "liquid temperature"
_LBL_PUMP_SPEED = "pump speed"
_LBL_PUMP_DUTY = "pump duty"
_LBL_FAN_SPEED = "fan speed"
_LBL_FAN_DUTY = "fan duty"
_LBL_FIRMWARE = "firmware"
_LBL_LCD_BRIGHTNESS = "brightness"
_LBL_LCD_ORIENTATION = "orientation"

# --------------------------------------------------------------------------- #
# Native LED control (NZXT HUE2 "Direct" path).  Every byte layout below is
# taken from the confirmed sections of PROTOCOL.md (§2 channel map, §3 init,
# §4 direct write, §6 discovery) -- NOTHING from §7 (do-not-use) or §9 (FYI
# hardware-effect tables).  All of it is encapsulated here; nothing byte-level
# leaks above device.py.
# --------------------------------------------------------------------------- #

#: App lighting channel name -> wire mask written into HID byte ``0x02``
#: (PROTOCOL.md §2: ring = channel 0 = mask ``1<<0``, fans = channel 1 = ``1<<1``).
LIGHTING_CHANNELS: dict[str, int] = {"ring": 0x01, "fans": 0x02}

#: HID report length for the lighting (HUE2) path; right-zero-padded (PROTOCOL.md
#: §3 / kraken3.py ``_WRITE_LENGTH``/``_READ_LENGTH``).
_LIGHTING_REPORT_LENGTH = 64

#: Reads to attempt while waiting for the ``0x21 0x03`` lighting-info reply
#: (mirrors kraken3.py ``_MAX_READ_ATTEMPTS``).
_LIGHTING_MAX_READ_ATTEMPTS = 12

#: Bytes per LED on the wire: one G, R, B triplet (PROTOCOL.md §4).
_BYTES_PER_LED = 3

#: First report (``0x22 0x10``) carries up to 20 LEDs = 60 colour bytes; the rest
#: spill into the ``0x22 0x11`` continuation (PROTOCOL.md §4, Quirk A workaround).
_LEDS_PER_PACKET = 20
_COLOR_BYTES_PER_PACKET = _LEDS_PER_PACKET * _BYTES_PER_LED  # 60

#: Discovery: ``0x20 0x03`` request and its ``0x21 0x03`` reply prefix
#: (PROTOCOL.md §3 step 2 / §6).
_LIGHTING_INFO_REQUEST = [0x20, 0x03]
_LIGHTING_INFO_REPLY_PREFIX = (0x21, 0x03)

#: ``0x20 0x03`` reply layout (PROTOCOL.md §6): channel count at byte 14,
#: accessory ids start at byte 15 with a stride of 6 slots per channel.
_LIGHTING_INFO_CHANNEL_COUNT_OFFSET = 14
_LIGHTING_INFO_ACCESSORY_OFFSET = 15
_HUE2_MAX_ACCESSORIES_IN_CHANNEL = 6

#: Accessory id -> LED count, using the OpenRGB-authoritative counts called out
#: in PROTOCOL.md §6 (the installed liquidctl enum does NOT name 0x1E / 0x18, so
#: we keep our own table rather than relying on it).  Unknown ids fall back to
#: ``_FALLBACK_ACCESSORY_LEDS`` with a log line.
_ACCESSORY_LED_COUNTS: dict[int, int] = {
    0x1E: 24,  # Kraken 2024 Elite Pump Ring
    0x17: 8,   # F140 RGB Core (per-fan)
    0x18: 8,   # F120 RGB Core (per-fan)
    0x1B: 24,  # RGB Core radiator-kit aggregate (HW-CONFIRMED 2026-06-02: our unit
    #            reports a single 0x1B on the fan channel; 24-LED frames light the
    #            entire chain — see PROTOCOL.md §11)
    0x1C: 16,  # F280 RGB Core (radiator-kit aggregate, 2x 8-LED fans) —
    #            HW-CONFIRMED by a Kraken 2024 Elite 280 RGB owner (issue #5)
    0x1D: 24,  # F360 RGB Core (radiator-kit aggregate)
    0x29: 16,  # Kraken 2024 Plus 240 fans (2x 8 LEDs) — HW-CONFIRMED by a
    #            Kraken 2024 Plus 240 RGB owner (issue #12). The Plus has no
    #            pump ring: this id arrives on channel 0, the "ring" channel.
    0x2A: 24,  # Kraken 2024 Plus 360 fans (3x 8 LEDs) — from OpenRGB's table,
    #            not hardware-tested here
}
_FALLBACK_ACCESSORY_LEDS = 8

#: Fallback LED counts when ``query_lighting_info()`` never succeeded
#: (PROTOCOL.md §11: our unit reports ring 24 / fans 24).
_FALLBACK_LED_COUNTS: dict[str, int] = {"ring": 24, "fans": 24}

#: Apply-packet (``0x22 0xA0``) byte-7 variants (PROTOCOL.md §4 + §11):
#: index 0 = OpenRGB (0x28) — HW-CONFIRMED on our unit 2026-06-02 (full ring and
#: fan chain lit first try; variant 1 never needed).  Index 1 = liquidctl
#: super-fixed (0x08), kept only for the probe's A/B path.  The only difference
#: between the two 16-byte templates is this byte.
_APPLY_VARIANTS: tuple[tuple[int, ...], ...] = (
    # OpenRGB SendApply (verbatim): byte 0x07 = 0x28.  DEFAULT.
    (0x22, 0xA0, 0x00, 0x00, 0x01, 0x00, 0x00, 0x28, 0x00, 0x00, 0x80, 0x00, 0x32, 0x00, 0x00, 0x01),
    # liquidctl super-fixed apply: byte 0x07 = 0x08.
    (0x22, 0xA0, 0x00, 0x00, 0x01, 0x00, 0x00, 0x08, 0x00, 0x00, 0x80, 0x00, 0x32, 0x00, 0x00, 0x01),
)
#: Byte index of the channel mask inside an apply template.
_APPLY_MASK_OFFSET = 2


@dataclass
class LightingInfo:
    """Parsed ``0x20 0x03`` lighting/accessory reply (PROTOCOL.md §6).

    ``accessories`` maps each app channel name to the list of non-zero accessory
    ids found in that channel's slots; ``led_counts`` maps each channel name to
    the summed LED count (ring is expected to report 24).
    """

    channel_count: int
    accessories: dict[str, list[int]]
    led_counts: dict[str, int]


@dataclass
class DeviceStatus:
    """A single snapshot of the cooler's reported telemetry.

    ``connected`` is ``False`` (and all readings ``None``) whenever the most
    recent status read failed or the device is not connected.
    """

    liquid_temp: float | None
    pump_rpm: int | None
    pump_duty: int | None
    fan_rpm: int | None
    fan_duty: int | None
    connected: bool
    timestamp: float  # time.monotonic()

    @classmethod
    def disconnected(cls) -> "DeviceStatus":
        """Return an all-``None`` snapshot flagged as disconnected."""
        return cls(
            liquid_temp=None,
            pump_rpm=None,
            pump_duty=None,
            fan_rpm=None,
            fan_duty=None,
            connected=False,
            timestamp=time.monotonic(),
        )


class KrakenDevice:
    """Thread-safe facade over a single NZXT Kraken Z3-class cooler."""

    # Speed channel duty clamps (mirrors the firmware/driver limits).
    PUMP_DUTY_MIN, PUMP_DUTY_MAX = 20, 100
    FAN_DUTY_MIN, FAN_DUTY_MAX = 0, 100

    #: Liquid temperature at/above which profiles are normalized to 100 % duty.
    CRITICAL_TEMP = 59

    #: Round LCD resolution (px).
    LCD_RESOLUTION = (640, 640)

    def __init__(self) -> None:
        """Construct the wrapper.  Does **not** touch hardware."""
        self._lock = threading.RLock()
        self._dev: Any | None = None
        self._connected: bool = False
        self._description: str = ""
        #: USB product id of the connected cooler (e.g. 0x3012), ``None`` until
        #: connected.  Selects the sensor-frame streaming path in ``"auto"`` mode.
        self.product_id: int | None = None
        #: Name of the kernel hwmon driver bound to the cooler (``"nzxt_kraken3"``),
        #: ``None`` if none is.  Since Linux 7.3 it also binds the 2024 Elite
        #: (issue #11); it shares the HID stream with us, which the ring cannot
        #: survive, so ``"auto"`` streams via full static uploads while it is bound.
        self.kernel_driver: str | None = None
        self.firmware_version: str = ""
        #: Sensor-screen streaming path: ``"auto"`` (ring on products in
        #: :data:`_LCD_RING_STREAM_PRODUCTS`, static elsewhere, static after the
        #: ring misbehaves), ``"ring"`` (always the bucket ring) or ``"static"``
        #: (always the driver's full per-frame upload).  Set by the engine from
        #: ``LcdConfig.sensor_stream``.
        self.lcd_stream_mode: str = "auto"
        #: Latched for the rest of the process once ``"auto"`` has given up on
        #: the ring for this cooler (wedged bucket memory or repeated held frames).
        #: Deliberately NOT cleared by a reconnect: the reconnect is what clears
        #: the wedge, and re-trying the ring after it is the loop in issue #8.
        self._lcd_ring_fallback: bool = False
        #: Latched once a duty write via the kernel hwmon driver's sysfs was
        #: refused (EACCES: the pwm/curve attributes are root-only by default);
        #: later writes go straight to the HID interface (issue #10).
        self._hwmon_direct: bool = False
        self.lcd_brightness: int = 50
        self.lcd_orientation: int = 0
        #: Parsed lighting/accessory info; ``None`` until a successful
        #: :meth:`query_lighting_info` (which is best-effort during connect()).
        self.lighting_info: LightingInfo | None = None
        #: Raw bytes of the most recent ``0x21 0x03`` lighting-info reply, kept
        #: verbatim so the hardware probe can hex-dump it for PROTOCOL.md §10.3
        #: (no raw dump from a real 3012 exists yet).  ``None`` until a reply with
        #: the ``0x21 0x03`` prefix has been read.
        self.last_lighting_reply: list[int] | None = None
        #: Watches the driver logger for swallowed LCD bucket failures so uploads
        #: can self-heal (installed once, lazily, in :meth:`_set_screen`).
        self._bucket_watcher: _BucketFailureWatcher | None = None
        #: While True (set only around image/GIF uploads), the driver's LCD
        #: bucket-switch is gated so a contention-failed frame never reaches the
        #: panel: the firmware-liquid switch the driver uses for its memory reset
        #: is suppressed, and switching to a bucket whose setup failed is refused
        #: (the panel holds the last good frame). See :meth:`_install_lcd_switch_guard`.
        self._lcd_guard_active: bool = False
        #: Per-bucket result of the most recent ``_setup_bucket`` while guarding.
        self._lcd_setup_ok: dict[int, bool] = {}
        #: Data bucket the driver last switched the panel to during a guarded
        #: upload; lets :meth:`set_lcd_gif` repeat that switch once the firmware
        #: is ready (see :data:`_LCD_GIF_SWITCH_REASSERT_DELAYS`).
        self._lcd_last_data_bucket: int | None = None
        #: Believed position in the LCD bucket ring (0..``_LCD_RING_BUCKETS``-1) of
        #: the frame last successfully switched to -- i.e. what *should* be on
        #: screen.  ``None`` until the first sensor frame lands.  May drift from the
        #: firmware's actual displayed bucket on a silent switch de-sync; the ring
        #: is sized so that drift never blanks the panel.  See
        #: :meth:`set_lcd_sensor_frame`.
        self._lcd_ring_pos: int | None = None
        #: Count of consecutive streamed-frame bucket failures, to trigger a
        #: reconnect once the firmware's LCD memory is wedged (see
        #: :data:`_LCD_FAIL_RECONNECT_THRESHOLD` / :meth:`_note_lcd_frame_stuck`).
        self._lcd_consec_fail: int = 0
        #: Count of consecutive HID read desyncs, tracked separately from
        #: :attr:`_lcd_consec_fail` so a crowded read stream never masquerades as
        #: wedged bucket memory (see :data:`_LCD_DESYNC_RECONNECT_THRESHOLD`).
        self._lcd_desync_consec: int = 0
        #: Outcome of the most recent ring frames (``True`` = held), for the
        #: ``"auto"`` fallback (:data:`_LCD_RING_TROUBLE_FALLBACK`).
        self._lcd_ring_recent: deque[bool] = deque(maxlen=_LCD_RING_TROUBLE_WINDOW)
        #: Latched when the USB *bulk* interface (image/GIF/sensor-frame uploads)
        #: fails with EBUSY/EACCES.  The HID side keeps working, so we stay
        #: connected and simply stop attempting bulk uploads until a manual
        #: static/GIF apply succeeds or the device reconnects (issue #1: the
        #: "(broken)" 2023 Elite 0x300C never frees its bulk interface).
        self._lcd_bulk_unavailable: bool = False
        #: True when the panel is NOT known to be in image/bucket display mode --
        #: a fresh connect, or after a liquid/static/gif :meth:`_set_screen` left it
        #: in firmware-liquid (or another) display mode.  The lightweight
        #: double-buffer ``_switch_bucket`` can only swap the active bucket; it
        #: cannot re-establish image display mode, so while this is set the next
        #: streamed frame is routed through the driver's full ``set_screen("static")``
        #: path (which does).  Otherwise a liquid->sensors switch leaves the panel
        #: black (empty bucket) with no error.  See :meth:`set_lcd_sensor_frame`.
        self._lcd_stream_needs_reinit: bool = True

    def _ensure_bucket_watcher(self) -> _BucketFailureWatcher:
        """Install (once) and return the driver bucket-failure watcher."""
        if self._bucket_watcher is None:
            self._bucket_watcher = _BucketFailureWatcher()
            logging.getLogger(_DRIVER_LOGGER_NAME).addHandler(self._bucket_watcher)
        return self._bucket_watcher

    def _install_lcd_switch_guard(self, dev: Any) -> None:
        """Wrap the driver's bucket setup/switch so a bad frame never displays.

        The kraken3 image-upload path (``_send_data``) switches the panel to the
        freshly-written bucket even when ``_setup_bucket`` failed (HID contention
        wrote nothing valid) -- which flashes the firmware screen mid-stream. We
        wrap both primitives once: while ``_lcd_guard_active`` (set only around
        image/GIF uploads) the wrapper records each setup result and refuses to
        switch to a *data* bucket whose setup failed, so the panel holds the last
        good frame until a retry lands. The driver's memory-reset liquid switch
        (mode ``0x2``) is deliberately NOT blocked -- it is required to free the
        active bucket during a clear. Outside guarded uploads (e.g. an explicit
        liquid-mode request) both pass straight through. No-op if the private
        primitives are absent.
        """
        if getattr(dev, "_ok_switch_guard_installed", False):
            return
        if not (hasattr(dev, "_setup_bucket") and hasattr(dev, "_switch_bucket")):
            logger.debug("LCD switch guard not installed: driver primitives absent")
            return
        orig_setup = dev._setup_bucket
        orig_switch = dev._switch_bucket

        def guarded_setup(start_index, end_index, mem_start, mem_size):
            ok = orig_setup(start_index, end_index, mem_start, mem_size)
            if self._lcd_guard_active:
                self._lcd_setup_ok[start_index] = bool(ok)
            return ok

        def guarded_switch(bucket_index, mode=0x4):
            # NB: we must NOT suppress the mode 0x2 (liquid) switch -- the driver
            # uses it inside _delete_all_buckets to move the panel off the active
            # data bucket so it can be freed; blocking it leaves memory full and
            # every later upload fails (permanent dark). We only refuse switching
            # to a *data* bucket whose setup failed, so a contention-failed frame
            # holds the last good image instead of flashing on screen.
            if self._lcd_guard_active and mode != 0x2:
                if not self._lcd_setup_ok.get(bucket_index, True):
                    return False
                self._lcd_last_data_bucket = bucket_index
            return orig_switch(bucket_index, mode)

        dev._setup_bucket = guarded_setup
        dev._switch_bucket = guarded_switch
        dev._ok_switch_guard_installed = True
        logger.debug("LCD switch guard installed")

    # --------------------------------------------------------------- discovery
    def connect(self) -> bool:
        """Find, open and initialize the cooler.

        Enumerates liquidctl devices, picks the first NZXT (``0x1e71``)
        :class:`KrakenZ3` instance, opens it, and runs ``initialize()`` to learn
        the firmware version and current LCD brightness/orientation.

        Idempotent: returns ``True`` immediately if already connected.  Returns
        ``False`` (and logs) on any failure, leaving the device disconnected.
        """
        with self._lock:
            if self._connected and self._dev is not None:
                return True

            # Lazy import: importing this module must never touch hardware.
            try:
                from liquidctl import find_liquidctl_devices
                from liquidctl.driver.kraken3 import KrakenZ3
            except Exception:
                logger.exception("liquidctl is not importable; cannot connect")
                self._mark_disconnected()
                return False

            try:
                candidates = list(find_liquidctl_devices())
            except Exception:
                logger.exception("find_liquidctl_devices() failed")
                self._mark_disconnected()
                return False

            chosen = None
            for dev in candidates:
                try:
                    vendor_id = getattr(dev, "vendor_id", None)
                except Exception:  # pragma: no cover - defensive
                    vendor_id = None
                if isinstance(dev, KrakenZ3) and vendor_id == _NZXT_VENDOR_ID:
                    chosen = dev
                    break

            if chosen is None:
                logger.warning(
                    "No NZXT Kraken Z3 device found among %d liquidctl device(s)",
                    len(candidates),
                )
                self._mark_disconnected()
                return False

            try:
                chosen.connect()
            except Exception:
                logger.exception("Failed to connect() to the Kraken device")
                self._safe_disconnect(chosen)
                self._mark_disconnected()
                return False

            try:
                init_status = chosen.initialize()
            except Exception:
                logger.exception("Failed to initialize() the Kraken device")
                self._safe_disconnect(chosen)
                self._mark_disconnected()
                return False

            self._dev = chosen
            self._connected = True
            self._description = str(getattr(chosen, "description", "") or "")
            try:
                self.product_id = int(getattr(chosen, "product_id", None))
            except (TypeError, ValueError):
                self.product_id = None
            hwmon = getattr(chosen, "_hwmon", None)
            self.kernel_driver = (getattr(hwmon, "driver", None) or "nzxt_kraken3") if hwmon else None
            self._lcd_ring_recent.clear()
            # Fresh handles: let the hwmon path prove itself again (a udev rule
            # may have been installed since).
            self._hwmon_direct = False
            self._install_lcd_switch_guard(chosen)
            # Fresh device: no ring slot is displayed yet, and the panel is in its
            # firmware-stored display mode -- force a full re-init on the first
            # streamed frame so image display mode is established cleanly.
            self._lcd_ring_pos = None
            self._lcd_stream_needs_reinit = True
            # Fresh handles: give the bulk interface another chance.
            self._lcd_bulk_unavailable = False
            self._apply_init_status(init_status)
            logger.info(
                "Connected to %s (fw=%s, brightness=%d%%, orientation=%d°)",
                self._description or "Kraken device",
                self.firmware_version or "?",
                self.lcd_brightness,
                self.lcd_orientation,
            )
            if self.kernel_driver and self.lcd_stream_mode == "auto":
                logger.info(
                    "%s kernel driver is bound to the cooler; streaming sensor frames "
                    "as full static uploads (blacklist the module to use the "
                    "flicker-free ring, see README)",
                    self.kernel_driver,
                )

            # Best-effort lighting discovery (PROTOCOL.md §3 step 2 / §6).  A
            # failure here must NOT fail the connection: lighting is optional and
            # callers fall back to the default LED counts.  ``query_lighting_info``
            # re-enters the RLock (re-entrant), never raises, and -- crucially --
            # never tears down the connection on its own I/O error (a genuine
            # disconnect is caught by the next get_status).  We still return the
            # live ``_connected`` flag rather than a bare ``True`` so the result is
            # always honest about the connection state.
            self.query_lighting_info()
            return self._connected

    def disconnect(self) -> None:
        """Disconnect from the device if connected.  Always safe to call."""
        with self._lock:
            self._mark_disconnected()

    # ----------------------------------------------------------- introspection
    @property
    def is_connected(self) -> bool:
        """Whether a device is currently open and usable."""
        with self._lock:
            return self._connected and self._dev is not None

    @property
    def description(self) -> str:
        """Human-readable device description, or ``""`` when disconnected."""
        with self._lock:
            return self._description if self.is_connected else ""

    @property
    def lcd_bulk_unavailable(self) -> bool:
        """True when LCD image uploads are latched off (bulk EBUSY/EACCES).

        Cooling/lighting/HID screens keep working; the engine uses this to stop
        rendering+pushing sensor frames and to surface one clear error instead
        of a reconnect storm (issue #1).
        """
        with self._lock:
            return self._lcd_bulk_unavailable

    # -------------------------------------------------------------- telemetry
    def get_status(self) -> DeviceStatus:
        """Read a telemetry snapshot.

        On any driver error the device is marked disconnected and an all-``None``
        :class:`DeviceStatus` (``connected=False``) is returned.
        """
        with self._lock:
            if self._dev is None or not self._connected:
                return DeviceStatus.disconnected()
            try:
                raw = self._dev.get_status()
            except Exception:
                logger.exception("get_status() failed; marking device disconnected")
                self._mark_disconnected()
                return DeviceStatus.disconnected()

            parsed = _parse_tuples(raw)
            return DeviceStatus(
                liquid_temp=_get_float(parsed, _LBL_LIQUID_TEMP),
                pump_rpm=_get_int(parsed, _LBL_PUMP_SPEED),
                pump_duty=_get_int(parsed, _LBL_PUMP_DUTY),
                fan_rpm=_get_int(parsed, _LBL_FAN_SPEED),
                fan_duty=_get_int(parsed, _LBL_FAN_DUTY),
                connected=True,
                timestamp=time.monotonic(),
            )

    # ----------------------------------------------------------------- cooling
    def set_speed_profile(self, channel: str, points: list[tuple[float, int]]) -> bool:
        """Write a liquid-temp duty profile for ``channel`` (``pump``/``fan``).

        The driver normalizes/interpolates the profile to a 40-point firmware
        curve.  Returns ``True`` on success, ``False`` (logged) on failure; an
        I/O failure marks the device disconnected.
        """
        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("set_speed_profile(%s): device not connected", channel)
                return False
            try:
                self._duty_write(
                    f"set_speed_profile({channel})",
                    self._dev.set_speed_profile,
                    channel,
                    list(points),
                )
                return True
            except Exception:
                logger.exception(
                    "set_speed_profile(%s, %r) failed", channel, points
                )
                self._mark_disconnected()
                return False

    def _duty_write(self, what: str, call: Any, *args: Any) -> None:
        """Run a driver duty write, surviving a root-only hwmon sysfs.

        With the ``nzxt_kraken3`` kernel driver bound, liquidctl writes duty
        curves/fixed speeds to the driver's hwmon attributes
        (``temp1_auto_point*_pwm``, ``pwm1`` ...) instead of the HID interface.
        Those files are ``root:root 0200`` by default, so an ordinary user gets
        ``PermissionError`` -- which used to be treated as a dead device and
        kicked off a disconnect/reconnect/reapply loop (issue #10).  The cooler
        is fine and the HID node is already ours (udev rule), so retry the write
        with ``direct_access=True`` and keep using direct writes for the rest of
        this connection.  The one-time warning points at the hwmon udev rule for
        people who prefer the kernel-driver path.
        """
        try:
            call(*args, direct_access=self._hwmon_direct)
        except PermissionError as exc:
            if self._hwmon_direct:
                raise
            logger.warning(
                "%s: the kernel driver's hwmon attributes are not writable by this "
                "user (%s); writing cooling settings directly over HID instead. To "
                "use the kernel driver's hwmon path, install the hwmon udev rule "
                "(README, Permissions).",
                what,
                exc,
            )
            self._hwmon_direct = True
            call(*args, direct_access=True)

    def set_fixed_speed(self, channel: str, duty: int) -> bool:
        """Set ``channel`` to a flat ``duty`` (clamped to the channel limits)."""
        clamped = self._clamp_duty(channel, duty)
        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("set_fixed_speed(%s): device not connected", channel)
                return False
            try:
                self._duty_write(
                    f"set_fixed_speed({channel})",
                    self._dev.set_fixed_speed,
                    channel,
                    clamped,
                )
                logger.info("Set %s fixed speed to %d%%", channel, clamped)
                return True
            except Exception:
                logger.exception(
                    "set_fixed_speed(%s, %d) failed", channel, clamped
                )
                self._mark_disconnected()
                return False

    # --------------------------------------------------------------------- LCD
    def set_lcd_brightness(self, value: int) -> bool:
        """Set LCD brightness (0-100 %).  Updates :attr:`lcd_brightness`."""
        clamped = _clamp(int(value), 0, 100)
        if self._set_screen("brightness", clamped):
            with self._lock:
                self.lcd_brightness = clamped
            return True
        return False

    def set_lcd_orientation(self, degrees: int) -> bool:
        """Set LCD orientation (0/90/180/270 °).  Updates :attr:`lcd_orientation`."""
        deg = int(degrees)
        if deg not in (0, 90, 180, 270):
            logger.warning("Invalid LCD orientation %r; ignoring", degrees)
            return False
        if self._set_screen("orientation", deg):
            with self._lock:
                self.lcd_orientation = deg
            return True
        return False

    def request_lcd_reinit(self) -> None:
        """Force the next streamed sensor frame through the full image-mode path.

        Sets the same flag a fresh connect / mode switch sets, so the next
        :meth:`set_lcd_sensor_frame` runs the full liquid->image mode-cycle
        recovery (the automated form of the manual "switch LCD mode and back")
        and resets the double-buffer.  Used by the engine's periodic LCD self-heal
        to recover a silently-blacked panel (an HID reply de-sync can desync the
        double-buffer with no error logged; the panel can't be read back to detect
        it, so the recovery runs unconditionally on a schedule).
        """
        self._lcd_stream_needs_reinit = True

    def set_lcd_liquid_mode(self) -> bool:
        """Switch the LCD to the firmware liquid-temperature screen."""
        ok = self._set_screen("liquid", None)
        # The panel is now in firmware-liquid display mode (and its bucket memory
        # was reset); a later switch back to sensor streaming must re-establish
        # image display mode via the full path, not just a bucket switch.
        self._lcd_stream_needs_reinit = True
        return ok

    def set_lcd_static(self, image_path: str) -> bool:
        """Upload a static image to the LCD (blocking; ~0.1-1 s)."""
        ok = self._set_screen("static", str(image_path))
        # Driver-managed buckets now own the panel; the double-buffer streamer's
        # bookkeeping is stale, so a return to sensors must re-init (see flag).
        self._lcd_stream_needs_reinit = True
        return ok

    def set_lcd_gif(self, gif_path: str) -> bool:
        """Upload an animated GIF to the LCD (blocking)."""
        self._lcd_last_data_bucket = None
        self._free_lcd_buckets_for_gif()
        ok = self._set_screen("gif", str(gif_path))
        self._lcd_stream_needs_reinit = True
        if ok:
            self._reassert_gif_switch()
        return ok

    def _free_lcd_buckets_for_gif(self) -> None:
        """Empty the LCD buckets before a GIF upload. Best-effort, never raises.

        A GIF takes up to the whole bucket memory, and the firmware refuses to
        delete the bucket that is on screen.  Without this, re-applying a GIF
        while one is playing costs two full uploads that the firmware rejects
        before the retry path clears the buckets anyway (~7 s for an 11 MB
        file).  Clearing first shows the liquid screen for the duration of the
        upload, which is what the retry path ended up doing too.
        """
        with self._lock:
            dev = self._dev
            if dev is None or not self._connected:
                return
            try:
                self._flush_hid_reports("gif pre-clear")
                dev._delete_all_buckets()  # noqa: SLF001
            except AssertionError as exc:
                self._flush_hid_reports("gif pre-clear")
                logger.debug("LCD gif: bucket pre-clear got no reply (%s)", exc)
            except Exception:  # noqa: BLE001 - the upload that follows reports real I/O loss
                logger.debug("LCD gif: bucket pre-clear failed", exc_info=True)

    def _reassert_gif_switch(self) -> None:
        """Repeat the bucket switch after a GIF upload. Best-effort, never raises.

        The firmware accepts the driver's switch, sent the instant the transfer
        ends, without acting on it while it is still taking in a large GIF, so
        the panel stays on the previous screen.  Repeating the switch a moment
        later is what actually puts the GIF on screen.  The lock is released
        while waiting so cooling and status reads are not held up.
        """
        bucket = self._lcd_last_data_bucket
        if bucket is None:
            return
        for delay in _LCD_GIF_SWITCH_REASSERT_DELAYS:
            time.sleep(delay)
            with self._lock:
                dev = self._dev
                if dev is None or not self._connected:
                    return
                try:
                    # Match the reply by prefix: the driver's own switch reads
                    # whichever report comes next, usually a status broadcast.
                    self._flush_hid_reports("gif switch")
                    dev._write([0x38, 0x1, 0x4, bucket])  # noqa: SLF001
                    accepted = dev._read_until_first_match(  # noqa: SLF001
                        {b"\x39\x01": lambda msg: msg[14] == 0x1}
                    )
                    logger.debug("LCD gif: re-sent switch to bucket %d (accepted=%s)", bucket, accepted)
                except AssertionError as exc:
                    self._flush_hid_reports("gif switch")
                    logger.debug("LCD gif: switch re-send got no reply (%s)", exc)
                except Exception:  # noqa: BLE001 - the next device call reports real I/O loss
                    logger.debug("LCD gif: switch re-send failed", exc_info=True)
                    return

    #: Names of the private liquidctl primitives the double-buffered sensor
    #: uploader needs; absence (older/newer driver) falls back to set_lcd_static.
    _DB_PRIMITIVES = (
        "_prepare_static_file",
        "_setup_bucket",
        "_write_then_read",
        "_bulk_write",
        "_write",
        "_switch_bucket",
        "_delete_bucket",
    )

    def set_lcd_sensor_frame(self, image_path: str) -> bool:
        """Upload one streamed sensor frame, flicker-free, via a bucket ring.

        Continuous frame streaming through the driver's ``set_screen`` glitches
        the panel: it rotates through 16 buckets (exhausting memory ~every 30
        frames, which forces a clear that flips to the firmware liquid screen),
        and it switches the display to each freshly-allocated bucket even on a
        failed/partial write.  Instead we keep our own ring of
        :data:`_LCD_RING_BUCKETS` fixed-offset buckets and write the OLDEST one
        fully, then switch to it only when every step succeeded.  We never reuse a
        bucket that could still be on screen, so there is no rotation/exhaustion
        (no clears, no liquid flash) and a failed upload simply leaves the previous
        frame up.

        Crucially this also survives a *silent* switch de-sync: the driver's
        ``_switch_bucket`` reads a reply and returns ``response[14] == 0x1``, which
        on an out-of-order/stale reply can be a false positive -- the firmware
        never actually switched, but we think it did.  With only two buckets the
        next frame would then reuse (delete) the bucket actually on screen and the
        panel goes black with nothing logged.  With a ring of N>=3 the bucket we
        reuse is the oldest, never the displayed one (even after several
        consecutive de-syncs), so the worst case is a one-frame-stale image that
        self-corrects on the next good switch -- not a black screen.

        Falls back to :meth:`set_lcd_static` if the driver lacks the private
        primitives this relies on (it pins liquidctl, so they are present).
        Returns ``True`` only when a new frame reached the panel.
        """
        # First frame after a fresh connect, a liquid/static/gif switch, or a
        # self-heal: re-establish the panel's image display mode.  A plain static
        # re-push only does a mode-0x4 bucket switch -- the very op that silently
        # false-positives on an HID reply de-sync, so it CANNOT un-wedge a panel
        # that has silently gone black (proven in the field: repeated static
        # re-pushes left the screen black).  Replicate the manual recovery that
        # DOES work -- "switch to another LCD mode and back": force the firmware
        # into its built-in liquid display mode first (mode 0x2, a deeper reset of
        # the display pipeline + bucket memory), THEN re-establish image mode with
        # the static upload.  ``set_screen("liquid")`` is called directly (not via
        # set_lcd_liquid_mode) so it doesn't re-arm the reinit flag.  Done outside
        # the lock because ``_set_screen`` acquires it itself.
        # Bulk latched off (EBUSY/EACCES): every path below needs the bulk
        # interface, so skip cheaply instead of hammering a claim that cannot
        # succeed every 2 s (the engine also stops rendering; see
        # :attr:`lcd_bulk_unavailable`).
        if self.lcd_bulk_unavailable:
            logger.debug("set_lcd_sensor_frame: LCD bulk unavailable; skipping")
            return False
        if self._lcd_stream_needs_reinit:
            self._set_screen("liquid", None)  # deep display-pipeline reset (un-wedge)
            ok = self._set_screen("static", str(image_path))
            if ok:
                with self._lock:
                    self._lcd_ring_pos = None
                    self._lcd_stream_needs_reinit = False
                    self._lcd_consec_fail = 0
            return ok
        if self.lcd_stream_path() == "static":
            # The driver's full upload (delete-all + setup + bulk + switch) per
            # frame.  Heavier on the bus than the ring, but it is the path the
            # Z53/Z63/Z73 and the nzxt_kraken3-bound Kraken 360 run stably on
            # (issues #8/#9: 2349 frames, zero errors, on a Z73 fw 5.11.0).
            return self._set_screen("static", str(image_path))
        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("set_lcd_sensor_frame: device not connected")
                return False
            dev = self._dev
            if not all(hasattr(dev, n) for n in self._DB_PRIMITIVES) or (
                getattr(dev, "bulk_device", None) is None
            ):
                logger.debug("double-buffer primitives unavailable; using set_lcd_static")
                return self._set_screen("static", str(image_path))

            try:
                data = dev._prepare_static_file(str(image_path), getattr(dev, "orientation", 0))
            except _RECOVERABLE_SCREEN_ERRORS as exc:
                logger.warning("sensor frame: image prepare failed (%s)", exc)
                return False
            except Exception:
                logger.exception("sensor frame: image prepare crashed")
                return False

            # Replicate the driver's static bulk-transfer framing (set_screen
            # "static" -> _send_data with bulkInfo [0x02, 0,0,0] + len32).
            bulk_info = [0x02, 0x0, 0x0, 0x0] + list(len(data).to_bytes(4, "little"))
            header = [0x12, 0xFA, 0x01, 0xE8, 0xAB, 0xCD, 0xEF, 0x98, 0x76, 0x54, 0x32, 0x10] + bulk_info
            data_size = math.ceil((len(header) + len(data)) / 1024)

            # Ring of N CONTIGUOUS, non-overlapping slots, each exactly one frame
            # wide (``data_size`` -- raw RGBA, constant for a given resolution).
            # Advance to the next slot (the OLDEST, written N-1 frames ago) so we
            # never reuse the bucket currently on screen even if our pointer has
            # drifted from the firmware's after a silent switch de-sync. Slots are
            # packed back-to-back from offset 0 (slot i at i*data_size), mirroring
            # the original adjacent two-buffer layout: the firmware accepts
            # contiguous bucket memory but rejects a setup that leaves a GAP (an
            # earlier attempt that spaced slots across all memory failed setup on
            # every non-zero slot -> every frame fell back to set_screen("static"),
            # i.e. a full per-frame reload).
            if _LCD_RING_BUCKETS * data_size >= _LCD_TOTAL_MEMORY:
                logger.debug("frame too big to fit the bucket ring; using set_lcd_static")
                return self._set_screen("static", str(image_path))
            prev = self._lcd_ring_pos
            target = 0 if prev is None else (prev + 1) % _LCD_RING_BUCKETS

            try:
                dev._write_then_read([0x36, 0x03])  # transfer preamble (per _send_data)
                # Reuse the OLDEST ring slot (target); with N>=3 it is never the
                # displayed one, so the panel keeps its current frame throughout.
                # A refused delete (firmware status 0x09) means this slot is not
                # ours to reuse -- it is what the panel is showing, e.g. after a
                # full set_screen("static") fallback landed there.  The setup that
                # follows would be refused too (0x04), so step to the next slot
                # within this same frame.  Abandoning the frame after the preamble
                # instead blanks the panel until the next frame lands (issue #11:
                # a ~2 s black flash every 20-60 s on the 2024 Elite).  If the
                # next slot is refused as well, hold the frame and record the
                # slot as our position: the next frame then advances off it.
                # Without that the ring pins to one bucket and every frame fails,
                # which trips the reconnect threshold in a loop.
                if not dev._delete_bucket(target):
                    refused = target
                    target = (target + 1) % _LCD_RING_BUCKETS
                    if target == prev or not dev._delete_bucket(target):
                        self._lcd_ring_pos = target if target != prev else refused
                        return self._note_lcd_frame_stuck(
                            "delete bucket %d" % refused, trouble=False
                        )
                    logger.debug(
                        "sensor frame: bucket %d in use; writing bucket %d instead",
                        refused,
                        target,
                    )
                mem_offset = target * data_size
                if not dev._setup_bucket(
                    target,
                    target + 1,
                    list(mem_offset.to_bytes(2, "little")),
                    list(data_size.to_bytes(2, "little")),
                ):
                    return self._note_lcd_frame_stuck("setup bucket %d" % target)
                dev._write_then_read([0x36, 0x01, target])  # begin data transfer
                dev._bulk_write(header)
                for i in range(0, len(data), dev.bulk_buffer_size):
                    dev._bulk_write(list(data[i : i + dev.bulk_buffer_size]))
                dev._write([0x36, 0x02])  # end data transfer
                if not dev._switch_bucket(target):
                    return self._note_lcd_frame_stuck("switch to bucket %d" % target)
                self._lcd_ring_pos = target
                self._lcd_consec_fail = 0  # frame reached the panel; clear streaks
                self._lcd_desync_consec = 0
                self._note_ring_outcome(held=False)
                return True
            except AssertionError as exc:
                # liquidctl asserts "missing messages" when the reply it is
                # waiting for gets crowded out of its 12-report read budget by
                # other traffic on the shared HID stream (firmware error bursts,
                # streamed status, a reply we never consumed).  The cooler is
                # healthy; the read stream is just out of step.  Disconnecting
                # costs a full reconnect whose own init burst provokes the next
                # desync -- the storm this used to produce.  Flush the stale
                # reports so the next exchange starts clean, and hold the frame.
                if _DESYNC_MARKER not in str(exc):
                    logger.exception("sensor frame: unexpected assertion; marking disconnected")
                    self._mark_disconnected()
                    return False
                self._flush_hid_reports("sensor frame")
                self._lcd_desync_consec += 1
                if self._note_ring_outcome(held=True):
                    self._lcd_desync_consec = 0
                elif self._lcd_desync_consec >= _LCD_DESYNC_RECONNECT_THRESHOLD:
                    logger.warning(
                        "LCD HID stream desynced %d× in a row despite flushing; "
                        "reconnecting to resync",
                        self._lcd_desync_consec,
                    )
                    self._lcd_desync_consec = 0
                    self._mark_disconnected()
                else:
                    logger.warning(
                        "sensor frame: HID read desync (%s); flushed, holding frame (%d/%d)",
                        exc,
                        self._lcd_desync_consec,
                        _LCD_DESYNC_RECONNECT_THRESHOLD,
                    )
                return False
            except _USB_ERRORS as exc:
                # Same discrimination as _set_screen: a bulk claim/permission
                # failure is not a dead device -- latch uploads off and keep the
                # HID side (cooling/lighting) connected instead of storming.
                if getattr(exc, "errno", None) in (errno.EBUSY, errno.EACCES):
                    self._lcd_bulk_unavailable = True
                    logger.warning(
                        "sensor frame: LCD bulk interface unavailable (%s); "
                        "disabling LCD image uploads, device stays connected",
                        exc,
                    )
                    return False
                logger.exception("sensor frame: bulk transfer failed; marking disconnected")
                self._mark_disconnected()
                return False
            except Exception:
                logger.exception("sensor frame: bulk transfer failed; marking disconnected")
                self._mark_disconnected()
                return False

    def _note_lcd_frame_stuck(self, what: str, trouble: bool = True) -> bool:
        """Record a held LCD frame; reconnect once the bucket memory is wedged.

        A few consecutive bucket setup/switch failures (firmware rejecting them
        with status 0x09/0x04) mean the LCD's bucket memory is wedged.  The
        in-process liquid->image re-assert does NOT clear this (verified: it
        survived 6 self-heals over an hour) -- only a full device reconnect
        (re-open + ``initialize()``) does.  So after
        :data:`_LCD_FAIL_RECONNECT_THRESHOLD` held frames in a row, drop the device
        and let the engine's reconnect loop re-open it and re-apply the LCD.  Caller
        holds the lock; ``_mark_disconnected`` is re-entrant-safe under the RLock.
        Always returns ``False`` (this frame did not reach the panel).

        ``trouble=False`` keeps a refused *delete* out of the ``"auto"`` fallback
        window: on a healthy cooler it routinely means "that slot is on screen"
        and the ring just steps past it (~1 frame in 8 on the 2024 Elite).  A
        delete that keeps failing still reaches the wedge reconnect above.
        """
        if trouble:
            self._note_ring_outcome(held=True)
        self._lcd_consec_fail += 1
        if self._lcd_consec_fail >= _LCD_FAIL_RECONNECT_THRESHOLD:
            logger.warning(
                "LCD %s failed %d× in a row (bucket memory wedged); reconnecting to recover",
                what,
                self._lcd_consec_fail,
            )
            if self.lcd_stream_mode == "auto":
                # Reconnecting un-wedges the memory, but re-trying the ring
                # afterwards just wedged it again (issue #8's reconnect loop).
                self._give_up_ring("bucket memory wedged")
            self._lcd_consec_fail = 0
            self._mark_disconnected()
        else:
            logger.debug(
                "sensor frame: %s failed; holding frame (%d/%d before reconnect)",
                what,
                self._lcd_consec_fail,
                _LCD_FAIL_RECONNECT_THRESHOLD,
            )
        return False

    def _note_ring_outcome(self, held: bool) -> bool:
        """Record a ring frame's outcome; in ``"auto"``, give the ring up once
        :data:`_LCD_RING_TROUBLE_FALLBACK` of the recent frames were held.

        Returns ``True`` when this call made ``"auto"`` fall back.
        """
        self._lcd_ring_recent.append(held)
        if self.lcd_stream_mode != "auto" or self._lcd_ring_fallback:
            return False
        held_count = sum(self._lcd_ring_recent)
        if held_count < _LCD_RING_TROUBLE_FALLBACK:
            return False
        self._give_up_ring(
            "%d of the last %d ring frames were held (HID desync or refused bucket)"
            % (held_count, len(self._lcd_ring_recent))
        )
        return True

    def lcd_stream_path(self) -> str:
        """The sensor-frame path in use right now: ``"ring"`` or ``"static"``.

        Resolves :attr:`lcd_stream_mode`: a forced mode wins; ``"auto"`` uses
        the ring only on :data:`_LCD_RING_STREAM_PRODUCTS`, only while no kernel
        hwmon driver shares the HID stream (:attr:`kernel_driver`) and only until
        the ring has misbehaved on this cooler (:attr:`_lcd_ring_fallback`).
        """
        mode = self.lcd_stream_mode
        if mode == "ring":
            return "ring"
        if mode == "static" or self._lcd_ring_fallback or self.kernel_driver:
            return "static"
        return "ring" if self.product_id in _LCD_RING_STREAM_PRODUCTS else "static"

    def _give_up_ring(self, why: str) -> None:
        """Latch the ``"auto"`` fallback to full static uploads (logged once)."""
        if self._lcd_ring_fallback:
            return
        self._lcd_ring_fallback = True
        logger.warning(
            "LCD sensor streaming: %s on this cooler (%s); using full static "
            "uploads per frame from now on (set LCD streaming to 'ring' to force "
            "the bucket ring, or restart to retry it)",
            why,
            self._description or "Kraken device",
        )

    def clear_lcd_media(self) -> bool:
        """Erase all media stored in the cooler's onboard LCD memory.

        Uploaded images/GIFs persist in the device's media buckets and the
        firmware replays the last one standalone (during boot, before any host
        software runs).  This deletes every bucket via the driver's
        ``_delete_all_buckets`` (which first switches the screen to the
        firmware liquid mode), so subsequent boots show the firmware default
        instead of stale media.  Callers should re-apply the configured LCD
        mode afterwards.
        """
        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("clear_lcd_media: device not connected")
                return False
            try:
                # Private driver API (no public equivalent); pinned liquidctl
                # version in the venv makes this dependable.
                self._dev._delete_all_buckets()  # noqa: SLF001
                logger.info("LCD media buckets cleared")
                return True
            except Exception:
                logger.exception("clear_lcd_media failed")
                self._mark_disconnected()
                return False

    # ------------------------------------------------------------ LED lighting
    def query_lighting_info(self) -> LightingInfo | None:
        """Discover per-channel LED accessories (PROTOCOL.md §3 step 2 / §6).

        Writes the ``0x20 0x03`` lighting-info request and reads 64-byte reports
        until one prefixed ``0x21 0x03`` arrives, then parses the channel count
        (byte 14) and the per-channel accessory ids (byte 15 onward, stride 6)
        into a :class:`LightingInfo`.  Each non-zero accessory id is mapped to an
        LED count via :data:`_ACCESSORY_LED_COUNTS` (unknown ids log a warning and
        count as :data:`_FALLBACK_ACCESSORY_LEDS`), summed per channel.

        Stores the result in :attr:`lighting_info` and returns it.  This is
        **best-effort**: any failure (not connected, I/O error, malformed reply)
        is logged and returns ``None`` with :attr:`lighting_info` left unchanged
        from a previous success (or ``None``); callers fall back to
        :data:`_FALLBACK_LED_COUNTS` (ring 24, fans 16).  A genuine I/O error
        marks the device disconnected so the engine can reconnect.
        """
        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("query_lighting_info: device not connected")
                return None
            try:
                # Clear stale reports before the request/reply exchange, exactly
                # as kraken3.py does around its own request reads.
                self._dev.device.clear_enqueued_reports()
                self._lighting_write(_LIGHTING_INFO_REQUEST)
                reply = self._lighting_read_until(_LIGHTING_INFO_REPLY_PREFIX)
            except Exception:
                # Discovery is best-effort and explicitly non-fatal
                # (INTERFACES-LIGHTING.md): an I/O error here must NOT tear down
                # the connection -- doing so would make connect()'s best-effort
                # discovery call report a healthy device as disconnected, and the
                # engine would emit connection_changed(True) then silently skip
                # every apply.  Log it, leave ``lighting_info`` unchanged, and keep
                # the connection; a genuine disconnect is caught by the next
                # control/telemetry call (get_status / write_lighting_frame).
                logger.exception(
                    "query_lighting_info() I/O failed; keeping connection, "
                    "falling back to default LED counts"
                )
                return None

            if reply is None:
                logger.warning(
                    "query_lighting_info: no %02x %02x reply within %d reads; "
                    "falling back to default LED counts",
                    _LIGHTING_INFO_REPLY_PREFIX[0],
                    _LIGHTING_INFO_REPLY_PREFIX[1],
                    _LIGHTING_MAX_READ_ATTEMPTS,
                )
                return None

            # Keep the verbatim wire bytes for the §10.3 hardware-probe hex dump
            # (retained even if parsing below fails, so a malformed reply can
            # still be inspected).
            self.last_lighting_reply = list(reply)

            info = _parse_lighting_info(reply)
            if info is None:
                # Malformed/short reply: validation problem, not an I/O fault --
                # do NOT disconnect.
                return None

            self.lighting_info = info
            logger.info(
                "Lighting info: %d channel(s); LED counts %s; accessories %s",
                info.channel_count,
                info.led_counts,
                info.accessories,
            )
            return info

    def led_count_for(self, channel: str) -> int:
        """Return the detected LED count for ``channel`` (else the fallback).

        Uses :attr:`lighting_info` when available, otherwise the conservative
        defaults from PROTOCOL.md §6 (ring 24, fans 16).
        """
        info = self.lighting_info
        if info is not None and channel in info.led_counts:
            return info.led_counts[channel]
        return _FALLBACK_LED_COUNTS.get(channel, _FALLBACK_ACCESSORY_LEDS)

    def write_lighting_frame(
        self,
        channel: str,
        led_colors: list[tuple[int, int, int]],
        apply_variant: int = 0,
    ) -> bool:
        """Write one full per-LED Direct frame to ``channel`` (PROTOCOL.md §4).

        This is the **only** lighting write path.  ``led_colors`` is a list of
        ``(r, g, b)`` triplets (0-255, already brightness-scaled host-side by the
        effect engine -- the device has no brightness command).  Each triplet is
        converted to the device's **GRB** wire order, then sent as:

        * packet ``0x22 0x10`` carrying LEDs 0-19 (``leds[0:60]``);
        * packet ``0x22 0x11`` carrying LEDs 20-39 (``leds[60:]``) -- sent **only
          when the LED count exceeds 20** (Quirk A workaround: the 24-LED ring
          needs it, a <=20-LED chain does not);
        * the apply/commit packet ``0x22 0xA0`` (``_APPLY_VARIANTS[apply_variant]``,
          default index 0 = OpenRGB byte-7 ``0x28``).

        Returns ``True`` on success, ``False`` (logged) on failure.  An I/O error
        marks the device disconnected so the engine can reconnect.  ``channel``
        must be a key of :data:`LIGHTING_CHANNELS`.
        """
        mask = LIGHTING_CHANNELS.get(channel)
        if mask is None:
            logger.warning(
                "write_lighting_frame: unknown channel %r (valid: %s)",
                channel,
                ", ".join(LIGHTING_CHANNELS),
            )
            return False

        if apply_variant < 0 or apply_variant >= len(_APPLY_VARIANTS):
            logger.warning(
                "write_lighting_frame: apply_variant %r out of range; using 0",
                apply_variant,
            )
            apply_variant = 0

        # RGB -> GRB on the wire (PROTOCOL.md §4), clamped defensively.  Flatten
        # to a single byte list: [g0, r0, b0, g1, r1, b1, ...].
        color_bytes: list[int] = []
        for color in led_colors:
            try:
                r, g, b = color[0], color[1], color[2]
            except (TypeError, IndexError, ValueError):
                logger.warning("write_lighting_frame: skipping malformed colour %r", color)
                continue
            color_bytes.append(_clamp(int(g), 0, 255))
            color_bytes.append(_clamp(int(r), 0, 255))
            color_bytes.append(_clamp(int(b), 0, 255))

        led_count = len(color_bytes) // _BYTES_PER_LED

        # Packet 1: LEDs 0-19 (first 60 colour bytes).  Packet 2 (continuation)
        # is sent ONLY when there are more than 20 LEDs (Quirk A).
        packet1 = [0x22, 0x10, mask, 0x00] + color_bytes[:_COLOR_BYTES_PER_PACKET]
        packet2: list[int] | None = None
        if led_count > _LEDS_PER_PACKET:
            packet2 = [0x22, 0x11, mask, 0x00] + color_bytes[_COLOR_BYTES_PER_PACKET:]

        apply_packet = list(_APPLY_VARIANTS[apply_variant])
        apply_packet[_APPLY_MASK_OFFSET] = mask

        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("write_lighting_frame(%s): device not connected", channel)
                return False
            try:
                self._lighting_write(packet1)
                if packet2 is not None:
                    self._lighting_write(packet2)
                self._lighting_write(apply_packet)
                return True
            except Exception:
                logger.exception(
                    "write_lighting_frame(%s, %d LEDs) failed; marking disconnected",
                    channel,
                    led_count,
                )
                self._mark_disconnected()
                return False

    def _lighting_write(self, data: list[int]) -> None:
        """Send one HID OUT report through the driver's HID handle.

        Mirrors kraken3.py ``_write``: right-zero-pad ``data`` to the 64-byte
        report length and hand the list to the underlying hidapi handle
        (``self._dev.device.write``).  Caller must hold the lock; raises on I/O
        error (handled by the caller).
        """
        if len(data) > _LIGHTING_REPORT_LENGTH:
            # Defensive: never over-length a report (would corrupt framing).
            logger.warning(
                "lighting report of %d bytes truncated to %d",
                len(data),
                _LIGHTING_REPORT_LENGTH,
            )
            data = data[:_LIGHTING_REPORT_LENGTH]
        padding = [0x00] * (_LIGHTING_REPORT_LENGTH - len(data))
        self._dev.device.write(data + padding)

    def _lighting_read_until(
        self, prefix: tuple[int, int]
    ) -> list[int] | None:
        """Read 64-byte IN reports until one starts with ``prefix``.

        Mirrors kraken3.py ``_read``/``_read_until`` semantics: read up to
        :data:`_LIGHTING_MAX_READ_ATTEMPTS` reports and return the first whose
        first two bytes match ``prefix``; return ``None`` if none matched (the
        caller treats that as a non-fatal miss, NOT an I/O error).  Caller holds
        the lock; raises only on a genuine read I/O error.
        """
        for _ in range(_LIGHTING_MAX_READ_ATTEMPTS):
            msg = list(self._dev.device.read(_LIGHTING_REPORT_LENGTH))
            if len(msg) >= 2 and msg[0] == prefix[0] and msg[1] == prefix[1]:
                return msg
        return None

    # ----------------------------------------------------------------- helpers
    def _set_screen(self, mode: str, value: Any) -> bool:
        """Serialized ``dev.set_screen("lcd", mode, value)`` with error handling.

        ``value`` is passed as-is: int for brightness/orientation (the driver
        calls ``int(value)``), ``str`` path for static/gif, ``None`` for liquid.

        The driver raises two very different kinds of error from ``set_screen``:

        * *Recoverable* application/validation errors on a perfectly healthy,
          connected device -- an oversized GIF (``AssertionError`` "Max file size
          after resize is 24MB"), a missing/non-image path
          (``FileNotFoundError`` / ``PIL.UnidentifiedImageError``), an
          out-of-range brightness/orientation (``AssertionError``), etc.  These
          must **not** mark the device disconnected: doing so would trigger a
          spurious disconnect + reconnect storm (and a full re-apply) just because
          the user picked a 30 MB GIF or a deleted file.
        * Genuine *I/O* errors (USB/OS level) which mean the device really went
          away and the engine should attempt a reconnect.

        We therefore only call :meth:`_mark_disconnected` for the I/O kind.
        """
        # Image/GIF uploads can hit the swallowed bucket-transfer failure; watch
        # for it so we can clear buckets and retry. Brightness/orientation/liquid
        # don't use buckets, so they skip the watcher entirely.
        is_data_upload = mode in ("static", "gif")
        watcher = self._ensure_bucket_watcher() if is_data_upload else None

        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("set_screen(%s): device not connected", mode)
                return False
            try:
                if is_data_upload:
                    # Gate the driver's bucket switch so a contention-failed frame
                    # holds the last good image instead of flashing the firmware
                    # screen (see _install_lcd_switch_guard).
                    self._lcd_guard_active = True
                    self._lcd_setup_ok.clear()
                if watcher is not None:
                    watcher.reset()
                self._set_screen_once(mode, value)
                # The driver swallows bucket-transfer failures (the switch guard
                # kept the bad frame off-screen, so the panel held its last good
                # image) and returns as if successful. Recover the content:
                #   * transient HID contention -- a plain re-upload usually lands;
                #   * bucket-memory exhaustion (~every 30 frames) -- clear buckets
                #     and retry (the guard suppresses the liquid switch, so even
                #     this is flash-free).
                if watcher is not None and watcher.failed:
                    if not self._retry_lcd_upload(mode, value, watcher):
                        return False
                logger.info("LCD set_screen mode=%s value=%r ok", mode, value)
                if is_data_upload:
                    # A bulk upload just worked: clear any "bulk unavailable"
                    # latch (e.g. after the user freed the interface).
                    self._lcd_bulk_unavailable = False
                return True
            except _RECOVERABLE_SCREEN_ERRORS as exc:
                # Content/validation problem on a healthy device: surface it as a
                # plain failure WITHOUT disconnecting.
                logger.warning(
                    "set_screen(lcd, %s, %r) rejected (recoverable): %s%s",
                    mode,
                    value,
                    exc,
                    (
                        " -- another process is reading this device's HID node "
                        "(a second OpenKraken instance, or another monitoring "
                        "tool); the setting was not applied"
                        if _DESYNC_MARKER in str(exc)
                        else ""
                    ),
                )
                if _DESYNC_MARKER in str(exc):
                    # Not a content problem at all: the reply was crowded out of
                    # liquidctl's read budget.  Leaving those reports queued makes
                    # the next call fail identically, so drain them here -- this is
                    # what turned a momentary desync into minutes of rejections.
                    # Reached only once _set_screen_once has spent its retries.
                    self._flush_hid_reports("set_screen")
                return False
            except _USB_ERRORS as exc:
                # Image/GIF uploads go over the separate USB *bulk* interface
                # (pyusb).  A claim/permission failure there (EBUSY: another
                # driver owns the interface, e.g. the "(broken)" 2023 Elite
                # 0x300C variant; EACCES: no usbfs permission) does NOT mean the
                # device is gone -- the HID side (cooling, lighting, brightness,
                # liquid screen) still works.  Disconnecting here caused an
                # infinite reconnect->reapply->fail storm (issue #1), so latch
                # "LCD bulk unavailable" and stay connected.  Anything else
                # (ENODEV/EIO/...) is a real I/O failure -> disconnect.
                if getattr(exc, "errno", None) in (errno.EBUSY, errno.EACCES):
                    if is_data_upload:
                        # Only image/GIF uploads use the bulk interface; a
                        # busy/denied HID write (rare) shouldn't latch them off.
                        self._lcd_bulk_unavailable = True
                    logger.warning(
                        "set_screen(lcd, %s, %r): USB interface unavailable "
                        "(%s); %sdevice stays connected",
                        mode,
                        value,
                        exc,
                        "disabling LCD image uploads, " if is_data_upload else "",
                    )
                    return False
                logger.exception("set_screen(lcd, %s, %r) failed", mode, value)
                self._mark_disconnected()
                return False
            except Exception:
                logger.exception("set_screen(lcd, %s, %r) failed", mode, value)
                self._mark_disconnected()
                return False
            finally:
                self._lcd_guard_active = False

    def _flush_hid_reports(self, where: str) -> None:
        """Drain reports still queued on the HID handle. Best-effort, never raises.

        Called after a read desync: liquidctl was waiting for a reply that got
        crowded out of its 12-report budget, so whatever *is* queued is stale and
        would make the next exchange fail the same way. Caller holds the lock.
        """
        try:
            self._dev.device.clear_enqueued_reports()
        except Exception:  # pragma: no cover - flush is best-effort
            logger.debug("%s: report flush failed", where, exc_info=True)

    def _set_screen_once(self, mode: str, value: Any) -> None:
        """``dev.set_screen("lcd", mode, value)``, retried if its handshake starves.

        Caller holds the lock. Raises whatever the driver raises once the
        retries are used up, so the callers' existing recoverable/IO error
        handling is unchanged.

        Only a read desync (:data:`_DESYNC_MARKER`) is retried, and only after
        flushing the stale reports — without that flush the retry re-reads the
        same desynced queue and fails identically. Every other
        ``AssertionError`` from the driver is a real validation failure — an
        out-of-range brightness, an oversized GIF, a bad channel — and must fail
        immediately rather than be attempted three times.

        This is the control path's equivalent of what
        :meth:`set_lcd_sensor_frame` does for streamed frames, with one
        difference: a dropped frame is retried by the next tick anyway, whereas
        a dropped brightness/orientation is a one-shot setting that would
        otherwise be silently lost until the next apply.
        """
        for attempt in range(1, _LCD_HANDSHAKE_RETRIES + 1):
            try:
                self._dev.set_screen("lcd", mode, value)
                return
            except AssertionError as exc:
                if (
                    _DESYNC_MARKER not in str(exc)
                    or attempt == _LCD_HANDSHAKE_RETRIES
                ):
                    raise
                self._flush_hid_reports("LCD %s" % mode)
                logger.debug(
                    "LCD %s: HID read desync (%s); flushed, retrying %d/%d",
                    mode,
                    exc,
                    attempt,
                    _LCD_HANDSHAKE_RETRIES,
                )

    def _retry_lcd_upload(self, mode: str, value: Any, watcher: _BucketFailureWatcher) -> bool:
        """Recover a failed LCD upload. Caller holds the lock and ``watcher.failed``.

        First retries the upload as-is (cheap, no visible glitch) to ride out
        transient HID contention; if those keep failing it's bucket exhaustion,
        so clear all buckets (brief liquid screen) and retry from a clean slate.
        Returns ``True`` once an upload succeeds, ``False`` if all attempts fail.
        """
        for attempt in range(1, _LCD_PLAIN_RETRIES + 1):
            logger.debug("LCD %s: upload failed; plain retry %d/%d", mode, attempt, _LCD_PLAIN_RETRIES)
            watcher.reset()
            self._set_screen_once(mode, value)
            if not watcher.failed:
                return True
        for attempt in range(1, _LCD_CLEAR_RETRIES + 1):
            logger.info(
                "LCD %s: still failing after %d plain retries; clearing buckets (%d/%d)",
                mode,
                _LCD_PLAIN_RETRIES,
                attempt,
                _LCD_CLEAR_RETRIES,
            )
            self._dev._delete_all_buckets()  # noqa: SLF001
            watcher.reset()
            self._set_screen_once(mode, value)
            if not watcher.failed:
                return True
        logger.warning("LCD %s: upload still failing after plain + clear retries", mode)
        return False

    def _clamp_duty(self, channel: str, duty: int) -> int:
        """Clamp ``duty`` to the limits of ``channel`` (defaults to fan limits)."""
        try:
            duty_int = int(duty)
        except (TypeError, ValueError):
            logger.warning("Non-integer duty %r for %s; using 0", duty, channel)
            duty_int = 0
        if channel == "pump":
            return _clamp(duty_int, self.PUMP_DUTY_MIN, self.PUMP_DUTY_MAX)
        return _clamp(duty_int, self.FAN_DUTY_MIN, self.FAN_DUTY_MAX)

    def _apply_init_status(self, init_status: Any) -> None:
        """Parse ``initialize()`` output (by label) into cached attributes."""
        parsed = _parse_tuples(init_status)

        fw = _get_str(parsed, _LBL_FIRMWARE)
        if fw is not None:
            self.firmware_version = fw

        brightness = _get_int(parsed, _LBL_LCD_BRIGHTNESS)
        if brightness is not None:
            self.lcd_brightness = _clamp(brightness, 0, 100)

        orientation = _get_int(parsed, _LBL_LCD_ORIENTATION)
        if orientation is not None:
            # initialize() reports orientation already in degrees (0/90/180/270).
            self.lcd_orientation = orientation if orientation in (0, 90, 180, 270) else 0

    def _mark_disconnected(self) -> None:
        """Tear down the current driver instance and reset connection state.

        Caller must hold the lock (or be ``__init__``).  Crucially this releases
        the *real* OS handles the ``KrakenZ3`` instance is holding before dropping
        the reference: the HID device (``dev.disconnect()``) **and** the separate
        pyusb bulk-out interface (``dev.bulk_device``).  Without releasing the bulk
        interface, a subsequent :func:`find_liquidctl_devices` would build a fresh
        ``KrakenZ3`` whose ``__init__`` tries to ``open()`` the still-claimed bulk
        interface and fails (``LIBUSB_ERROR_BUSY`` on Linux), so reconnection would
        fail permanently and leak a handle on every attempt.
        """
        dev = self._dev
        self._dev = None
        self._connected = False
        self._description = ""
        if dev is not None:
            self._safe_release(dev)

    @staticmethod
    def _safe_release(dev: Any) -> None:
        """Best-effort teardown of a driver instance's HID + bulk handles.

        Never raises.  Releases the bulk-out interface (pyusb ``release()`` on
        Linux / WinUSB ``close_winusb_device()`` on Windows) in addition to the
        HID device.
        """
        try:
            dev.disconnect()
        except Exception:
            logger.exception("Error while disconnecting device (ignored)")
        bulk = getattr(dev, "bulk_device", None)
        if bulk is None:
            return
        releaser = getattr(bulk, "release", None) or getattr(
            bulk, "close_winusb_device", None
        )
        if releaser is None:
            return
        try:
            releaser()
        except Exception:
            logger.exception("Error while releasing bulk interface (ignored)")

    # Backwards-compatible alias (older callers used ``_safe_disconnect``).
    _safe_disconnect = _safe_release


# --------------------------------------------------------------------------- #
# Module-level parsing helpers for liquidctl ``(label, value, unit)`` tuples.
# All match by case-insensitive label substring and never raise.
# --------------------------------------------------------------------------- #
def _parse_tuples(raw: Any) -> list[tuple[str, Any]]:
    """Coerce a liquidctl status/init list into ``[(lower_label, value), ...]``.

    Accepts the ``(label, value, unit)`` 3-tuples liquidctl emits (and tolerates
    2-tuples).  Returns an empty list for ``None`` or malformed input.
    """
    result: list[tuple[str, Any]] = []
    if not raw:
        return result
    try:
        items = list(raw)
    except TypeError:
        logger.warning("Cannot iterate status payload %r", type(raw))
        return result
    for item in items:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        label = item[0]
        value = item[1]
        if not isinstance(label, str):
            continue
        result.append((label.lower(), value))
    return result


def _find(parsed: list[tuple[str, Any]], fragment: str) -> Any | None:
    """Return the value whose label contains ``fragment`` (lower-cased), else None."""
    for label, value in parsed:
        if fragment in label:
            return value
    return None


def _get_float(parsed: list[tuple[str, Any]], fragment: str) -> float | None:
    value = _find(parsed, fragment)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        logger.warning("Expected float for %r, got %r", fragment, value)
        return None


def _get_int(parsed: list[tuple[str, Any]], fragment: str) -> int | None:
    value = _find(parsed, fragment)
    if value is None:
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        logger.warning("Expected int for %r, got %r", fragment, value)
        return None


def _get_str(parsed: list[tuple[str, Any]], fragment: str) -> str | None:
    value = _find(parsed, fragment)
    if value is None:
        return None
    return str(value)


def _clamp(value: int, low: int, high: int) -> int:
    """Clamp ``value`` to the inclusive range ``[low, high]``."""
    return max(low, min(high, value))


def _parse_lighting_info(reply: list[int]) -> LightingInfo | None:
    """Parse a ``0x21 0x03`` reply into :class:`LightingInfo` (PROTOCOL.md §6).

    Layout: channel count at byte 14; accessory ids start at byte 15 with a
    stride of :data:`_HUE2_MAX_ACCESSORIES_IN_CHANNEL` (6) slots per channel
    (slot value 0 = empty).  We map our two known app channels (``ring`` =
    channel index 0, ``fans`` = channel index 1) onto their slots, regardless of
    the reported ``channel_count`` (which on this device is 2 -- see Quirk B; we
    deliberately model both channels rather than asserting equality).

    Each non-zero accessory id is looked up in :data:`_ACCESSORY_LED_COUNTS`
    (unknown ids -> :data:`_FALLBACK_ACCESSORY_LEDS` with a warning) and summed
    per channel.  Returns ``None`` (logged) for a reply too short to parse.
    """
    # Channel-name -> channel index (PROTOCOL.md §2).
    channel_indices = {"ring": 0, "fans": 1}

    # Need to reach the last slot of the highest channel index we read.
    max_index = max(channel_indices.values())
    min_len = (
        _LIGHTING_INFO_ACCESSORY_OFFSET
        + max_index * _HUE2_MAX_ACCESSORIES_IN_CHANNEL
        + _HUE2_MAX_ACCESSORIES_IN_CHANNEL
    )
    if not reply or len(reply) <= _LIGHTING_INFO_CHANNEL_COUNT_OFFSET:
        logger.warning(
            "Lighting-info reply too short (%d bytes); cannot parse",
            len(reply) if reply else 0,
        )
        return None

    channel_count = int(reply[_LIGHTING_INFO_CHANNEL_COUNT_OFFSET])

    accessories: dict[str, list[int]] = {}
    led_counts: dict[str, int] = {}
    for name, ch_index in channel_indices.items():
        ids: list[int] = []
        total = 0
        base = _LIGHTING_INFO_ACCESSORY_OFFSET + ch_index * _HUE2_MAX_ACCESSORIES_IN_CHANNEL
        for slot in range(_HUE2_MAX_ACCESSORIES_IN_CHANNEL):
            idx = base + slot
            if idx >= len(reply):
                break
            acc_id = int(reply[idx])
            if acc_id == 0:
                continue
            ids.append(acc_id)
            count = _ACCESSORY_LED_COUNTS.get(acc_id)
            if count is None:
                logger.warning(
                    "Unknown lighting accessory id 0x%02X on channel %r; assuming %d LEDs",
                    acc_id,
                    name,
                    _FALLBACK_ACCESSORY_LEDS,
                )
                count = _FALLBACK_ACCESSORY_LEDS
            total += count
        accessories[name] = ids
        # Fall back to the conservative default when a channel reports nothing
        # (e.g. a short reply that didn't include this channel's slots).
        led_counts[name] = total if total > 0 else _FALLBACK_LED_COUNTS.get(name, 0)

    if len(reply) < min_len:
        logger.warning(
            "Lighting-info reply length %d shorter than expected %d; "
            "parsed what was present, channels may be incomplete",
            len(reply),
            min_len,
        )

    return LightingInfo(
        channel_count=channel_count,
        accessories=accessories,
        led_counts=led_counts,
    )

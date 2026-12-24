"""
HP Integrated Lights-Out (iLO) - Domoticz Python Plugin

Author: MadPatrick
Version: 1.3.1

<plugin key="hp_ilo" name="HP Integrated Lights-Out (iLO)" author="MadPatrick"
        version="1.3.1" externallink="https://github.com/MadPatrick/domoticz_hp_ilo">
    <description>
        <h2>HP Integrated Lights-Out (iLO)</h2>
        <p><strong>Version:</strong> 1.3.1</p>
        <p>Monitors and configures an HPE server through the iLO Redfish API.</p>
        <h3>Features</h3>
        <ul>
            <li>Health, temperature, fan, power, memory, processor, storage and SSD lifetime sensors.</li>
            <li>Server identification and firmware information.</li>
            <li>Minimum fan speed and thermal configuration controls when supported by iLO.</li>
            <li>Power Regulator mode control when supported by the server.</li>
        </ul>
        <h3>Configuration</h3>
        <p>Enter the iLO hostname, HTTPS port and an account with access to the required Redfish resources.</p>
        <p>Leave the CA certificate file empty to skip TLS certificate verification (iLO uses a self-signed certificate by default). Enter the path to a PEM file with the iLO certificate or its CA to verify the connection.</p>
    </description>
    <params>
        <param field="Address"  label="IP Address / Hostname" width="200px" required="true" default="192.168.1.1"/>
        <param field="Port"     label="Port"                  width="75px"  required="true" default="443"/>
        <param field="Username" label="Username"              width="150px" required="true" default="Administrator"/>
        <param field="Password" label="Password"              width="150px" required="true" default="" password="true"/>
        <param field="Mode1"    label="Poll interval (sec)"   width="75px"  required="true" default="300"/>
        <param field="Mode2"    label="CA certificate file (optional)" width="300px" required="false" default=""/>
        <param field="Mode6"    label="Debug"                 width="100px">
            <options>
                <option label="Off" value="0" default="true"/>
                <option label="On"  value="1"/>
            </options>
        </param>
    </params>
</plugin>
"""

import Domoticz
import urllib3
import redfish
import json
import threading
import queue
import time
from datetime import datetime, timedelta

# --- Device Units ---

UNIT_SERVER_NAME = 1
UNIT_POWER_STATE = 2
UNIT_HEALTH      = 3
UNIT_SSD_LIFETIME = 4
UNIT_CPU_TEMP    = 5
UNIT_INLET_TEMP  = 6
UNIT_FIRMWARE    = 7
UNIT_STORAGE     = 8
UNIT_NETWORK     = 9
UNIT_SERIAL      = 10
UNIT_MODEL       = 11
UNIT_MIN_FAN_SPEED = 12
UNIT_THERMAL_CONFIG = 13
UNIT_POWER_REGULATOR = 14

CONTROL_UNITS = (UNIT_MIN_FAN_SPEED, UNIT_THERMAL_CONFIG, UNIT_POWER_REGULATOR)

THERMAL_CONFIG_SELECTOR_STYLE = "1"
POWER_REGULATOR_SELECTOR_STYLE = "1"

MIN_FAN_PERCENT = 0
MAX_FAN_PERCENT = 100

THERMAL_CONFIG_OPTIONS = [
    (10, "Optimal Cooling", ["OptimalCooling", "Optimal", "Optimal_Cooling"]),
    (20, "Enhanced CPU Cooling", ["EnhancedCPUCooling", "EnhancedCpuCooling", "EnhancedCooling", "Enhanced_CPU_Cooling"]),
    (30, "Increased Cooling", ["IncreasedCooling", "Increased", "Increased_Cooling"]),
    (40, "Maximum Cooling", ["MaximumCooling", "Maximum", "MaxCooling", "Maximum_Cooling"]),
    (50, "Smooth Cooling", ["SmoothCooling", "Smooth", "Smooth_Cooling"]),
]

POWER_REGULATOR_OPTIONS = [
    (10, "Dynamic Power Savings Mode", ["DynamicPowerSavings", "DynamicPowerSavingsMode", "DynamicPowerSavings_Mode"]),
    (20, "Static Low Power Mode", ["StaticLowPower", "StaticLowPowerMode", "StaticLowPower_Mode"]),
    (30, "Static High Performance Mode", ["StaticHighPerf", "StaticHighPerformance", "StaticHighPerformanceMode", "StaticHighPerformance_Mode"]),
    (40, "OS Control Mode", ["OSControl", "OsControl", "OSControlMode", "OSControl_Mode"]),
]

POWER_REGULATOR_KEYS = (
    "PowerRegulator",
    "PowerRegulatorMode",
    "PowerProfile",
)

MIN_FAN_SETTING_KEYS = (
    "FanPercentMinimum",
    "MinimumFanSpeedPercent",
    "MinimumFanSpeed",
    "MinFanSpeedPercent",
    "MinFanSpeed",
    "FanSpeedMinimum",
    "FanSpeedMin",
    "FanMinimumPercent",
)

THERMAL_CONFIG_KEYS = (
    "ThermalConfiguration",
    "ThermalConfig",
    "CoolingConfiguration",
    "CoolingMode",
    "FanConfiguration",
)

# --- Device Definitions ---

SENSOR_DEFINITIONS = [
    (UNIT_SERVER_NAME, "Server Name",       243, 19, {}),
    (UNIT_POWER_STATE, "Power State",       243, 19, {}),
    (UNIT_HEALTH,      "Health",            243, 22, {}),
    (UNIT_SSD_LIFETIME, "SSD Lifetime",      243,  6, {}),
    (UNIT_CPU_TEMP,    "CPU Temperature",    80,  5, {"Custom": "1;C"}),
    (UNIT_INLET_TEMP,  "Inlet Temperature",  80,  5, {"Custom": "1;C"}),
    (UNIT_FIRMWARE,    "iLO Firmware",      243, 19, {}),
    (UNIT_STORAGE,     "Storage",           243, 22, {}),
    (UNIT_NETWORK,     "Network",           243, 19, {}),
    (UNIT_SERIAL,      "Serial Number",     243, 19, {}),
    (UNIT_MODEL,       "Model",             243, 19, {}),
]

# --- Redfish Helper ---

class RedfishILO:
    # Connect/read timeout (seconds) for the underlying Redfish HTTP client.
    CONNECT_TIMEOUT = 10
    # python-redfish-library retries a timed-out request 10 times by default,
    # which turns one unreachable iLO request into ~100 s. One retry is enough.
    MAX_RETRY = 1

    def __init__(self, host, username, password, port=443, ca_cert=None):
        self.base_url = "https://{}:{}".format(host, port)
        self.client = redfish.redfish_client(
            base_url=self.base_url,
            username=username,
            password=password,
            default_prefix="/redfish/v1",
            timeout=self.CONNECT_TIMEOUT,
            max_retry=self.MAX_RETRY,
            cafile=ca_cert or None
        )
        self.client.login(auth="session")

    def get(self, path):
        if path.startswith("http"):
            path = path.replace(self.base_url, "")
        response = self.client.get(path)
        if response.status not in [200, 201]:
            raise Exception("GET failed (HTTP {}): {}".format(response.status, path))
        return response.dict

    def patch(self, path, payload):
        if path.startswith("http"):
            path = path.replace(self.base_url, "")
        response = self.client.patch(path, body=payload)
        if response.status not in [200, 201, 202, 204]:
            detail = self._response_detail(response)
            if detail:
                raise Exception("PATCH failed (HTTP {}): {} -> {}".format(response.status, path, detail))
            raise Exception("PATCH failed (HTTP {}): {}".format(response.status, path))
        return getattr(response, "dict", {})

    def _response_detail(self, response):
        for attr in ("dict", "obj"):
            value = getattr(response, attr, None)
            if value:
                try:
                    return json.dumps(value)
                except Exception:
                    return str(value)
        for attr in ("text", "content"):
            value = getattr(response, attr, None)
            if value:
                try:
                    if isinstance(value, bytes):
                        value = value.decode("utf-8", "replace")
                    return str(value)
                except Exception:
                    pass
        return ""

    def logout(self):
        try:
            self.client.logout()
        except Exception:
            pass


def _describe_error(err):
    """Readable text for an exception. python-redfish-library raises
    RetriesExhaustedError() without a message when iLO is unreachable or the
    TLS handshake fails; the real reason is in __cause__."""
    message = str(err).strip()
    if message:
        return message
    text = type(err).__name__
    cause = err.__cause__ or err.__context__
    if cause is not None and cause is not err:
        text += ": " + _describe_error(cause)
    return text


def _is_http_answer(err):
    """True when iLO actually answered with an HTTP status (our get/patch
    wrappers put "HTTP <code>" in the message); False for a connection
    error, a timeout or a TLS failure."""
    return "HTTP " in str(err)


def _is_auth_error(err):
    """True for an expired/invalid Redfish session (HTTP 401)."""
    return "HTTP 401" in str(err)


def _should_reconnect(err):
    """Decide whether a failed Redfish action is worth one retry on a fresh
    session. A 401 or a connection-level error (no HTTP status at all) is;
    any other HTTP answer (400 PropertyNotWritable, 404, 405, ...) or an
    aggregated "not accepted" from the PATCH search is a real answer from
    iLO, and repeating it - with dozens of PATCH requests - helps nothing."""
    message = str(err)
    if _is_auth_error(err):
        return True
    if "HTTP " in message or "not accepted by this iLO Redfish interface" in message:
        return False
    return True


def _normalize_option(value):
    return str(value).replace(" ", "").replace("_", "").lower()


def _option_level_to_value(options, level):
    """Selector level -> preferred Redfish value for an *_OPTIONS table."""
    try:
        level = int(level)
    except Exception:
        return None
    for item_level, _label, aliases in options:
        if item_level == level:
            return aliases[0]
    return None


def _option_value_to_level(options, value):
    """Redfish value (any known alias or label) -> selector level."""
    normalized = _normalize_option(value)
    for level, label, aliases in options:
        for item in [label] + aliases:
            if normalized == _normalize_option(item):
                return level
    return None


def _option_aliases(options, value):
    """All known aliases for a Redfish value, preferred one first."""
    for _level, _label, aliases in options:
        if value in aliases:
            return aliases
    return [value]


# --- Plugin ---

class BasePlugin:
    # Force a fresh Redfish login after this long, conservatively under a
    # typical iLO session-idle timeout.
    SESSION_MAX_AGE = timedelta(minutes=25)

    # How long onStop() waits for the worker to finish its current request.
    # The worker checks _stop_event between requests and each request is
    # bounded by CONNECT_TIMEOUT * (MAX_RETRY + 1).
    WORKER_STOP_TIMEOUT = RedfishILO.CONNECT_TIMEOUT * (RedfishILO.MAX_RETRY + 1) + 2

    # How long (seconds) a command received before Parameters is available
    # (e.g. Domoticz replaying a queued/scene command right at process start,
    # before onStart() has run) is held for retry before being dropped.
    PENDING_COMMAND_MAX_AGE_SECS = 120

    # How long a feature stays marked unsupported after iLO refused it.
    FEATURE_RETRY_COOLDOWN = timedelta(hours=1)

    def __init__(self):
        self.debug               = False
        self.poll_interval       = 300
        self.heartbeat_count     = 0
        self.heartbeats_per_poll = 1
        self.ca_cert             = None
        self.min_fan_speed_supported = None
        self.thermal_config_supported = None
        self.power_regulator_supported = None
        # Cooldown timestamps: once a feature is marked unsupported after a total
        # PATCH failure, retry detection again after FEATURE_RETRY_COOLDOWN.
        self.min_fan_speed_retry_after = None
        self.thermal_config_retry_after = None
        self.power_regulator_retry_after = None
        self.imageID = 0

        # Persistent Redfish session, used only from the worker thread
        # (and from onStop for the final logout). _redfish_lock guards it.
        self._rf = None
        self._rf_created_at = None
        self._redfish_lock = threading.Lock()

        # Per feature, the (path, payload shape) the iLO accepted last time,
        # so a command does one PATCH instead of searching all variants again.
        # Touched only from the worker thread.
        self._patch_cache = {}

        # One long-lived worker thread does every Redfish call - polls and
        # commands - so neither onHeartbeat nor onCommand ever blocks the
        # Domoticz callback thread. Jobs go in through _job_queue; results come
        # back through _result_queue and are applied to Devices[...] on the
        # main thread in onHeartbeat.
        self._stop_event = threading.Event()
        self._job_queue = queue.Queue()
        self._result_queue = queue.Queue()
        self._worker = None
        self._poll_lock = threading.Lock()
        self._poll_queued = False

        # Last poll error that was logged, so a lasting outage is logged once
        # and its end is logged as "restored". Main thread only.
        self._last_poll_error = None
        # Last pending BIOS Power Regulator value that was logged. Main thread only.
        self._logged_pending_power_regulator = None

        # Commands received before Parameters was ready, queued for retry on
        # the next onHeartbeat tick(s). Each entry: (Unit, Command, Level, Color, first_seen_ts).
        self._pending_commands = []

    @property
    def _devices(self):
        """Safely access the Domoticz Devices global, returning an empty dict if unavailable."""
        return globals().get('Devices', {})

    @property
    def _parameters(self):
        """Safely access the Domoticz Parameters global, returning an empty dict if
        unavailable. Domoticz can deliver a queued onCommand callback (e.g. one sent
        right before a full Domoticz restart) before this plugin's own Start()
        sequence has finished injecting Parameters."""
        return globals().get('Parameters', {})

    def _wlog(self, message):
        """Log from the worker thread. The message goes to the main thread
        through _result_queue, so the worker never calls Domoticz.* itself
        (it may still be running while the plugin is being unloaded)."""
        self._result_queue.put(("log", message))

    def _feature_blocked(self, supported_attr, retry_attr):
        """Return True if a control feature is currently known-unsupported and still
        within its retry cooldown. If the cooldown has elapsed, reset the feature's
        state to unknown so the next attempt re-probes the iLO."""
        if getattr(self, supported_attr) is False:
            retry_after = getattr(self, retry_attr)
            if retry_after is not None and datetime.now() >= retry_after:
                setattr(self, supported_attr, None)
                setattr(self, retry_attr, None)
                return False
            return True
        return False

    def _get_device_svalue(self, unit):
        """Return the sValue of a device unit, or None if unavailable."""
        return getattr(self._devices.get(unit), 'sValue', None)

    def _health_nvalue(self, health):
        """Map a Redfish Status.Health value to a Domoticz alert nValue:
        OK = 1 (green), Critical = 4 (red), Warning or any other reported
        status = 3 (orange). A missing status (iLO 4 often has none) is
        0 (grey): unknown, but not a warning that never goes away."""
        normalized = "" if health is None else str(health).strip().upper()
        if normalized in ("", "UNKNOWN", "NONE", "N/A"):
            return 0
        if normalized == "OK":
            return 1
        if normalized == "CRITICAL":
            return 4
        return 3

    # --- Redfish session (worker thread only) ---

    def _get_redfish_client(self, force_new=False):
        """Returns the persistent Redfish session, creating (or refreshing) it
        as needed. Must only be called while holding self._redfish_lock."""
        now = datetime.now()
        if not force_new and self._rf is not None and self._rf_created_at is not None:
            if now - self._rf_created_at >= self.SESSION_MAX_AGE:
                force_new = True

        if force_new and self._rf is not None:
            if self._stop_event.is_set():
                raise Exception("plugin stopping")
            self._rf.logout()
            self._rf = None

        if self._rf is None:
            if self._stop_event.is_set():
                raise Exception("plugin stopping")
            parameters = self._parameters
            if not parameters:
                raise RuntimeError(
                    "Domoticz Parameters not available yet (plugin still starting up); try again shortly"
                )
            self._rf = RedfishILO(
                host=parameters["Address"],
                username=parameters["Username"],
                password=parameters["Password"],
                port=int(parameters["Port"]),
                ca_cert=self.ca_cert
            )
            self._rf_created_at = now
        return self._rf

    def _with_redfish(self, action):
        """Runs `action(rf)` on the persistent Redfish session. Retries once on
        a fresh session only when the failure looks like an expired session or
        a connection problem (see _should_reconnect) - not when iLO gave a
        real answer such as "property not writable"."""
        with self._redfish_lock:
            rf = self._get_redfish_client()
            try:
                return action(rf)
            except Exception as first_err:
                if not _should_reconnect(first_err) or self._stop_event.is_set():
                    raise
                if self.debug:
                    self._wlog("Redfish call failed, reconnecting once: {}".format(_describe_error(first_err)))
                rf = self._get_redfish_client(force_new=True)
                return action(rf)

    # --- Icons and devices ---

    def _load_device_icon(self):
        # icon_name must start with this plugin's key ("hp_ilo") - Domoticz
        # only loads a plugin's pre-existing custom icons into Images at
        # startup when the icon's Base (in icons.txt) satisfies
        # Base LIKE '<PluginKey>%'.
        icon_name = "hp_ilo"
        existing_image = next(
            (image for name, image in Images.items()
             if str(name).casefold() == icon_name.casefold()),
            None,
        )
        if existing_image is not None:
            self.imageID = existing_image.ID
            Domoticz.Log("Icons found in database (ImageID={}).".format(self.imageID))
            return

        try:
            Domoticz.Image("hpilo_icons.zip").Create()
        except Exception as e:
            Domoticz.Error("Unable to load icon pack 'hpilo_icons.zip': {}".format(e))
            return
        created_image = next(
            (image for name, image in Images.items()
             if str(name).casefold() == icon_name.casefold()),
            None,
        )
        if created_image is not None:
            self.imageID = created_image.ID
            Domoticz.Log("Icons created and loaded.")
        else:
            Domoticz.Error("Unable to load icon pack 'hpilo_icons.zip'")

    def _apply_device_icon(self):
        if not self.imageID:
            return
        for device in self._devices.values():
            if device.Image != self.imageID:
                device.Update(nValue=device.nValue, sValue=device.sValue, Image=self.imageID)

    def _create_devices(self):
        devices = self._devices
        for unit, name, type_num, subtype, options in SENSOR_DEFINITIONS:
            if unit not in devices:
                Domoticz.Device(
                    Name=name,
                    Unit=unit,
                    Type=type_num,
                    Subtype=subtype,
                    Options=options,
                    Image=self.imageID,
                    Used=1
                ).Create()
                Domoticz.Log("Created device: {}".format(name))

        if UNIT_MIN_FAN_SPEED not in devices:
            Domoticz.Device(
                Name="Minimum Fan Speed",
                Unit=UNIT_MIN_FAN_SPEED,
                TypeName="Dimmer",
                Switchtype=7,
                Image=self.imageID,
                Used=1
            ).Create()
            Domoticz.Log("Created device: Minimum Fan Speed")

        if UNIT_THERMAL_CONFIG not in devices:
            Domoticz.Device(
                Name="Thermal Configuration",
                Unit=UNIT_THERMAL_CONFIG,
                TypeName="Selector Switch",
                Switchtype=18,
                Options={
                    "LevelActions": "|||||",
                    "LevelNames": "Off|Optimal Cooling|Enhanced CPU Cooling|Increased Cooling|Maximum Cooling|Smooth Cooling",
                    "LevelOffHidden": "true",
                    "SelectorStyle": THERMAL_CONFIG_SELECTOR_STYLE
                },
                Image=self.imageID,
                Used=1
            ).Create()
            Domoticz.Log("Created device: Thermal Configuration")

        if UNIT_POWER_REGULATOR not in devices:
            Domoticz.Device(
                Name="Power Regulator",
                Unit=UNIT_POWER_REGULATOR,
                TypeName="Selector Switch",
                Switchtype=18,
                Options={
                    "LevelActions": "||||",
                    "LevelNames": "Off|Dynamic Power Savings Mode|Static Low Power Mode|Static High Performance Mode|OS Control Mode",
                    "LevelOffHidden": "true",
                    "SelectorStyle": POWER_REGULATOR_SELECTOR_STYLE
                },
                Image=self.imageID,
                Used=1
            ).Create()
            Domoticz.Log("Created device: Power Regulator")

    def _update_device(self, unit, value, nvalue=0):
        """Update a device if it exists (the user may have deleted it).
        The controls (dimmer and selectors) are only updated when their value
        changes: every Update() of a switch fires the event system and adds a
        switch-log entry. Sensors are always updated so they don't time out."""
        devices = self._devices
        if unit not in devices:
            return
        device = devices[unit]
        if unit in CONTROL_UNITS and device.nValue == nvalue and device.sValue == str(value):
            return
        device.Update(nValue=nvalue, sValue=str(value))
        if self.debug:
            Domoticz.Log("Updated unit {} = {}".format(unit, value))

    # --- Domoticz callbacks ---

    def onStart(self):
        self._stop_event.clear()
        self.debug = Parameters["Mode6"] == "1"
        if self.debug:
            Domoticz.Debugging(1)
        try:
            self.poll_interval = int(Parameters["Mode1"])
        except Exception:
            self.poll_interval = 300

        self.ca_cert = str(Parameters.get("Mode2", "") or "").strip() or None
        if self.ca_cert:
            Domoticz.Log("TLS certificate verification enabled ({})".format(self.ca_cert))
        else:
            # Without a CA file python-redfish-library does not verify the
            # certificate; silence the per-request warning in that case only.
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        heartbeat_sec = 10
        self.heartbeats_per_poll = max(1, self.poll_interval // heartbeat_sec)
        Domoticz.Heartbeat(heartbeat_sec)
        Domoticz.Log("HP iLO Redfish plugin started")
        self._load_device_icon()
        self._create_devices()
        self._apply_device_icon()
        self._start_worker()
        self._connect_and_update()

    def onStop(self):
        start = time.time()

        # Stop accepting work and wake the worker; it checks _stop_event
        # between Redfish requests.
        self._stop_event.set()
        self._job_queue.put(None)
        if self.debug:
            Domoticz.Log("HP iLO: shutdown requested.")

        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=self.WORKER_STOP_TIMEOUT)
            if worker.is_alive():
                Domoticz.Error("HP iLO: worker did not stop within shutdown timeout.")
        self._worker = None

        # Close the session, but never wait unbounded for a worker that is
        # still stuck in a request.
        if self._redfish_lock.acquire(timeout=2):
            try:
                if self._rf is not None:
                    self._rf.logout()
                    self._rf = None
                    self._rf_created_at = None
            finally:
                self._redfish_lock.release()

        Domoticz.Log("HP iLO: Plugin stopped ({:.2f}s).".format(time.time() - start))

    def onHeartbeat(self):
        if self._stop_event.is_set():
            return

        self._flush_pending_commands()
        self._process_results()

        self.heartbeat_count += 1
        if self.heartbeat_count >= self.heartbeats_per_poll:
            self.heartbeat_count = 0
            self._connect_and_update()

    def onCommand(self, Unit, Command, Level, Color):
        if self._stop_event.is_set():
            return
        self._dispatch_command(Unit, Command, Level, Color, first_seen=None)

    # --- Commands (main thread: validate and queue) ---

    def _flush_pending_commands(self):
        """Retry any commands that arrived before Parameters was ready."""
        if not self._pending_commands:
            return
        pending, self._pending_commands = self._pending_commands, []
        for Unit, Command, Level, Color, first_seen in pending:
            self._dispatch_command(Unit, Command, Level, Color, first_seen=first_seen)

    def _dispatch_command(self, Unit, Command, Level, Color, first_seen):
        """Route a command to its handler. If Parameters isn't ready yet,
        queue it for retry (up to PENDING_COMMAND_MAX_AGE_SECS) - `first_seen`
        is None for a fresh command, or the original queue timestamp when
        called from _flush_pending_commands."""
        if not self._parameters:
            now = time.time()
            queued_since = first_seen if first_seen is not None else now
            if now - queued_since > self.PENDING_COMMAND_MAX_AGE_SECS:
                Domoticz.Error(
                    "Giving up on command for Unit {}: Domoticz Parameters still not available after {}s.".format(
                        Unit, int(now - queued_since)
                    )
                )
                return
            self._pending_commands.append((Unit, Command, Level, Color, queued_since))
            if first_seen is None:
                Domoticz.Status(
                    "Domoticz Parameters not available yet (plugin still starting up); "
                    "command for Unit {} queued for retry.".format(Unit)
                )
            return

        if Unit == UNIT_MIN_FAN_SPEED:
            self._handle_min_fan_speed_command(Command, Level)
        elif Unit == UNIT_THERMAL_CONFIG:
            self._handle_selector_command(UNIT_THERMAL_CONFIG, Level)
        elif Unit == UNIT_POWER_REGULATOR:
            self._handle_selector_command(UNIT_POWER_REGULATOR, Level)

    def _handle_min_fan_speed_command(self, Command, Level):
        previous_level = self._get_device_svalue(UNIT_MIN_FAN_SPEED)
        if self._feature_blocked("min_fan_speed_supported", "min_fan_speed_retry_after"):
            Domoticz.Log("This iLO does not expose writable minimum fan speed via Redfish; restoring previous level")
            self._update_min_fan_speed(previous_level)
            return
        if Command != "Set Level":
            # On/Off on the dimmer has no iLO equivalent; keep the current value.
            self._update_min_fan_speed(previous_level)
            return

        percent = self._clamp_percent(Level)
        if percent is None:
            percent = MIN_FAN_PERCENT
        percent = max(MIN_FAN_PERCENT, min(MAX_FAN_PERCENT, percent))
        Domoticz.Log("Setting iLO minimum fan speed to {}%".format(percent))
        self._job_queue.put(("command", UNIT_MIN_FAN_SPEED, percent, previous_level))

    def _handle_selector_command(self, unit, Level):
        feature = FEATURES[unit]
        previous_level = self._get_device_svalue(unit)
        if self._feature_blocked(feature["supported_attr"], feature["retry_attr"]):
            Domoticz.Log("This iLO does not expose writable {} via Redfish; restoring previous level".format(feature["label"]))
            self._restore_selector_level(unit, previous_level)
            return

        value = _option_level_to_value(feature["options"], Level)
        if value is None:
            self._restore_selector_level(unit, previous_level)
            return

        Domoticz.Log("Setting iLO {} to {}".format(feature["label"], value))
        self._job_queue.put(("command", unit, value, previous_level, int(Level)))

    def _restore_selector_level(self, unit, level):
        if level is None:
            return
        self._update_device(unit, level, nvalue=1)

    def _update_min_fan_speed(self, percent):
        level = self._clamp_percent(percent) if percent is not None else None
        if level is None:
            return
        self._update_device(UNIT_MIN_FAN_SPEED, level, nvalue=2 if level > 0 else 0)

    def _update_selector_from_ilo(self, unit, value):
        if value is None:
            return
        level = _option_value_to_level(FEATURES[unit]["options"], value)
        if level is None:
            if self.debug:
                Domoticz.Log("Unknown {} value from iLO: {}".format(FEATURES[unit]["label"], value))
            return
        self._update_device(unit, level, nvalue=1)

    # --- Worker thread ---

    def _start_worker(self):
        if self._worker is not None and self._worker.is_alive():
            return
        # Fresh queue: a stop sentinel from an earlier onStop must not end
        # the new worker straight away.
        self._job_queue = queue.Queue()
        self._worker = threading.Thread(target=self._worker_loop, name="HP-iLO-Worker", daemon=True)
        self._worker.start()

    def _connect_and_update(self):
        """Queue one poll, unless one is already queued or running."""
        if self._stop_event.is_set():
            return
        with self._poll_lock:
            if self._poll_queued:
                if self.debug:
                    Domoticz.Log("Redfish poll already queued, skipping this heartbeat trigger.")
                return
            self._poll_queued = True
        self._job_queue.put(("poll",))

    def _worker_loop(self):
        """Background thread: runs every Redfish job in order and hands the
        results to the main thread through _result_queue. Never touches
        Devices[...]."""
        while not self._stop_event.is_set():
            job = self._job_queue.get()
            if job is None or self._stop_event.is_set():
                break
            try:
                if job[0] == "poll":
                    with self._poll_lock:
                        self._poll_queued = False
                    try:
                        bundle = self._with_redfish(self._gather_all_sections)
                        self._result_queue.put(("poll", bundle))
                    except Exception as err:
                        self._result_queue.put(("error", _describe_error(err)))
                elif job[0] == "command":
                    self._result_queue.put(self._run_command(job))
            except Exception as err:
                # Never let one bad job kill the worker thread.
                self._result_queue.put(("error", "worker: {}".format(_describe_error(err))))

    def _run_command(self, job):
        """Worker thread: perform one PATCH command and describe the outcome."""
        unit = job[1]
        value = job[2]
        previous_level = job[3]
        try:
            if unit == UNIT_MIN_FAN_SPEED:
                def _do(rf):
                    self._set_min_fan_speed_percent(rf, value)
                    # Read back so the dimmer shows what iLO actually applied.
                    return self._gather_all_sections(rf)
                bundle = self._with_redfish(_do)
                return ("command_ok", unit, value, bundle)
            if unit == UNIT_THERMAL_CONFIG:
                self._with_redfish(lambda rf: self._set_thermal_configuration(rf, value))
            else:
                self._with_redfish(lambda rf: self._set_power_regulator(rf, value))
            return ("command_ok", unit, job[4], None)
        except Exception as err:
            return ("command_failed", unit, previous_level, _describe_error(err))

    # --- Results (main thread) ---

    def _process_results(self):
        while True:
            try:
                result = self._result_queue.get_nowait()
            except queue.Empty:
                break
            kind = result[0]
            if kind == "log":
                Domoticz.Log(result[1])
            elif kind == "poll":
                if self._last_poll_error is not None:
                    Domoticz.Log("Redfish connection restored")
                    self._last_poll_error = None
                self._apply_all_sections(result[1])
            elif kind == "error":
                # Log a lasting outage once (and again if the reason changes),
                # not every poll interval.
                if result[1] != self._last_poll_error:
                    Domoticz.Error("Redfish connection error: {}".format(result[1]))
                elif self.debug:
                    Domoticz.Log("Redfish connection still failing: {}".format(result[1]))
                self._last_poll_error = result[1]
            elif kind == "command_ok":
                self._apply_command_ok(result[1], result[2], result[3])
            elif kind == "command_failed":
                self._apply_command_failed(result[1], result[2], result[3])

    def _apply_command_ok(self, unit, level, bundle):
        feature = FEATURES[unit]
        setattr(self, feature["supported_attr"], True)
        setattr(self, feature["retry_attr"], None)
        if unit == UNIT_MIN_FAN_SPEED:
            self._update_min_fan_speed(level)
            if bundle is not None:
                self._apply_all_sections(bundle)
        else:
            self._update_device(unit, level, nvalue=1)
            Domoticz.Log(feature["accepted_message"])

    def _apply_command_failed(self, unit, previous_level, err):
        feature = FEATURES[unit]
        if self._is_fan_control_not_writable(err):
            setattr(self, feature["supported_attr"], False)
            setattr(self, feature["retry_attr"], datetime.now() + self.FEATURE_RETRY_COOLDOWN)
            Domoticz.Error("iLO {} is read-only or not exposed through this Redfish path".format(feature["label"]))
        else:
            Domoticz.Error("Unable to set iLO {}: {}".format(feature["label"], err))
        if unit == UNIT_MIN_FAN_SPEED:
            self._update_min_fan_speed(previous_level)
        else:
            self._restore_selector_level(unit, previous_level)
        self._connect_and_update()

    # --- Redfish helpers (worker thread) ---

    def _get_hpe_oem(self, data):
        oem = data.get("Oem", {})
        return oem.get("Hpe", oem.get("Hp", {}))

    def _get_thermal_setting_value(self, thermal, keys):
        hpe = self._get_hpe_oem(thermal)
        for source in (hpe, thermal):
            for key in keys:
                if source.get(key) is not None:
                    return source.get(key)
        return None

    def _get_bios_attribute_value(self, bios, keys):
        attributes = bios.get("Attributes", {})
        for source in (attributes, bios):
            for key in keys:
                if source.get(key) is not None:
                    return source.get(key)
        return None

    def _settings_targets(self, rf, collection, suffix, fallback_suffix):
        """PATCH targets for a Redfish resource with an optional
        @Redfish.Settings object: the settings object first, then the
        fallback path. Returns (targets, resource)."""
        root = rf.get("/redfish/v1/")
        collection_path = root.get(collection, {}).get("@odata.id", "/redfish/v1/" + collection)
        member_uri = self._get_first_member_uri(rf, collection_path)
        resource_path = member_uri.rstrip("/") + suffix
        resource = rf.get(resource_path)
        settings_uri = resource.get("@Redfish.Settings", {}).get("SettingsObject", {}).get("@odata.id")
        targets = []
        if settings_uri:
            targets.append(settings_uri)
        fallback = resource_path + fallback_suffix
        if fallback not in targets:
            targets.append(fallback)
        return targets, resource

    def _patch_with_candidates(self, rf, feature, targets, candidates):
        """Try PATCH payloads until iLO accepts one.

        `candidates` is a list of (shape, payload); shape identifies where the
        value goes (e.g. ("Hpe", "FanPercentMinimum")). The (path, shape) that
        worked is cached per feature, so later commands send a single PATCH.
        Only when that fails does it fall back to the full search."""
        cached = self._patch_cache.get(feature)
        if cached is not None:
            path, shape = cached
            for cand_shape, payload in candidates:
                if cand_shape != shape:
                    continue
                try:
                    rf.patch(path, payload)
                    self._wlog("iLO accepted {} update via {}".format(feature, path))
                    return
                except Exception as err:
                    # 401 -> reconnect; no HTTP answer at all -> iLO is
                    # unreachable, which says nothing about whether the
                    # setting is writable. Both go up to _with_redfish.
                    if _is_auth_error(err) or not _is_http_answer(err):
                        raise
                    if self.debug:
                        self._wlog("Cached {} PATCH failed on {} with {}: {}".format(feature, path, self._json_for_log(payload), err))
            self._patch_cache.pop(feature, None)

        errors = []
        for path in targets:
            for shape, payload in candidates:
                if self._stop_event.is_set():
                    raise Exception("plugin stopping")
                try:
                    rf.patch(path, payload)
                    self._patch_cache[feature] = (path, shape)
                    self._wlog("iLO accepted {} update via {}".format(feature, path))
                    return
                except Exception as err:
                    if _is_auth_error(err) or not _is_http_answer(err):
                        raise
                    errors.append(str(err))
                    if self.debug:
                        self._wlog("{} PATCH failed on {} with {}: {}".format(feature, path, self._json_for_log(payload), err))
        raise Exception("{} update not accepted by this iLO Redfish interface ({})".format(feature, "; ".join(errors)))

    def _thermal_targets(self, rf):
        targets, thermal = self._settings_targets(rf, "Chassis", "/Thermal", "")
        if self.debug:
            self._wlog("Thermal setting patch targets: {}".format(", ".join(targets)))
            self._wlog("Thermal OEM HPE data: {}".format(self._json_for_log(self._get_hpe_oem(thermal))))
        return targets

    def _bios_targets(self, rf):
        targets, bios = self._settings_targets(rf, "Systems", "/Bios", "/Settings")
        if self.debug:
            self._wlog("BIOS setting patch targets: {}".format(", ".join(targets)))
            self._wlog("BIOS attributes: {}".format(self._json_for_log(bios.get("Attributes", {}))))
        return targets

    @staticmethod
    def _thermal_candidates(keys, values):
        candidates = []
        for key in keys:
            for value in values:
                candidates.append((("Hpe", key), {"Oem": {"Hpe": {key: value}}}))
                candidates.append((("Hp", key), {"Oem": {"Hp": {key: value}}}))
                candidates.append(((None, key), {key: value}))
        return candidates

    def _set_min_fan_speed_percent(self, rf, percent):
        self._patch_with_candidates(
            rf, "minimum fan speed", self._thermal_targets(rf),
            self._thermal_candidates(MIN_FAN_SETTING_KEYS, [percent]),
        )

    def _set_thermal_configuration(self, rf, config):
        self._patch_with_candidates(
            rf, "thermal configuration", self._thermal_targets(rf),
            self._thermal_candidates(THERMAL_CONFIG_KEYS, _option_aliases(THERMAL_CONFIG_OPTIONS, config)),
        )

    def _set_power_regulator(self, rf, value):
        candidates = []
        for key in POWER_REGULATOR_KEYS:
            for item in _option_aliases(POWER_REGULATOR_OPTIONS, value):
                candidates.append((("Attributes", key), {"Attributes": {key: item}}))
        self._patch_with_candidates(rf, "power regulator", self._bios_targets(rf), candidates)

    def _is_fan_control_not_writable(self, err):
        message = str(err)
        return (
            "PropertyNotWritableOrUnknown" in message or
            "HTTP 405" in message or
            "not accepted by this iLO Redfish interface" in message
        )

    def _get_first_member_uri(self, rf, collection_path):
        data    = rf.get(collection_path)
        members = data.get("Members", [])
        if not members:
            raise Exception("No members found in: {}".format(collection_path))
        uri = members[0].get("@odata.id")
        if not uri:
            raise Exception("No @odata.id in first member of: {}".format(collection_path))
        return uri

    def _get_drive_lifetime_percent(self, drive):
        left_keys = (
            "PredictedMediaLifeLeftPercent",
            "RemainingLifePercent",
            "PercentLifeRemaining",
            "MediaLifeLeftPercent",
            "SSDLifeLeft",
        )
        # Some controllers report endurance used instead of lifetime left.
        used_keys = ("SSDEnduranceUtilizationPercentage", "DriveLifeUsedPercent", "PercentLifeUsed")

        oem = drive.get("Oem", {})
        sources = [drive] + [oem.get(vendor, {}) for vendor in ("Hpe", "Hp")]
        for source in sources:
            for key in left_keys:
                if source.get(key) is not None:
                    return self._clamp_percent(source.get(key))
        for source in sources[1:] + sources[:1]:
            for key in used_keys:
                if source.get(key) is not None:
                    used = self._clamp_percent(source.get(key))
                    return None if used is None else 100 - used
        return None

    def _clamp_percent(self, value):
        try:
            percent = int(round(float(value)))
        except Exception:
            return None
        return max(0, min(100, percent))

    def _json_for_log(self, value):
        try:
            text = json.dumps(value, sort_keys=True)
        except Exception:
            text = str(value)
        if len(text) > 900:
            return text[:900] + "..."
        return text

    def _section_failed(self, bundle, name, err):
        """Record a per-section error. An expired session (HTTP 401) is
        re-raised so _with_redfish reconnects: the Redfish service root is
        readable without authentication, so the first GET alone can't tell."""
        if _is_auth_error(err):
            raise err
        bundle[name + "_error"] = _describe_error(err)

    def _gather_all_sections(self, rf):
        """Worker thread. Does ONLY the blocking rf.get(...) calls for each
        section, with per-section error isolation, and returns a bundle of
        raw data. Never touches Devices[...] - that happens afterwards in
        _apply_all_sections() on the main thread."""
        root = rf.get("/redfish/v1/")
        systems_path  = root.get("Systems",  {}).get("@odata.id", "/redfish/v1/Systems")
        chassis_path  = root.get("Chassis",  {}).get("@odata.id", "/redfish/v1/Chassis")
        managers_path = root.get("Managers", {}).get("@odata.id", "/redfish/v1/Managers")

        if self.debug:
            self._wlog("Systems:  {}".format(systems_path))
            self._wlog("Chassis:  {}".format(chassis_path))
            self._wlog("Managers: {}".format(managers_path))

        bundle = {}
        system_uri = None

        # System
        try:
            system_uri  = self._get_first_member_uri(rf, systems_path)
            system      = rf.get(system_uri)
            model       = system.get("Model",        "Unknown")
            bios        = system.get("BiosVersion",  "")
            model_str   = "{} | BIOS: {}".format(model, bios) if bios else model
            bundle["system"] = {
                "hostname":     system.get("HostName", "Unknown"),
                "power_state":  system.get("PowerState", "Unknown"),
                "serial":       system.get("SerialNumber", "Unknown"),
                "model_str":    model_str,
                "health":       system.get("Status", {}).get("Health") or "Unknown",
            }
        except Exception as err:
            self._section_failed(bundle, "system", err)

        if self._stop_event.is_set():
            return bundle

        # Power Regulator
        try:
            if system_uri is None:
                system_uri = self._get_first_member_uri(rf, systems_path)
            bios = rf.get(system_uri.rstrip("/") + "/Bios")
            bundle["power_regulator_value"] = self._get_bios_attribute_value(bios, POWER_REGULATOR_KEYS)
            # A new Power Regulator mode sits in the BIOS settings object until
            # the server reboots; read it so the selector doesn't jump back.
            settings_uri = bios.get("@Redfish.Settings", {}).get("SettingsObject", {}).get("@odata.id")
            if settings_uri:
                try:
                    settings = rf.get(settings_uri)
                    bundle["power_regulator_pending"] = self._get_bios_attribute_value(settings, POWER_REGULATOR_KEYS)
                except Exception as err:
                    if _is_auth_error(err):
                        raise
                    if self.debug:
                        self._wlog("BIOS settings {} read error: {}".format(settings_uri, _describe_error(err)))
        except Exception as err:
            self._section_failed(bundle, "power_regulator", err)

        if self._stop_event.is_set():
            return bundle

        # Thermal
        try:
            thermal = rf.get(self._get_first_member_uri(rf, chassis_path).rstrip("/") + "/Thermal")

            cpu_temp   = None
            inlet_temp = None
            for sensor in thermal.get("Temperatures", []):
                name    = sensor.get("Name", "").lower()
                reading = sensor.get("ReadingCelsius")
                if reading is None:
                    continue
                if "cpu" in name and cpu_temp is None:
                    cpu_temp = reading
                if "ambient" in name:
                    inlet_temp = reading
                elif "inlet" in name and "board" not in name and inlet_temp is None:
                    inlet_temp = reading

            bundle["thermal"] = {
                "min_fan_setting":        self._get_thermal_setting_value(thermal, MIN_FAN_SETTING_KEYS),
                "thermal_config_setting": self._get_thermal_setting_value(thermal, THERMAL_CONFIG_KEYS),
                "cpu_temp":               cpu_temp,
                "inlet_temp":             inlet_temp,
            }
        except Exception as err:
            self._section_failed(bundle, "thermal", err)

        if self._stop_event.is_set():
            return bundle

        # Firmware and network (both from the first manager)
        try:
            manager_uri = self._get_first_member_uri(rf, managers_path)
            manager = rf.get(manager_uri)
            bundle["firmware"] = manager.get("FirmwareVersion", "Unknown")
        except Exception as err:
            manager_uri = None
            self._section_failed(bundle, "firmware", err)

        if self._stop_event.is_set():
            return bundle

        try:
            if manager_uri is None:
                manager_uri = self._get_first_member_uri(rf, managers_path)
            eth  = rf.get(self._get_first_member_uri(rf, manager_uri.rstrip("/") + "/EthernetInterfaces"))
            ipv4 = eth.get("IPv4Addresses", [])
            ip   = ipv4[0].get("Address", "N/A") if ipv4 else "N/A"
            mac  = eth.get("MACAddress", "N/A")
            bundle["network"] = "IP: {} | MAC: {}".format(ip, mac)
        except Exception as err:
            self._section_failed(bundle, "network", err)

        if self._stop_event.is_set():
            return bundle

        # Storage
        try:
            if system_uri is None:
                system_uri = self._get_first_member_uri(rf, systems_path)
            storage = rf.get(system_uri.rstrip("/") + "/Storage")
            drives        = []
            ssd_lifetimes = []
            controllers   = []

            for member in storage.get("Members", []):
                uri = member.get("@odata.id")
                if not uri:
                    continue
                if self._stop_event.is_set():
                    return bundle
                try:
                    ctrl = rf.get(uri)
                except Exception as err:
                    if _is_auth_error(err):
                        raise
                    if self.debug:
                        self._wlog("Storage controller {} read error: {}".format(uri, err))
                    continue
                controllers.append({
                    "name":   ctrl.get("Name", "Controller"),
                    "status": (ctrl.get("Status") or {}).get("Health") or "Unknown",
                })
                for drive_ref in ctrl.get("Drives", []):
                    drive_uri = drive_ref.get("@odata.id")
                    if not drive_uri:
                        continue
                    if self._stop_event.is_set():
                        return bundle
                    try:
                        drive = rf.get(drive_uri)
                    except Exception as err:
                        if _is_auth_error(err):
                            raise
                        if self.debug:
                            self._wlog("Drive {} read error: {}".format(drive_uri, err))
                        continue
                    capacity = drive.get("CapacityBytes", 0)
                    media    = drive.get("MediaType", "Unknown")
                    lifetime = self._get_drive_lifetime_percent(drive)
                    if lifetime is not None and str(media).lower() in ("ssd", "solidstate", "solid state drive"):
                        ssd_lifetimes.append(lifetime)
                    drives.append({
                        "gb":     round(capacity / 1e9, 1) if capacity else 0,
                        "media":  media,
                        "health": drive.get("Status", {}).get("Health", "Unknown"),
                    })

            bundle["storage"] = {
                "drives":        drives,
                # iLO 4 fallback: no individual drive data, controller health only
                "controllers":   controllers,
                "ssd_lifetimes": ssd_lifetimes,
            }
        except Exception as err:
            self._section_failed(bundle, "storage", err)

        return bundle

    # --- Apply poll results (main thread) ---

    def _apply_all_sections(self, bundle):
        """Devices[...]-touching part of one refresh cycle. Main thread only.
        Every update goes through _update_device, which skips devices the
        user deleted, so one missing device can't stop the other sections."""
        # System
        if "system" in bundle:
            s = bundle["system"]
            self._update_device(UNIT_SERVER_NAME, s["hostname"])
            self._update_device(UNIT_POWER_STATE, s["power_state"])
            self._update_device(UNIT_SERIAL, s["serial"])
            self._update_device(UNIT_MODEL, s["model_str"])
            health = s["health"]
            nvalue = self._health_nvalue(health)
            self._update_device(UNIT_HEALTH, "All OK" if nvalue == 1 else health, nvalue=nvalue)
        elif "system_error" in bundle:
            Domoticz.Error("System error: {}".format(bundle["system_error"]))

        # Power Regulator
        if "power_regulator_value" in bundle:
            active = bundle["power_regulator_value"]
            pending = bundle.get("power_regulator_pending")
            options = POWER_REGULATOR_OPTIONS
            if (pending is not None and active is not None and
                    _option_value_to_level(options, pending) is not None and
                    _option_value_to_level(options, pending) != _option_value_to_level(options, active)):
                if pending != self._logged_pending_power_regulator:
                    Domoticz.Log("Power regulator {} is pending; it becomes active after a server reboot (now {})".format(pending, active))
                    self._logged_pending_power_regulator = pending
                self._update_selector_from_ilo(UNIT_POWER_REGULATOR, pending)
            else:
                self._logged_pending_power_regulator = None
                self._update_selector_from_ilo(UNIT_POWER_REGULATOR, active)
        elif "power_regulator_error" in bundle and self.debug:
            Domoticz.Log("Power regulator read error: {}".format(bundle["power_regulator_error"]))

        # Thermal
        if "thermal" in bundle:
            t = bundle["thermal"]
            self._update_min_fan_speed(t["min_fan_setting"])
            self._update_selector_from_ilo(UNIT_THERMAL_CONFIG, t["thermal_config_setting"])
            if t["cpu_temp"] is not None:
                self._update_device(UNIT_CPU_TEMP, t["cpu_temp"])
            if t["inlet_temp"] is not None:
                self._update_device(UNIT_INLET_TEMP, t["inlet_temp"])
        elif "thermal_error" in bundle:
            Domoticz.Error("Thermal error: {}".format(bundle["thermal_error"]))

        # Firmware
        if "firmware" in bundle:
            self._update_device(UNIT_FIRMWARE, bundle["firmware"])
        elif "firmware_error" in bundle:
            Domoticz.Error("Firmware error: {}".format(bundle["firmware_error"]))

        # Network
        if "network" in bundle:
            self._update_device(UNIT_NETWORK, bundle["network"])
        elif "network_error" in bundle:
            Domoticz.Error("Network error: {}".format(bundle["network_error"]))

        # Storage
        if "storage" in bundle:
            st = bundle["storage"]
            drives = st["drives"]
            if drives:
                parts = []
                worst_nvalue = 1
                for i, d in enumerate(drives, 1):
                    parts.append("Storage {}: {} | {} | {} GB".format(i, d["health"], d["media"], d["gb"]))
                    worst_nvalue = max(worst_nvalue, self._health_nvalue(d["health"]))
                self._update_device(UNIT_STORAGE, "\n".join(parts), nvalue=worst_nvalue)
            else:
                bad, ok = [], []
                worst_nvalue = 1
                for ctrl in st["controllers"]:
                    status = ctrl["status"]
                    if str(status).upper() != "OK":
                        bad.append("{}: {}".format(ctrl["name"], status))
                        worst_nvalue = max(worst_nvalue, self._health_nvalue(status))
                    else:
                        ok.append(ctrl["name"])
                if bad:
                    # Only unknown statuses (grey) and no real warning: grey, not green.
                    if worst_nvalue < 3:
                        worst_nvalue = 0
                    self._update_device(UNIT_STORAGE, " | ".join(bad), nvalue=worst_nvalue)
                elif ok:
                    self._update_device(UNIT_STORAGE, "OK: {}".format(", ".join(ok)), nvalue=1)
                else:
                    self._update_device(UNIT_STORAGE, "No storage data", nvalue=0)

            if st["ssd_lifetimes"]:
                self._update_device(UNIT_SSD_LIFETIME, min(st["ssd_lifetimes"]))
        elif "storage_error" in bundle:
            err = bundle["storage_error"]
            if "404" in str(err):
                self._update_device(UNIT_STORAGE, "Not supported by this iLO version", nvalue=0)
            else:
                Domoticz.Error("Storage error: {}".format(err))


# Per controllable unit: which support flags it uses and how it is described.
FEATURES = {
    UNIT_MIN_FAN_SPEED: {
        "label": "minimum fan speed",
        "options": None,
        "supported_attr": "min_fan_speed_supported",
        "retry_attr": "min_fan_speed_retry_after",
        "accepted_message": "Minimum fan speed accepted",
    },
    UNIT_THERMAL_CONFIG: {
        "label": "thermal configuration",
        "options": THERMAL_CONFIG_OPTIONS,
        "supported_attr": "thermal_config_supported",
        "retry_attr": "thermal_config_retry_after",
        "accepted_message": "Thermal configuration accepted; skipping immediate refresh because iLO may restart",
    },
    UNIT_POWER_REGULATOR: {
        "label": "power regulator",
        "options": POWER_REGULATOR_OPTIONS,
        "supported_attr": "power_regulator_supported",
        "retry_attr": "power_regulator_retry_after",
        "accepted_message": "Power regulator accepted; a server reboot may be required before it becomes active",
    },
}


# --- Domoticz Hooks ---

_plugin = BasePlugin()

def onStart():    _plugin.onStart()
def onStop():     _plugin.onStop()
def onHeartbeat(): _plugin.onHeartbeat()
def onCommand(Unit, Command, Level, Color): _plugin.onCommand(Unit, Command, Level, Color)

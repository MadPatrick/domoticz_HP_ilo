"""Unit tests for the HP iLO plugin.

Run from the repository root:  python3 -m unittest discover -s tests -v

They load plugin.py with a fake Domoticz module and a fake redfish library
(tests/fakes) that simulates an iLO 5 in memory. No server, iLO or Domoticz
installation is needed; only urllib3, which the plugin imports.
"""
import importlib.util
import os
import sys
import time
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "fakes"))
import Domoticz  # noqa: E402  (the fake)
import redfish  # noqa: E402  (the fake)

ILO = redfish.ILO
PLUGIN = os.path.join(os.path.dirname(HERE), "plugin.py")

UNIT_SERVER_NAME, UNIT_HEALTH, UNIT_SSD, UNIT_CPU, UNIT_INLET = 1, 3, 4, 5, 6
UNIT_STORAGE, UNIT_MIN_FAN, UNIT_THERMAL, UNIT_POWER_REG = 8, 12, 13, 14


def load_plugin(**parameters):
    Domoticz.reset()
    redfish.reset()
    spec = importlib.util.spec_from_file_location("hp_ilo_plugin", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    module.Devices = Domoticz.DEVICES
    module.Images = Domoticz.IMAGES
    module.Parameters = {
        "Address": "ilo.local", "Port": "443", "Username": "domoticz",
        "Password": "topsecret", "Mode1": "10", "Mode2": "", "Mode6": "0",
    }
    module.Parameters.update(parameters)
    spec.loader.exec_module(module)
    return module


def errors():
    return [m for kind, m in Domoticz.LOG if kind == "Error"]


class PluginTestCase(unittest.TestCase):
    parameters = {}

    def setUp(self):
        self.plugin = load_plugin(**self.parameters)
        self.plugin.onStart()
        self.settle()

    def tearDown(self):
        self.plugin.onStop()

    def settle(self, timeout=5):
        """Wait until the worker has picked up every queued job and finished
        it, then apply the results on the "main thread" like onHeartbeat."""
        p = self.plugin._plugin
        deadline = time.time() + timeout
        while time.time() < deadline and not p._job_queue.empty():
            time.sleep(0.02)
        time.sleep(0.2)
        p._process_results()

    def command(self, unit, command, level):
        start = time.time()
        self.plugin.onCommand(unit, command, level, None)
        self.assertLess(time.time() - start, 0.1, "onCommand must not block")
        self.settle()

    @property
    def devices(self):
        return Domoticz.DEVICES


class TestPolling(PluginTestCase):
    def test_sensors(self):
        d = self.devices
        self.assertEqual(d[UNIT_SERVER_NAME].sValue, "srv")
        self.assertEqual((d[UNIT_HEALTH].nValue, d[UNIT_HEALTH].sValue), (1, "All OK"))
        self.assertEqual(d[UNIT_CPU].sValue, "40")
        self.assertEqual(d[UNIT_INLET].sValue, "22")
        self.assertEqual(d[UNIT_SSD].sValue, "97")
        self.assertTrue(d[UNIT_STORAGE].sValue.startswith("Storage 1: OK | SSD"))
        self.assertEqual(d[UNIT_MIN_FAN].sValue, "20")
        self.assertEqual(d[UNIT_THERMAL].sValue, "10")
        self.assertEqual(d[UNIT_POWER_REG].sValue, "10")

    def test_icon_pack_loaded_and_applied(self):
        self.assertIn("hp_ilo", Domoticz.IMAGES)
        image_id = self.plugin._plugin.imageID
        self.assertNotEqual(image_id, 0)
        self.assertTrue(all(d.Image == image_id for d in self.devices.values()))

    def test_health_levels(self):
        nvalue = self.plugin._plugin._health_nvalue
        self.assertEqual(nvalue("OK"), 1)
        self.assertEqual(nvalue("Warning"), 3)
        self.assertEqual(nvalue("Critical"), 4)
        self.assertEqual(nvalue("Degraded"), 3)
        self.assertEqual(nvalue("Unknown"), 0)
        self.assertEqual(nvalue(None), 0)

    def test_missing_health_is_grey_not_orange(self):
        ILO["system_health"] = None
        self.plugin._plugin._connect_and_update()
        self.settle()
        self.assertEqual(self.devices[UNIT_HEALTH].nValue, 0)
        self.assertEqual(self.devices[UNIT_HEALTH].sValue, "Unknown")

    def test_deleted_device_does_not_stop_other_updates(self):
        del self.devices[UNIT_HEALTH]
        ILO["min_fan"] = 33
        self.plugin._plugin._connect_and_update()
        self.settle()
        self.assertEqual(self.devices[UNIT_MIN_FAN].sValue, "33")
        self.assertEqual(errors(), [])

    def test_expired_session_reconnects_once_without_errors(self):
        ILO["valid_sessions"].clear()
        logins = ILO["logins"]
        Domoticz.LOG.clear()
        self.plugin._plugin._connect_and_update()
        self.settle()
        self.assertEqual(ILO["logins"], logins + 1)
        self.assertEqual(errors(), [])

    def test_password_never_logged(self):
        for _kind, message in Domoticz.LOG:
            self.assertNotIn("topsecret", message)

    def test_client_options(self):
        self.assertEqual(ILO["client_kwargs"]["max_retry"], 1)
        self.assertIsNone(ILO["client_kwargs"]["cafile"])


class TestCommands(PluginTestCase):
    def test_min_fan_speed_uses_cached_target_second_time(self):
        self.command(UNIT_MIN_FAN, "Set Level", 35)
        self.assertEqual(ILO["min_fan"], 35)
        self.assertEqual(self.devices[UNIT_MIN_FAN].sValue, "35")
        ILO["patches"].clear()
        self.command(UNIT_MIN_FAN, "Set Level", 40)
        self.assertEqual(len(ILO["patches"]), 1)
        self.assertEqual(ILO["min_fan"], 40)

    def test_dimmer_off_sends_nothing(self):
        ILO["patches"].clear()
        self.command(UNIT_MIN_FAN, "Off", 0)
        self.assertEqual(ILO["patches"], [])
        self.assertEqual(self.devices[UNIT_MIN_FAN].sValue, "20")

    def test_refused_thermal_restores_and_does_not_relogin(self):
        logins = ILO["logins"]
        self.command(UNIT_THERMAL, "Set Level", 40)  # Maximum Cooling: refused by fake iLO
        self.assertEqual(ILO["logins"], logins)
        self.assertEqual(self.devices[UNIT_THERMAL].sValue, "10")
        self.assertIs(self.plugin._plugin.thermal_config_supported, False)

        ILO["patches"].clear()
        self.command(UNIT_THERMAL, "Set Level", 30)
        self.assertEqual(ILO["patches"], [], "blocked during cooldown")

        self.plugin._plugin.thermal_config_retry_after = datetime.now()
        self.command(UNIT_THERMAL, "Set Level", 30)  # Increased Cooling: accepted
        self.assertEqual(ILO["thermal"], "IncreasedCooling")
        self.assertEqual(self.devices[UNIT_THERMAL].sValue, "30")

    def test_power_regulator_via_bios_settings(self):
        self.command(UNIT_POWER_REG, "Set Level", 40)
        self.assertEqual(ILO["power_regulator_pending"], "OSControl")
        self.assertEqual(self.devices[UNIT_POWER_REG].sValue, "40")
        self.assertEqual(ILO["patches"][-1][0], "/redfish/v1/Systems/1/Bios/Settings/")

    def test_pending_power_regulator_survives_poll(self):
        self.command(UNIT_POWER_REG, "Set Level", 40)
        self.assertEqual(ILO["power_regulator"], "DynamicPowerSavings", "active until reboot")
        self.plugin._plugin._connect_and_update()
        self.settle()
        self.assertEqual(self.devices[UNIT_POWER_REG].sValue, "40")
        self.assertTrue(any("pending" in m for kind, m in Domoticz.LOG if kind == "Log"))

    def test_unreachable_ilo_during_command_keeps_feature(self):
        ILO["fail_patch"] = redfish.unreachable()
        self.command(UNIT_MIN_FAN, "Set Level", 40)
        p = self.plugin._plugin
        self.assertIsNot(p.min_fan_speed_supported, False, "a connection error is not 'read-only'")
        self.assertLessEqual(len(ILO["patches"]), 2, "no search over all PATCH variants")
        self.assertTrue(any("No route to host" in e for e in errors()), errors())
        self.assertEqual(self.devices[UNIT_MIN_FAN].sValue, "20")

        ILO["fail_patch"] = None
        self.command(UNIT_MIN_FAN, "Set Level", 40)
        self.assertEqual(ILO["min_fan"], 40)

    def test_command_with_expired_session_reconnects(self):
        ILO["valid_sessions"].clear()
        self.command(UNIT_MIN_FAN, "Set Level", 50)
        self.assertEqual(ILO["min_fan"], 50)


class TestConnectionErrors(PluginTestCase):
    def test_poll_error_has_text_and_is_logged_once(self):
        ILO["fail_get"] = redfish.unreachable()
        for _ in range(3):
            self.plugin._plugin._connect_and_update()
            self.settle()
        poll_errors = [e for e in errors() if e.startswith("Redfish connection error")]
        self.assertEqual(len(poll_errors), 1, poll_errors)
        self.assertIn("RetriesExhaustedError", poll_errors[0])
        self.assertIn("No route to host", poll_errors[0])

        ILO["fail_get"] = None
        self.plugin._plugin._connect_and_update()
        self.settle()
        self.assertIn(("Log", "Redfish connection restored"), Domoticz.LOG)

    def test_unchanged_controls_are_not_updated(self):
        dev = self.devices[UNIT_THERMAL]
        calls = []
        original = dev.Update
        dev.Update = lambda **kw: (calls.append(kw), original(**kw))
        self.plugin._plugin._connect_and_update()
        self.settle()
        self.assertEqual(calls, [])


class TestOptionHelpers(unittest.TestCase):
    def setUp(self):
        self.m = load_plugin()

    def test_level_value_round_trip(self):
        for options in (self.m.THERMAL_CONFIG_OPTIONS, self.m.POWER_REGULATOR_OPTIONS):
            for level, label, aliases in options:
                value = self.m._option_level_to_value(options, level)
                self.assertEqual(value, aliases[0])
                self.assertEqual(self.m._option_value_to_level(options, value), level)
                self.assertEqual(self.m._option_value_to_level(options, label), level)

    def test_should_reconnect(self):
        self.assertTrue(self.m._should_reconnect(Exception("GET failed (HTTP 401): /x")))
        self.assertTrue(self.m._should_reconnect(Exception("Connection refused")))
        self.assertFalse(self.m._should_reconnect(Exception("PATCH failed (HTTP 400): /x")))
        self.assertFalse(self.m._should_reconnect(Exception("x update not accepted by this iLO Redfish interface ()")))

    def test_describe_error_uses_cause(self):
        self.assertEqual(self.m._describe_error(Exception("boom")), "boom")
        text = self.m._describe_error(redfish.unreachable())
        self.assertTrue(text.startswith("RetriesExhaustedError: "), text)
        self.assertIn("No route to host", text)


class TestShutdownAndTls(unittest.TestCase):
    def test_on_stop_during_slow_poll_is_quick(self):
        plugin = load_plugin()
        plugin.onStart()
        ILO["delay"] = 0.3
        plugin._plugin._connect_and_update()
        time.sleep(0.1)
        start = time.time()
        plugin.onStop()
        self.assertLess(time.time() - start, 2)

    def test_ca_certificate_is_passed(self):
        plugin = load_plugin(Mode2="/etc/ssl/ilo.pem")
        plugin.onStart()
        time.sleep(0.3)
        plugin.onStop()
        self.assertEqual(ILO["client_kwargs"]["cafile"], "/etc/ssl/ilo.pem")


if __name__ == "__main__":
    unittest.main()

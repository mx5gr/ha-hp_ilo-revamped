"""Run with python -m unittest discover -s tests, python-hpilo 4.4.3 and voluptuous."""
import asyncio
import importlib
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import hpilo
import voluptuous as vol


class Coordinator:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, name, update_interval):
        self.update_interval = update_interval


class Flow:
    def __init_subclass__(cls, **kwargs):
        pass

    def async_show_form(self, **kwargs):
        return kwargs

    def async_create_entry(self, **kwargs):
        return kwargs


def load_modules():
    """Isolate the integration from Home Assistant startup and network access."""
    package = ModuleType("ilo_under_test")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/hp_ilo")]
    modules = {"ilo_under_test": package}
    for name in ("homeassistant", "homeassistant.core", "homeassistant.config_entries",
                 "homeassistant.helpers.update_coordinator", "homeassistant.const",
                 "homeassistant.helpers.service_info.ssdp", "homeassistant.data_entry_flow",
                 "ilo_under_test.sensor"):
        modules[name] = MagicMock()
    modules["homeassistant"].config_entries = modules["homeassistant.config_entries"]
    modules["homeassistant.core"].callback = lambda fn: fn
    modules["homeassistant.config_entries"].ConfigFlow = Flow
    modules["homeassistant.config_entries"].OptionsFlowWithReload = Flow
    modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = Coordinator
    with patch.dict(sys.modules, modules):
        return (importlib.import_module("ilo_under_test.coordinator"),
                importlib.import_module("ilo_under_test.config_flow"))


coordinator, flow = load_modules()


class PollTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec=hpilo.Ilo)
        self.api.get_fw_version.return_value = {"management_processor": "iLO 5"}
        self.api.get_embedded_health.return_value = {}
        self.api.get_network_settings.return_value = {"ipv4_address": "192.0.2.1"}
        self.api.get_critical_temp_remain_off.return_value = None
        self.api.get_asset_tag.return_value = {"asset_tag": "abc"}
        self.api.get_host_data.return_value = []
        self.entry = SimpleNamespace(options={}, data=dict(host="example.invalid", port=443,
                                                           username="", password=""))
        self.c = coordinator.HpIloDataUpdateCoordinator(None, self.entry)
        self.c._create_ilo = lambda: self.api

    def poll(self, seconds):
        self.api.reset_mock()
        with patch.object(coordinator, "monotonic", return_value=seconds):
            data = self.c._fetch_data()
        return data, {call[0] for call in self.api.method_calls}

    def test_schedule(self):
        first, calls = self.poll(0)
        self.assertEqual(len(calls), 12)
        self.assertEqual(first.ilo_gen, 5)
        first.network_settings.clear()
        second, calls = self.poll(60)
        self.assertEqual(second.network_settings["ip_address"], "192.0.2.1")
        self.assertEqual(second.asset_tag, "abc")
        self.assertEqual(calls, {"get_embedded_health", "get_host_power_status",
                                 "get_power_readings", "get_uid_status"})
        self.assertEqual(len(self.poll(299)[1]), 4)
        self.assertEqual(len(self.poll(300)[1]), 7)
        self.assertEqual(len(self.poll(3600)[1]), 9)
        self.assertEqual(len(self.poll(21600)[1]), 11)
        self.assertEqual(len(self.poll(86400)[1]), 12)

    def test_clear_refreshes_both_logs(self):
        self.poll(0)
        self.c.invalidate_logs()
        _, calls = self.poll(1)
        self.assertEqual(len(calls), 6)
        self.assertIn("get_ilo_event_log", calls)
        self.assertIn("get_server_event_log", calls)

    def test_generations(self):
        for generation in (3, 4, 5, 6, 0):
            self.api.get_fw_version.return_value = {"management_processor": f"iLO{generation}"}
            _, calls = self.poll((generation + 1) * 86400 if generation else 8 * 86400)
            self.assertEqual("get_pwreg" in calls, generation < 5)
            self.assertEqual("get_host_power_saver_status" in calls, generation < 5)

    def test_errors(self):
        self.api.get_fw_version.return_value = {"management_processor": "iLO4"}
        self.api.get_critical_temp_remain_off.side_effect = hpilo.IloFeatureNotSupported("no")
        self.assertIsNone(self.poll(0)[0].critical_temp_remain_off)
        for error in (hpilo.IloCommunicationError, hpilo.IloLoginFailed):
            self.api.get_embedded_health.side_effect = error("unavailable")
            with self.assertRaises(error):
                self.poll(60)

    def test_options(self):
        handler = flow.HpIloFlowHandler.async_get_options_flow(self.entry)
        handler.config_entry = self.entry
        schema = asyncio.run(handler.async_step_init())["data_schema"]
        values = schema({})
        self.assertEqual(values["scan_interval"], 60)
        for invalid in (0, 29, 86401):
            with self.assertRaises(vol.Invalid):
                schema({"scan_interval": invalid})
        values["scan_interval"] = 600
        self.assertIn("log_interval", asyncio.run(handler.async_step_init(values))["errors"])
        values.update(scan_interval=90, log_interval=180)
        self.entry.options = asyncio.run(handler.async_step_init(values))["data"]
        self.c = coordinator.HpIloDataUpdateCoordinator(None, self.entry)
        self.c._create_ilo = lambda: self.api
        self.assertEqual(self.c.update_interval.total_seconds(), 90)
        self.poll(0)
        self.assertEqual(len(self.poll(180)[1]), 6)

    def test_daily_call_budget(self):
        """Compare a fixed 24-hour schedule, excluding time spent on I/O."""
        count = 0
        for second in range(0, 86400, 60):
            self.poll(second)
            count += len(self.api.method_calls)
        self.assertEqual(count, 4 * 1440 + 3 * 288 + 2 * 24 + 2 * 4 + 1)

    def test_clear_during_refresh(self):
        self.api.get_server_event_log.side_effect = self.c.invalidate_logs
        self.poll(0)
        self.api.get_server_event_log.side_effect = None
        self.assertIn("get_server_event_log", self.poll(1)[1])
        self.assertNotIn("get_server_event_log", self.poll(2)[1])

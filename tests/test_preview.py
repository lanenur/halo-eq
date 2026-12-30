import ctypes as c
import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication

import halo_eq
from preview.metadata import CONTROLS, LABEL, PLUGIN
from preview.pipewire import LADSPA_PATH, bunny_sink, controls, filter_args, format_pipewire_error, graph_route


def graph_object(kind, ident, **props):
    return {"id": ident, "type": "PipeWire:Interface:" + kind, "info": {"props": props}}


class RoutingTests(unittest.TestCase):
    def setUp(self):
        device = graph_object("Device", 10, **{"device.vendor.id": "0x31b2",
                                               "device.product.id": "0x1112",
                                               "device.serial": "KTMicro_Bunny_ABC"})
        self.sink = graph_object("Node", 11, **{"media.class": "Audio/Sink",
                                               "device.id": 10, "object.serial": 101,
                                               "device.profile.name": "analog-stereo",
                                               "audio.channels": 2})
        self.graph = [device, self.sink]

    def test_sink_matches_exact_hid_serial_and_usb_ids(self):
        self.assertIs(bunny_sink(self.graph, "ABC"), self.sink)
        for serial in ("", "BC", "XYZ"):
            with self.assertRaises(RuntimeError):
                bunny_sink(self.graph, serial)
        with self.assertRaises(RuntimeError):
            bunny_sink([*self.graph, self.sink], "ABC")
        self.graph[0]["info"]["props"]["device.product.id"] = "0x1113"
        with self.assertRaises(RuntimeError):
            bunny_sink(self.graph, "ABC")

    def test_filter_is_pinned_to_one_sink_and_cannot_fall_back(self):
        args = filter_args("test", 101, controls(halo_eq.FLAT, 0))
        node = args["filter.graph"]["nodes"][0]
        self.assertEqual((node["type"], node["plugin"], node["label"]), ("ladspa", PLUGIN, LABEL))
        self.assertEqual(args["capture.props"]["filter.smart.target"], '{"object.serial": "101"}')
        self.assertEqual(args["playback.props"]["target.object"], "101")
        self.assertTrue(args["playback.props"]["node.dont-fallback"])

    def test_format_pipewire_error_surfaces_root_cause(self):
        stderr = (
            "[E] mod.filter-chain: can't load plugin type 'ladspa': No such file or directory\n"
            "[E] default [ pipewire.c: 124 main()] failed to create context: No such file or directory\n"
        )
        self.assertIn("LADSPA", format_pipewire_error(stderr))
        other = (
            "[E] mod.filter-chain: can't load plugin 'tanchjim_preview': No such file or directory\n"
            "[E] default [ pipewire.c: 124 main()] failed to create context: No such file or directory\n"
        )
        self.assertIn("mod.filter-chain", format_pipewire_error(other))

    def test_route_requires_both_links_to_bunny_and_detects_a_direct_stream(self):
        def link(src, dst):
            return {"type": "PipeWire:Interface:Link", "info": {"output-node-id": src, "input-node-id": dst}}
        self.graph.extend([
            graph_object("Node", 12, **{"node.name": "test"}),
            graph_object("Node", 13, **{"node.name": "test.output", "media.class": "Stream/Output/Audio"}),
            graph_object("Node", 14, **{"media.class": "Stream/Output/Audio"}),
            link(13, 11), link(13, 11), link(14, 11),
        ])
        self.assertEqual(graph_route(self.graph, "test", 11), (12, True, True))
        self.graph.append(link(13, 42))
        self.assertEqual(graph_route(self.graph, "test", 11), (12, False, True))


class PortRangeHint(c.Structure):
    _fields_ = [
        ("hint_descriptor", c.c_int),
        ("lower_bound", c.c_float),
        ("upper_bound", c.c_float),
    ]


class Descriptor(c.Structure):
    _fields_ = [
        ("unique_id", c.c_ulong),
        ("label", c.c_char_p),
        ("properties", c.c_int),
        ("name", c.c_char_p),
        ("maker", c.c_char_p),
        ("copyright", c.c_char_p),
        ("port_count", c.c_ulong),
        ("port_descriptors", c.POINTER(c.c_int)),
        ("port_names", c.POINTER(c.c_char_p)),
        ("port_range_hints", c.POINTER(PortRangeHint)),
        ("implementation_data", c.c_void_p),
        ("instantiate", c.CFUNCTYPE(c.c_void_p, c.c_void_p, c.c_ulong)),
        ("connect_port", c.CFUNCTYPE(None, c.c_void_p, c.c_ulong, c.c_void_p)),
        ("activate", c.CFUNCTYPE(None, c.c_void_p)),
        ("run", c.CFUNCTYPE(None, c.c_void_p, c.c_ulong)),
        ("run_adding", c.c_void_p),
        ("set_run_adding_gain", c.c_void_p),
        ("deactivate", c.c_void_p),
        ("cleanup", c.CFUNCTYPE(None, c.c_void_p)),
    ]


class DSPTests(unittest.TestCase):
    rate = 48000
    library = c.CDLL(str(LADSPA_PATH / f"{PLUGIN}.so"))
    library.ladspa_descriptor.argtypes = [c.c_ulong]
    library.ladspa_descriptor.restype = c.POINTER(Descriptor)

    def setUp(self):
        descriptor = self.library.ladspa_descriptor(0)
        self.eq = descriptor.contents
        self.handle = self.eq.instantiate(descriptor, self.rate)
        self.addCleanup(self.eq.cleanup, self.handle)
        self.settings = (c.c_float * 21)()
        for i in range(21):
            self.eq.connect_port(self.handle, i + 4, c.byref(self.settings, i * c.sizeof(c.c_float)))
        self.eq.activate(self.handle)

    def test_ladspa_descriptor_metadata_matches_controls(self):
        self.assertFalse(bool(self.library.ladspa_descriptor(1)))
        self.assertEqual(self.eq.label.decode(), LABEL)
        self.assertEqual(self.eq.port_count, 4 + len(CONTROLS))
        names = [self.eq.port_names[i].decode() for i in range(self.eq.port_count)]
        self.assertEqual(names, ["in_l", "in_r", "out_l", "out_r", *(p[0] for p in CONTROLS)])

    def settings_for(self, bands, preamp):
        self.settings[:] = tuple(controls(bands, preamp).values())

    def render(self, signal, right=None):
        count = len(signal)
        left_in = (c.c_float * count)(*signal)
        right_in = (c.c_float * count)(*(right if right is not None else signal))
        left_out, right_out = (c.c_float * count)(), (c.c_float * count)()
        for index, buffer in enumerate((left_in, right_in, left_out, right_out)):
            self.eq.connect_port(self.handle, index, buffer)
        self.eq.run(self.handle, count)
        return list(left_out), list(right_out)

    def test_filter_types_match_editor_and_keep_channels_separate(self):
        for kind, frequency, test_freq, gain in (
            ("PEAKING", 1000, 1000, 6), ("LOW_SHELF", 500, 100, -6),
            ("HIGH_SHELF", 2000, 5000, 6), ("LOW_PASS", 3000, 6000, 0),
        ):
            with self.subTest(kind=kind):
                bands = list(halo_eq.FLAT)
                bands[4] = [kind, frequency, gain, 0.707]
                self.eq.activate(self.handle)
                self.settings_for(bands, -3)
                source = [0.05 * math.sin(2 * math.pi * test_freq * i / self.rate) for i in range(self.rate)]
                left, right = self.render(source, [0] * len(source))
                self.assertEqual(max(map(abs, right)), 0)
                power_in = sum(x * x for x in source[24000:])
                power_out = sum(x * x for x in left[24000:])
                measured = 10 * math.log10(power_out / power_in)
                self.assertAlmostEqual(measured, halo_eq.response(bands, -3, test_freq), places=3)

    def test_crossfade_changes_preamp_without_a_step_and_limiter_is_stereo(self):
        self.settings_for(halo_eq.FLAT, 0)
        self.render([0.5] * 1024)
        self.settings_for(halo_eq.FLAT, -12)
        left, _ = self.render([0.5] * 2000)
        self.assertAlmostEqual(left[0], 0.5, places=6)
        self.assertAlmostEqual(left[-1], 0.5 * 10 ** (-12 / 20), places=6)
        self.assertLess(max(abs(a - b) for a, b in zip(left, left[1:])), 0.001)
        self.eq.activate(self.handle)
        self.settings_for(halo_eq.FLAT, 0)
        left, right = self.render([2] * 128, [1] * 128)
        self.assertLessEqual(max(left), 0.981)
        self.assertAlmostEqual(right[-1], left[-1] / 2, places=6)
        self.assertTrue(all(math.isfinite(x) for x in self.render([float("nan")])[0]))


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = Path(directory.name) / "preview-restore.json"
        for patcher in (
            patch.object(halo_eq, "PREVIEW_BACKUP", self.journal),
            patch.object(halo_eq, "read_json", side_effect=lambda _path, default=None: [] if default is None else default),
            patch.object(halo_eq, "write_json"),
            patch.object(halo_eq.Window, "post"), patch.object(halo_eq.Window, "connect_device"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.window = halo_eq.Window()
        self.window.hotplug.stop()
        self.addCleanup(self.window.close)

    def test_preset_and_editor_updates_use_preview_and_stock_is_flat(self):
        self.window.preview.temp = unittest.mock.Mock()
        self.window.preview.node = 99
        preview = self.window.preview
        with patch.object(preview, "send_controls"), patch.object(self.window, "apply") as save:
            self.window.preview_toggle.blockSignals(True)
            self.window.preview_toggle.setChecked(True)
            self.window.load({"name": "Test", "bands": [["PEAKING", 60, 8, 1], *halo_eq.FLAT[1:]], "preamp": -2})
            self.assertTrue(self.window.preview_update.isActive())
            self.window.update_preview()
            self.assertEqual(preview.settings["gain1"], 8)
            self.assertLess(preview.settings["preamp"], -8)
            self.window.compare.setChecked(True)
            self.assertEqual(preview.settings, controls(halo_eq.FLAT, 0))
            save.assert_not_called()

    def test_backup_is_written_before_hardware_can_be_changed(self):
        halo_eq.store_preview_backup(self.journal, "ABC", halo_eq.FLAT, -3)
        data = json.loads(self.journal.read_text())
        self.assertEqual(data["serial"], "ABC")
        self.assertEqual(data["bands"], halo_eq.FLAT)
        self.assertEqual(data["preamp"], -3)

    def test_single_click_auditions_and_double_click_saves_during_preview(self):
        window = self.window
        preset = {"name": "Community test", "bands": halo_eq.FLAT, "preamp": -4}
        window.fill(window.community, [preset], raw=True)
        item = window.community.item(0)
        window.preview_toggle.blockSignals(True)
        window.preview_toggle.setChecked(True)
        with patch.object(window, "apply") as save:
            window.compare.setChecked(True)
            window.community.setCurrentItem(item)
            window.community.itemClicked.emit(item)
            self.assertIsNotNone(window.current)
            self.assertEqual(window.preamp.value(), -4)
            self.assertFalse(window.compare.isChecked())
            save.assert_not_called()
            window.community.itemDoubleClicked.emit(item)
            save.assert_called_once_with()

    def test_bottom_bar_buttons_stay_readable_and_wrap_when_narrow(self):
        window = self.window
        window.show()
        window.load({"name": "Clip test", "bands": [["PEAKING", 60, 4.0, 1.0], *halo_eq.FLAT[1:]], "preamp": 0})
        window.preview_status.setText("B · Software EQ (-4.0 dB headroom) · Direct stream active")
        window.resize(880, 580)
        self.app.processEvents()
        self.assertTrue(window.bottom_bar._wrapped)
        for btn in window._bar_btns:
            if btn.isVisible():
                self.assertEqual(btn.styleSheet(), "")
                self.assertGreaterEqual(btn.width(), btn.sizeHint().width())
                right = btn.mapTo(window, btn.rect().bottomRight()).x()
                self.assertLess(right, window.width())
        window.resize(1360, 720)
        self.app.processEvents()
        self.assertFalse(window.bottom_bar._wrapped)
        for btn in window._bar_btns:
            if btn.isVisible():
                self.assertGreaterEqual(btn.width(), btn.sizeHint().width())
                right = btn.mapTo(window, btn.rect().bottomRight()).x()
                self.assertLess(right, window.width())

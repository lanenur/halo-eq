"""Own one temporary PipeWire filter chain, scoped to a single output sink."""
import json
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .metadata import CONTROLS, LABEL, PLUGIN

LADSPA_PATH = Path(__file__).resolve().parents[1] / "build/ladspa"
FILTER_TYPES = ("PEAKING", "LOW_SHELF", "HIGH_SHELF", "LOW_PASS")


def find_ladspa_path():
    for candidate in (LADSPA_PATH, Path(__file__).resolve().parent / "ladspa"):
        if (candidate / f"{PLUGIN}.so").is_file():
            return candidate
    return None


def properties(obj):
    return obj.get("info", {}).get("props", {})


def bunny_sink(graph, serial):
    """Correlate HID and ALSA by USB serial, vendor, product and stereo profile."""
    devices = {
        obj["id"] for obj in graph
        if obj["type"] == "PipeWire:Interface:Device"
        and (props := properties(obj)).get("device.vendor.id") == "0x31b2"
        and props.get("device.product.id") == "0x1112"
        and str(props.get("device.serial", "")).endswith("_" + serial)
    }
    sinks = [
        obj for obj in graph if obj["type"] == "PipeWire:Interface:Node"
        and (props := properties(obj)).get("device.id") in devices
        and props.get("media.class") == "Audio/Sink"
        and props.get("device.profile.name") == "analog-stereo"
        and str(props.get("audio.channels")) == "2"
    ]
    if not serial or len(sinks) != 1:
        raise RuntimeError("Connect one original Bunny DSP and select its Analog Stereo profile.")
    return sinks[0]


def controls(bands, preamp):
    values = [preamp]
    for kind, freq, gain, q in bands:
        values.extend((FILTER_TYPES.index(kind), freq, gain, q))
    return dict(zip((port[0] for port in CONTROLS), values, strict=True))


def filter_args(name, target_serial, values):
    return {
        "node.link-group": name,
        "audio.channels": 2,
        "audio.position": ["FL", "FR"],
        "filter.graph": {"nodes": [
            {"type": "ladspa", "plugin": PLUGIN, "label": LABEL, "name": "eq", "control": values}
        ]},
        "capture.props": {
            "node.name": name,
            "node.description": "Halo EQ Live Preview",
            "media.class": "Audio/Sink",
            "filter.smart": True,
            "filter.smart.target": json.dumps({"object.serial": str(target_serial)}),
            "priority.session": 0,
            "node.virtual": True,
        },
        "playback.props": {
            "node.name": name + ".output",
            "node.passive": True,
            "node.dont-fallback": True,
            "target.object": str(target_serial),
            "stream.dont-remix": True,
        },
    }


def graph_snapshot():
    try:
        result = subprocess.run(["pw-dump", "-N"], capture_output=True, text=True, timeout=1, check=True)
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise RuntimeError("Could not read the PipeWire audio graph.") from error


def filter_config(name, target_serial, values):
    args = json.dumps(filter_args(name, target_serial, values), indent=2)
    return f"""
context.spa-libs = {{
    audio.convert.* = audioconvert/libspa-audioconvert
    support.* = support/libspa-support
}}
context.modules = [
    {{ name = libpipewire-module-rt args = {{ rtportal.enabled = false }} flags = [ ifexists nofail ] }}
    {{ name = libpipewire-module-protocol-native }}
    {{ name = libpipewire-module-client-node }}
    {{ name = libpipewire-module-adapter }}
    {{ name = libpipewire-module-filter-chain args = {args} }}
]
"""


def format_pipewire_error(stderr):
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return "The PipeWire preview process stopped."
    for line in lines:
        if "plugin type 'ladspa'" in line:
            return "PipeWire LADSPA filter-chain support is missing on this system."
    for line in lines:
        if "mod.filter-chain" in line or "filter-graph" in line:
            return line
    for line in reversed(lines):
        if "failed to create context" not in line:
            return line
    return lines[-1]


def graph_route(graph, name, target_id):
    nodes = {obj["id"]: properties(obj) for obj in graph if obj["type"] == "PipeWire:Interface:Node"}
    by_name = {props.get("node.name"): ident for ident, props in nodes.items()}
    capture, playback = by_name.get(name), by_name.get(name + ".output")
    links = [(obj["info"]["output-node-id"], obj["info"]["input-node-id"]) for obj in graph
             if obj["type"] == "PipeWire:Interface:Link" and "info" in obj]
    outputs = [dst for src, dst in links if src == playback]
    direct = any(dst == target_id and nodes.get(src, {}).get("media.class") == "Stream/Output/Audio"
                 and src != playback for src, dst in links)
    return capture, outputs.count(target_id) == 2 and set(outputs) == {target_id}, direct


class PipeWirePreview(QObject):
    ready = Signal()
    failed = Signal(str)
    routing = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.finished.connect(self.exited)
        self.process.errorOccurred.connect(self.process_error)
        self.update_process = QProcess(self)
        self.update_process.finished.connect(self.update_finished)
        self.update_process.errorOccurred.connect(self.update_error)
        self.dump_process = QProcess(self)
        self.dump_process.finished.connect(self.dump_finished)
        self.dump_process.errorOccurred.connect(self.dump_error)
        self.watch = QTimer(self, interval=250)
        self.watch.timeout.connect(self.check_graph)
        self.temp = None
        self.node = None
        self.settings = None

    @staticmethod
    def check_dependencies():
        if not all(shutil.which(tool) for tool in ("pipewire", "pw-dump", "pw-cli", "bash")):
            raise RuntimeError("Install the PipeWire command-line tools to use Live Preview.")
        if find_ladspa_path() is None:
            raise RuntimeError("Build the Live Preview audio filter with `make preview`.")

    def start(self, sink, values):
        self.check_dependencies()
        ladspa_path = find_ladspa_path()
        self.name = "tanchjim.preview." + uuid.uuid4().hex
        self.target_id, self.target_serial = sink["id"], properties(sink)["object.serial"]
        self.temp = tempfile.TemporaryDirectory(prefix="tanchjim-preview-")
        path = Path(self.temp.name) / "preview.conf"
        path.write_text(filter_config(self.name, self.target_serial, values))
        env = QProcessEnvironment.systemEnvironment()
        # Search only the project's plugin directory. Nothing is installed system-wide.
        env.insert("LADSPA_PATH", str(ladspa_path))
        self.process.setProcessEnvironment(env)
        self.process.setStandardOutputFile(QProcess.nullDevice())
        # Closing the parent pipe also stops PipeWire if the GUI crashes.
        supervisor = (
            'pipewire -c "$1" </dev/null & child=$!\n'
            'trap \'kill "$child" 2>/dev/null; wait "$child"\' EXIT\n'
            'trap \'exit 0\' HUP INT TERM\n'
            'while kill -0 "$child" 2>/dev/null; do\n'
            '    read -r -t 0.2 unused || [ "$?" -gt 128 ] || break\n'
            'done'
        )
        # bash read distinguishes a closed pipe from a timeout while checking the child.
        self.process.start("bash", ["-c", supervisor, "preview", str(path)])
        self.deadline = time.monotonic() + 4
        self.watch.setInterval(250)
        self.watch.start()

    def set_controls(self, values):
        self.settings = values
        self.send_controls()

    def send_controls(self):
        if self.node is None or self.settings is None or self.update_process.state() != QProcess.NotRunning:
            return
        values = self.settings
        self.settings = None
        params = [entry for name, value in values.items() for entry in (f"eq:{name}", value)]
        self.update_process.start("pw-cli", ["set-param", str(self.node), "Props", json.dumps({"params": params})])

    def update_finished(self, code, _status):
        error = bytes(self.update_process.readAllStandardError()).decode(errors="replace")
        self.update_process.readAllStandardOutput()
        if self.temp is not None and (code or "Error:" in error):
            self.abort("PipeWire rejected the EQ update.")
        else:
            self.send_controls()

    def update_error(self, error):
        if self.temp is not None and error == QProcess.FailedToStart:
            self.abort("Could not run pw-cli to update the EQ.")

    def check_graph(self):
        if self.temp is None or self.dump_process.state() != QProcess.NotRunning:
            return
        self.dump_process.start("pw-dump", ["-N"])

    def dump_finished(self, code, _status):
        raw = bytes(self.dump_process.readAllStandardOutput()).decode(errors="replace")
        self.dump_process.readAllStandardError()
        if self.temp is None:
            return
        if code != 0:
            return self.abort("Could not read the PipeWire audio graph.")
        try:
            graph = json.loads(raw)
        except ValueError:
            return self.abort("Could not read the PipeWire audio graph.")
        if not any(obj["id"] == self.target_id and properties(obj).get("object.serial") == self.target_serial
                   for obj in graph):
            return self.abort("Bunny DSP disconnected. Reconnect it to start a new preview.")
        node, linked, direct = graph_route(graph, self.name, self.target_id)
        if node is not None and linked:
            if self.node is None:
                self.node = node
                self.watch.setInterval(1000)
                self.ready.emit()
                self.send_controls()
            self.routing.emit(direct)
        elif self.node is not None or time.monotonic() >= self.deadline:
            self.abort("WirePlumber could not route the preview to the Bunny DSP.")

    def dump_error(self, error):
        if self.temp is not None and error == QProcess.FailedToStart:
            self.abort("Could not run pw-dump to inspect the PipeWire graph.")

    def process_error(self, error):
        if self.temp is not None and error == QProcess.FailedToStart:
            self.abort("Could not start the PipeWire preview process.")

    def exited(self, _code, _status):
        error = bytes(self.process.readAllStandardError()).decode(errors="replace").strip()
        if self.temp is not None:
            self.abort(format_pipewire_error(error))

    def abort(self, message):
        self.stop()
        self.failed.emit(message)

    def stop(self):
        self.watch.stop()
        self.settings = self.node = None
        temp, self.temp = self.temp, None
        for proc in (self.dump_process, self.update_process):
            if proc.state() != QProcess.NotRunning:
                proc.kill()
                proc.waitForFinished(500)
        if self.process.state() != QProcess.NotRunning:
            self.process.closeWriteChannel()
            if not self.process.waitForFinished(800):
                self.process.terminate()
                if not self.process.waitForFinished(500):
                    self.process.kill()
                    self.process.waitForFinished(500)
        if temp is not None:
            temp.cleanup()

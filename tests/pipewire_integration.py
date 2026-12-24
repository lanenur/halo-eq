"""Run with PYTHONPATH=. /usr/bin/python tests/pipewire_integration.py.

Uses a private PipeWire socket and a policy-only WirePlumber, with no hardware.
"""
import array
from contextlib import ExitStack
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time

from PySide6.QtCore import QCoreApplication, QProcess

from halo_eq import FLAT
from preview.pipewire import PipeWirePreview, controls, graph_snapshot, properties


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        result = condition()
        if result:
            return result
        time.sleep(0.025)
    raise AssertionError("Timed out waiting for PipeWire")


def paths():
    graph = graph_snapshot()
    nodes = {obj["id"]: properties(obj).get("node.name") for obj in graph
             if obj["type"] == "PipeWire:Interface:Node"}
    return {(nodes[info["output-node-id"]], nodes[info["input-node-id"]])
            for obj in graph if obj["type"] == "PipeWire:Interface:Link" and (info := obj.get("info"))}


def run(root, stack):
    os.environ.update(
        PIPEWIRE_RUNTIME_DIR=str(root), PIPEWIRE_REMOTE="pipewire-0", XDG_RUNTIME_DIR=str(root),
        XDG_CONFIG_HOME=str(root / "config"), XDG_STATE_HOME=str(root / "state"),
        XDG_CACHE_HOME=str(root / "cache"),
    )
    log = stack.enter_context((root / "pipewire.log").open("wb"))

    def child(*args):
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=log)

        def stop():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        stack.callback(stop)
        return process

    child("pipewire")
    wait_until(lambda: (root / "pipewire-0").exists())
    child("wireplumber", "-p", "policy")
    for name in ("bunny_test", "unrelated_test"):
        subprocess.run(["pw-cli", "create-node", "adapter",
                        "{ factory.name=support.null-audio-sink media.class=Audio/Sink "
                        f"object.linger=true node.name={name} audio.position=[FL FR] }}"], check=True, timeout=3)
    sink = next(obj for obj in graph_snapshot() if properties(obj).get("node.name") == "bunny_test")
    # Positive, low-level test data makes a buffer-sized gap easy to detect.
    source = root / "source.raw"
    source.write_bytes(array.array("f", [0.1]).tobytes() * (48000 * 2 * 25))
    cat = ("pw-cat", "--raw", "--format", "f32", "--latency", "512")
    players = {
        name: child(*cat, "--playback", "--target", name, "-P", f"node.name={name}.player", str(source))
        for name in ("bunny_test", "unrelated_test")
    }
    direct = {("bunny_test.player", "bunny_test"), ("unrelated_test.player", "unrelated_test")}
    wait_until(lambda: direct <= paths())

    preview = PipeWirePreview()
    stack.callback(preview.stop)
    errors = []
    preview.failed.connect(errors.append)
    preview.start(sink, controls(FLAT, 0))
    node_id = wait_until(lambda: preview.node)
    preview_paths = {("bunny_test.player", preview.name), (preview.name + ".output", "bunny_test"),
                     ("unrelated_test.player", "unrelated_test")}
    assert preview_paths <= paths(), paths()

    output = root / "capture.raw"
    recorder = child(*cat, "--record", "--target", "0", "-P", "node.name=bunny_measure", str(output))
    def input_ports_ready():
        ports = subprocess.check_output(["pw-link", "-i"], text=True)
        return all(f"bunny_measure:input_{side}" in ports for side in ("FL", "FR"))

    wait_until(input_ports_ready)
    for side in ("FL", "FR"):
        subprocess.run(["pw-link", f"bunny_test:monitor_{side}", f"bunny_measure:input_{side}"], check=True)
    wait_until(lambda: output.exists() and output.stat().st_size > 100000)
    for level in (-6, -12, -3, 0):
        preview.set_controls(controls(FLAT, level))
        wait_until(lambda: preview.update_process.state() == QProcess.NotRunning)
        # Record steady-state audio after the 30 ms transition.
        QCoreApplication.processEvents()
        time.sleep(0.35)
        samples = array.array("f")
        data = output.read_bytes()
        samples.frombytes(data[-8192:])
        expected = 0.1 * 10 ** (level / 20)
        assert math.isclose(sum(samples) / len(samples), expected, abs_tol=0.002), (level, samples[-1])
        assert preview.node == node_id and preview_paths <= paths()
        assert not errors, errors
    data = output.read_bytes()
    samples.frombytes(data[100000:len(data) // 4 * 4])
    assert min(samples) > 0.02, "An audio gap appeared while changing EQ"
    recorder.terminate()
    recorder.wait(timeout=3)
    preview.stop()
    wait_until(lambda: direct <= paths())
    assert all(player.poll() is None for player in players.values())
    assert not any(properties(obj).get("node.name", "").startswith("tanchjim.preview.") for obj in graph_snapshot())
    print("Pass: stereo audio continued through all updates; other sink and cleanup verified.")


if __name__ == "__main__":
    app = QCoreApplication([])
    with tempfile.TemporaryDirectory(prefix="tanchjim-integration-") as directory:
        root = Path(directory)
        try:
            with ExitStack() as stack:
                run(root, stack)
        except Exception:
            print((root / "pipewire.log").read_text(errors="replace")[-4000:])
            raise

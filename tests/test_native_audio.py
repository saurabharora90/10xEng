"""Opt-in native acceptance using disposable simulators and synthetic audio only."""

import collections
import contextlib
import json
import math
import os
import platform
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import device_test_support
import httpx
import psutil
import pytest
import uvicorn
from app_support import FENCE, create_app
from job_support import start_job
from websockets.sync import client as ws_client

ROOT = Path(__file__).parents[1]
HELPER = ROOT / "native/.build/audio-capture"
pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("MOBILE_DEV_TEST_NATIVE_AUDIO") != "1",
    reason="Opt in to disposable native simulator/audio permission acceptance",
)


def command(*args, timeout=90):
    return subprocess.check_output(list(map(str, args)), text=True, timeout=timeout).strip()


@pytest.fixture(scope="module")
def native(tmp_path_factory):
    directory = tmp_path_factory.mktemp("native-audio")
    command("bash", ROOT / "native/build-audio.sh", timeout=300)
    sdk = command("xcrun", "--sdk", "iphonesimulator", "--show-sdk-path")
    tone = directory / "synthetic-tone"
    command(
        "xcrun",
        "swiftc",
        "-sdk",
        sdk,
        "-target",
        f"{platform.machine()}-apple-ios18.0-simulator",
        "-module-cache-path",
        directory / "module-cache",
        ROOT / "tests/fixtures/synthetic_tone.swift",
        "-o",
        tone,
        timeout=120,
    )
    runtimes = json.loads(command("xcrun", "simctl", "list", "runtimes", "--json"))["runtimes"]
    requested = os.environ.get("MOBILE_DEV_TEST_AUDIO_RUNTIME")
    available = [
        r
        for r in runtimes
        if r["isAvailable"]
        and r["platform"] == "iOS"
        and (not requested or r["identifier"] == requested)
    ]
    assert available, "An installed iOS simulator runtime is required"
    runtime = max(available, key=lambda r: tuple(map(int, r["version"].split("."))))
    device_type = os.environ.get("MOBILE_DEV_TEST_AUDIO_DEVICE_TYPE") or next(
        d["identifier"] for d in runtime["supportedDeviceTypes"] if d["productFamily"] == "iPhone"
    )
    devices = []
    try:
        for label in ("A", "B"):
            device = command(
                "xcrun",
                "simctl",
                "create",
                "mobile-dev-native-audio-test-" + label,
                device_type,
                runtime["identifier"],
            )
            devices.append(device)
            command("xcodebuildmcp", "simulator", "boot", "--simulator-id", device)
            command("xcrun", "simctl", "bootstatus", device, "-b", timeout=120)
        yield devices, tone
    finally:
        for device in devices:
            subprocess.run(["xcrun", "simctl", "shutdown", device], capture_output=True, timeout=30)
            command("xcrun", "simctl", "delete", device)


@contextlib.contextmanager
def tone(device, binary, frequency):
    # The process emits its known child PID; killing only that process leaves the
    # rest of the disposable simulator alive for source replacement acceptance.
    process = subprocess.Popen(
        ["xcrun", "simctl", "spawn", device, str(binary), str(frequency)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    try:
        assert select.select([process.stdout], [], [], 15)[0], "Synthetic tone did not start"
        line = process.stdout.readline()
        assert line.startswith("Synthetic tone started"), line
        child = int(line.rsplit(" ", 1)[1])
        yield child
    finally:
        if process.poll() is None:
            if "child" in locals():
                with contextlib.suppress(psutil.NoSuchProcess):
                    owned = psutil.Process(child)
                    if (
                        owned.exe() == str(binary)
                        and owned.environ().get("SIMULATOR_UDID") == device
                    ):
                        owned.terminate()
            if "child" not in locals():
                process.terminate()
            process.wait(timeout=10)


@contextlib.contextmanager
def capture(device, *, drain=True):
    process = subprocess.Popen(
        [str(HELPER), "--simulator", device],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    recorder = Recorder(process) if drain else None
    try:
        yield recorder if drain else process
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        if recorder:
            recorder.thread.join(timeout=5)
            assert not recorder.thread.is_alive()
            print("Native capture diagnostics:", process.stderr.read().decode())
        process.stdout.close()
        process.stderr.close()


def exact(process, count, deadline):
    assert process.stdout is not None
    data = bytearray()
    while len(data) < count:
        remaining = deadline - time.monotonic()
        assert remaining > 0 and select.select([process.stdout], [], [], remaining)[0], (
            "Audio timed out"
        )
        chunk = os.read(process.stdout.fileno(), count - len(data))
        assert chunk, process.stderr.read().decode()[-2000:]
        data.extend(chunk)
    return bytes(data)


class Recorder:
    def __init__(self, process):
        self.process = process
        self.packets = collections.deque(maxlen=128)
        self.condition = threading.Condition()
        self.error = None
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        try:
            while True:
                deadline = time.monotonic() + 60
                size = struct.unpack(">I", exact(self.process, 4, deadline))[0]
                assert 14 < size <= 131072
                packet = exact(self.process, size, deadline)
                with self.condition:
                    self.packets.append(packet)
                    self.condition.notify_all()
        except BaseException as error:
            with self.condition:
                self.error = error
                self.condition.notify_all()

    def next(self, deadline):
        with self.condition:
            while not self.packets:
                assert self.error is None, str(self.error)
                remaining = deadline - time.monotonic()
                assert remaining > 0, "Audio timed out"
                self.condition.wait(remaining)
            return self.packets.popleft()


def signal(recorder, *, newer_than=0):
    samples = []
    deadline = time.monotonic() + 15
    rate = None
    while len(samples) < 12000:
        packet = recorder.next(deadline)
        tag, timestamp, sample_rate, channels = struct.unpack(">BdIB", packet[:14])
        assert tag == 4 and channels == 2 and 8000 <= sample_rate <= 192000
        assert math.isfinite(timestamp) and abs(timestamp / 1000 - time.time()) < 15
        pcm = struct.unpack("<" + "f" * ((len(packet) - 14) // 4), packet[14:])
        assert len(pcm) % channels == 0 and all(math.isfinite(x) and abs(x) <= 1 for x in pcm)
        if timestamp / 1000 > newer_than:
            assert rate is None or rate == sample_rate
            rate = sample_rate
            samples.extend(pcm[::channels])
    return samples, rate


def amplitude(samples, rate, frequency):
    sine = sum(x * math.sin(i * 2 * math.pi * frequency / rate) for i, x in enumerate(samples))
    cosine = sum(x * math.cos(i * 2 * math.pi * frequency / rate) for i, x in enumerate(samples))
    return 2 * math.hypot(sine, cosine) / len(samples)


def assert_tone(process, expected, excluded, *, newer_than=0):
    samples, rate = signal(process, newer_than=newer_than)
    wanted, other = amplitude(samples, rate, expected), amplitude(samples, rate, excluded)
    rms = math.sqrt(sum(x * x for x in samples) / len(samples))
    assert wanted > 0.00001 and wanted > rms, (wanted, other, rms)
    assert other < wanted * 0.01, (wanted, other)


def test_invalid_assignment_never_starts_capture(native):
    assert command(HELPER, "--version") == "mobile-dev-audio 1"
    for device in ("not-a-uuid", "00000000-0000-0000-0000-000000000000"):
        result = subprocess.run(
            [str(HELPER), "--simulator", device],
            capture_output=True,
            timeout=15,
        )
        assert result.returncode != 0 and not result.stdout


def test_device_isolation_and_app_source_replacement(native):
    devices, binary = native
    with capture(devices[0]) as first, capture(devices[1]) as second:
        with tone(devices[1], binary, 880):
            with tone(devices[0], binary, 440):
                started = time.time()
                assert_tone(first, 440, 880, newer_than=started + 0.5)
                assert_tone(second, 880, 440, newer_than=started + 0.5)
            with tone(devices[0], binary, 660):
                started = time.time()
                assert_tone(first, 660, 880, newer_than=started + 0.5)
                assert_tone(second, 880, 660, newer_than=started + 0.5)
        assert first.process.poll() is None and second.process.poll() is None
        command("xcrun", "simctl", "shutdown", devices[1])
        assert second.process.wait(timeout=5) != 0
        assert first.process.poll() is None


def test_slow_bridge_has_bounded_audio_backlog(native):
    devices, binary = native
    with tone(devices[0], binary, 440), capture(devices[0], drain=False) as process:
        # Deliberately never read stdout: the native helper must terminate after
        # its bounded writer queue fills instead of retaining audio indefinitely.
        assert process.wait(timeout=15) != 0
        assert b"Audio output backlog exceeded limit" in process.stderr.read()


@contextlib.contextmanager
def coordinator(app):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    instance = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=lambda: instance.run(sockets=[listener]), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not instance.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert instance.started, "Test coordinator did not start"
        yield f"http://127.0.0.1:{port}"
    finally:
        instance.should_exit = True
        thread.join(timeout=15)
        listener.close()
        assert not thread.is_alive()


def test_native_bridge_streams_authenticated_video_and_audio(native):
    devices, binary = native
    ui = "native-audio-test-" + "u" * 32
    app = create_app(ui)
    db = app.state.store
    job = db.submit("Synthetic preview", "test-user", "test", "synthetic", "diagnostic", "native")
    claimed = start_job(db, "mac", "test")
    db.finish(claimed["id"], "mac", claimed["lease"], "succeeded", "fixture")
    session = job["session"]
    with coordinator(app) as origin, tone(devices[0], binary, 440):
        env = os.environ | {
            "MOBILE_DEV_STREAM_URL": origin.replace("http:", "ws:")
            + f"/worker/live/{session}?worker=mac",
            "MOBILE_DEV_STREAM_HEADERS": json.dumps(
                {"Authorization": "Bearer " + device_test_support.token(), **FENCE}
            ),
        }
        bridge = subprocess.Popen(
            ["node", str(ROOT / "native/stream.cjs"), devices[0]],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        children = []
        try:
            deadline = time.monotonic() + 20
            logs = b""
            os.set_blocking(bridge.stdout.fileno(), False)
            while b"Native H.264 stream connected" not in logs:
                remaining = deadline - time.monotonic()
                assert remaining > 0 and select.select([bridge.stdout], [], [], remaining)[0], logs
                chunk = os.read(bridge.stdout.fileno(), 4096)
                assert chunk, "Native bridge exited before connecting"
                logs = (logs + chunk)[-16000:]
            with httpx.Client(base_url=origin) as browser:
                browser.post("/login", json={"token": ui}).raise_for_status()
                cookie = browser.cookies.get("mobile_dev")
            url = origin.replace("http:", "ws:") + f"/api/sessions/{session}/live"
            for _ in range(2):
                # Reconnect the same viewer without restarting either native source.
                with ws_client.connect(
                    url, origin=origin, additional_headers={"Cookie": f"mobile_dev={cookie}"}
                ) as viewer:
                    assert json.loads(viewer.recv(timeout=10)) == {"controller": True}
                    joined = time.time()
                    seen, samples, rate = set(), [], None
                    deadline = time.monotonic() + 20
                    while not {1, 2, 4}.issubset(seen) or len(samples) < 12000:
                        message = viewer.recv(timeout=max(0.01, deadline - time.monotonic()))
                        assert time.monotonic() < deadline
                        if isinstance(message, str):
                            continue
                        seen.add(message[0])
                        if message[0] == 4:
                            _, timestamp, rate, channels = struct.unpack(">BdIB", message[:14])
                            assert timestamp / 1000 > joined - 1
                            values = struct.unpack(
                                "<" + "f" * ((len(message) - 14) // 4), message[14:]
                            )
                            samples.extend(values[::channels])
                    wanted = amplitude(samples, rate, 440)
                    other = amplitude(samples, rate, 880)
                    assert wanted > 0.00001 and other < wanted * 0.01
            children = psutil.Process(bridge.pid).children()
            audio_children = [p for p in children if p.exe() == str(HELPER)]
            assert len(audio_children) == 1
            assert "MOBILE_DEV_STREAM_HEADERS" not in audio_children[0].environ()
        finally:
            if bridge.poll() is None:
                bridge.terminate()
            try:
                bridge.wait(timeout=10)
            except subprocess.TimeoutExpired:
                bridge.kill()
                bridge.wait(timeout=5)
            print("Native bridge diagnostics:", bridge.stderr.read().decode()[-4000:])
            deadline = time.monotonic() + 5
            while any(p.is_running() and p.status() != psutil.STATUS_ZOMBIE for p in children):
                assert time.monotonic() < deadline, "Native audio child survived the preview bridge"
                time.sleep(0.05)
            bridge.stdout.close()
            bridge.stderr.close()

"""Windows 录音端点枚举与 WASAPI 共享模式 PCM16 采集。"""
from __future__ import annotations

import argparse
import ctypes as C
import json
import struct
import sys
import threading
import time
import uuid
import wave
from collections import deque
from contextlib import contextmanager


class DeviceNotFound(Exception):
    """没有匹配的可用设备。"""


class DeviceGone(Exception):
    """已打开的设备被移除，或 Windows 使它的流失效。"""


class _Session:
    """每次 start 单独持有状态，让旧的 read 能在 stop 时醒来。"""

    def __init__(self, capacity):
        self.items = deque(maxlen=capacity)
        self.changed = threading.Condition()
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.finished = False
        self.error = None
        self.dropped = 0

    def put(self, value):
        with self.changed:
            if len(self.items) == self.items.maxlen:
                self.dropped += 1
            self.items.append(value)
            self.changed.notify()


class _Reader:
    """两个 Windows 设备读取器共用的启动握手、超时读取和线程回收。"""

    def __init__(self, capacity):
        self._capacity = capacity
        self._lifecycle = threading.Lock()
        self._session = None
        self._thread = None

    @property
    def dropped(self) -> int:
        session = self._session
        return session.dropped if session else 0

    def _run(self, session):
        try:
            self._stream(session)
        except Exception as exc:
            with session.changed:
                session.error = exc.with_traceback(None)
        finally:
            with session.changed:
                session.finished = True
                session.changed.notify_all()
            session.ready.set()

    def start(self) -> None:
        with self._lifecycle:
            if self._thread and self._thread.is_alive():
                return
            session = self._session = _Session(self._capacity)
            thread = threading.Thread(target=self._run, args=(session,),
                                      name=type(self).__name__, daemon=True)
            self._thread = thread
            thread.start()
            session.ready.wait()
            if session.error:
                thread.join()
                raise type(session.error)(*session.error.args)

    def read(self, timeout=1.0):
        session = self._session
        if session is None:
            raise RuntimeError("Call start() before read()")
        with session.changed:
            session.changed.wait_for(lambda: session.items or session.finished or session.stop.is_set(), timeout)
            if session.error:
                raise type(session.error)(*session.error.args)
            if session.items and not session.stop.is_set():
                return session.items.popleft()
            return None

    def stop(self) -> None:
        with self._lifecycle:
            if self._thread:
                session = self._session
                with session.changed:
                    session.stop.set()
                    session.items.clear()
                    session.changed.notify_all()
                self._thread.join()
                self._thread = None


P = C.c_void_p
U32 = C.c_uint32
OUT = C.byref
if sys.platform == "win32":
    ole = C.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [P, U32]
    ole.CoCreateInstance.argtypes = [P, P, U32, P, P]
    ole.PropVariantClear.argtypes = [P]
    ole.CoTaskMemFree.argtypes = [P]
    ole.CoTaskMemFree.restype = None
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None


def _guid(value):
    return (C.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)


def _method(obj, slot, *signature):
    # Vtable slots from mmdeviceapi.h / audioclient.h; preserve HRESULT for unplug.
    table = C.cast(obj, C.POINTER(C.POINTER(P)))[0]
    function = C.WINFUNCTYPE(C.c_int32, P, *signature)(table[slot])
    return lambda *args: function(obj, *args)


def _check(hr, action):
    if hr >= 0:
        return
    code = hr & 0xffffffff
    message = f"{action}: HRESULT 0x{code:08X}"
    if code in (0x88890004, 0x88890026, 0x80070490, 0x8007048f):
        raise DeviceGone(message)
    raise OSError(message)


@contextmanager
def _interface(acquire):
    obj = P()
    _check(acquire(OUT(obj)), "Acquire COM interface")
    try:
        yield obj
    finally:
        _method(obj, 2)()  # IUnknown::Release


@contextmanager
def _enumerator():
    if sys.platform != "win32":
        raise OSError("Windows Core Audio is required")
    hr = ole.CoInitializeEx(None, 2)
    # A caller of list_devices may already own an MTA apartment.
    if hr & 0xffffffff != 0x80010106:
        _check(hr, "CoInitializeEx")
    try:
        clsid = _guid("bcde0395-e52f-467c-8e3d-c4579291692e")
        iid = _guid("a95664d2-9614-4f35-a746-de8db63617e6")
        with _interface(lambda dest: ole.CoCreateInstance(clsid, None, 1, iid, dest)) as enum:
            yield enum
    finally:
        if hr >= 0:
            ole.CoUninitialize()


class _Blob(C.Structure):
    _fields_ = [("size", U32), ("data", P)]


class _Value(C.Union):
    _fields_ = [("string", P), ("blob", _Blob)]


class _Variant(C.Structure):
    _fields_ = [("vt", C.c_uint16), ("reserved", C.c_uint16 * 3), ("value", _Value)]


def _property(store, fmtid, pid, kind):
    key = C.create_string_buffer(bytes(_guid(fmtid)) + struct.pack("<I", pid))
    value = _Variant()
    _check(_method(store, 5, P, P)(key, OUT(value)), "IPropertyStore.GetValue")
    try:
        if value.vt != kind:
            raise ValueError(f"Unexpected endpoint property type {value.vt} for {fmtid}/{pid}")
        if kind == 31:
            return C.wstring_at(value.value.string)
        return C.string_at(value.value.blob.data, value.value.blob.size)
    finally:
        ole.PropVariantClear(OUT(value))


def _endpoint_info(device, direction):
    endpoint_id = P()
    _check(_method(device, 5, P)(OUT(endpoint_id)), "IMMDevice.GetId")
    try:
        identifier = C.wstring_at(endpoint_id)
    finally:
        ole.CoTaskMemFree(endpoint_id)
    with _interface(lambda dest: _method(device, 4, U32, P)(0, dest)) as store:
        name = _property(store, "a45c254e-df1c-4efd-8020-67d146a850e0", 14, 31)
        fmt = _property(store, "f19f064d-082c-4e27-bc73-6882a1bb8e4c", 0, 65)
    _, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", fmt)
    return dict(id=identifier, name=name, direction=direction, rate=rate, channels=channels, bits=bits)


def _endpoints(enum, direction, states):
    flow = 1 if direction == "capture" else 0
    enumerate_flow = _method(enum, 3, C.c_int, U32, P)
    with _interface(lambda dest: enumerate_flow(flow, states, dest)) as collection:
        count = U32()
        _check(_method(collection, 3, P)(OUT(count)), "GetCount")
        item = _method(collection, 4, U32, P)
        for index in range(count.value):
            try:
                with _interface(lambda dest: item(index, dest)) as device:
                    yield _endpoint_info(device, direction)
            except DeviceGone:
                continue  # Hot removal between enumeration and reading properties.


def list_devices() -> list[dict]:
    """列出当前在场的录音和播放端点及 Windows 设备格式。"""
    with _enumerator() as enum:
        return [row for direction in ("capture", "render") for row in _endpoints(enum, direction, 3)]


class Capture(_Reader):
    def __init__(self, name_contains: str, rate: int = 16000, channels: int = 2, chunk_ms: int = 100):
        super().__init__(50)
        if rate <= 0 or not 1 <= channels <= 32 or chunk_ms <= 0 or rate * chunk_ms % 1000:
            raise ValueError("Expected positive rate, 1..32 channels and a whole number of frames per chunk")
        self.name_contains = name_contains
        self.rate, self.channels, self.chunk_ms = rate, channels, chunk_ms
        self._chunk_bytes = (rate * chunk_ms // 1000) * channels * 2

    def read(self, timeout: float = 1.0) -> bytes | None:
        return super().read(timeout)

    def _stream(self, session):
        with _enumerator() as enum:
            # Exhaust the generator before closing its COM apartment.
            devices = list(_endpoints(enum, "capture", 1))
            row = next((d for d in devices if self.name_contains.casefold() in d["name"].casefold()), None)
            if row is None:
                raise DeviceNotFound(f"No active capture endpoint containing {self.name_contains!r}")
            get_device = _method(enum, 5, C.c_wchar_p, P)
            with _interface(lambda dest: get_device(row["id"], dest)) as device:
                activate = _method(device, 3, P, U32, P, P)
                audio_iid = _guid("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
                with _interface(lambda dest: activate(audio_iid, 23, None, dest)) as client:
                    self._capture(session, client, device)

    def _capture(self, session, client, device):
        align = self.channels * 2
        fmt = struct.pack("<HHIIHHH", 1, self.channels, self.rate, self.rate * align, align, 16, 0)
        init = _method(client, 3, C.c_int, U32, C.c_int64, C.c_int64, P, P)
        _check(init(0, 0x80000000, 1_000_000, 0, C.create_string_buffer(fmt), None),
               "Initialize shared PCM16 with AUTOCONVERTPCM")
        capture_iid = _guid("c8adbd64-e71e-48a0-a4de-185c395cd317")
        get_service = _method(client, 14, P, P)
        with _interface(lambda dest: get_service(capture_iid, dest)) as capture:
            get_buffer = _method(capture, 3, P, P, P, P, P)
            release = _method(capture, 4, U32)
            get_state = _method(device, 6, P)
            frames, address, flags, state = U32(), P(), U32(), U32()
            pending = bytearray()
            _check(_method(client, 10)(), "IAudioClient.Start")
            try:
                session.ready.set()
                next_check = time.monotonic() + 0.25
                while not session.stop.is_set():
                    if time.monotonic() >= next_check:
                        _check(get_state(OUT(state)), "IMMDevice.GetState")
                        if state.value != 1:
                            raise DeviceGone(f"Capture endpoint state is {state.value}")
                        next_check = time.monotonic() + 0.25
                    _check(get_buffer(OUT(address), OUT(frames), OUT(flags), None, None), "GetBuffer")
                    if frames.value == 0:
                        session.stop.wait(0.005)
                        continue
                    try:
                        size = frames.value * align
                        pending.extend(bytes(size) if flags.value & 2 else C.string_at(address, size))
                    finally:
                        _check(release(frames), "ReleaseBuffer")
                    while len(pending) >= self._chunk_bytes:
                        session.put(bytes(pending[:self._chunk_bytes]))
                        del pending[:self._chunk_bytes]
            finally:
                _method(client, 11)()  # Stop may itself return DEVICE_INVALIDATED after unplug.


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_mutually_exclusive_group(required=True)
    command.add_argument("--list", action="store_true")
    command.add_argument("--record", metavar="SECONDS", type=float)
    parser.add_argument("--device", default="")
    parser.add_argument("--out")
    args = parser.parse_args()
    if args.list:
        print(json.dumps(list_devices(), ensure_ascii=False, indent=2))
        return
    if not args.out or not args.record > 0:
        parser.error("--record requires positive seconds and --out")
    capture = Capture(args.device)
    target = round(args.record * capture.rate)
    frames = chunks = 0
    capture.start()
    started = time.monotonic()
    try:
        with wave.open(args.out, "wb") as recording:
            recording.setparams((capture.channels, 2, capture.rate, 0, "NONE", "not compressed"))
            while frames < target:
                data = capture.read(3.0)
                if data is None:
                    raise TimeoutError("No audio chunk arrived for 3 seconds")
                data = data[:(target - frames) * capture.channels * 2]
                recording.writeframesraw(data)
                frames += len(data) // (capture.channels * 2)
                chunks += 1
    finally:
        capture.stop()
    print(json.dumps(dict(frames=frames, chunks=chunks, rate=capture.rate, channels=capture.channels,
                          bits=16, dropped=capture.dropped, elapsed_s=time.monotonic() - started)))


if __name__ == "__main__":
    _main()

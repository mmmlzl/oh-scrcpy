"""PCM (S16LE) audio playback for the OHScrcpy desktop client.

The device streams raw PCM over packet type 0x05; this module plays it
through sounddevice (PortAudio). The module is optional at runtime: if
sounddevice is missing or the output device fails, audio is disabled
with a single warning and the video path keeps working.

Concurrency: ``feed`` is called from the network receiver thread while
``_callback`` runs on PortAudio's thread. A deque plus a byte budget
(~200 ms) keeps latency bounded; when the budget overflows the oldest
chunks are dropped, and the callback pads with silence on underrun.
"""

import collections
import logging
import threading

import numpy as np

import protocol

log = logging.getLogger("ohscrcpy.audio")

try:
    import sounddevice as sd
except Exception as _exc:  # noqa: BLE001 - missing lib must not crash the client
    sd = None
    _SD_ERROR = _exc
else:
    _SD_ERROR = None


class AudioPlayer(object):
    def __init__(self, max_latency_ms=200, muted=False, volume=1.0):
        self._lock = threading.Lock()
        self._chunks = collections.deque()
        self._queued_bytes = 0
        self._max_bytes = 0
        self._stream = None
        self._rate = 0
        self._channels = 0
        self._max_latency_ms = max(50, int(max_latency_ms))
        self._muted = bool(muted)
        self._volume = min(max(float(volume), 0.0), 1.0)
        self._closed = False
        self._warned_missing = False
        self.active = False
        self.dropped_chunks = 0
        self.underruns = 0

    # -- public API -----------------------------------------------------

    def configure(self, sample_rate, channels, fmt):
        """Prepare playback for a 0x04 audio config. False = audio off."""
        sample_rate = int(sample_rate)
        channels = int(channels)
        if fmt != protocol.AUDIO_FMT_S16LE:
            log.warning("不支持的音频格式 fmt=%d（仅 S16LE），音频已禁用", fmt)
            return False
        if sample_rate <= 0 or channels not in (1, 2):
            log.warning("非法音频参数 %d Hz x%d，音频已禁用",
                        sample_rate, channels)
            return False
        if sd is None:
            if not self._warned_missing:
                self._warned_missing = True
                log.warning(
                    "sounddevice 不可用，音频已禁用（视频不受影响）: %s",
                    _SD_ERROR,
                )
            return False
        with self._lock:
            if (self.active and self._rate == sample_rate
                    and self._channels == channels):
                return True
            old = self._stream
            self._stream = None
            self.active = False
            self._rate = sample_rate
            self._channels = channels
            self._max_bytes = int(
                sample_rate * channels * 2 * self._max_latency_ms / 1000
            )
        # 停旧流不能持锁：PortAudio 的 stop() 会等待回调线程退出，
        # 而回调线程需要同一把锁。
        if old is not None:
            self._stop_stream(old)
        try:
            stream = sd.RawOutputStream(
                samplerate=sample_rate,
                channels=channels,
                dtype="int16",
                blocksize=0,
                callback=self._make_output_callback(channels),
            )
        except Exception as exc:  # noqa: BLE001 - device errors vary
            log.warning("音频输出设备不可用，音频已禁用: %s", exc)
            return False
        try:
            stream.start()
        except Exception as exc:  # noqa: BLE001
            self._stop_stream(stream)
            log.warning("音频输出流启动失败，音频已禁用: %s", exc)
            return False
        with self._lock:
            self._stream = stream
            self._chunks.clear()
            self._queued_bytes = 0
            self._closed = False
            self.active = True
        log.info("音频已启用: %d Hz x%d S16LE", sample_rate, channels)
        return True

    def feed(self, data, pts_ms=0):  # noqa: ARG002 - pts kept for symmetric API
        if not data:
            return
        with self._lock:
            if not self.active or self._closed:
                return
            if self._muted or self._volume <= 0.0:
                return
            payload = bytes(data)
            if len(payload) & 1:
                payload = payload[:len(payload) - 1]
            if self._volume < 1.0:
                samples = np.frombuffer(payload, dtype=np.int16)
                payload = (samples * self._volume).astype(np.int16).tobytes()
            self._chunks.append(payload)
            self._queued_bytes += len(payload)
            while (self._queued_bytes > self._max_bytes
                   and len(self._chunks) > 1):
                old = self._chunks.popleft()
                self._queued_bytes -= len(old)
                self.dropped_chunks += 1

    def set_muted(self, muted):
        with self._lock:
            self._muted = bool(muted)

    def set_volume(self, volume):
        with self._lock:
            self._volume = min(max(float(volume), 0.0), 1.0)

    def close(self):
        with self._lock:
            self._closed = True
            self.active = False
            self._chunks.clear()
            self._queued_bytes = 0
            stream = self._stream
            self._stream = None
        if stream is not None:
            self._stop_stream(stream)

    @property
    def sample_rate(self):
        return self._rate

    @property
    def channels(self):
        return self._channels

    # -- internals --------------------------------------------------------

    @staticmethod
    def _stop_stream(stream):
        try:
            stream.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass

    def _make_output_callback(self, channels):
        # PortAudio thread; channels is captured per stream so a
        # reconfigure (1ch <-> 2ch) cannot mis-size an in-flight buffer.
        def _output(outdata, frames, time_info, status):
            del time_info, status
            self._handle_output(outdata, frames, channels)
        return _output

    def _handle_output(self, outdata, frames, channels):
        need = frames * channels * 2
        with self._lock:
            if self._closed or not self.active:
                outdata[:] = bytes(need)
                return
            buffer = bytearray()
            while len(buffer) < need and self._chunks:
                chunk = self._chunks.popleft()
                self._queued_bytes -= len(chunk)
                buffer.extend(chunk)
            if len(buffer) < need:
                self.underruns += 1
                buffer.extend(bytes(need - len(buffer)))
            elif len(buffer) > need:
                tail = bytes(buffer[need:])
                self._chunks.appendleft(tail)
                self._queued_bytes += len(tail)
                del buffer[need:]
            outdata[:] = bytes(buffer)

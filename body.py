"""Reachy Mini Lite hardware operations and their JSON command interface."""

import base64
import json
import logging
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import time
from datetime import datetime
from pathlib import Path
from queue import Empty, Full, Queue
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import uuid4


DAEMON = "http://127.0.0.1:8000"
LIBRARIES = {
    "emotions": "pollen-robotics/reachy-mini-emotions-library",
    "dances": "pollen-robotics/reachy-mini-dances-library",
}
TEACHER_GESTURES = {
    "nod": (0, 6, (-5, 5)),
    "tilt_left": (5, 1, (-8, 1)),
    "tilt_right": (-5, 1, (-1, 8)),
    "attentive": (3, 4, (-8, 8)),
    "listen_nod": (0, 4, (0, 0)),
}
LOG = logging.getLogger(__name__)


def daemon_request(path, data=None, *, post=False, timeout=5):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    request = Request(
        DAEMON + "/api" + path,
        data=body,
        method="POST" if post else "GET",
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Reachy Mini 服務回應 HTTP {error.code}：{detail}") from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError("Reachy Mini 服務沒有回應。請確認官方服務已啟動。") from error
    LOG.debug("%s %s 成功", request.get_method(), path)
    return result


def robot_status():
    status = daemon_request("/daemon/status")
    backend = status.get("backend_status") or {}
    LOG.debug("服務狀態 %s", json.dumps(status, ensure_ascii=False))
    if (
        status["state"] != "running" or backend.get("ready") is not True
        or any(status.get(key) for key in ("wireless_version", "simulation_enabled", "mockup_sim_enabled"))
    ):
        raise RuntimeError("請確認已連接 Reachy Mini Lite，且本機服務已就緒。")
    return status


def play_move(dataset, name):
    from websockets.sync.client import connect

    robot_status()
    path = f"/move/play/recorded-move-dataset/{quote(dataset)}/{quote(name, safe='')}"
    updates_url = DAEMON.replace("http://", "ws://", 1) + "/api/move/ws/updates"
    with connect(updates_url, proxy=None, open_timeout=5, close_timeout=1) as updates:
        LOG.info("送出播放動作 %s 的請求", name)
        task = daemon_request(path, post=True, timeout=20)
        deadline = time.monotonic() + 180
        try:
            while time.monotonic() < deadline:
                try:
                    event = json.loads(updates.recv(timeout=0.5))
                except TimeoutError:
                    continue
                if event["uuid"] != task["uuid"]:
                    continue
                LOG.debug("動作 %s 狀態 %s", name, event["type"])
                if event["type"] == "move_failed":
                    raise RuntimeError(f"動作 {name} 播放失敗：{event['details']}")
                if event["type"] in ("move_completed", "move_cancelled"):
                    result = "已完成" if event["type"] == "move_completed" else "已停止"
                    LOG.info("動作 %s %s", name, result)
                    return {"name": name, "state": event["type"]}
            raise TimeoutError(f"等待動作 {name} 結束時逾時。")
        except (KeyboardInterrupt, TimeoutError):
            try:
                daemon_request("/move/stop", data=task, post=True)
            except RuntimeError:
                LOG.exception("無法確認動作 %s 是否已停止", name)
            raise


def open_media():
    from reachy_mini import ReachyMini

    status = robot_status()
    if status["no_media"] or status["media_released"]:
        raise RuntimeError("Reachy Mini 的媒體目前無法使用。請確認官方服務已啟用相機與音訊。")
    LOG.info("正在連接 Reachy Mini Lite 媒體")
    return ReachyMini(connection_mode="localhost_only", log_level="DEBUG")


def record_audio(media, seconds, stop, ready):
    import numpy as np

    if media.audio is None:
        raise RuntimeError("無法初始化 Reachy Mini 音訊。")
    input_rate = media.get_input_audio_samplerate()
    if input_rate <= 0:
        raise RuntimeError("無法取得 Reachy Mini 麥克風取樣率。")
    remaining = round(input_rate * seconds)
    chunks = []
    LOG.info("錄音開始，目標 %d 個取樣幀，取樣率 %d Hz", remaining, input_rate)
    media.start_recording()
    try:
        ready.set()
        deadline = time.monotonic() + seconds + 5
        while remaining and not stop.is_set() and time.monotonic() < deadline:
            chunk = media.get_audio_sample()
            if chunk is None or len(chunk) == 0:
                time.sleep(0.005)
                continue
            chunks.append(chunk[:remaining])
            remaining -= len(chunks[-1])
        if remaining and not stop.is_set():
            raise RuntimeError("麥克風未能在時限內提供完整錄音。")
    finally:
        media.stop_recording()

    if not chunks:
        raise RuntimeError("這次沒有錄到聲音，請再錄一次。")
    return np.concatenate(chunks), input_rate


def play_audio(media, samples, input_rate, stop=None):
    import numpy as np

    output_rate = media.get_output_audio_samplerate()
    if output_rate <= 0:
        raise RuntimeError("無法取得 Reachy Mini 喇叭取樣率。")
    if input_rate != output_rate:
        positions = np.arange(round(len(samples) * output_rate / input_rate)) * (input_rate / output_rate)
        source = np.arange(len(samples))
        channels = samples.reshape(len(samples), -1).T
        samples = np.column_stack([np.interp(positions, source, channel) for channel in channels])

    samples = np.ascontiguousarray(samples, dtype=np.float32)
    stop = stop or threading.Event()
    LOG.info("開始回放 %.2f 秒，輸出取樣率 %d Hz", len(samples) / output_rate, output_rate)
    media.start_playing()
    try:
        # Keep a small head start for the GStreamer pipeline without queuing five seconds at once.
        block_size = output_rate // 10
        started = time.monotonic()
        for offset in range(0, len(samples), block_size):
            if stop.wait(max(0, started + offset / output_rate - 0.15 - time.monotonic())):
                return
            media.push_audio_sample(samples[offset:offset + block_size])
        stop.wait(max(0, started + len(samples) / output_rate + 0.25 - time.monotonic()))
    finally:
        media.stop_playing()
    LOG.info("回放結束")


def gesture_pose(head, antennas, name):
    import numpy as np
    from reachy_mini.utils import create_head_pose

    roll, pitch, offsets = TEACHER_GESTURES[name]
    return head @ create_head_pose(roll=roll, pitch=pitch), antennas + np.deg2rad(offsets)


def play_teacher_gesture(mini, gesture, finished, extra_gestures):
    import numpy as np

    try:
        state = daemon_request(
            "/state/full?with_target_head_pose=true&with_target_antenna_positions=true&use_pose_matrix=true"
        )
        # Reuse the commanded pose so measured tracking error does not accumulate each turn.
        pose = state["target_head_pose"] or state["head_pose"]
        original = np.asarray(pose["m"]).reshape(4, 4)
        antennas = np.asarray(state["target_antennas_position"] or state["antennas_position"])
        if finished.is_set():
            return
        target_head, target_antennas = gesture_pose(original, antennas, gesture)
        mini.goto_target(head=target_head, antennas=target_antennas, duration=0.55, body_yaw=None)
        LOG.info("陪讀動作 %s 已到位", gesture)
        try:
            if extra_gestures is None:
                finished.wait(0.3)
            else:
                while not finished.is_set():
                    try:
                        extra = extra_gestures.get(timeout=0.15)
                    except Empty:
                        continue
                    if finished.is_set():
                        break
                    head, ears = gesture_pose(target_head, target_antennas, extra)
                    mini.goto_target(head=head, antennas=ears, duration=0.55, body_yaw=None)
                    LOG.info("陪讀間隔動作 %s 已到位", extra)
                    if not finished.wait(0.25):
                        mini.goto_target(head=target_head, antennas=target_antennas, duration=0.55, body_yaw=None)
        finally:
            mini.goto_target(head=original, antennas=antennas, duration=0.55, body_yaw=None)
            LOG.info("陪讀動作 %s 已回到原姿勢", gesture)
    except Exception:
        LOG.exception("執行陪讀動作 %s 失敗，繼續語音流程", gesture)


def take_photo(root, media):
    from PIL import Image

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        frame = media.get_frame()
        if frame is not None and frame.size:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("5 秒內未收到 Reachy Mini 相機畫面。")

    folder = root / "photos"
    folder.mkdir(exist_ok=True)
    path = folder / f"reachy_{datetime.now():%Y%m%d_%H%M%S_%f}.jpg"
    # The SDK returns BGR. Pillow expects RGB.
    Image.fromarray(frame[:, :, ::-1]).save(path, quality=95)
    LOG.info("已儲存照片 %s，尺寸 %d × %d", path, frame.shape[1], frame.shape[0])
    return {"path": str(path), "width": frame.shape[1], "height": frame.shape[0]}


def show_status():
    status = robot_status()
    media = daemon_request("/media/status")
    motors = status["backend_status"]["motor_control_mode"]
    LOG.info("Reachy Mini Lite 已連線，服務版本 %s，馬達 %s，媒體 %s", status["version"], motors, media)
    return {"version": status["version"], "motors": motors, "media": media}


class VoiceCapture:
    def __init__(self, gesture):
        self.id = uuid4().hex
        self.rate = 0
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.chunks = Queue(maxsize=2048)
        self.gestures = Queue(maxsize=1) if gesture is not None else None


class Body:
    def __init__(self, root, media_dir):
        self.root = root
        self.media_dir = media_dir.resolve()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="reachy-mic")
        self._media_lock = threading.Lock()
        self._mini = None
        self._recording = None
        self._voice = None
        self._actions = {
            "status": show_status,
            "list_moves": self.list_moves,
            "play_move": self.play_move,
            "take_photo": self.take_photo,
            "start_recording": self.start_recording,
            "finish_recording": self.finish_recording,
            "start_voice": self.start_voice,
            "read_voice": self.read_voice,
            "gesture_voice": self.gesture_voice,
            "stop_voice": self.stop_voice,
            "play_audio": self.play_wave,
        }

    def handle_json(self, message):
        request_id = None
        action = None
        try:
            command = json.loads(message)
            if not isinstance(command, dict):
                raise ValueError("指令必須是 JSON 物件。")
            if not isinstance(command.get("id"), str) or not command["id"]:
                raise ValueError("指令缺少 id。")
            request_id = command["id"]
            action = command.get("action")
            if not isinstance(action, str) or action not in self._actions:
                raise ValueError("未知的身體指令。")
            args = command.get("args", {})
            if not isinstance(args, dict):
                raise ValueError("args 必須是 JSON 物件。")
            if self._voice is not None and action in ("play_move", "play_audio", "take_photo"):
                raise RuntimeError("請先結束麥克風串流。")
            if action != "read_voice":
                LOG.info("身體收到 %s [%s]", action, request_id)
            result = self._actions[action](**args)
        except Exception as error:
            LOG.exception("身體指令失敗 [%s]", request_id)
            response = {"id": request_id, "ok": False, "error": str(error)}
        else:
            if action != "read_voice":
                LOG.info("身體完成 %s [%s]", action, request_id)
            response = {"id": request_id, "ok": True, "result": result}
        return json.dumps(response, ensure_ascii=False)

    def list_moves(self, library):
        dataset = LIBRARIES[library]
        names = daemon_request(f"/move/recorded-move-datasets/list/{quote(dataset)}", timeout=20)
        return {"moves": sorted(names)}

    def play_move(self, library, name):
        with self._media_lock:
            return play_move(LIBRARIES[library], name)

    def take_photo(self):
        with self._use_media() as media:
            return take_photo(self.root, media)

    @contextmanager
    def _use_media(self):
        with self._media_lock:
            if self._mini is None:
                self._mini = open_media().__enter__()
            try:
                yield self._mini.media
            except Exception:
                self._close_media()
                raise

    def _close_media(self):
        mini, self._mini = self._mini, None
        if mini is not None:
            try:
                mini.__exit__(None, None, None)
            except Exception:
                LOG.exception("關閉 Reachy Mini 媒體連線失敗")

    @contextmanager
    def _teacher_gesture(self, gesture, *, extra_gestures=None):
        if gesture is None:
            yield
            return
        finished = threading.Event()
        motion = threading.Thread(
            target=play_teacher_gesture, args=(self._mini, gesture, finished, extra_gestures), name="reachy-gesture",
        )
        motion.start()
        try:
            yield
        finally:
            finished.set()
            motion.join()

    def start_recording(self, seconds=30, echo=False):
        if type(seconds) not in (int, float) or not 0.1 <= seconds <= 60:
            raise ValueError("錄音長度須在 0.1 到 60 秒之間。")
        if self._recording is not None or self._voice is not None:
            raise RuntimeError("請先結束目前的錄音。")
        recording_id = uuid4().hex
        stop = threading.Event()
        ready = threading.Event()
        future = self._executor.submit(self._capture, recording_id, seconds, echo, stop, ready)
        future.add_done_callback(lambda _: ready.set())
        self._recording = recording_id, stop, future
        try:
            ready.wait()
            if future.done() and future.exception() is not None:
                future.result()
        except BaseException:
            stop.set()
            self._recording = None
            raise
        return {"recording_id": recording_id}

    def finish_recording(self, recording_id, *, stop=True):
        if self._recording is None or self._recording[0] != recording_id:
            raise ValueError("找不到這段錄音。")
        _, signal, future = self._recording
        if stop:
            signal.set()
        try:
            return future.result()
        except KeyboardInterrupt:
            signal.set()
            raise
        finally:
            self._recording = None

    def _capture(self, recording_id, seconds, echo, stop, ready):
        import numpy as np

        with self._use_media() as media:
            samples, rate = record_audio(media, seconds, stop, ready)
            if echo and not stop.is_set():
                play_audio(media, samples, rate, stop)
        result = {"seconds": len(samples) / rate}
        if not echo:
            path = self.media_dir / f"recording_{recording_id}.wav"
            pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
            with wave.open(str(path), "wb") as wav_file:
                wav_file.setparams((pcm.reshape(len(pcm), -1).shape[1], 2, rate, 0, "NONE", "not compressed"))
                wav_file.writeframes(pcm.tobytes())
            result["path"] = str(path)
        return result

    def start_voice(self, gesture=None):
        if self._recording is not None or self._voice is not None:
            raise RuntimeError("請先結束目前的錄音。")
        if gesture is not None and gesture not in TEACHER_GESTURES:
            raise ValueError("未知的陪讀動作。")
        voice = VoiceCapture(gesture)
        future = self._executor.submit(self._capture_voice, voice, gesture)
        future.add_done_callback(lambda _: voice.ready.set())
        self._voice = voice, future
        try:
            while not voice.ready.wait(0.25):
                pass
            if future.done():
                future.result()
        except BaseException:
            voice.stop.set()
            self._voice = None
            raise
        return {"stream_id": voice.id, "sample_rate": voice.rate}

    def _capture_voice(self, voice, gesture):
        import numpy as np

        with self._use_media() as media, self._teacher_gesture(gesture, extra_gestures=voice.gestures):
            voice.rate = media.get_input_audio_samplerate()
            if voice.rate != 16000:
                raise RuntimeError("陪讀需要 16 kHz 的 Reachy Mini 麥克風音訊。")
            media.start_recording()
            try:
                voice.ready.set()
                deadline = time.monotonic() + 5
                while not voice.stop.is_set():
                    chunk = media.get_audio_sample()
                    if chunk is None or not len(chunk):
                        if time.monotonic() >= deadline:
                            raise RuntimeError("未收到 Reachy Mini 麥克風音訊。")
                        voice.stop.wait(0.005)
                        continue
                    deadline = time.monotonic() + 5
                    mono = chunk.reshape(len(chunk), -1).mean(axis=1, dtype=np.float32)
                    try:
                        voice.chunks.put_nowait(mono.astype("<f4", copy=False).tobytes())
                    except Full as error:
                        raise RuntimeError("麥克風緩衝區已滿，請重新開始陪讀。") from error
            finally:
                media.stop_recording()

    def _voice_session(self, stream_id):
        if self._voice is None or self._voice[0].id != stream_id:
            raise ValueError("找不到這個麥克風串流。")
        return self._voice

    def read_voice(self, stream_id):
        voice, future = self._voice_session(stream_id)
        if future.done():
            future.result()
        try:
            samples = voice.chunks.get(timeout=0.2)
        except Empty:
            return {"samples": ""}
        return {"samples": base64.b64encode(samples).decode("ascii")}

    def gesture_voice(self, stream_id, gesture):
        voice, future = self._voice_session(stream_id)
        if future.done():
            future.result()
        if voice.gestures is None or gesture not in TEACHER_GESTURES:
            raise ValueError("此串流無法播放指定的陪讀動作。")
        try:
            voice.gestures.put_nowait(gesture)
        except Full:
            return {"queued": False}
        return {"queued": True}

    def stop_voice(self, stream_id):
        voice, future = self._voice_session(stream_id)
        voice.stop.set()
        try:
            future.result()
        finally:
            self._voice = None
        return {"stopped": True}

    def play_wave(self, path, gesture=None):
        import numpy as np

        if gesture is not None and gesture not in TEACHER_GESTURES:
            raise ValueError("未知的陪讀動作。")
        source = Path(path).resolve()
        if not source.is_relative_to(self.media_dir) or source.suffix.lower() != ".wav":
            raise ValueError("請使用本次執行產生的 WAV 檔案。")
        with wave.open(str(source), "rb") as wav_file:
            channels = wav_file.getnchannels()
            if wav_file.getsampwidth() != 2 or channels not in (1, 2):
                raise ValueError("播放支援單聲道或立體聲的 16-bit PCM WAV。")
            rate = wav_file.getframerate()
            pcm = wav_file.readframes(wav_file.getnframes())
        samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels) / np.float32(32768)
        if not len(samples):
            raise ValueError("WAV 沒有音訊取樣。")
        with self._use_media() as media, self._teacher_gesture(gesture):
            play_audio(media, samples, rate)
        return {"seconds": len(samples) / rate}

    def close(self):
        if self._recording is not None:
            self._recording[1].set()
        if self._voice is not None:
            self._voice[0].stop.set()
        self._executor.shutdown(wait=True)
        self._close_media()



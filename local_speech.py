"""Local Mandarin speech tools used by the brain."""

import logging
import re
import wave
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory


LOG = logging.getLogger(__name__)
FULLWIDTH_NUMBERS = str.maketrans("０１２３４５６７８９％／．－", "0123456789%/.-")


def mandarin_number_text(text):
    """Expand symbols that Kokoro's Mandarin number rules leave in the text."""
    text = text.translate(FULLWIDTH_NUMBERS)
    text = re.sub(r"(?<![0-9,])[0-9]{1,3}(?:,[0-9]{3})+(?![0-9,])",
                  lambda match: match[0].replace(",", ""), text)
    text = re.sub(r"((?<![0-9])[-−])?([0-9]+(?:\.[0-9]+)?)\s*%",
                  lambda match: f"{'負' if match[1] else ''}百分之{match[2]}", text)
    # Leave slash-delimited dates to Kokoro's date rules.
    return re.sub(
        r"(?<![0-9./])([0-9]+)\s*/\s*([0-9]+)(\s*/\s*[0-9]+)?(?![0-9]|\.[0-9]|\s*/)",
        lambda match: match[0] if match[3] else f"{match[2]}分之{match[1]}", text,
    )


class LocalSpeech:
    def __init__(self, root, config):
        self.stt_enabled = config.get("stt_enabled", False)
        self.tts_enabled = config.get("tts_enabled", False)
        self.stt_dir = root / config.get("stt_dir", "")
        self.tts_dir = root / config.get("tts_dir", "")
        self.vad_model = root / config.get("vad_model", "models/silero_vad.onnx")
        self.speaker = config.get("tts_speaker", 3)
        if self.tts_enabled and (type(self.speaker) is not int or not 3 <= self.speaker <= 102):
            raise ValueError("Kokoro 中文音色編號須為 3 到 102。")

    @staticmethod
    def asset(directory, name):
        path = directory / name
        if not path.exists():
            raise RuntimeError(f"找不到本機語音模型檔案 {path}。請參考 README 的模型安裝方式。")
        return str(path)

    @cached_property
    def recognizer(self):
        import sherpa_onnx

        LOG.info("載入本機 SenseVoiceSmall 普通話辨識")
        return sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=self.asset(self.stt_dir, "model.int8.onnx"),
            tokens=self.asset(self.stt_dir, "tokens.txt"),
            num_threads=4, use_itn=True, language="zh", provider="cpu",
        )

    @cached_property
    def detector(self):
        import sherpa_onnx

        config = sherpa_onnx.VadModelConfig()
        config.silero_vad.model = self.asset(self.vad_model.parent, self.vad_model.name)
        config.silero_vad.threshold = 0.35
        config.silero_vad.min_silence_duration = 0.65
        config.silero_vad.min_speech_duration = 0.18
        config.silero_vad.max_speech_duration = 18.0
        config.sample_rate = 16000
        config.num_threads = 1
        if not config.validate():
            raise RuntimeError("本機語音偵測模型設定無法驗證。")
        return sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=30)

    @cached_property
    def synthesizer(self):
        import sherpa_onnx

        LOG.info("載入本機 Kokoro 中文合成，音色 %d", self.speaker)
        model_dir = self.tts_dir
        lexicon_zh = Path(self.asset(model_dir, "lexicon-zh.txt")).read_text(encoding="utf-8")
        with TemporaryDirectory(prefix="reachy-kokoro-") as directory:
            compatible_lexicon = Path(directory) / "lexicon-zh.txt"
            # Sherpa accepts an empty pronunciation for 呣. The shipped placeholder emits a warning.
            compatible_lexicon.write_text(lexicon_zh.replace("\n呣 ❓\n", "\n呣\n", 1), encoding="utf-8")
            config = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                        model=self.asset(model_dir, "model.int8.onnx"),
                        voices=self.asset(model_dir, "voices.bin"),
                        tokens=self.asset(model_dir, "tokens.txt"),
                        data_dir=self.asset(model_dir, "espeak-ng-data"),
                        lexicon=f"{self.asset(model_dir, 'lexicon-us-en.txt')},{compatible_lexicon}",
                    ),
                    num_threads=4, provider="cpu",
                ),
                rule_fsts=",".join(self.asset(model_dir, name) for name in (
                    "phone-zh.fst", "date-zh.fst", "number-zh.fst",
                )),
            )
            if not config.validate():
                raise RuntimeError("Kokoro 中文模型設定無法驗證。")
            return sherpa_onnx.OfflineTts(config)

    def transcribe(self, path):
        import numpy as np

        with wave.open(str(path), "rb") as audio:
            if audio.getsampwidth() != 2:
                raise ValueError("語音辨識需要 16-bit PCM WAV。")
            rate = audio.getframerate()
            pcm = audio.readframes(audio.getnframes())
            samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, audio.getnchannels())
        mono = samples.mean(axis=1, dtype=np.float32) / np.float32(32768)
        return self.transcribe_samples(mono, rate)

    def transcribe_samples(self, samples, rate=16000):
        from opencc import OpenCC

        stream = self.recognizer.create_stream()
        stream.accept_waveform(rate, samples)
        self.recognizer.decode_stream(stream)
        transcript = OpenCC("s2twp").convert(stream.result.text.strip())
        LOG.info("本機語音辨識完成，%d 個字元", len(transcript))
        return transcript

    def synthesize(self, text, path: Path):
        import numpy as np
        from opencc import OpenCC

        spoken_text = OpenCC("t2s").convert(mandarin_number_text(text))
        audio = self.synthesizer.generate(spoken_text, sid=self.speaker, speed=1.0)
        samples = np.asarray(audio.samples, dtype=np.float32)
        if not len(samples) or not np.isfinite(samples).all():
            raise RuntimeError("本機語音合成沒有產生可播放的音訊。")
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setparams((1, 2, audio.sample_rate, 0, "NONE", "not compressed"))
            wav_file.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())

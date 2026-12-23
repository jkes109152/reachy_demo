"""Homework coaching, scheduling, and JSON commands to the body."""

import base64
import hashlib
import json
import logging
import math
import random
import re
import shutil
import threading
import time
import unicodedata
from contextlib import closing
from datetime import datetime
from queue import SimpleQueue
from urllib.parse import urlsplit
from uuid import uuid4

from local_speech import LocalSpeech


LOG = logging.getLogger(__name__)
MODEL_UNAVAILABLE = "無法連接語言模型,請檢查網路"
LIST_END = re.compile(
    r"(?:(?:這些?(?:就)?是|以上(?:就)?是)(?:我)?(?:今天(?:的)?)?(?:全部|所有)(?:的)?(?:回家)?作業"
    r"|以上(?:就)?是(?:我)?今天(?:的)?(?:回家)?作業"
    r"|(?:(?:今天(?:的)?|全部(?:的)?)?(?:回家)?作業)?(?:就|只有)這些"
    r"|今天就這些(?:回家)?作業|(?:我)?(?:作業)?(?:都|已經|全部)?說完"
    r"|(?:我)?(?:今天)?沒有(?:其他|別的)(?:回家)?作業)[了喔哦啦]*$"
)
STOP_TUTORING = re.compile(
    r"(?:我想|麻煩|請|今天|我們|可以|就|先)*(?:(?:結束|停止|退出)(?:今天的)?陪讀"
    r"|到(?:這裡|這邊)(?:就好|就可以)?|到此為止|不再陪讀)[了吧喔哦啦]*"
)
START_TASK = re.compile(
    r"(?:好(?:的)?|嗯|那|我|我們|已經|現在|可以|能|請|就|準備好)*(?:開始(?:計時)?|準備好|可以|好|沒問題|來吧)[了吧喔哦啦]*"
)
TASK_COMPLETE = re.compile(r"(?:我|這項|這個|這份|作業|已經|終於|都)*(?:(?:做|寫)(?:完|好了)|完成)[了吧喔哦啦]*")
NO_HOMEWORK = re.compile(r"(?:我)?(?:今天)?沒有(?:回家)?作業了?")
CHINESE_DIGITS = {digit: value for value, digit in enumerate("零一二三四五六七八九")}
CHINESE_DIGITS.update({"兩": 2, "〇": 0})
SPEECH_GESTURES = ("nod", "tilt_left", "tilt_right")
LISTENING_NOD_INTERVAL = 5.0
WORKLOAD_LABELS = {"many": "多", "normal": "普通", "few": "少", "unknown": "未確定"}


class EndTutoring(Exception):
    pass


class CrisisDetected(Exception):
    pass


def spoken_words(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text))


def markdown_bullets(section):
    return tuple(line.strip().removeprefix("- ") for line in section.splitlines() if line.strip())


class CrisisLanguage:
    def __init__(self, character):
        patterns = [re.escape(spoken_words(line)) for line in markdown_bullets(character["本機危機語句"])]
        patterns.extend(line.strip("`") for line in markdown_bullets(character["本機危機語意規則"]))
        exclusions = markdown_bullets(character["本機危機排除規則"])
        self.signals = tuple(re.compile(pattern) for pattern in patterns if pattern)
        self.exclusions = tuple(re.compile(line.strip("`")) for line in exclusions)
        self.context_cues = tuple(
            words for line in markdown_bullets(character["需要語意判斷的危機線索"])
            if (words := spoken_words(line))
        )
        if not self.signals:
            raise ValueError("character.md 需要至少一項本機危機辨識規則。")

    def matches(self, text):
        for clause in re.split(r"[。！？!?；;\n]+", text):
            words = spoken_words(clause)
            for exclusion in self.exclusions:
                words = exclusion.sub(" ", words)
            if any(signal.search(words) for signal in self.signals):
                return True
        return False

    def needs_context(self, text):
        words = spoken_words(text)
        return any(cue in words for cue in self.context_cues)


def homework_self_rating(answer):
    words = spoken_words(answer)
    words = re.sub(r"(?:沒有|沒)(?:怎麼|什麼|遇到)?(?:卡住|困難|問題)", "順利", words)
    if re.search(r"(?:不(?:太|算)?順|卡住|卡在|卡了一下|有點卡|困難|很難|有點難|吃力|做不來|看不懂)", words):
        return "有卡住"
    if re.search(r"普通|一般|還好|還行|還可以|差不多", words):
        return "普通"
    if re.search(r"順利|很順|容易|簡單|好寫|沒問題", words):
        return "順利"
    return "未明確自評"


def write_study_summary(directory, workload, completed):
    directory.mkdir(exist_ok=True)
    now = datetime.now().astimezone()
    path = directory / f"陪讀_{now:%Y%m%d_%H%M%S_%f}.txt"
    lines = ["Reachy 助教陪讀摘要", f"完成時間：{now:%Y-%m-%d %H:%M:%S %z}",
             f"作業量自評：{WORKLOAD_LABELS[workload]}", f"完成作業：{len(completed)} 項", ""]
    for number, title, rating in completed:
        title = " ".join(title.split())
        lines.append(f"第 {number} 項　{title}｜自評：{rating}")
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def local_study_intent(text, phase):
    words = spoken_words(text)
    if STOP_TUTORING.fullmatch(words) or words in ("結束", "可以結束了", "今天先結束"):
        return "end_session"
    if phase == "ready":
        if any(phrase in words for phrase in (
            "還沒", "不要開始", "不想開始", "不能開始", "還不行", "先不要", "等一下", "等等我", "再等",
        )):
            return "wait"
        if START_TASK.fullmatch(words):
            return "start"
        return None

    if TASK_COMPLETE.fullmatch(words) or re.fullmatch(r"(?:我|已經|這項|這份|都)*弄好了?", words):
        return "complete"
    if START_TASK.fullmatch(words):
        return "unknown"
    if re.search(r"(?:不需要|不用|不要|不必)(?:再)?(?:延長|提示|幫忙)", words):
        return None
    if "延長" in words or re.match(r"(?:我)?(?:還)?需要再|(?:請)?再給我", words):
        return "extend"
    if any(phrase in words for phrase in ("問助教", "問老師", "幫忙", "提示", "卡住", "不會")):
        return "help"
    if any(phrase in words for phrase in ("進度", "剩多久", "還剩", "還有多少時間")):
        return "status"
    if re.search(r"還沒(?:寫|做)?完|快(?:寫|做)?完|做到|寫到|(?:寫|做)了.+題", words):
        return "report"
    if any(phrase in words for phrase in ("作業好多", "作業太多", "不想寫了", "不想做作業", "累死了")):
        return "report"
    return None


def completed_list(transcript):
    # Match the sign-off across pauses and punctuation, while preserving the original task wording.
    positions = list(re.finditer(r"[^\W_]", transcript))
    match = LIST_END.search("".join(char[0] for char in positions))
    if match is None:
        return None
    return transcript[:positions[match.start()].start()].rstrip("。！？!?,，、：:\n ")


def spoken_seconds(text):
    answer = unicodedata.normalize("NFKC", text).strip("。！!？? ")
    if re.search(r"[一1]個?半(?:小時|鐘頭)", answer):
        return 5400
    numeral = r"[0-9]+(?:\.[0-9]+)?|[零〇一二兩三四五六七八九十]+|半"
    match = re.search(rf"({numeral})\s*(分鐘|分(?=$|[\W_]|左右)|個?小時|個?鐘頭)", answer)
    if match:
        number, unit = match.groups()
    elif re.fullmatch(numeral, answer):
        number, unit = answer, ""
    else:
        return None
    amount = spoken_number(number)
    if amount is None:
        return None
    seconds = amount * (3600 if unit.endswith(("小時", "鐘頭")) else 60)
    return seconds if 0 < seconds <= 86400 else None


def spoken_number(number):
    if number == "半":
        return 0.5
    if "十" in number:
        tens, ones = number.split("十", 1)
        if (tens and tens not in CHINESE_DIGITS) or (ones and ones not in CHINESE_DIGITS):
            return None
        return CHINESE_DIGITS.get(tens, 1) * 10 + CHINESE_DIGITS.get(ones, 0)
    if number in CHINESE_DIGITS:
        return CHINESE_DIGITS[number]
    try:
        return float(number)
    except ValueError:
        return None


HOMEWORK_NUMBER = re.compile(r"第?([0-9]+|[一二兩三四五六七八九十]+)(?:項|份|個|號)?")
HOMEWORK_NUMBER_PREFIX = re.compile(r"第([0-9]+|[一二兩三四五六七八九十]+)(?:項|份|個|號)")


def homework_choice_words(answer):
    words = spoken_words(answer).casefold()
    choice = re.sub(r"^(?:接下來|下一個|我想|我要|我選|那就|選項|先|選|做|寫)+", "", words)
    choice = re.sub(r"(?:這一項|這項|那一項|那個|先做|先寫|就好|吧)+$", "", choice)
    return words, choice


def selected_homework(answer, remaining):
    words, choice = homework_choice_words(answer)
    names = {number: spoken_words(title).casefold() for number, (title, _) in remaining.items()}

    for candidate in (words, choice):
        exact = [number for number, name in names.items() if name == candidate]
        if exact:
            return exact[0] if len(exact) == 1 else None

    ordinal = HOMEWORK_NUMBER.fullmatch(choice)
    if ordinal:
        number = spoken_number(ordinal[1])
        return int(number) if number in remaining else None

    if len(choice) < 2:
        return None
    matches = [number for number, name in names.items() if choice in name]
    return matches[0] if len(matches) == 1 else None


class Brain:
    def __init__(self, send_json, media_dir):
        self.send_json = send_json
        self.media_dir = media_dir

    def command(self, action, **args):
        request_id = uuid4().hex
        if action != "read_voice":
            LOG.debug("腦送出 %s [%s]", action, request_id)
        response = json.loads(self.send_json(json.dumps({
            "id": request_id, "action": action, "args": args,
        }, ensure_ascii=False)))
        if response.get("id") != request_id:
            raise RuntimeError("身體回應的指令編號不符。")
        if not response["ok"]:
            raise RuntimeError(response["error"])
        return response["result"]


def read_markdown_sections(path):
    intro, *sections = re.split(r"(?m)^##[ \t]+([^\n]+)$", path.read_text(encoding="utf-8-sig"))
    return intro.strip(), {
        heading.strip(): content.strip()
        for heading, content in zip(sections[::2], sections[1::2], strict=True)
    }


class TextModel:
    def __init__(self, root, config):
        self.on_unavailable = None
        self.base_url = config.get("base_url", "").strip().rstrip("/")
        self.model = config.get("model", "").strip()
        self.api_key = config.get("api_key", "").strip()
        self.timeout = config.get("timeout_seconds", 40)
        self.chat_template_kwargs = config.get("chat_template_kwargs", {})
        persona, self.character = read_markdown_sections(root / "character.md")
        study_flow, self.workflow = read_markdown_sections(root / "workflow.md")
        self.system_prompt = "\n\n".join([
            persona,
            study_flow,
            "用繁體中文和簡短純文字回覆。由程式管理計時和作業狀態。",
        ])
        if self.base_url:
            endpoint = urlsplit(self.base_url)
            if endpoint.scheme not in ("http", "https") or not endpoint.hostname or any((
                endpoint.username, endpoint.password, endpoint.query, endpoint.fragment,
            )):
                raise ValueError("config.json 的 base_url 須為有效的 API 網址。")
        if type(self.timeout) not in (int, float) or not 0 < self.timeout <= 180:
            raise ValueError("config.json 的 timeout_seconds 須大於 0 且不超過 180 秒。")
        if not isinstance(self.chat_template_kwargs, dict):
            raise ValueError("config.json 的 chat_template_kwargs 須為 JSON 物件。")

    @property
    def enabled(self):
        return bool(self.base_url and self.model)

    def _unavailable(self, fallback):
        if self.on_unavailable is not None:
            self.on_unavailable()
        return fallback

    def reply(self, messages, fallback):
        if not self.enabled:
            return fallback

        import requests

        payload = {"model": self.model, "messages": [
            {"role": "system", "content": self.system_prompt}, *messages,
        ], "max_tokens": 512}
        if self.chat_template_kwargs:
            payload["chat_template_kwargs"] = self.chat_template_kwargs
        try:
            response = requests.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                json=payload,
                timeout=(5, self.timeout), allow_redirects=False,
            )
        except requests.RequestException as error:
            LOG.warning("LLM 請求失敗 (%s)，使用本機提示", type(error).__name__)
            return self._unavailable(fallback)
        if response.status_code != 200:
            LOG.warning("LLM 回應 HTTP %d，使用本機提示", response.status_code)
            return self._unavailable(fallback)

        try:
            content = response.json()["choices"][0]["message"]["content"]
            if isinstance(content, str) and content.strip():
                LOG.info("LLM 已回覆")
                return content.strip()
            LOG.warning("LLM 回覆沒有可用文字，使用本機提示")
        except (ValueError, KeyError, IndexError, TypeError) as error:
            LOG.warning("LLM 回覆格式無法讀取 (%s)，使用本機提示", type(error).__name__)
        return fallback

    def homework_list(self, transcript):
        response = self.reply([{
            "role": "user",
            "content": (
                f'{self.workflow["整理作業清單"]}\n'
                '只輸出一個 JSON 物件，格式為 {"tasks":["第一項作業", "第二項作業"]}。'
                f"以下是作業口述逐字稿。\n{transcript}"
            ),
        }], "")
        if response:
            try:
                raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", response, flags=re.IGNORECASE)
                tasks = json.loads(raw)["tasks"]
                if isinstance(tasks, list) and all(isinstance(task, str) and task.strip() for task in tasks):
                    return [task.strip() for task in tasks]
            except (ValueError, TypeError, KeyError):
                LOG.warning("LLM 的作業清單格式無法讀取")
        LOG.warning("依本機逐字稿整理作業清單")
        text = re.sub(r"^今天(?:的作業)?有\s*", "", transcript)
        parts = re.split(r"[\n、，,；;。]+|以及|還有", text)
        return [part.strip() for part in parts if part.strip()]

    def choose_homework(self, answer, remaining):
        _, choice = homework_choice_words(answer)
        ordinal = HOMEWORK_NUMBER.fullmatch(choice)
        if ordinal:
            number = spoken_number(ordinal[1])
            return int(number) if number in remaining else None

        mentioned = HOMEWORK_NUMBER_PREFIX.match(choice)
        if mentioned and spoken_number(mentioned[1]) not in remaining:
            return None
        choices = [
            {"原編號": number, "作業": title, "預估分鐘": seconds / 60}
            for number, (title, seconds) in remaining.items()
        ]
        context = json.dumps({"未完成作業": choices, "學生回答": answer}, ensure_ascii=False)
        response = self.reply([{
            "role": "user",
            "content": (
                f"{self.workflow['選擇未完成作業']}\n"
                "選定時只回傳該作業的原編號，只用阿拉伯數字。需要再次詢問時，只回傳 unknown。"
                f"\n以下是清單與回答。\n{context}"
            ),
        }], None)
        if response is None:
            return selected_homework(answer, remaining)
        selected = {str(number): number for number in remaining}.get(response)
        if mentioned and spoken_number(mentioned[1]) != selected:
            return None
        return selected

    def homework_load(self, answer, question):
        words = spoken_words(answer)
        if re.search(r"普通|還好|差不多|剛剛?好|一般", words):
            return "normal"
        if re.search(r"不(?:算|會)?多|沒(?:有)?(?:很|太|那麼)?多|很少|太少|偏少|不太多|有點少", words) or words == "少":
            return "few"
        if re.search(r"很多|超多|好多|太多|有點多|比較多|偏多|蠻多|不少|比平常多|做不完|寫不完|負擔(?:很|太)?大", words) or words == "多":
            return "many"
        if question.endswith("多嗎？"):
            if words in ("是", "是啊", "對", "對啊", "嗯對"):
                return "many"
            if words in ("不", "沒有", "不是"):
                return "few"
        context = json.dumps({"助教問題": question, "學生回答": answer}, ensure_ascii=False)
        result = self.reply([{
            "role": "user",
            "content": (f"{self.workflow['判斷作業量']}\n只回傳一個英文代號。"
                        f"\n{context}"),
        }], "unknown").strip().lower()
        return result if result in WORKLOAD_LABELS else "unknown"

    def study_intent(self, transcript, phase):
        if phase == "ready":
            context = "助教剛問學生是否準備好開始這一項作業。"
            choices = {"start": "現在準備好並願意開始", "wait": "尚未準備好或希望再等"}
        else:
            context = "學生正在做這一項作業。"
            choices = {
                "complete": "表示目前這一項已經完成，可以選擇下一項作業",
                "extend": "想多給目前這項一些時間",
                "help": "請助教幫忙或給提示",
                "status": "主動詢問目前進度或還剩多少時間",
                "report": "回報做到哪裡、尚未完成或只是快完成",
            }
        choices.update({
            "crisis": "學生在表達自己想死、自殺或傷害自己的意圖或傾向，優先於其他代號",
            "end_session": "明確要結束整段陪讀",
            "unknown": "語意不明、假設、反問或沒有適合的意圖",
        })
        labels = "；".join(f"{key} 表示{meaning}" for key, meaning in choices.items())
        response = self.reply([{
            "role": "user",
            "content": (
                f"{context}請讀下方的學生語音逐字稿，依照這個情境只回傳一個英文代號。"
                f"{labels}。\n{self.workflow['判斷陪讀指令']}\n"
                f"{self.character['危機判斷原則']}\n"
                f"逐字稿為 {json.dumps(transcript, ensure_ascii=False)}"
            ),
        }], "unknown").strip().lower()
        return response if response in choices else "unknown"


class StudyRhythm:
    """Track active study time across individual assignments and extensions."""

    def __init__(self):
        self._elapsed = 0.0
        self._started = None
        self._next_progress = 300.0
        self._next_gesture = random.uniform(30, 120)

    def resume(self):
        self._started = time.monotonic()

    def pause(self):
        if self._started is not None:
            self._elapsed = self.elapsed
            self._started = None

    @property
    def elapsed(self):
        return self._elapsed if self._started is None else self._elapsed + time.monotonic() - self._started

    def progress_due(self):
        return self.elapsed >= self._next_progress

    def take_progress(self):
        elapsed = self.elapsed
        if elapsed < self._next_progress:
            return False
        self._next_progress = (math.floor(elapsed / 300) + 1) * 300
        return True

    def take_gesture(self):
        elapsed = self.elapsed
        if elapsed < self._next_gesture:
            return False
        self._next_gesture = elapsed + random.uniform(30, 120)
        return True


class HomeworkTimer:
    def __init__(self, title, seconds, notify):
        self.title = title
        self.deadline = time.monotonic() + seconds
        marks = (50, 100) if seconds < 15 * 60 else (25, 50, 75, 100)
        self.checkpoints = [(mark, self.deadline - seconds * (100 - mark) / 100) for mark in marks]
        self.cancelled = threading.Event()
        self.notify = notify
        self.thread = threading.Thread(target=self._run, name="homework-timer")
        self.thread.start()

    def status(self):
        now = time.monotonic()
        remaining = max(0, math.ceil(self.deadline - now))
        if not remaining:
            return f"{self.title} 已到預估時間，等待完成或延長。"
        mark = next(mark for mark, when in self.checkpoints if when > now)
        minutes, seconds = divmod(remaining, 60)
        return f"{self.title} 剩餘 {minutes} 分 {seconds} 秒，下次提醒 {mark}%。"

    def _run(self):
        LOG.info("%s", self.status())
        for mark, when in self.checkpoints:
            delay = when - time.monotonic()
            while delay > 0:
                if self.cancelled.wait(min(30, delay)):
                    return
                delay = when - time.monotonic()
                if delay > 0:
                    LOG.info("%s", self.status())
            if self.cancelled.is_set():
                return
            LOG.info("作業提醒 %d%%｜%s", mark, self.status())
            if mark == 100:
                message = f"{self.title}的預估時間到了（100%）。你完成了嗎？需要延長或提示嗎？"
            else:
                message = f"{self.title}的預估時間已過 {mark}%。你做到哪一步了？"
            self.notify(message)

    def close(self):
        self.cancelled.set()
        self.thread.join()


class Teacher:
    def __init__(self, brain, model, speech, records_dir=None, crisis_cache_dir=None, *, caption=None):
        self.brain = brain
        self.model = model
        self.speech = speech
        self.caption = caption
        self.character = model.character
        self.workflow = model.workflow
        self.progress_encouragement = markdown_bullets(self.character["進度鼓勵句"])
        if not self.progress_encouragement:
            raise ValueError("character.md 的「進度鼓勵句」至少需要一句台詞。")
        self.workload_questions = markdown_bullets(self.workflow["詢問作業量"])
        if not self.workload_questions:
            raise ValueError("workflow.md 的「詢問作業量」至少需要一句台詞。")
        self.crisis_language = CrisisLanguage(self.character)
        self.records_dir = records_dir
        self.crisis_cache_dir = crisis_cache_dir
        self.last_speech_gesture = None
        self.rhythm = StudyRhythm()

    def say(self, message, *, animate=True, prepared=None):
        LOG.info("助教發聲｜%s", message)
        path = self.brain.media_dir / f"speech_{uuid4().hex}.wav"
        try:
            if prepared is None:
                self.speech.synthesize(message, path)
            else:
                shutil.copyfile(prepared, path)
            gesture = None
            if animate:
                gesture = random.choice([name for name in SPEECH_GESTURES if name != self.last_speech_gesture])
                self.last_speech_gesture = gesture
            if self.caption is not None:
                self.caption("助教", message)
            self.brain.command("play_audio", path=str(path), gesture=gesture)
        finally:
            path.unlink(missing_ok=True)

    def prepare_crisis_audio(self):
        if self.crisis_cache_dir is None:
            return None
        message = self.character["危機固定語音"]
        identity = f"{self.speech.tts_dir.resolve()}\n{self.speech.speaker}\n{message}"
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        cached = self.crisis_cache_dir / f"crisis-{key}.wav"
        if cached.is_file():
            return cached

        temporary = self.crisis_cache_dir / f"{uuid4().hex}.tmp"
        try:
            self.crisis_cache_dir.mkdir(parents=True, exist_ok=True)
            LOG.info("預先合成危機求助語音")
            self.speech.synthesize(message, temporary)
            temporary.replace(cached)
            return cached
        except Exception:
            LOG.exception("無法預先合成危機求助語音")
            return None
        finally:
            temporary.unlink(missing_ok=True)

    def announce_model_unavailable(self):
        try:
            self.say(MODEL_UNAVAILABLE)
        except Exception:
            LOG.exception("無法播放語言模型連線提示")

    def _utterances(self, reminders=None):
        import numpy as np

        detector = self.speech.detector
        detector.reset()
        stream = self.brain.command("start_voice", gesture="attentive")
        next_nod = time.monotonic() + 0.65
        LOG.info("助教開始聆聽")
        try:
            while True:
                chunk = self.brain.command("read_voice", stream_id=stream["stream_id"])["samples"]
                if chunk:
                    samples = np.frombuffer(base64.b64decode(chunk), dtype="<f4")
                    detector.accept_waveform(samples)
                    while not detector.empty():
                        utterance = detector.front.samples
                        text = self.speech.transcribe_samples(utterance, stream["sample_rate"])
                        detector.pop()
                        if self.crisis_language.matches(text):
                            raise CrisisDetected
                        words = spoken_words(text)
                        if words and self.caption is not None:
                            self.caption("學生", text)
                        if STOP_TUTORING.fullmatch(words):
                            raise EndTutoring
                        if words:
                            yield text
                gesture = None
                if detector.is_speech_detected():
                    now = time.monotonic()
                    if now >= next_nod:
                        gesture = "listen_nod"
                        next_nod = now + LISTENING_NOD_INTERVAL
                elif reminders is not None:
                    if not reminders.empty() or self.rhythm.progress_due():
                        return
                    if self.rhythm.take_gesture():
                        gesture = random.choice(SPEECH_GESTURES)
                if gesture is not None:
                    try:
                        self.brain.command("gesture_voice", stream_id=stream["stream_id"], gesture=gesture)
                    except RuntimeError:
                        LOG.exception("聆聽動作無法排入，目前仍在收音")
        finally:
            try:
                self.brain.command("stop_voice", stream_id=stream["stream_id"])
            except RuntimeError:
                LOG.exception("關閉麥克風串流時發生錯誤")

    def answer(self, reminders=None):
        while True:
            if reminders is not None:
                messages = []
                while not reminders.empty():
                    messages.append(reminders.get_nowait())
                if self.rhythm.take_progress():
                    encouragement = random.choice(self.progress_encouragement)
                    LOG.info("定時詢問進度，累計陪讀 %.1f 分鐘", self.rhythm.elapsed / 60)
                    if messages:
                        messages[-1] += encouragement
                    else:
                        messages.append(f"{encouragement}{self.workflow['詢問目前進度']}")
                for message in messages:
                    self.say(message)
            with closing(self._utterances(reminders)) as utterances:
                reply = next(utterances, None)
            if reply is not None:
                return reply

    def collect_homework(self):
        self.say(self.workflow["詢問今天的作業"])
        fragments = []
        while True:
            with closing(self._utterances()) as utterances:
                for text in utterances:
                    if not fragments and NO_HOMEWORK.fullmatch(spoken_words(text)):
                        return ""
                    fragments.append(text)
                    transcript = completed_list("\n".join(fragments))
                    if transcript is not None:
                        if NO_HOMEWORK.fullmatch(spoken_words(transcript)):
                            return ""
                        if transcript:
                            LOG.info("已聽到作業列舉結束語，整理 %d 個語音片段", len(fragments))
                            return transcript
                        break
            fragments.clear()
            self.say(self.workflow["重新詢問作業"])

    def ask_minutes(self, question, reminders=None):
        self.say(question)
        while True:
            seconds = spoken_seconds(self.answer(reminders))
            if seconds is not None:
                return seconds
            self.say(self.workflow["重新詢問時間"])

    def ask_homework_load(self):
        questions = (random.choice(self.workload_questions), self.workflow["澄清作業量"])
        for question in questions:
            self.say(question)
            workload = self.model.homework_load(self.reflective_answer(), question)
            if workload != "unknown":
                break
        if workload == "many":
            message = self.character["作業多時的回應"]
        elif workload in ("normal", "few"):
            message = self.character["作業普通或少時的回應"]
        else:
            message = self.character["無法判斷作業量時的回應"]
        self.say(message)
        return workload

    def reflective_answer(self):
        answer = self.answer()
        if self.crisis_language.needs_context(answer) and self.model.study_intent(answer, "studying") == "crisis":
            raise CrisisDetected
        if local_study_intent(answer, "ready") == "end_session":
            raise EndTutoring
        return answer

    def ask_self_rating(self, title):
        self.say(self.workflow["詢問作業自評"].format(title=title))
        rating = homework_self_rating(self.reflective_answer())
        if rating == "未明確自評":
            self.say(self.workflow["重新詢問作業自評"])
            rating = homework_self_rating(self.reflective_answer())
        return rating

    def coach(self, title, context, history, reminders):
        self.say(self.character["詢問卡住的地方"])
        question = self.answer(reminders)
        messages = [*history, {
            "role": "user",
            "content": f"{self.character['解題提示原則']}\n目前作業：{title}。{context}\n我的問題：{question}",
        }]
        reply = self.model.reply(messages, self.character["解題的本機提示"])
        history[:] = [*history[-4:], {"role": "user", "content": question}, {"role": "assistant", "content": reply}]
        self.say(reply)

    def guide_task(self, title, seconds):
        self.say(self.workflow["準備開始"].format(title=title, minutes=seconds / 60))
        while True:
            answer = self.answer()
            intent = self.study_intent(answer, "ready")
            if intent == "start":
                context = json.dumps({"目前作業": title, "學生回覆": answer}, ensure_ascii=False)
                encouragement = self.model.reply([{
                    "role": "user",
                    "content": f"{self.character['開始前的鼓勵原則']}\n{context}",
                }], self.character["開始前的本機鼓勵"])
                self.say(encouragement)
                break
            if intent == "wait":
                self.say(self.workflow["等待準備好"])
            else:
                self.say(self.workflow["確認是否準備好"])
        reminders = SimpleQueue()
        timer = HomeworkTimer(title, seconds, reminders.put)
        self.rhythm.resume()
        history = []
        try:
            while True:
                answer = self.answer(reminders)
                intent = self.study_intent(answer, "studying")
                if intent == "complete":
                    timer.close()
                    self.rhythm.pause()
                    LOG.info("作業完成 %s", title)
                    self.say(self.character["完成一項作業"].format(title=title))
                    return
                if intent == "extend":
                    extra = spoken_seconds(answer)
                    if extra is None:
                        extra = self.ask_minutes(self.workflow["詢問延長時間"], reminders)
                    timer.close()
                    LOG.info("作業延長 %s %.2f 分鐘", title, extra / 60)
                    reminders = SimpleQueue()
                    timer = HomeworkTimer(title, extra, reminders.put)
                    self.say(self.workflow["確認延長時間"].format(minutes=extra / 60))
                elif intent == "help":
                    self.coach(title, timer.status(), history, reminders)
                elif intent == "status":
                    status = timer.status()
                    LOG.info("%s", status)
                    self.say(status)
                elif intent == "report":
                    self.say(random.choice(self.progress_encouragement))
                elif intent == "unknown":
                    self.say(self.workflow["澄清陪讀指令"])
        finally:
            self.rhythm.pause()
            timer.close()

    def study_intent(self, answer, phase):
        intent = local_study_intent(answer, phase)
        if intent is None or self.crisis_language.needs_context(answer):
            interpreted = self.model.study_intent(answer, phase)
            if interpreted == "crisis":
                raise CrisisDetected
            intent = intent or interpreted
        LOG.info("陪讀語意｜階段 %s，意圖 %s", phase, intent)
        if intent == "end_session":
            raise EndTutoring
        return intent

    def choose_homework(self, remaining):
        choices = "。".join(f"第 {number} 項，{title}" for number, (title, _) in remaining.items())
        prompt = self.workflow["詢問下一項作業"].format(count=len(remaining), choices=choices)
        self.say(prompt)
        while True:
            answer = self.answer()
            if local_study_intent(answer, "ready") == "end_session":
                raise EndTutoring
            selected = self.model.choose_homework(answer, remaining)
            if selected is not None:
                return selected
            self.say(self.workflow["澄清作業選擇"].format(prompt=prompt))

    def run(self):
        if not self.speech.stt_enabled or not self.speech.tts_enabled:
            raise RuntimeError("語音陪讀需要啟用本機語音辨識與合成。")
        print("\n助教陪讀｜語音模式。請在助教說完後回答。說「結束陪讀」或按 Ctrl+C 可返回。", flush=True)
        LOG.info("開始全語音陪讀")
        crisis_audio = self.prepare_crisis_audio()
        try:
            transcript = self.collect_homework()
            titles = []
            if transcript:
                try:
                    self.brain.command("play_move", library="emotions", name="understanding1")
                except RuntimeError:
                    LOG.exception("無法播放 understanding1，繼續整理作業")
                titles = self.model.homework_list(transcript)
            if not titles:
                self.say(self.workflow["沒有作業"])
                return
            recap = "。".join(f"第 {number} 項，{title}" for number, title in enumerate(titles, 1))
            self.say(self.workflow["複述作業清單"].format(count=len(titles), recap=recap))
            workload = self.ask_homework_load()
            remaining = {
                number: (title, self.ask_minutes(self.workflow["詢問預估時間"].format(number=number, title=title)))
                for number, title in enumerate(titles, 1)
            }
            completed = []
            while remaining:
                number = self.choose_homework(remaining)
                title, seconds = remaining[number]
                self.guide_task(title, seconds)
                rating = self.ask_self_rating(title)
                completed.append((number, title, rating))
                del remaining[number]
            if self.records_dir is not None:
                try:
                    path = write_study_summary(self.records_dir, workload, completed)
                    print(f"陪讀摘要已儲存到 {path}", flush=True)
                    LOG.info("已儲存陪讀摘要 %s", path)
                except OSError:
                    LOG.exception("無法儲存陪讀摘要")
                    print("無法儲存陪讀摘要，詳情可在除錯記錄查看。", flush=True)
            self.say(self.character["作業全部完成"])
        except CrisisDetected:
            LOG.warning("偵測到危機語句，停止陪讀並播放求助資訊")
            message = self.character["危機固定語音"]
            print(message, flush=True)
            try:
                self.say(message, animate=False, prepared=crisis_audio)
            except Exception:
                LOG.exception("求助語音播放失敗，已在終端顯示求助資訊")
        except EndTutoring:
            self.say(self.workflow["提前結束陪讀"])


def run_teacher(brain, root, *, caption=None):
    config = json.loads((root / "config.json").read_text(encoding="utf-8-sig"))
    model = TextModel(root, config)
    teacher = Teacher(
        brain, model, LocalSpeech(root, config.get("speech", {})),
        records_dir=root / "study_records", crisis_cache_dir=root / "models" / "prepared_speech",
        caption=caption,
    )
    model.on_unavailable = teacher.announce_model_unavailable
    try:
        teacher.run()
    finally:
        LOG.info("助教陪讀結束")

"""Interactive controls for the USB-connected Reachy Mini Lite."""

import logging
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from body import Body
from brain import Brain, run_teacher


ROOT = Path(__file__).resolve().parent
LIBRARIES = {
    "1": ("表情", "emotions"),
    "2": ("舞蹈", "dances"),
}
LOG = logging.getLogger("reachy_demo")


def choose_move(brain):
    print("\n1. 官方表情　2. 官方舞蹈　0. 返回")
    group = input("選擇動作庫 > ").strip()
    if group == "0":
        return
    if group not in LIBRARIES:
        print("請輸入 1、2 或 0。")
        return

    title, dataset = LIBRARIES[group]
    names = brain.command("list_moves", library=dataset)["moves"]
    LOG.info("已載入 %s 庫，共 %d 個動作", title, len(names))
    if not names:
        raise RuntimeError(f"官方{title}庫目前沒有可播放的動作。")

    shown = names
    while True:
        for number, name in enumerate(shown, 1):
            print(f"{number:>3}. {name}")
        if not shown:
            print("找不到符合的動作。")
        choice = input("輸入編號播放、關鍵字搜尋、Enter 顯示全部、0 返回 > ").strip()
        if choice == "0":
            return
        if choice.isascii() and choice.isdecimal():
            if len(choice) <= len(str(len(names))) and 1 <= int(choice) <= len(shown):
                name = shown[int(choice) - 1]
                print(f"正在播放 {name}。按 Ctrl+C 可停止。")
                result = brain.command("play_move", library=dataset, name=name)
                print(f"{name} 已完成。" if result["state"] == "move_completed" else f"{name} 已停止。")
                return
            print("請輸入清單上的編號。")
        else:
            shown = [name for name in names if choice.casefold() in name.casefold()]


def follow_log(path):
    print(f"Reachy Mini Lite 即時除錯記錄\n{path}\n按 Ctrl+C 關閉追蹤。\n", flush=True)
    try:
        with path.open(encoding="utf-8") as log_file:
            for line in log_file:
                print(line.rstrip("\n"), flush=True)
            while True:
                line = log_file.readline()
                if line:
                    print(line.rstrip("\n"), flush=True)
                else:
                    time.sleep(0.2)
    except KeyboardInterrupt:
        pass


@contextmanager
def caption_terminal():
    try:
        window = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "--captions"],
            stdin=subprocess.PIPE,
            encoding="utf-8",
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
    except OSError:
        LOG.exception("無法開啟字幕終端機")
        print("無法開啟字幕終端機，仍可使用語音陪讀。")
        yield None
        return

    stream = window.stdin

    def write_caption(speaker, message):
        if stream.closed:
            return
        line = "".join(character for character in " ".join(message.split()) if character.isprintable())
        try:
            print(f"{speaker}｜{line}", file=stream, flush=True)
        except OSError:
            LOG.info("字幕終端機已停止接收字幕")
            with suppress(OSError):
                stream.close()

    try:
        yield write_caption
    finally:
        with suppress(OSError):
            stream.close()
        try:
            window.wait(timeout=2)
        except subprocess.TimeoutExpired:
            window.terminate()
            window.wait()


def show_captions():
    from ctypes import windll

    title = "Reachy Mini Lite｜即時字幕"
    windll.kernel32.SetConsoleTitleW(title)
    sys.stdin.reconfigure(encoding="utf-8")
    # The pipe redirects stdin. Open the new console explicitly for output.
    with open("CONOUT$", "w", encoding="utf-8") as display:
        print(title, end="\n\n", file=display, flush=True)
        for line in sys.stdin:
            print(line.rstrip("\n"), file=display, flush=True)


def record_and_play(brain):
    print("麥克風準備中…", flush=True)
    recording = brain.command("start_recording", seconds=5, echo=True)
    print("開始錄音，請說話（5 秒）。錄完後會自動播放。", flush=True)
    brain.command("finish_recording", recording_id=recording["recording_id"], stop=False)
    print("回放完成。")


def take_photo(brain):
    print("正在拍照…", flush=True)
    photo = brain.command("take_photo")
    print(f"照片已儲存\n{photo['path']}")


def run_menu(brain, log_path):
    print(f"Reachy Mini Lite\n除錯記錄：{log_path}")
    try:
        brain.command("status")
        print("Reachy Mini Lite 已連線。")
    except RuntimeError as error:
        LOG.exception("啟動時無法取得裝置狀態")
        print(error)

    viewer = None
    actions = {"1": choose_move, "2": record_and_play, "3": take_photo}
    try:
        while True:
            LOG.info("等待操作")
            print("\n1. 官方表情與舞蹈\n2. 錄音 5 秒並回放\n3. 拍照\n4. 開啟即時除錯終端機\n5. 助教陪讀\n0. 離開")
            choice = input("請選擇 > ").strip()
            if choice == "0":
                return
            try:
                if choice == "4":
                    if viewer is None or viewer.poll() is not None:
                        viewer = subprocess.Popen(
                            [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "--follow-log", str(log_path)],
                            creationflags=subprocess.CREATE_NEW_CONSOLE,
                        )
                        print("已開啟除錯終端機。")
                    else:
                        print("除錯終端機已開啟。")
                    brain.command("status")
                elif choice == "5":
                    with caption_terminal() as caption:
                        run_teacher(brain, ROOT, caption=caption)
                elif choice in actions:
                    actions[choice](brain)
                else:
                    print("請輸入 0 到 5 的選項編號。")
            except KeyboardInterrupt:
                LOG.info("操作已中止")
                print("\n操作已中止。")
            except Exception as error:
                LOG.exception("選項 %s 執行失敗", choice)
                print(f"操作失敗：{error}\n詳情可在選項 4 的除錯終端機查看。")
    except (EOFError, KeyboardInterrupt):
        print()


def main():
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"reachy_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    logging.basicConfig(
        filename=log_path,
        encoding="utf-8",
        level=logging.DEBUG,
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    )
    LOG.info("程式已啟動，Python %s", sys.version.split()[0])
    with TemporaryDirectory(prefix="reachy-media-") as directory:
        media_dir = Path(directory)
        body = Body(ROOT, media_dir)
        try:
            run_menu(Brain(body.handle_json, media_dir), log_path)
        finally:
            body.close()
            LOG.info("程式已結束")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--follow-log":
        follow_log(Path(sys.argv[2]))
    elif sys.argv[1:] == ["--captions"]:
        show_captions()
    else:
        main()

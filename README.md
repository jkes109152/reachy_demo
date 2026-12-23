# Reachy Mini Lite 控制程式

在 Windows 上雙擊 `start_demo.cmd`，或在 PowerShell 執行：

```powershell
.\.venv\Scripts\python.exe -X utf8 .\reachy_demo.py
```

保持 USB 及機器人電源連接。程式使用本機 `127.0.0.1:8000` 的 Reachy Mini 服務。如果尚未啟動服務，可開啟 Reachy Mini Control，或另開終端機執行 `.\.venv\Scripts\reachy-mini-daemon.exe`。兩種啟動方式擇一。

| 選項 | 操作 |
| --- | --- |
| **1** | 進入官方表情庫或舞蹈庫。可輸入動作名稱的部分字串縮小清單，再輸入編號播放。播放中按 `Ctrl+C` 可停止。 |
| **2** | 等候「開始錄音」提示，對 Reachy Mini 說話。錄滿 5 秒後由 Reachy Mini 喇叭回放，音訊暫存在記憶體。 |
| **3** | 用 Reachy Mini 相機拍照，將 JPEG 存到 `photos`，並顯示檔案路徑。 |
| **4** | 另開終端機，即時顯示程式狀態、SDK 訊息和錯誤堆疊。每次執行的記錄存於 `logs`。按 `Ctrl+C` 可關閉這個追蹤視窗。 |
| **5** | 啟動全語音陪讀。說出多項作業後，助教整理並唸出清單，再逐項詢問預計時間。 |
| **0** | 離開程式。 |

## 助教陪讀

1. 等助教開口後，對 Reachy 說出各項作業，例如「國語生字第十二課。數學習作第二十頁。」中間可以停頓。列舉完請說「這就是全部的作業」或「就這些了」。
2. 聽完作業後，助教用官方表情 `understanding1` 回應，唸出作業清單，再問你覺得今天的作業量如何。作業多時，助教會引導你先完成一小部分。作業普通或少時，助教會鼓勵你早點完成，好自由安排剩下的時間。接著逐項詢問預計時間，可以回答「十五分鐘」或「半小時」。
3. 助教會唸出未完成的作業。可以用自己的話選擇，例如「先做有生字的那份」或「先做時間最短的」。也可以說作業名稱或原編號。若描述可能指多項作業，助教會再詢問。選好後說「開始」、「我準備好了」或「我可以了」。助教會請語言模型依這項作業說一句鼓勵，播完就開始計時。**少於 15 分鐘**在 50%、100% 提醒，**15 分鐘以上**在 25%、50%、75%、100% 提醒。
4. 計時中可以說「這一項寫好了」、「延長五分鐘」、「問助教」或「查進度」。每做完一項，助教會請你自評做得順利、普通或有些卡住，再問下一項。提前完成會取消這項的剩餘提醒。延長會以新增時間重新安排這項的百分比提醒。想結束整段，可說「今天先到這裡」或按 `Ctrl+C`。
5. 所有作業完成並回答自評後，助教會在 `study_records` 儲存一份 UTF-8 `.txt` 摘要，終端機會顯示檔案路徑。摘要包含作業量自評、完成項目與各項自評分類。

選擇 5 會自動開啟即時字幕終端機。「學生」顯示語音辨識結果，「助教」顯示即將播放的台詞。字幕透過本機管線傳送，陪讀結束時視窗會自動關閉。想一邊看計時和指令記錄，可以用選項 4 開啟除錯終端機。

助教陪讀使用 Reachy Mini 的麥克風和喇叭。Silero 在本機偵測說話的起訖，SenseVoice 在本機轉成繁體中文。列舉作業時會持續收聽，直到辨識到結束語才把累積的文字交給 Gemma。助教播放語音時會暫停收聽。計時提醒會等學生說完當前的話再播。作業清單和對話在當次陪讀中有效。

助教每次開口會隨機配上一個小幅點頭或歪頭動作，觸角也會跟著微動。聆聽時頭會微微前傾、觸角收攏。偵測到學生說話時會輕點頭，持續說話時每隔至少五秒再點一次。聽完回到原本的目標姿勢。陪讀動作沒有音效，除錯終端機會顯示動作到位及復位的狀態。

實際做作業時，助教會每隔 **30 秒至 2 分鐘**隨機點頭或歪頭。每累計 **5 分鐘**會詢問進度並給予一句鼓勵。如果同時到了百分比提醒，助教會合在同一次提醒中說出來。延長時間或切換作業時，累計陪讀時間會接續計算。

語音合成用中文讀出頁碼、題號、時間、小數、百分比及分數。例如 `12.5 分鐘` 會讀作「十二點五分鐘」，`25%` 會讀作「百分之二十五」。

語言模型連線失敗、逾時或回傳 HTTP 錯誤時，助教會說「無法連接語言模型，請檢查網路」，接著用本機流程繼續。

`config.json` 的 `base_url`、`api_key` 和 `model` 用於相容 Chat Completions 的文字 API。程式從 `character.md` 和 `workflow.md` 讀取系統提示和各階段台詞。Gemma 用於整理作業清單、理解作業量自評與學生想做哪項作業、理解本機無法判斷的口語指令、提供解題提示及開始前的鼓勵。這些用途會把相關作業資訊及辨識後的文字交給設定的文字 API。已設定 `chat_template_kwargs.enable_thinking` 為 `false`，以縮短回覆時間。若換到無此參數的供應商，可把 `chat_template_kwargs` 設成空物件。API 暫時無法使用時，助教可辨識常見指令、清楚的作業名稱和編號，也會依本機辨識的片段複述作業並用本機語句鼓勵學生。語音辨識和合成皆由本機 CPU 執行。照片保留在本機。真實憑證請留在已被 Git 排除的 `config.json`。

### 調整助教說話的方式

- 在 `character.md` 編輯助教的語氣、鼓勵句、解題提示原則及本機提示。
- 在 `workflow.md` 編輯作業整理、選擇與語意判斷的規則，以及開場、重問、列表和收尾等語音台詞。

程式每次進入陪讀時讀取這兩個檔案。檔首內容會作為 Gemma 的系統提示，各具名段落會在對應的對話階段使用。編輯段落內文時，請保留 `##` 標題及 `{title}`、`{count}`、`{minutes:g}` 等會代入作業資料的欄位。

### 危機回應

`character.md` 的「本機危機語句」可逐行加入常見警訊。「本機危機語意規則」與「本機危機排除規則」使用正規表示式。程式在每段語音轉成文字後先做本機檢查。Gemma 判斷其他陪讀指令或「需要語意判斷的危機線索」時，也會參考「危機判斷原則」。

偵測到危機後，程式會停止收音與作業提醒，播放預先合成的「危機固定語音」並返回主選單。該語音請學生立刻找信任的大人陪伴，並讀出台灣的求助資源。編輯語音台詞或換音色後，下次進入陪讀時會重新準備音檔。語音辨識可能漏聽，這項功能是提示家長或老師介入的輔助。 [衛福部心理健康急救](https://mohw.gov.tw/cp-16-80647-1.html) · [全國諮詢及救援服務專線](https://dep.mohw.gov.tw/domhaoh/fp-327-8715-107.html)

## 腦與身體

- `brain.py` 管理助教對話、作業選擇、計時與提醒。`local_speech.py` 是腦使用的本機語音工具。
- `body.py` 解析 JSON 並執行硬體指令。回應帶同一個 `id` 和 `ok`，成功時帶 `result`，失敗時帶 `error`。照片與可供辨識的錄音回傳本機檔案路徑。

```json
{"id":"photo-1","action":"take_photo","args":{}}
```

支援的指令有 `status`、`list_moves`、`play_move`、`take_photo`、`start_recording`、`finish_recording` 和 `play_audio`。錄滿時間可用 `finish_recording` 的 `stop: false` 等待，或用預設的 `stop: true` 停止錄音。陪讀用 `start_voice`、`read_voice` 和 `stop_voice` 在同一台電腦串流麥克風資料。模式 2 的錄音在記憶體完成回放，陪讀合成的 WAV 檔只在本次程式的暫存目錄內使用。

`play_audio` 和 `start_voice` 可加上 `gesture`，陪讀使用 `nod`、`tilt_left`、`tilt_right` 和 `attentive`。做作業時的間隔動作用 `gesture_voice` 送往正在聆聽的串流。

## 本機語音模型

在這台電腦上，模型已放在 `models`。重建環境時，把 Silero 的 ONNX 檔放在 `models`，其餘發布檔解壓到 `models` 並保留隨附的子目錄名稱。選項 5 需要啟用 `config.json` 的 `speech.stt_enabled` 與 `speech.tts_enabled`。

- 語音偵測使用 **Silero VAD**。[模型下載](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx)
- STT 使用 **SenseVoiceSmall INT8** 普通話模式，辨識後轉成臺灣常用繁體中文。[模型說明](https://k2-fsa.github.io/sherpa/onnx/sense-voice/pretrained.html) · [模型下載](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2)
- TTS 使用 **Kokoro v1.1-zh INT8**。預設音色 `3` 是普通話女聲 `zf_001`。[音色與範例](https://k2-fsa.github.io/sherpa/onnx/tts/all/Chinese-English/kokoro-multi-lang-v1_1.html) · [模型下載](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/kokoro-int8-multi-lang-v1_1.tar.bz2)

## 首次設定陪讀

在新複製的專案內執行下方指令，建立本機的 `config.json`。

```powershell
Copy-Item .\config.example.json .\config.json
```

範本已填好本機語音模型路徑。若要啟用語言模型，在 `config.json` 填上 API 的 `base_url`、`api_key` 和 `model`。將 `base_url` 和 `model` 留白即可使用本機陪讀流程。

## 重建 Python 環境

若需重建環境，在專案目錄執行：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r .\requirements.txt
```

[官方 Python SDK](https://huggingface.co/docs/reachy_mini/en/SDK/python-sdk) · [官方表情庫](https://huggingface.co/datasets/pollen-robotics/reachy-mini-emotions-library) · [官方舞蹈庫](https://huggingface.co/datasets/pollen-robotics/reachy-mini-dances-library)

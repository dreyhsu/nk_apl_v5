# 三色燈號指示設計（Light Tower Schema）— PATLITE LR5-LAN / PNS

## Context

燈塔改用 **PATLITE LR5-LAN**，走 **PNS 協定**（TCP binary，非 ZLAN Modbus 繼電器）。
實體塔為 **紅 / 琥珀(黃) / 綠 三色**；藍 / 白 通道不使用，PASS 時蜂鳴一次約 0.3 秒。

本專案既有燈號邏輯（`vision_core.py:1680` `set_stack_light`、`vision_core.py:1876` `apply_sop_output`）
是給 ZLAN 四通道繼電器用的布林 on/off，只由 SOP 引擎狀態驅動，**不適用** PATLITE；PATLITE 改由新的 `light_tower.py` 驅動（見文末「實作」）。

**目標**：把相機開啟、自動拍照開始、異常提示、判定逾時、判定 PASS 對應到
PATLITE 燈號 pattern。本文件定義 schema、協定對應與實作位置。

---

## PNS 協定摘要（依原廠範例）

- TCP 連線：`socket.connect((ip, 10000))`，預設 IP `192.168.10.1`。
- 封包 header：`struct.pack('>2ssxH', b'AB', cmd, data_size)`，`AB`＝product category。
- 指令 `cmd`：
  - `b'S'` 動作控制（run control）— 後接 **6 bytes** 資料區：`[Red][Amber][Green][Blue][White][Buzzer]`
  - `b'C'` 清除（clear）— 全燈熄、蜂鳴停，data_size=0
  - `b'G'` 讀狀態（get status）
- 回應首位元組：`0x06`＝ACK 正常；`0x15`＝NAK，應 raise。

### LED pattern 碼

| code | 意義 |
|---|---|
| `0` | OFF |
| `1` | ON 恆亮 |
| `2` | 慢閃 blinking(slow) |
| `3` | 中閃 blinking(medium) |
| `4` | 快閃 blinking(high) |
| `5` | 單閃 flashing single |
| `6` | 雙閃 flashing double |
| `7` | 三閃 flashing triple |
| `9` | no change 不改變 |

蜂鳴器碼：`0`=Stop、`1`=Ring、`9`=no change。PASS 先送 `1`，約 0.3 秒後由背景執行緒送 `0`，其餘事件為靜音。

> 只有三色，綠燈需同時表達「待命」與「PASS」兩種意義 —
> 以 **閃爍 vs 恆亮** 區分：**閃綠＝等待中，恆綠＝PASS**。

---

## 事件 → PNS 動作控制指令（`S`）

資料區 6 bytes 順序：**`[Red][Amber][Green][Blue][White][Buzzer]`**

| 事件 | R | A | G | B | W | Buz | 資料區 | 操作員解讀 |
|---|---|---|---|---|---|---|---|---|
| **相機開啟**（待機、串流中、無任務） | 0 | 0 | 2 | 0 | 0 | 0 | `00 00 02 00 00 00` | 綠慢閃＝就緒，等待進料 |
| **自動拍照開始**（掃入 MCIO SN，20 秒窗口） | 0 | 2 | 0 | 0 | 0 | 0 | `00 02 00 00 00 00` | 琥珀慢閃＝拍照進行中 |
| **異常提示**（高信心辨識到未插卡、未關蓋、卡未插到底或未放產品） | 4 | 0 | 0 | 0 | 0 | 0 | `04 00 00 00 00 00` | 紅快閃＝依畫面提示調整，持續比對 |
| **判定逾時**（自動比對窗口內未 PASS） | 0 | 4 | 0 | 0 | 0 | 0 | `00 04 00 00 00 00` | 黃快閃＝逾時，需操作員介入 |
| **判定 PASS** | 0 | 0 | 1 | 0 | 0 | 1→0 | `00 00 01 00 00 01` → `00 00 01 00 00 00` | 蜂鳴一次約 0.3 秒，綠恆亮 4 秒，之後恢復綠慢閃 |

上述狀態互斥，每次送**完整 6-byte 絕對指令**（不用 `9` no-change delta），
避免前一輪殘留通道卡在亮著。系統啟動 / 關閉 / 重置時送 `C` clear 全熄。

對應原廠範例呼叫（verbatim 參數順序）：

```
S  <R> <A> <G> <B> <W> <Buz>
相機開啟      → S 0 0 2 0 0 0
自動拍照開始  → S 0 2 0 0 0 0
異常提示      → S 4 0 0 0 0 0
判定逾時      → S 0 4 0 0 0 0
判定 PASS     → S 0 0 1 0 0 1；約 0.3 秒後 S 0 0 1 0 0 0
重置 / 熄燈   → C
```

---

## 色彩語意

- **綠閃 → 綠恆亮 4 秒 → 綠閃**：恆亮＝PASS；4 秒後恢復待機燈號，不表示 SFIS Step4 已成功。
  上傳成功、等待、失敗或重試都不縮短或延長這 4 秒；下一件開始拍照或逾時時，琥珀／紅燈優先，取消前一件的恆綠。
- **黃慢閃＝拍照進行中，黃快閃＝自動比對逾時**。逾時優先於保留的異常診斷；overlay 的 LIGHT 指示同步顯示黃色情境。
- **紅快閃＝異常提示**，包括卡未插到底、未插卡、未關蓋、未插卡且未關蓋、未放產品。
- **蜂鳴一次＝PASS**：每個 cycle 一次；同一件的上傳等待或重試不會重播。停鳴不依賴相機後續更新，保留綠恆亮。
- **藍 / 白**：本站不使用。

---

## 實作（已落地）

- **driver**：`light_tower.py` 的 `PatliteTower` — 照原廠範例組 `S`/`C` 封包，單一背景執行緒持有 socket；
  `request()` 只記下想要的燈號就返回（latest-wins、相同燈號與 PASS cycle 不重送），不阻塞相機迴圈。
  背景執行緒以 monotonic clock 控制 PASS 短鳴約 0.3 秒，之後只關閉蜂鳴器，保留原燈號。
  新事件與關閉會中止蜂鳴；短鳴期限到後重連只補送停止蜂鳴的燈號。實際聲長受網路與裝置反應影響。
  連線失敗或 NAK 會記錄一次警告、每 2 秒重試，恢復後自動補送目前燈號。閃爍由 PATLITE 自身 pattern 處理。
- **觸發**：`edge_runtime.py` `_light_tower_tick()` 在每次推論、auto-capture probe 之後依站台狀態挑事件
  （`light_tower.select_event`）：
  - PASS 結果提交成功時，以 monotonic clock 啟動一次 4 秒 `judge_pass`；每個 cycle 只觸發一次。
    runtime 在回傳拍照結果前記錄，避免 Step4 太快完成、清除 cycle 後漏掉 PASS 燈號。
    預覽迴圈首次看到 `PASS_CONFIRM` / `UPLOADING` 的 PASS 時也可啟動，但不會重啟同一 cycle 的計時。
  - 4 秒內即使 Step4 成功、站台回到 `WAITING_SN`，仍維持 `judge_pass`；4 秒到期後切回 `camera_on`，
    即使仍在 `PASS_CONFIRM` / `UPLOADING`、或 Step4 失敗重試，也不再延長恆綠。
  - 下一個 cycle 需要 `auto_capture_start` 或 `judge_timeout` 時，立即取消前一件的 PASS 計時，以新燈號為準。
    下一次 PASS 重新計時 4 秒。計時不阻塞相機或 SFIS；實際切換仍受相機迴圈排程與網路傳送時間影響。
  - `NOT_MATCHED` **且**本週期是 auto-capture 視窗逾時 → `judge_timeout`（黃快閃，優先於異常診斷）
  - 自動比對中或 `NOT_MATCHED` 有合格異常診斷 → `judge_ng`（紅快閃）
    （手動拍照不符且無合格異常診斷、`RECOVERY_REQUIRED` 回到 `camera_on`）
  - probe 已啟動的 `WAITING_CAPTURE`、或 `JUDGING` → `auto_capture_start`
  - 其他相機運作中的狀態 → `camera_on`
  - 相機停止／燈塔關閉 → 取消 PASS 計時，送 `C` 全熄；重新開啟不重播同一個待上傳 PASS
- **config**：`config/apl_workflow.json` 的 `light_tower` 區塊目前為 **`enabled: true`**；未提供此區塊時預設停用。
  IP 會變動，所以 `host` / `port` 寫在 config；改 IP 後重啟服務即可。
  每個事件可寫 `comment` 說明，`red/amber/green/blue/white` 取 0–7、9，`buzzer` 取 0、1、9；
  沒寫的通道為 0。站台啟動時驗證，設定錯誤會直接拒絕啟動。
  狀態可在 runtime status 的 `light_tower`（`connected` / `event` / `error`）看到。

```json
"light_tower": {
  "enabled": false,
  "host": "192.168.10.1",
  "port": 10000,
  "timeout_sec": 1.0,
  "events": {
    "camera_on": {"comment": "...", "red": 0, "amber": 0, "green": 2},
    "auto_capture_start": {"comment": "...", "red": 0, "amber": 2, "green": 0},
    "judge_timeout": {"comment": "...", "red": 0, "amber": 4, "green": 0},
    "judge_ng": {"comment": "...", "red": 4, "amber": 0, "green": 0},
    "judge_pass": {"comment": "...", "red": 0, "amber": 0, "green": 1, "buzzer": 1}
  }
}
```

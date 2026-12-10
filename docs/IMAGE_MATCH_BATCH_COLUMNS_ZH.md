# 批次影像比對欄位與 SPC 圖表說明

本文件依 `scripts/image_match_batch.py`、`apl_matching.py`、`snapshot_diagnostics.py`
與 `image_quality.py` 的實作整理。下列判定公式以目前的
`single_snapshot_cover_card` 單張影像模式為準。

「目標狀態」指卡片存在且蓋板關閉的合格狀態；「反例狀態」指缺卡、開蓋、未插到底等不應通過的狀態。
所有狀態與診斷都是模板推定，不能直接當作人工確認的真實答案。

## 時間、產品與檔案

| 欄位 | 中文名稱 | 說明 |
|---|---|---|
| `datetime_utc` | UTC 時間 | 從檔名解析，`Z` 代表 UTC。台灣時間需加 8 小時，例如 02:41 UTC 為台灣 10:41。 |
| `sn` | 產品序號 | 這張影像對應的產品 SN。 |
| `runtime_result` | 當時系統結果 | 從原始檔名讀取的 `OK`、`NOT_MATCHED` 或 `TIMEOUT_PASS`。`TIMEOUT_PASS` 是逾時放行紀錄，不代表實際模板匹配通過。 |
| `folder` | 所在資料夾 | 相對於本次輸入根目錄的資料夾。 |
| `filename` | 檔案名稱 | 原始影像的完整檔名。 |
| `relative_path` | 相對路徑 | 從輸入根目錄到影像檔案的路徑。 |
| `cycle_id` | 檢驗週期識別碼 | 辨認同一個檢驗週期；一個週期可能有多次嘗試。 |
| `attempt_id` | 檢驗嘗試識別碼 | 區分每一次檢驗嘗試。 |

`runtime_result` 是歷史結果；`detect_result` 是使用本次載入的模板與設定重新判定的結果。
兩者不同時，應檢查影像及模板／設定版本，不能直接認定其中之一正確。

## 整體判定與分數

| 欄位 | 中文名稱 | 說明 |
|---|---|---|
| `detect_result` | 本次判定結果 | `PASS` 通過、`NOT_MATCHED` 未符合通過條件、`ERROR` 讀取或評估失敗。 |
| `raw_state` | 原始狀態判定 | 單張影像模式通過時顯示目標狀態，未通過為 `UNKNOWN`；不等同最高分狀態。 |
| `reason` | 判定原因 | 本次通過或拒絕的原因，代碼見下表。 |
| `match_score` | 目標模板匹配分數 | 目標類別所有模板中取得的最佳分數，不一定是所有類別最高分。 |
| `ng_gap` | 目標與最強反例的分數差 | 目標分數減去最高反例分數；負值表示反例更相似。 |
| `threshold` | 匹配分數門檻 | 目標分數至少應達到此值；範例為 0.77。 |
| `min_gap` | 最小分數差門檻 | 目標分數必須比每個反例至少高出此值；範例為 0.05。 |
| `score_margin` | 分數門檻餘裕 | `match_score - threshold`，正值代表分數達標，負值代表不足。 |
| `gap_margin` | 分數差門檻餘裕 | `ng_gap - min_gap`，正值代表與最強反例的區分程度達標。 |

```text
ng_gap = match_score - max(各反例分數)
PASS = (match_score >= threshold) 且 (ng_gap >= min_gap)
```

等於門檻也算達標。匹配分數是相似度，不是正確率或機率。
舊版 `legacy_workflow` 模式的 `match_score` 是最高類別分數，`ng_gap` 是第一名減第二名，
不能套用單張模式的目標減反例解釋。

| `reason` 值 | 中文說明 |
|---|---|
| `accepted` | 通過所有條件。 |
| `below_threshold` | 匹配分數不足。 |
| `card_missing_or_ambiguous` | 無法充分區分目標與缺卡狀態，可能缺卡或影像不明確。 |
| `cover_open_or_ambiguous` | 無法充分區分目標與開蓋狀態，可能未關蓋或影像不明確。 |
| `reject_state_or_ambiguous` | 與其他反例的分數差不足，例如卡片未插到底。 |
| `insufficient_gap` | 舊版流程使用：最高分與第二高分的差距不足。 |

## 最高分狀態與診斷

| 欄位 | 中文名稱 | 說明 |
|---|---|---|
| `winning_state` | 最高分狀態 | 目標與所有反例中分數最高的狀態，不代表已確認正確。 |
| `winning_score` | 最高狀態分數 | `winning_state` 對應的分數。 |
| `winning_gap` | 第一名與第二名分數差 | 所有狀態的最高分減第二高分；接近零表示難以區分。 |
| `diagnostic_code` | 診斷代碼 | 最高分及其分數差達標時提供操作提示；不足時可能空白。 |
| `failed_reject_states` | 未達區分要求的反例清單 | 列出目標減反例的分數差小於 `min_gap` 的類別，可能同時多個。 |

診斷代碼需有兩個可比較類別、非零勝出差距，且最高分及差距達標。
`ng_gap` 固定以目標為基準，可能為負；`winning_gap` 是所有狀態的第一名減第二名，為非負值。

| `diagnostic_code` 值 | 中文意思 |
|---|---|
| `TARGET_MATCH` | 符合目標狀態。 |
| `MCIO_NOT_FULLY_INSERTED` | MCIO 卡片未完全插入。 |
| `MCIO_MISSING` | 缺少 MCIO 卡片。 |
| `COVER_OPEN` | 蓋板未關閉。 |
| `MCIO_MISSING_COVER_OPEN` | 缺少 MCIO 卡片，且蓋板未關閉。 |
| `PRODUCT_MISSING` | 治具中沒有產品。 |

## 卡片與蓋板推定

| 欄位 | 中文名稱 | 說明 |
|---|---|---|
| `mcio_card_present` | 推定卡片存在 | `card_margin >= min_gap` 為 `TRUE`，否則 `FALSE`；未設定對應反例則空白。 |
| `cover_closed` | 推定蓋板關閉 | `cover_margin >= min_gap` 為 `TRUE`，否則 `FALSE`；未設定對應反例則空白。 |
| `card_margin` | 卡片存在的分數差 | 目標分數減去蓋板關閉但缺卡的反例分數。 |
| `cover_margin` | 蓋板關閉的分數差 | 目標分數減去蓋板開啟且有卡的反例分數。 |

`FALSE` 也可能表示影像不明確；卡片存在為 `TRUE` 不代表卡片已完全插到底。
若同一物理狀態的別名同時設定，條件顯示採較保守的最小分數差。

## 模板、角度與影像品質

| 欄位 | 中文名稱 | 說明 |
|---|---|---|
| `template` | 最佳目標模板檔名 | 單張模式下是最佳目標模板，即使反例獲勝，此欄仍是目標模板。 |
| `angle_deg` | 最佳模板旋轉角度 | 最佳目標模板使用的搜尋角度，單位度；不是直接量測相機角度。 |
| `brightness` | 亮度 | 匹配區域灰階像素平均值，0～255；越高越亮。 |
| `contrast` | 對比度 | 灰階像素的母體標準差；越高表示區域內明暗差異越大。 |
| `sharpness` | 清晰度／銳利度 | Laplacian 結果的母體變異數；清晰細節通常使數值提高，雜訊也可能提高數值。沒有通用合格門檻。 |
| `image_width` | 影像寬度 | 原始影像水平像素數，例如 1920。 |
| `image_height` | 影像高度 | 原始影像垂直像素數，例如 1080。 |
| `evaluation_ms` | 評估耗時 | 模板匹配與適用的品質計算毫秒數，不包含先前讀檔與解碼。 |
| `metadata_warning` | 檔案資訊警告 | 例如檔名格式不符或日期無法解析；不一定表示影像不能匹配。 |
| `error` | 錯誤訊息 | 無法解碼、尺寸不符或評估失敗的原因。 |

品質計算只在 PASS 時，取未標註原圖中的匹配小框，轉成灰階後計算：

```python
brightness = gray.mean()
contrast = gray.std()
sharpness = cv2.Laplacian(gray, cv2.CV_64F).var()
```

空白表示沒有取得數值，不是零。這三個值僅作診斷，不影響 PASS 條件。
比較品質數值時應維持相同區域、解析度與相近產品狀態；亮度或清晰度並非越高越好。

## 每個狀態的動態欄位

| 欄位格式 | 中文意思 | 計算方式 |
|---|---|---|
| `score:狀態名稱` | 該狀態最佳匹配分數 | 在該類別的模板、測試角度與搜尋位置中取最佳分數。 |
| `angle_deg:狀態名稱` | 該狀態最佳模板旋轉角度 | 該類別取得最佳分數時的模板角度。 |
| `reject_margin:狀態名稱` | 目標相對反例的分數差 | 目標分數減該反例分數，至少需達到 `min_gap`。 |

| 狀態名稱 | 中文意思 | 對應欄位 |
|---|---|---|
| `50_COVER_CLOSED_CARD_PRESENT_CROOP` | 蓋板關閉且卡片存在，目標狀態 | `score:`、`angle_deg:` |
| `50_COVER_CLOSED_CROOP` | 蓋板關閉但沒有卡片 | `score:`、`angle_deg:`、`reject_margin:` |
| `50_COVER_OPEN_CARD_PRESENT_CROOP` | 蓋板開啟且卡片存在 | `score:`、`angle_deg:`、`reject_margin:` |
| `50_PRODUCT_LOADED_CROOP` | 產品已放入，但缺卡且蓋板開啟 | `score:`、`angle_deg:`、`reject_margin:` |
| `50_CARD_NOT_FULLY_INSERTED` | 卡片未完全插入 | `score:`、`angle_deg:`、`reject_margin:` |
| `EMPTY_FIXTURE_CROOP` | 空治具，沒有產品 | `score:`、`angle_deg:`、`reject_margin:` |

`50` 與 `_CROOP` 是現有類別／資料夾命名的一部分，不是計算單位。

## 計算範例

使用先前提供的第一筆資料：

```text
match_score = 0.834649
score:50_CARD_NOT_FULLY_INSERTED = 0.984327
threshold = 0.77
min_gap = 0.05

score_margin = 0.834649 - 0.77 = 0.064649
reject_margin:50_CARD_NOT_FULLY_INSERTED
             = 0.834649 - 0.984327 = -0.149678
ng_gap       = -0.149678
gap_margin   = -0.149678 - 0.05 = -0.199678
```

目標分數達標，但未插到底反例更相似，因此本次為 `NOT_MATCHED`。
`winning_state` 為 `50_CARD_NOT_FULLY_INSERTED`；卡片存在和蓋板關閉仍可能同時為 `TRUE`。

## 產生 SPC 圖

安裝依賴並使用新版批次工具產生 Excel：

```bash
python -m pip install -r requirements.txt
python scripts/image_match_batch.py --input test_assets --excel test_output/image_match_report.xlsx
python scripts/image_match_spc.py \
  --input test_output/image_match_report.xlsx \
  --config config/image_match_spc.json \
  --output test_output/image_match_spc
```

以上是預設路徑；省略參數時使用專案根目錄下的對應位置，可從任意工作目錄執行。
明確提供的相對路徑則相對於執行時的工作目錄。

工具讀取 `Images`，依 `datetime_utc` 由舊到新排序後取最後 500 筆，少於 500 筆時全部使用。
相同時間保留原始列順序。無效時間略過並提示；無有效時間或缺少必要欄位則停止。
共同視窗保留所有判定結果，不會模擬連續命中。
`match_score` 與 `ng_gap` 僅使用 `detect_result` 等於 `PASS` 的數值，
適用於圖表、超限標記、有效點數及首次 JSON 管制線計算。
非 PASS 紀錄保留原始橫軸位置並顯示缺口，不回補更早的 PASS 紀錄；其他三個指標維持原本的取值方式。

五個指標共用這批紀錄；空白、非數值、布林值或非有限數值保留缺口，不補零、不補更早資料。
因此品質指標可能只有少量有效點，但橫軸位置仍與匹配分數一致。
輸出 `match_score.png`、`ng_gap.png`、`brightness.png`、`contrast.png`、`sharpness.png`
及 `overview.png`。圖上顯示時間、紀錄數、有效值數及缺值數，既有同名 PNG 會更新。
兩個匹配指標另顯示 `excluded non-PASS`，與 PASS 紀錄中的缺值分開計數。

`match_score` 的 Y 軸固定為 **[-1, 1]**，個別圖與總覽皆適用；其他指標自動縮放。
原始分數與 JSON 界線不重新換算或截斷，超出此顯示範圍的界線仍在圖例顯示原值。

### 五條界線與初始化

| 名稱 | 中文 | 來源與意義 |
|---|---|---|
| USL | 規格上限 | 人工訂定的可接受上限，不由資料自動推定。 |
| UCL | 管制上限 | 首次由 Individuals 移動全距估算，之後讀 JSON。 |
| CL | 中心線 | 首次使用有效值平均數。 |
| LCL | 管制下限 | 首次由 Individuals 移動全距估算，之後讀 JSON。 |
| LSL | 規格下限 | 人工訂定的可接受下限；匹配分數及分數差預設沿用報表門檻。 |

首次執行、JSON 不存在時才建立基準。五個指標分別使用共同 500 筆範圍內的有效值計算：

```text
CL = 有效值平均數
MR平均 = 相鄰有效觀測值差的絕對值之平均
σ估計 = MR平均 / 1.128
UCL = CL + 3 × σ估計
LCL = CL - 3 × σ估計
```

依 [NIST Individuals 管制圖公式](https://www.itl.nist.gov/div898/handbook/pmc/section3/pmc322.htm)。
缺值不參與統計，MR 使用前後有效觀測值，即使中間有空白紀錄。
管制線不截斷到像素或分數理論範圍。一個有效值只設定 CL，沒有有效值時三線皆為 `null`，並提示資料不足。

`match_score.lsl` 取所選 PASS 資料的 `threshold`，`ng_gap.lsl` 取 PASS 資料的 `min_gap`；沒有有效門檻則為 `null`。
其他 USL／LSL 一律先設為 `null`。初始化範圍的 PASS 紀錄若包含多個不同 `threshold` 或 `min_gap`，
會停止並要求先分開不同設定的報表，避免混用標準。

### JSON 維護

本分支附帶的 `config/image_match_spc.json` 已由驗證報表
`test_output/image_match_spc_source.xlsx` 初始化：共 225 筆，品質指標各 178 個有效值。
這是本機測試資料的探索基準；使用其他正式基準時，請指定新的 JSON 路徑重新初始化，或手動維護界線。
該既有基準建立於加入 PASS 篩選之前，兩個匹配指標包含全部 225 筆。
程式不自動覆寫舊基準；需要 PASS 專用界線時，請用例如 `--config test_output/image_match_spc_pass.json`
建立新基準。新建設定的各指標以 `sample_filter` 記錄取樣條件。

JSON 保存 `version: 1`、`baseline` 來源／時間範圍／有效點數／算法，以及 `metrics` 中每個指標的五個界線。
例如某個指標的內容可能如下，數字僅為格式範例：

```json
{
  "usl": null,
  "ucl": 0.98,
  "cl": 0.90,
  "lcl": 0.82,
  "lsl": 0.77,
  "baseline_valid_count": 258
}
```

可手動修改各指標的 `usl`、`ucl`、`cl`、`lcl`、`lsl`。
JSON 已存在時只讀、不更新，不會因新資料重算，也不更動初始化來源或基準點數。
`baseline_valid_count` 記錄首次基準，不是每次圖上的有效點數。
重新初始化請指定新的 JSON 檔案路徑，保留舊基準方便比較。

界線僅接受有限數字或 `null`。已設定的界線須滿足 `LCL ≤ CL ≤ UCL`、`LSL ≤ USL`；
規格線和管制線可以交叉。`null` 在圖例顯示「未設定」，不畫出虛構水平線。
有中文字型時使用中文狀態標示，否則以 `not set`、`No valid values` 顯示。
超出管制線使用紅色空心圓，超出規格線使用橘色空心三角形；剛好等於界線不算超限。

### 限制與結束碼

品質指標目前只針對 PASS 的匹配區域計算，不能據此完整評估被拒絕影像的相機品質。
混合正常與缺陷狀態會影響平均值及管制線，因此首次自動基準屬探索用途，
不能直接當作已驗證的穩定製程。正式使用應由已確認穩定且量測條件一致的資料設定基準。
本工具只標示單點超界，不實作連續偏側、趨勢等其他 SPC 規則，也不計算 Cp／Cpk。

程序結束碼：`0` 為成功；`2` 為輸入、設定、依賴或檔案操作錯誤。
圖上有超限點仍為成功執行，不會改寫原始 Excel、原始圖片或既有模板匹配設定。

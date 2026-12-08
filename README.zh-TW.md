# cad-eye-mcp

**兩個 MCP 伺服器，讓 AI 像人一樣處理 CAD 圖面。**

- **cad-eye** 是 AI 自己操作的 CAD 檢視器。AI 拿到的不是一張固定的截圖。它會自己開啟圖面，再縮放、平移、點選物件、開關圖層和量測，每做一步就看一次結果。也能比對兩個版本，一區一區檢查改了什麼。支援 **DXF**、**DWG** 和 PCB 的 **Gerber / Excellon** 鑽孔檔（可以是單一檔案、資料夾或 zip）。
- **cad-hand**（2.0 新增）用 CADCraft 的 400 多個 AutoCAD 風格指令建立和編輯 DXF 圖面。AI 提交（commit）之前，檔案完全不會被寫入。提交時只寫入這次修改的部分，檔案其他每個位元組都保持原樣，而且要通過三項檢查才會寫入。每個版本都保存在圖檔旁邊。

台灣、港澳、中國大陸的中文，以及日文、英文，都會以正確字形顯示。

兩個伺服器各自是獨立的下載檔，少了另一個也能運作。AI 客戶端同時執行兩者時，它們會自己找到對方並完成握手，不需要任何設定（見[兩者一起使用](#cad-eye-和-cad-hand-一起使用)）。

刻意把讀圖和寫圖分成兩個伺服器，是因為：

- **可以放心交給任何 AI。** cad-eye 除了自己的轉檔快取，不寫任何檔案。存檔、匯出、出圖、自動存檔，以及其他所有會寫檔的指令，都會被拒絕或關閉。檢查圖面不會動到檔案，所以用戶端可以讓 cad-eye 自行操作，不必每一步都確認。寫入權限只隨 cad-hand 提供，而且只有你加上它才有。
- **編輯結果由沒有參與修改的工具檢查。** cad-hand 改完圖之後，cad-eye 會把結果和上一個版本比對（`compare(revision=n)`），並回報畫面上沒顯示的內容（`check`）。
- **只讀圖時工具更少。** 檢查、量測、比對都不需要編輯工具，只需要讀圖的模型就不會拿到它們。

[English](README.md)

![AI 看到的畫面：以圖面單位標示的座標尺和格線，點選的日文文字和 MTEXT 以洋紅色框出，另有小地圖和狀態列](docs/screenshot.png)

## cad-eye：AI 看到什麼

每個動作都會回傳**新的畫面**（PNG）和一段簡短的 JSON 狀態：

- 上方和左方有以圖面單位標示的**座標尺**，加上淡格線，可以直接從圖上讀出位置。
- 選取的物件以**洋紅色**標出，太小看不見的物件會加一個圓圈。
- **標記**和**量測線**以橘色顯示。
- 放大時，右上角會出現整張圖的**小地圖**，標出目前看的位置。
- 底部的**狀態列**顯示目前範圍、每像素代表多少單位、縮放倍率、可見圖層數和選取狀態。
- 比對版本時，原圖會調暗，差異畫在上面：**新增**是綠色，**刪除**是紅色，**修改**是藍色（舊版本用細紅線），每一群變更有一個編號框。

工具的座標可以用 `px`（剛剛那張圖的像素）或 `world`（圖面單位）表示，AI 看到哪裡就能直接指哪裡。

| 工具 | 功能 |
|---|---|
| `open_drawing` | 開啟 DXF、DWG、Gerber/鑽孔檔、資料夾或 zip，顯示全圖 |
| `look` | 重新顯示目前畫面 |
| `zoom` / `zoom_window` / `zoom_extents` / `zoom_to` | 以某點為中心縮放（像滾輪）、框選縮放、顯示全圖、縮放到指定圖元 |
| `pan` / `back` | 平移；回到上一個視角 |
| `click` | 點選某處的物件，取得精確資料（類型、圖層、座標、文字、圖塊屬性、長度等），並列出附近其他可能的物件 |
| `select_window` / `select` / `clear` | 框選（可依類型或圖層篩選）、依 handle 選取、清除 |
| `inspect` | 圖元的所有 DXF 屬性、實際顏色、外框、長度/面積、圖塊內容（也能查比對基準版本的圖元） |
| `find` | 搜尋文字（標籤、元件編號、屬性）或圖元類型，並跳過去 |
| `measure` | 點與點之間的距離、角度和面積，或圖元的長度/面積 |
| `layers` | 列出圖層；顯示、隱藏或只顯示指定圖層 |
| `layout` | 在模型空間和圖紙空間配置（有標題欄、視埠、注意事項、表格的圖紙）之間切換；在視埠內點選和量測，會直接作用到視埠後面的零件 |
| `compare` | 把目前的圖和另一個版本（DXF、DWG 或 Gerber），或 cad-hand 保存的某個版本（`revision=n`）比對：新增、刪除、移動、修改了什麼，分成編號區域逐一檢查 |
| `history` | 列出 cad-hand 保存的圖面版本；`open_drawing(revision=n)` 可以開啟其中一版 |
| `check` | 完整性檢查：檔案中有哪些內容沒顯示在畫面上、原因是什麼（畫不出來的圖元、引擎讀不到的圖元、缺少的外部參考與影像檔、隱藏圖層、其他配置、稽核問題、未轉換的 Gerber 資料），並在圖上標出有位置的問題 |
| `mark` | 在圖上放帶標籤的標記，標出發現的問題 |
| `screen_settings` | 畫面大小、格線、小地圖、中日文字形地區 |
| `cad_command` | 用 CADCraft 的 400 多個 AutoCAD 風格指令做查詢（list、dist、area、massprop 等）和調整顯示（繪製順序）；會改動圖面的指令會被撤銷，會寫檔的指令會被拒絕 |

cad-eye 不會修改任何檔案。開著的檔案在磁碟上被改動時（例如 cad-hand 提交了修改），下一個畫面的狀態會說明，並指出是哪個新版本。

## cad-hand：建立和編輯圖面

一次編輯的流程：

1. 用 `open_drawing` 開啟 DXF 或 DWG，或用 `new_drawing` 開一張新圖。
2. 用 `run_command` 執行 CADCraft 指令，參數是 JSON，例如 `move {handles:["1F"], delta:[5,0]}` 或 `layer.new {name:"Walls", color:"red"}`。`find_commands` 可以查指令名稱和參數。`undo`、`redo` 也是指令。
3. 用 `look` 看加上未提交修改的圖面，用 `preview` 看提交時會寫入什麼。
4. 用 `commit` 附上說明寫入，或用 `discard` 放棄修改。

| 工具 | 功能 |
|---|---|
| `open_drawing` / `new_drawing` | 開啟要編輯的 DXF 或 DWG，或在一個還不存在的路徑開新圖 |
| `drawing_info` | 編輯中圖面的圖元數量、範圍、圖層、圖塊、配置和樣式，以及工作狀態：檔案、版本、未提交的指令 |
| `find_commands` | 用指令名稱、標籤或別名的一部分搜尋 CADCraft 指令，並列出 JSON 參數 |
| `run_command` | 對圖面執行指令；修改在提交前都只是暫存。會開啟、讀取或寫入檔案的指令會被拒絕 |
| `entities` / `find_text` | 圖元的 handle 和幾何（可依類型、圖層、範圍或選取篩選），以及文字和它們的 handle |
| `look` | 編輯中圖面的圖片，全圖或指定範圍 |
| `preview` | 提交時會新增、刪除、修改哪些記錄，但不寫入 |
| `commit` | 所有檢查都通過才寫入未提交的修改，並記錄成一個版本 |
| `discard` | 放棄未提交的修改 |
| `history` / `restore` | 列出版本；把較早的版本寫回去，記成一個新版本 |

### 提交時寫入什麼

CADCraft 自己也能存檔，但它會依自己讀到的內容把整個檔案重寫一遍：它讀不懂的記錄會被丟掉，其餘的也會換成它自己的寫法。cad-hand 則是把修改寫進原本的檔案。它算出這次修改新增、刪除、改動了哪些記錄，只把這些放進檔案，其他每筆記錄都一個位元組不差地保留。繪製順序的修改會寫進檔案的繪製順序表，所以其他軟體讀到的也是新的順序。

必須通過三項檢查才會寫入：

1. 這次沒動到的每筆記錄，在寫出的檔案中位元組完全相同，順序也相同。
2. CADCraft 讀回寫出的檔案，得到的就是它編輯後的圖面。
3. 和 CADCraft 沒有共用任何程式碼的 [ezdxf](https://github.com/mozman/ezdxf) 比對寫出的檔案和原檔，找不到這次修改宣告以外的變動，也沒有多出結構錯誤。

只要有一項沒通過，就不會寫入，修改保持未提交，並說明原因。[docs/write-benchmark.md](docs/write-benchmark.md) 把同樣的修改在 13 個檔案上分別用 CADCraft 自己存檔和用 cad-hand 寫入，統計兩者各保留了多少。

有些圖面只能照 CADCraft 存出的樣子整份寫入：

- **DWG** 會寫成旁邊同名的 DXF，DWG 本身永遠不會被改動。CADCraft 讀取 DWG 時說它略過的東西（它不保留的物件種類、讀不出來的記錄），開圖時會列在 `left_out_of_dwg`，也會記在第一個版本裡。AutoCAD R12 以前的 DWG 會被拒絕，因為 CADCraft 會把它讀成空圖。
- **新圖** 沒有原檔可以保留。
- **CADCraft 會存成其他版本的檔案**（R12、R14，以及 I-DEAS 等軟體的輸出）只有在提交時指定 `upgrade=true` 才會整份寫入。版本 0 保留原檔，這個版本也會列出整份寫入時少了哪些種類的記錄。

### 每個版本都會保存

cad-hand 寫入的每張圖，旁邊都會有一個 `.cad-hand/<檔名>/` 資料夾。版本 0 是 cad-hand 第一次看到時的檔案，之後每次提交加一個版本。每個版本會記錄：

- 說明；
- 執行了哪些指令；
- 改了什麼；
- 檢查結果；
- CADCraft 和 cad-hand 的版本。

如果在 cad-hand 上次寫入之後，有其他程式存過這張圖，下次提交時會先把當時的檔案記成一個版本，不會遺失任何內容。修改還沒提交時，如果圖檔在磁碟上被改動，就不會覆寫它。`restore` 會把較早的版本寫回去並記成新版本，歷史紀錄永遠不會刪除任何東西。格式是一般檔案（JSON Lines 紀錄檔和 gzip 壓縮的 DXF），說明見 [docs/history-format.md](docs/history-format.md)。

### cad-eye 和 cad-hand 一起使用

兩個伺服器都能單獨運作：cad-eye 自己就能讀 cad-hand 保存的版本（它帶著自己的一份讀取程式，不需要 cad-hand 的程式碼），cad-hand 也不需要檢視器。兩者在同一個 AI 客戶端裡執行時，不論誰先啟動，都會在啟動時找到對方，並確認彼此的握手版本和版本紀錄格式相容。之後 AI 在兩邊的回應裡都看得到對方：

- cad-eye 的 `open_drawing` 會回報 `paired`：cad-hand 的版本、它正在編輯哪張圖；如果正是畫面上這張，還會說它有幾個指令尚未提交（畫面上的檔案還沒有這些修改）。
- cad-hand 的 `open_drawing` 會說 cad-eye 是否正顯示這張圖。
- 每次提交或還原後，cad-hand 會通知 cad-eye。cad-eye 的回覆放在提交結果的 `cad_eye` 裡：它是否正顯示這張圖，以及要怎麼在那裡看這次修改。

因此 AI 可以用檢視器檢查自己的修改：

- `open_drawing` 會回報圖面的版本紀錄：共有幾個版本、檔案目前是哪一版，以及是否在 cad-hand 之外被改過。圖面開著時 cad-hand 提交了修改，下一個畫面就會說明。
- `compare(revision=n)` 把檔案和某個版本逐一比對圖元。
- `open_drawing(path, revision=n)` 可以開啟舊版本。

兩者不相容時，會說明該更新哪一個：握手版本完全對不上，或某一方讀得懂的版本紀錄格式比另一方寫的舊，都會寫在 `paired` 裡。單獨執行時不會有任何多餘訊息：沒有另一個伺服器，回應裡就不會提到它。兩邊的自我檢查（`--check`）都會說明另一個是否在執行、握手是否成功。

## 安裝

從 [Releases](https://github.com/trajis-tech/cad-eye-mcp/releases) 頁面下載需要的伺服器，也可以兩個都下載：

| 下載檔 | 用途 |
|---|---|
| `cad-eye-<版本>.zip` | 檢視器：查看 DXF、DWG 和 Gerber 檔案並比對版本，從不修改檔案 |
| `cad-hand-<版本>.zip` | 編輯器：建立和編輯 DXF 圖面，保存每個版本 |

每個 zip 解壓縮到各自的資料夾，再在裡面執行安裝器（見下方）。每個資料夾只含一個伺服器和它需要的一切，彼此互不依賴。同一頁的 `SHA256SUMS` 列出各 zip 的檢查碼。如果想把兩個裝在同一個資料夾，就 clone 整個 repository，它的安裝器會同時裝好兩者。

```sh
git clone https://github.com/trajis-tech/cad-eye-mcp.git
cd cad-eye-mcp
```

安裝器會把所有東西放進該資料夾的 `runtime/`：portable Python、該伺服器需要的 Python 套件、CADCraft 引擎和中日文字型。不會動到系統的 Python、PATH、登錄檔或系統字型。每個下載檔都固定版本，並依 [`runtime.lock.json`](runtime.lock.json) 驗證 SHA-256。要移除時，刪掉整個資料夾即可。

**Windows**（PowerShell）：

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

**Linux / macOS**：

```sh
./install.sh
```

每個資料夾的下載量約 150 MB。安裝完成後會自動檢查該資料夾的伺服器（cad-hand 的檢查會在它自己的工作資料夾做一次修改，並跑完三項檢查），並印出註冊用的指令。

## 連接 MCP 客戶端

兩個伺服器都透過 stdio 使用 MCP。每個資料夾裡有該伺服器的執行檔：Windows 是 `cad-eye-mcp.cmd` 或 `cad-hand-mcp.cmd`，Linux/macOS 是 `cad-eye-mcp` 或 `cad-hand-mcp`。只有要讓 AI 能寫入圖面時才加上 cad-hand。

**Claude Code**

```sh
claude mcp add cad-eye -- "D:\path\to\cad-eye-2.0.0\cad-eye-mcp.cmd"
claude mcp add cad-hand -- "D:\path\to\cad-hand-2.0.0\cad-hand-mcp.cmd"
```

**Claude Desktop、Cursor、VS Code 等**（JSON 設定）：

```json
{
  "mcpServers": {
    "cad-eye": { "command": "D:\\path\\to\\cad-eye-2.0.0\\cad-eye-mcp.cmd" },
    "cad-hand": { "command": "D:\\path\\to\\cad-hand-2.0.0\\cad-hand-mcp.cmd" }
  }
}
```

兩個一起啟用時會自動配對（見 [cad-eye 和 cad-hand 一起使用](#cad-eye-和-cad-hand-一起使用)），不需要其他設定。

接著就可以這樣問：「打開 D:\\boards\\rev3.zip，檢查頂層銅箔有沒有走線離固定孔不到 0.2 mm。」或是「把 D:\\plans\\floor2.dxf 北牆上的門往東移 600 mm，提交之後和上一版比對，確認沒有動到其他東西。」

## 運作方式

```
AI 客戶端 ──MCP──▶ cad-eye（Python）──MCP──▶ cadcraft-cli mcp（無頭 CADCraft）
                     │ 視角狀態、座標尺、點選、          開啟 DXF/DWG、圖層狀態、
                     │ 高亮、小地圖、量測               算出指定範圍的 PNG
                     └─ ezdxf：精確的圖元資料，以及點選與高亮用的幾何
                        gerbonara：Gerber/Excellon → 分層 DXF

AI 客戶端 ──MCP──▶ cad-hand（Python）──MCP──▶ cadcraft-cli mcp（它自己的 CADCraft）
                     │ 把修改接進原檔、                  執行指令，存出修改前後
                     │ 保存版本紀錄                      的圖面
                     └─ ezdxf：獨立檢查寫出的檔案
```

兩個伺服器只共用 `src/cad_core`（CADCraft 用戶端、ezdxf 讀檔、比對、版本紀錄讀取和下面的配對），每個下載檔都帶著自己的一份。

### 兩個伺服器怎麼找到對方

- 每個執行中的伺服器都在使用者自己的資料夾裡占一個位置：Windows 是 `%LOCALAPPDATA%\cad-mcp\peers`，macOS 是 `~/Library/Caches/cad-mcp/peers`，Linux 是 `~/.cache/cad-mcp/peers`（只用每個 MCP 客戶端都會傳給伺服器的環境變數，所以在終端機執行的自我檢查也會找同一個地方）。這個位置是一個由作業系統鎖住的檔案，伺服器執行期間一直鎖著；伺服器結束（即使是當掉）時就會釋放，不會刪除任何檔案。旁邊是伺服器的名片：名稱、版本、支援的握手版本、讀得懂的版本紀錄格式、它的行程和 AI 客戶端，以及監聽埠和權杖。
- 監聽埠只接受 `127.0.0.1` 的連線，而且只回應帶著名片上權杖的訊息，只有同一個使用者讀得到這個權杖。Linux 和 macOS 上這個資料夾的權限是 `0700`。名片上記有所在的電腦，所以透過網路共用的家目錄不會讓不同電腦上的伺服器配對。
- 伺服器啟動時會向另一種伺服器中還在執行的那些打招呼（`hello`）；對方回 `welcome`，附上雙方都支援的最新握手版本，或回 `incompatible`，說明該更新哪一個。之後雙方就認得彼此。位置被釋放的伺服器，在下一次回應時就會被遺忘。
- 由同一個 AI 客戶端啟動的伺服器會標示 `same_client`；同時有好幾個在執行時，優先採用同一個客戶端的（兩個客戶端同時開著時，各自啟動自己的一組）。
- `CAD_MCP_PEERS` 可以指定其他資料夾，設為 `off` 則讓伺服器不參與配對。

### 檢視器

本節以下說明的是 cad-eye；cad-hand 的說明在[上面](#cad-hand建立和編輯圖面)。

- [CADCraft](https://github.com/storytold/cadcraft) 是畫面引擎，負責算圖、保存圖層狀態和讀取 DWG。即使是 20 萬個圖元的電路板，每張畫面也只要約 0.1 到 0.4 秒。
- [ezdxf](https://github.com/mozman/ezdxf) 讀取同一份 DXF。兩邊保留相同的 handle，所以點在哪個像素，都能精確對應到哪個圖元。DWG 會由 CADCraft 在快取資料夾另存一份 DXF 給 ezdxf 讀。
- Gerber 和鑽孔檔用 [gerbonara](https://gitlab.com/gerbolyze/gerbonara) 轉成實心的 DXF 幾何，每個 PCB 層對應一個 DXF 圖層（`F.Cu`、`B.Cu`、`In1.Cu`、`F.SilkS`、`Edge.Cuts`、`Drill.PTH`…）。防焊、鋼板和底層絲印預設隱藏。轉換結果會快取。
- CADCraft 沒有建模的圖元類型會改用替代圖形顯示：
  - AutoCAD Mechanical、Civil 3D 等應用程式的自訂物件（proxy entity）顯示它們的 proxy graphics，也就是沒裝該應用程式時 AutoCAD 自己顯示的替代圖形。
  - 弧長標註和大半徑標註顯示它們的標註圖形。
  - 平面構成的 ACIS 實體和網格（MESH）顯示線框。

  替代圖形的每個部分都能點選和量測，`drawn_for` 會指出原本的物件。其中有些物件 CADCraft 自己也畫得出來，但會畫成單一物件，用它自己的查詢在線上也找不到；這時由替代圖形取代它的畫法，不會重複畫兩次。仍然畫不出來的會在開圖時列在 `not_drawn`。
- 表格（`ACAD_TABLE`）可以點選和搜尋，`inspect` 會逐列回傳儲存格文字。
- 沒有圖元 handle 的舊 DXF（I-DEAS、CAM 軟體等 R12 輸出）會先由 CADCraft 另存一份，讓兩邊的圖元編號一致。handle 用小寫字母寫的檔案，會改用大寫讀取，和 CADCraft 回報的一致。
- AutoCAD R12 以前的 DWG 會被拒絕並說明原因：CADCraft 只讀 R13 以後的 DWG，這麼舊的檔案會被它讀成空圖。請先另存成 DXF 或較新的 DWG。
- 外部參考（xref）的檔案只要放在圖檔旁邊就會載入；找不到的會在開圖時列出。
- 在圖紙上點選視埠內部時，會依視埠的比例和旋轉換算到模型空間，所以 AI 拿到的是零件本身的圖元，`measure` 也會給出模型空間的距離。
- `compare` 依內容配對圖元，而不是依 handle，比的是類型、圖層、屬性和容差內的幾何。即使檔案被其他程式重存或匯出、handle 全部重新編號，仍然能逐一比對。
  - 配不到的圖元，如果 handle 相同、在別處有相同形狀（移動）或位置重疊（就地修改），會被配成「修改」。
  - 每一處修改都會說明差在哪裡：移動了多少，或新舊值（半徑、文字、屬性、圖塊定義）。
  - 圖紙空間配置也會比對；同一塊電路板的兩版 Gerber 會逐層比對。

### 畫面上沒有的東西

如果檢視器默默漏掉內容，AI 就容易答錯，例如回答「那裡沒有孔」。所以只要檔案中有東西沒顯示出來，狀態列、`open_drawing` 和 `check` 都會說明。報告開頭先給結論（完整、完整但含替代圖形、不完整），再列出具體發現：

- **畫不出來：** 依原因分組，附 handle，`inspect` 仍然可以讀。例如：proxy graphics 是空的自訂物件、有曲面的 ACIS 實體、無法解析的 ACIS 資料。
- **引擎讀不到：** 檔案裡有、但引擎完全讀不進來的圖元。DXF 會比對兩邊的 handle，指出是哪幾個；DWG 只能給數量。
- **缺少的檔案：** 找不到的外部參考，以及影像或參考底圖的檔案。
- **刻意隱藏的：** 關閉或凍結圖層上的圖元、設為不可見的圖元、在視埠中被凍結的圖層，以及其他配置裡畫得出來的內容。
- **檔案本身的問題：** 引擎稽核找到的問題（不會修改檔案），例如長度為 0 的線、缺少的圖層或圖塊；也會說明 DXF 是否經過修復才讀進來。
- **PCB：** 無法轉換的 Gerber 物件、沒被辨識成任何圖層的檔案，以及負片極性用近似方式畫出的位置。

有位置的問題會直接標在圖上。

### 和 CADCraft 內建 MCP 的差別

CADCraft 本身就有 MCP 伺服器，所以「多包一層到底多了什麼」是合理的問題。[docs/benchmark.md](docs/benchmark.md) 把同樣的工作在同樣的檔案上分別交給兩者，列出各自實際回傳的結果。這份對照由 `scripts/bench_native.py` 產生，包括：

- Gerber 電路板（CADCraft 開不了）。
- AutoCAD Mechanical 組立圖的圖紙（CADCraft 把視圖畫成單一物件，在其中一條線上查詢也找不到它；cad-eye 把同樣的視圖畫成 2,683 個可以個別點選的部分）。
- 弧長標註的數值，以及表格內的文字。
- 指出引擎讀不到的是哪個圖元（CADCraft 只給數量）。
- 在 1:2 視埠內點選和量測。
- 版本比對：CADCraft 內建的比對把每處修改都寫成「geometry」，handle 重新編號後，大部分修改會被當成「刪除 + 新增」。

兩邊回傳相同資料的項目也照實列出。

### 中日文字

runtime 內附 Noto Sans CJK，一個字型集就涵蓋繁體中文、港字（HKSCS）、簡體中文和日文。開圖時，伺服器會依圖面上的文字自動選擇字形地區（TC、HK、SC 或 JP）。也可以用 `screen_settings(cjk=...)` 或環境變數 `CAD_EYE_CJK` 指定。即使文字樣式指定了你電腦上沒有的字型（例如 SHX 大字體 `chineset.shx`、`mingliu.ttc`、`simsun.ttc` 等），還是能正常顯示，缺的字會由內附字型補上。

### 設定

| 環境變數 | 說明 |
|---|---|
| `CAD_EYE_CJK` | `tc`、`hk`、`sc` 或 `jp`：固定字形地區（會關閉自動判斷） |
| `CAD_EYE_CADCRAFT` | 改用指定的 `cadcraft-cli` 執行檔，不用內附的（兩個伺服器都適用） |
| `CAD_EYE_RUNTIME` | 改用 `./runtime` 以外的 runtime 資料夾（兩個伺服器都適用） |
| `CAD_EYE_CACHE` | Gerber/DWG 轉檔以及 cad-hand 工作檔的快取資料夾（預設為系統暫存資料夾） |
| `CAD_MCP_PEERS` | cad-eye 和 cad-hand 互相尋找的資料夾（兩者必須用同一個），設為 `off` 則讓伺服器不參與配對 |

## 限制

- cad-eye 刻意設計成唯讀，不會存檔。編輯由 cad-hand 負責。
- cad-hand 只寫 DXF：DWG 的修改會寫進同名的 DXF。它透過 CADCraft 的指令編輯，所以 CADCraft 做得到的它才做得到。CADCraft 自己把某個修改寫錯時，檢查會拒絕寫入。已知的兩種情況是清除（purge）仍在使用中的表格圖塊，以及複製多欄 MTEXT。
- cad-hand 每次提交都要讀檔好幾次：CADCraft 和 ezdxf 各讀一次結果，ezdxf 還要讀一次原檔。20 萬個圖元的圖（48 MB），一次提交約需 70 到 85 秒；一般的圖不到 1 秒。
- 圖紙上的視埠如果是俯視圖（正上方往下看）就可以點選；3D 視角的視埠會畫出來，但不能點選。框選和 `find` 只作用在圖紙本身的圖元，要找零件請切回 `Model`。如果模型空間沒有可畫的東西，開圖時會直接顯示第一個配置。
- `compare` 需要兩個版本使用同一個座標系統。完全相同的形狀（孔、焊墊）在一處被刪掉、另一處被加上時，會被回報成「移動」。不同 CAD 軟體寫出的檔案，對同一件事的寫法可能不同；如果某個「修改」看起來只是寫法差異，可以調高 `tolerance`，或看它列出的屬性。比對兩塊 20 萬個圖元的電路板約需 30 到 40 秒。
- proxy graphics 的內容由原應用程式決定：只有 3D 的物件（例如 AutoCAD Mechanical 的零件）沒有替代圖形，所以看不到。
- 有曲面的 ACIS 實體需要 3D 建模核心，所以不會畫出來；其他實體畫成俯視線框，隱藏線也會畫出來。
- DWG 透過 CADCraft 讀取，它還讀不了的物件會被略過（見其 [file-format parity](https://github.com/storytold/cadcraft/blob/main/docs/file-format-parity.md)）。`check` 會回報略過的數量，但 DWG 無法得知是哪幾個。
- Gerber 的「clear」（負片）極性，是在 `<圖層>.clear` 圖層上用接近背景的顏色畫出，不是真的挖空。
- 點選和高亮用的文字外框是估算的，中日文字會估得偏寬。
- 大型 Gerber 第一次開啟時要先轉檔，20 萬個圖元的電路板約需 20 秒；之後會用快取，幾秒內就能開啟。
- 非常大的圖，第一次 `click` 或 `inspect` 要等 ezdxf 讀完檔案（20 萬個圖元約 15 秒）。算圖不受影響。
- 已在 Windows x64 和 Linux x64 測試，macOS（Apple Silicon）也通過 CI 的測試。Windows ARM、Linux ARM 和 Intel Mac 版本已固定好下載來源，但還沒測試。

## 開發

```sh
runtime/python/python -I scripts/fetch_samples.py           # 下載範例 DXF/DWG/Gerber 到 samples/
runtime/python/python -I -m unittest discover -s tests      # 跑測試（Linux/macOS 用 runtime/python/bin/python3）
runtime/python/python -I scripts/try_tools.py scenario.json out/   # 像客戶端一樣驅動伺服器
```

`scenario.json` 是一串 `[工具名稱, {參數}]`。每個回傳的畫面都會存到 `out/`。

`scripts/build_release.py` 會在 `dist/` 建立兩個下載檔：`cad-eye-<版本>.zip`、`cad-hand-<版本>.zip` 和 `SHA256SUMS`。每個 zip 含 `src/cad_core`、該伺服器本身和執行檔、安裝器，以及去掉另一個伺服器專用套件的 `requirements.txt`。`tests/test_release.py` 會把兩個 zip 解壓縮到各自的資料夾並從那裡執行：在另一個伺服器的套件被封鎖的情況下，每個都必須能載入、通過自我檢查並正常運作，兩者也必須能配對成功。CI 還會在 Windows、Linux 和 macOS 上用各自的安裝器單獨安裝每個 zip。

`tests/test_samples.py` 會對下載的範例圖檔做固定檢查，包括：
- 機械圖
- 有表格和縮放視埠的圖紙
- 含 proxy 物件和外部參考的組立圖
- ACIS 實體
- 超過 20 萬個圖元的電路板和它的上一版

開圖和比對的耗時會寫到 `samples/regress-timings.json`，超過 10 秒的會標記出來。沒有下載範例時，這些檢查會跳過。`scripts/bench_native.py` 會重新產生 [docs/benchmark.md](docs/benchmark.md)（加上 `--large` 會一併比對電路板的兩個版本），`scripts/bench_write.py` 會重新產生 [docs/write-benchmark.md](docs/write-benchmark.md)（加上 `--large` 會加入一張產生的 20 萬圖元圖面）。

## 授權

MIT。第三方元件和它們的授權列在 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

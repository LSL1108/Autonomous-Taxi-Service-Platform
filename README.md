# 🚖 Autonomous Taxi Service Platform

這是一個基於 Python Flask 和 MySQL 建置的「自動駕駛計程車服務平台」。系統為三種不同的角色（乘客、車主、管理員）提供了專屬的介面與 API，支援錢包儲值、點數扣款、車輛即時狀態追蹤、行程預約以及退款審核機制。

## ✨ 主要功能 (Key Features)

### 🧑‍💻 乘客 (Riders)
* **帳號管理**：註冊與登入系統。
* **行程服務**：預約自駕計程車、查看行程歷史紀錄。
* **錢包與支付**：支援錢包儲值、使用點數支付車資。
* **客服服務**：針對有問題的行程提出退款申請。

### 🚗 車主 (Vehicle Owners)
* **車輛管理**：新增車輛、更新車牌、車輛型號。
* **即時追蹤**：更新與監控車輛即時位置（經緯度）、電池電量（SoC）與車輛狀態（可用、行程中、充電中、離線）。
* **營運數據**：查看所屬車輛的近期行程、乘客評價（Reviews）與平均星級。
* **帳務管理**：可代為提交退款申請與查詢款項狀態。

### 🛡️ 管理員 (Administrators)
* **數據儀表板**：檢視平台 KPI（總用戶數、總車主數、車輛數、總營收與退款金額）。
* **實體管理**：瀏覽與管理系統中的所有乘客（Users）、車主（Owners）、車輛（Vehicles）與行程（Trips）。
* **退款審核**：處理乘客或車主提出的退款請求（支援核准、拒絕、保留狀態）。

## 🛠️ 技術棧 (Tech Stack)

* **後端架構**：Python 3, Flask
* **資料庫**：MySQL (`flask_mysqldb`)
* **前端介面**：HTML5, CSS, JavaScript (各角色專屬 Dashboard)
* **安全與驗證**：Bcrypt (密碼雜湊), Session-based Authentication
* **外部 API**：Nominatim OpenStreetMap API (地理座標與地址轉換)

## 📁 專案架構 (Project Structure)

```text
.
├── app.py                   # 應用程式主程式碼 (Flask 路由、API、資料庫邏輯)
├── .env                     # 環境變數設定檔 (需自行建立)
├── templates/
│   ├── landing.html         # 網站首頁
│   ├── login.html           # 乘客登入頁面
│   ├── register.html        # 乘客註冊頁面
│   ├── dashboard.html       # 乘客主控台
│   ├── payment_methods.html # 乘客付款/錢包頁面
│   ├── reviews.html         # 乘客評價頁面
│   ├── owner_register.html  # 車主註冊頁面
│   ├── owner_dashboard.html # 車主主控台
│   ├── admin_login.html     # 管理員登入頁面
│   └── admin_dashboard.html # 管理員主控台
```

## 🚀 安裝與執行 (Installation & Setup)

1. **複製專案 (Clone the repository)**
   ```bash
   git clone https://github.com/yourusername/your-repo-name.git
   cd your-repo-name
   ```

2. **建立虛擬環境與安裝依賴套件**
   ```bash
   python -m venv venv
   source venv/bin/activate  # Windows 請使用 venv\Scripts\activate
   pip install flask flask-mysqldb python-dotenv bcrypt requests
   ```

3. **設定環境變數**
   在專案根目錄建立一個 `.env` 檔案，並填入以下資料庫與環境資訊：
   ```env
   FLASK_SECRET_KEY=your_super_secret_key
   MYSQL_HOST=localhost
   MYSQL_USER=root
   MYSQL_PASSWORD=your_mysql_password
   MYSQL_DB=autonomoustaxi
   WALLET_POINT_RATE=1
   ```

4. **初始化資料庫**
   請確保你的 MySQL 伺服器已啟動，並建立對應的 `autonomoustaxi` 資料庫與資料表（包含 Users, Owners, Vehicles, Trips, Wallets, WalletLedger, RefundRequests, Reviews 等）。

5. **啟動應用程式**
   ```bash
   python app.py
   ```
   伺服器預設會運行在 `http://127.0.0.1:5000/`。

## 🌐 API 路由規劃簡介

系統內建了完善的 RESTful API 提供前端 AJAX 呼叫：
* `/api/...`：乘客專用端點（如預約、付款、退款申請）。
* `/owner/api/...`：車主專屬端點（如車輛狀態更新、行程查詢）。
* `/admin/api/...`：管理員端點（如數據統計、退款審核操作）。

---
*Developed with Flask. 2026*

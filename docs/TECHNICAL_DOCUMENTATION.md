# Cloud Index Hub 全栈技术文档（v2.1.0）

> **文档范围**：记录 **Cloud Index Hub（多网盘/多账号只读元数据索引与重复分析桌面软件）** 从 0 到 1 的需求演进、技术选型、系统架构、各核心模块实现细节、Windows 安装包构建以及完整测试与缺陷复盘。  
> **当前版本**：`v2.1.0`（Windows x64 独立桌面安装包 + 嵌入式 OpenList v4.2.10）

---

## 目录

1. [项目背景与演进历程](#1-项目背景与演进历程)
2. [技术选型与权衡分析](#2-技术选型与权衡分析)
3. [系统架构设计](#3-系统架构设计)
4. [数据模型与 SQLite 引擎设计](#4-数据模型与-sqlite-引擎设计)
5. [核心模块详细实现](#5-核心模块详细实现)
6. [Windows 打包与便携安装方案](#6-windows-打包与便携安装方案)
7. [测试体系、压测与缺陷复盘](#7-测试体系压测与缺陷复盘)
8. [构建、运行与扩展指南](#8-构建运行与扩展指南)

---

## 1. 项目背景与演进历程

### 1.1 业务痛点与核心目标

个人用户通常同时拥有多个网盘平台（百度网盘、阿里云盘、夸克网盘等）及同一平台的多个账号（主号、工作号、归档号），面临三大高频痛点：

1. **检索割裂**：找一份资料需逐个切换网盘客户端和账号，无法跨平台、跨账号一键定位。
2. **重复冗余难排查**：同一大文件分散在多个账号中占用大量配额，但缺乏统一视图对比各副本的新旧时间与位置。
3. **存储结构不透明**：难以统计各账号容量分布、文件分类占比及 Top 大文件排行。

### 1.2 核心设计边界（Strict Read-Only）

为保证账号安全与极低风控风险，项目确立严格边界：

- **只读元数据索引**：仅采集文件名、路径、目录标记、字节大小、修改时间，**严禁**执行云端删除、移动、重命名或拉取文件内容计算哈希（MD5/SHA256）。
- **人工决策 + 一键直达**：重复对比与保留建议（`keep_latest` / `review_candidate`）仅作辅助提示，用户点击直达链接前往网盘/OpenList 核验后自行清理。
- **全数据便携本地化**：数据库、配置、日志、内嵌 OpenList 数据及 WebView2 缓存全部落在用户选定的安装目录内，不污染系统盘或注册表数据区。

### 1.3 版本演进路线

| 阶段 | 里程碑 | 关键升级 |
| :--- | :--- | :--- |
| **V1 原型构想** | 方案评审 | 确立“AList 网关 + SQLite 元数据索引 + FastAPI Web”核心思路。 |
| **V2 架构定稿** | 全栈实现 | 补齐 WAL 模式、`parent_path` 索引、`FTS5 trigram` 中文检索、`scan_queue` 断点续传队列、目录差量清理、跨进程文件锁、防 CSV 公式注入流式导出、零构建模块化前端。 |
| **v2.0 体验升级** | 桌面软件化 | 集成内嵌 OpenList v4.2.10；新增「资产分析」「定时自动重扫」「深浅色主题」；引入独立沙盒 WebView2 一键登录捕获（免复制 Token/Cookie，支持微信/QQ/手机验证码）。 |
| **v2.1.0 正式发布** | 打包与 QA 闭环 | 封装为 `pywebview + pystray` 原生 Windows 桌面应用（自定义安装路径、最小化到托盘、关闭确认弹窗、异步防死锁）；PyInstaller + Inno Setup 6 输出单文件安装向导；完成 34 项后端/压测用例与 6 项深度缺陷闭环修复。 |

---

## 2. 技术选型与权衡分析

| 架构层 | 最终选型 | 备选方案 | 选型理由 |
| :--- | :--- | :--- | :--- |
| **多网盘接入网关** | **OpenList v4.2.10**（兼容 AList v3 API） | 自研各网盘 SDK / Rclone | 百度、阿里、夸克等网盘鉴权与风控策略变化频繁；OpenList 提供统一 `/api/fs/list`、`/api/admin/storage/*` 与内置刷新令牌机制，单 Go 二进制免依赖易内嵌。 |
| **Web / API 服务** | **FastAPI + Uvicorn (单 Worker)** | Flask / Django / Node.js | 原生 `async/await` 与异步扫描器天然契合；Pydantic 强校验请求体；单进程 `--workers 1` 完美匹配 SQLite 写锁与内存状态（`_RUNNING_ACCOUNTS`、调度器、登录会话）。 |
| **HTTP 客户端** | **httpx (AsyncClient)** | aiohttp / requests | 统一异步连接池、精细超时控制、支持 `trust_env=False` 避免 Windows 系统代理劫持 `127.0.0.1`、支持 `MockTransport` 便于无网单元测试。 |
| **嵌入式数据库** | **SQLite 3 (WAL + FTS5 trigram)** | PostgreSQL / DuckDB / ES | 零运维单文件随安装目录便携迁移；`WAL` 模式支持读写并发；`FTS5 trigram` 原生支持中英文任意子串检索（3 字以上走倒排索引，1–2 字自动降级 `LIKE`）。 |
| **前端界面** | **原生 HTML5 + CSS 变量 + 模块化 Vanilla JS** | React / Vue + Vite | 零构建链路、免 Node 运行时、加载极快；`static/utils.js` 采用 UMD 封装，同时支持浏览器运行与 Node.js 直接单元测试；CSS 变量原生实现深/浅色无闪烁切换。 |
| **桌面容器与托盘** | **pywebview (Edge WebView2) + pystray + Pillow** | Electron / Tauri / PyQt | Windows 10/11 系统自带 Edge WebView2 运行时，无需打包 100MB+ Chromium；与 Python 后端同进程托管，打包后整包仅 ~63 MB（含 OpenList）。 |
| **打包与分发** | **PyInstaller (onedir) + Inno Setup 6 (LZMA2)** | PyInstaller onefile / NSIS | `onedir` 启动秒开且无临时目录解压残留；Inno Setup 6 原生提供现代化安装向导、自定义安装路径、目录写入授权（`Permissions: users-full`）与桌面快捷方式。 |

---

## 3. 系统架构设计

### 3.1 总体分层与进程拓扑

```mermaid
flowchart TB
    subgraph Desktop["Windows 原生桌面进程 (CloudIndexHub.exe)"]
        UI["Edge WebView2 主窗口<br/>(HTML5 + app.js + utils.js)"]
        Tray["pystray 系统托盘<br/>(显示主界面 / 设置 / 退出)"]
        API["内嵌 FastAPI + Uvicorn<br/>127.0.0.1:8000 (workers=1)"]
        Sched["AutoRescanScheduler<br/>(asyncio 定时增量重扫)"]
        Scan["ScanManager 扫描引擎<br/>(断点续传 / 抖动限流 / 文件锁)"]
        UI <-->|"HTTP JSON / JS-API 桥接"| API
        Tray -->|"异步线程控制显隐/路由/退出"| UI
        API --> Scan
        Sched --> Scan
    end

    subgraph SubProcs["受托管子进程"]
        OL["内嵌 OpenList 网关<br/>127.0.0.1:5244 (无黑框)"]
        Auth["独立隐私沙盒 WebView2<br/>(--auth-capture 子进程)"]
    end

    subgraph Storage["用户安装目录 (APP_DIR — 全便携隔离)"]
        DB[("data/index.sqlite3<br/>(WAL + FTS5)")]
        Cfg["accounts.json / .env<br/>data/scheduler.json"]
        OLData[("openlist/data/<br/>data.db & config.json")]
        WVCache["data/desktop_webview/<br/>WebView2 缓存"]
    end

    Cloud["上游网盘 API<br/>(百度 / 阿里 / 夸克 等)"]

    Scan <-->|"httpx (绕过系统代理)"| OL
    API -->|"一键挂载 / 自动发现"| OL
    API -.->|"按需拉起 / 临时 JSON 回收凭证"| Auth
    Auth <-->|"OAuth / Passport SSO / Cookie"| Cloud
    OL <-->|"官方开放 API / Cookie"| Cloud
    Scan <--> DB
    API <--> DB
    API <--> Cfg
    OL <--> OLData
    UI -.-> WVCache
```

### 3.2 便携路径与冻结资源分离架构

打包为 PyInstaller 独立程序后，只读静态资源与用户可写数据必须严格分离（实现于 `core/config.py`）：

- **`APP_DIR`（可写安装目录）**：冻结态取 `Path(sys.executable).resolve().parent`，开发态取仓库根目录。存放：
  - `.env`（网关凭证与扫描参数）
  - `accounts.json`（账号配置清单）
  - `data/index.sqlite3`（SQLite 数据库及 `-wal`/`-shm`）
  - `data/scheduler.json`（定时重扫策略与上次运行摘要）
  - `data/.scan_<tag>.lock`（账号级跨进程文件锁）
  - `data/desktop_webview/`（通过 `WEBVIEW2_USER_DATA_FOLDER` 强制锁定的 WebView2 缓存）
  - `logs/indexer.log`（运行日志）
  - `openlist/openlist.exe` 与 `openlist/data/`（内嵌网关二进制及挂载存储库）
- **`RESOURCE_DIR`（只读内置资源目录）**：冻结态取 `sys._MEIPASS`（即 `_internal/`），开发态取仓库根目录。存放 `templates/`、`static/`、`assets/`、`.env.example`。

### 3.3 项目代码目录结构

```text
cloud-index-hub/
├── core/
│   ├── config.py           # 路径分离、环境变量/JSON读写、路径与时间标准化、分类字典、CSV防注入
│   ├── db.py               # SQLite 建表、FTS5 触发器、目录树/检索/重复/存储分析查询、流式 CSV
│   ├── alist_client.py     # OpenList 异步客户端、Single-flight JWT 刷新、错误分类、自动发现与建挂载
│   ├── scanner.py          # 断点续传扫描状态机、跨进程文件锁、完整目录差量清理、平台串行限流
│   ├── scheduler.py        # 轻量 asyncio 定时自动重扫调度器（interval / daily / weekly）
│   └── auth_capture.py     # 独立隐私沙盒 WebView2 登录窗口（免复制 OAuth Token / Cookie 捕获）
├── templates/
│   └── index.html          # 六大视图骨架、一键添加网盘弹窗、关闭确认弹窗、防闪烁主题引导
├── static/
│   ├── app.css             # CSS 变量双主题设计系统（浅色/深色）、响应式布局、图表样式
│   ├── utils.js            # UMD 纯工具库（浏览器 + Node 复用：保留建议、CSV、类型徽标、Hash 路由）
│   └── app.js              # 前端状态机与六大视图交互逻辑（2,340 行）
├── assets/
│   ├── app.ico             # Windows 应用与安装程序图标
│   └── app.png             # 系统托盘 RGBA 图标
├── packaging/
│   ├── CloudIndexHub.spec  # PyInstaller onedir 打包配置（含 pywebview/pythonnet/clr_loader hooks）
│   ├── CloudIndexHub.iss   # Inno Setup 6 安装向导脚本（UTF-8 BOM 中文消息）
│   └── build_installer.ps1 # 一键构建脚本
├── tests/
│   ├── test_api.py         # 20 项 API、向导、多账号隔离、分析、调度测试
│   ├── test_scanner.py     # 4 项扫描器、防误删、锁与冷却测试
│   ├── test_qa_edge_cases.py # 10 项空库、对抗检索、分页回滚、2万行压测、桌面状态机测试
│   └── test_utils.js       # Node.js 前端纯函数单元测试
├── server.py               # FastAPI 服务入口与 25+ REST API 路由
├── desktop_app.py          # Windows 原生桌面主程序（自举、托管 OpenList/Uvicorn、托盘、关闭拦截）
├── indexer.py              # CLI 命令行扫描入口（支持 --account / --path / --mode / --force-refresh）
├── seed_demo.py            # 演示数据生成脚本（用于无真实网盘时预览全部视图）
└── requirements.txt        # Python 依赖声明
```

---

## 4. 数据模型与 SQLite 引擎设计

### 4.1 连接级 Pragma 调优

每次打开连接（`core/db.py: connect_db`）统一启用：

```sql
PRAGMA journal_mode = WAL;     -- 读写并发，扫描写入不阻塞前端浏览与搜索
PRAGMA synchronous = NORMAL;   -- 兼顾断电安全与批量提交吞吐
PRAGMA busy_timeout = 5000;    -- 短暂写竞争自动等待 5 秒，避免立即 SQLITE_BUSY
PRAGMA temp_store = MEMORY;    -- 排序与聚合临时表常驻内存
```

### 4.2 核心表结构与索引设计

```mermaid
erDiagram
    files_index {
        INTEGER id PK
        TEXT platform
        TEXT account_tag
        TEXT file_name
        TEXT parent_path
        TEXT full_path UK
        INTEGER is_dir
        INTEGER size
        TEXT modified_at
        TEXT indexed_at
    }
    files_fts {
        INTEGER rowid FK
        TEXT file_name
        TEXT full_path
    }
    scan_queue {
        INTEGER id PK
        TEXT account_tag
        TEXT dir_path
        TEXT status
        INTEGER retries
        REAL next_retry_at
        TEXT last_error
        TEXT updated_at
    }
    account_state {
        TEXT account_tag PK
        REAL cooldown_until
        TEXT health_status
        TEXT last_error
    }
    scan_jobs {
        TEXT account_tag PK
        TEXT status
        TEXT mode
        TEXT target_path
        TEXT started_at
        TEXT finished_at
        INTEGER scanned_dirs
        TEXT last_message
    }
    files_index ||--|| files_fts : "AFTER INSERT/UPDATE/DELETE Triggers"
    account_state ||--o{ scan_queue : "account_tag"
    account_state ||--|| scan_jobs : "account_tag"
```

#### 关键索引与设计考量

1. **目录树覆盖索引 `idx_files_tree(account_tag, parent_path, is_dir DESC, file_name ASC)`**：
   - 目录浏览页按 `(account_tag, parent_path)` 精确匹配并直接有序返回“文件夹优先 + 名称升序”，无需回表排序，十万级文件下毫秒响应。
2. **重复文件聚合索引 `idx_files_dup(is_dir, file_name, size)`**：
   - 加速 `WHERE is_dir = 0 AND size >= ? GROUP BY file_name, size HAVING ...` 分组统计。
3. **外部内容全文索引 `files_fts`（`tokenize='trigram'`）**：
   - 使用 `content='files_index', content_rowid='id'` 避免双份冗余存储，通过 `AFTER INSERT / DELETE / UPDATE` 三个触发器自动保持强一致。
4. **崩溃恢复机制（`recover_stale_tasks`）**：
   - 无论进程因强杀还是断电中断，重启时自动将 `scan_queue.status = 'running'` 重置回 `'pending'`，并将 `scan_jobs.status = 'running'` 标记为 `'interrupted'`，实现天然断点续传。

---

## 5. 核心模块详细实现

### 5.1 配置与规范化模块（`core/config.py`）

- **路径规范化（`normalize_path`）**：统一使用 `/` 分隔符、折叠多余斜杠、去除末尾 `/`（根目录 `/` 除外），但**严格保留合法文件名中的首尾空格**（仅清理 `\r`/`\n`），防止带空格云端文件的跳转链接失配。
- **多格式时间标准化（`normalize_modified_at`）**：兼容 Unix 秒/毫秒时间戳（数值与纯数字字符串）、空格分隔日期、带时区 ISO-8601，统一归一化为 UTC `YYYY-MM-DDTHH:MM:SSZ`，确保跨平台副本新旧排序准确。
- **7 大文件分类映射（`FILE_CATEGORY_META`）**：覆盖 `video`、`image`、`audio`、`document`、`archive`、`code_app`、`other`；`extract_extension` 要求点号前存在有效主文件名（`dot_idx > 0`），确保 `.pdf`/`.gitignore` 等点文件前后端分类完全一致。
- **原子文件持久化**：`save_accounts_config` 与 `update_env_file` 均采用“写 `.tmp` 临时文件 → `Path.replace()` 原子替换”，同时 `update_env_file` 保留 `.env` 中原有注释和无关配置项。
- **CSV 公式注入防护（`sanitize_csv_cell`）**：对以 `=`、`+`、`-`、`@`（含前导空格后）或 `\t`/`\r` 开头的单元格前置单引号 `'`，阻断 Excel/WPS 表格公式执行风险。

### 5.2 存储查询与分析引擎（`core/db.py`）

- **双模式中文检索（`build_fts_query` + `search_files`）**：
  - 所有分词长度 `>= 3` 时：将每个词双引号转义后拼装为 `FTS5 MATCH` 查询，并按 `bm25(files_fts)` 相关度排序；若遭遇极端语法异常（`sqlite3.OperationalError`）自动无感降级到 `LIKE`。
  - 含 1–2 字短词（如 `"简历"`、`"AI"`）时：Trigram 无法建索引，自动切换为转义通配符后的 `LIKE ... ESCAPE '\'`，彻底解决中文短词查不到的问题。
- **重复对比与保留建议（`get_duplicates` + `annotate_copies_with_retention`）**：
  - 支持 `scope=cross_account`（跨账号重复，默认）与 `scope=all`（含同账号多路径重复），支持过滤 `.DS_Store`、`Thumbs.db`、`desktop.ini`、`.gitkeep` 等噪声文件。
  - **SQLite 变量上限防护**：详情回查将 `(file_name, size)` 条件按每批 **100 组**分块查询，即使 `limit=500` 也远低于 SQLite 的绑定参数上限（999）。
  - **保留建议算法**：对同组副本的 `modified_at` 去重降序排名；最新时间（含并列）标为 `age_rank=1, retention_hint='keep_latest'`，较旧副本标为 `review_candidate`，缺失时间标为 `unknown`。
- **流式 CSV 导出（`iter_duplicates_csv`）**：带 UTF-8 BOM（`\ufeff`）避免 Windows Excel 中文乱码，按批（每次 200 组）生成器流式输出，内存占用恒定。
- **资产存储分析（`get_storage_analytics`）**：单次聚合输出总文件数/总容量、按文件分类占比、按账号容量分布、Top 12 扩展名排行、以及支持按分类下钻的 Top N 最大文件榜。

### 5.3 OpenList/AList 异步客户端（`core/alist_client.py`）

- **绕过 Windows 本地代理**：当 `base_url` 主机为 `127.0.0.1` / `localhost` / `::1` 时自动设置 `httpx.AsyncClient(trust_env=False)`，根治系统代理拦截本地网关返回 `502 Bad Gateway` 的常见环境故障。
- **Single-Flight JWT 刷新（`_ensure_token`）**：使用 `asyncio.Lock` 串行化 `/api/auth/login` 刷新；当并发请求遇到 401 时仅发起一次重新登录并自动重试一次原请求。
- **软错误四分类（`classify_alist_error`）**：OpenList 常返回 HTTP 200 但 JSON 体内 `code != 200`。客户端按状态码与中英文关键词精确划分为：
  1. `AListTokenExpiredError`（401 JWT 过期，触发自动重登）
  2. `AListRateLimitError`（429 / 风控 / 频繁 / QPS，触发指数冷却）
  3. `AListNotFoundError`（404 / object not found，触发已删子树清理）
  4. `AListAuthError`（OAuth / refresh_token / cookie 失效，标记账号需人工重授权）
- **双路径自动发现挂载点（`discover_mounts`）**：优先调用 `/api/admin/storage/list` 获取精确驱动类型与备注；若使用只读账号无权访问管理接口，自动降级为列举根目录 `/` 一级目录并智能推断平台。
- **一键创建并校验挂载（`create_storage` + `build_storage_addition`）**：针对百度（`BaiduNetdisk` + OpenList 在线续期 API）、阿里（`AliyundriveOpen`）、夸克（`Quark` + Cookie）自动组装标准驱动参数，创建后回查状态确认 `status == "work"`，若失败自动删除残留无效存储。

### 5.4 断点续传扫描引擎（`core/scanner.py`）

- **跨进程账号级文件锁（`AccountFileLock`）**：Windows 使用 `msvcrt.locking(LK_NBLCK)`、POSIX 使用 `fcntl.flock(LOCK_EX | LOCK_NB)`，防止 CLI（`indexer.py`）与 Web 后台同时扫描同一账号导致双写冲突。采用 `"a+b"` 模式并定位文件尾判断空文件，保证锁文件体积恒定 1 字节不膨胀。
- **分页完整性与防误删保障（`_fetch_all_pages` + 事务提交）**：
  - 只有当一个目录的**全部页**（核对 `total` 与累计拉取量，且带 10,000 页防死循环上限）全部成功拉取且未被取消时，才进入单事务执行 `upsert_directory_entries` → `purge_missing_children`（移除远端已删文件及其子树）→ 子目录入队 → 标记当前目录 `done`。
  - 若中途第 2 页失败、限流或被用户取消，事务不提交，**绝对保留旧索引不误删**。
- **平台分组串行与抖动限流（`scan_all_accounts`）**：
  - 不同网盘平台之间并发执行；**同一平台多个账号自动串行并插入随机抖动延迟**（`SCAN_MIN_DELAY` ~ `SCAN_MAX_DELAY`），显著降低同平台风控概率。
  - 遇到 `AListRateLimitError` 时计算指数退避冷却时间 `max(cooldown_seconds, min(3600, 2^(retries+1) * 15))`，写入 `account_state.cooldown_until` 并优雅暂停该账号。
- **深度与排除路径控制**：支持每账号配置 `max_depth`（默认 12/16，上限 64）与 `exclude_paths`，采用精确前缀边界匹配（`norm == ex_norm or norm.startswith(ex_norm + "/")`），避免 `/baidu/rec` 误伤 `/baidu/record`。

### 5.5 定时自动增量重扫调度器（`core/scheduler.py`）

- **三种调度模式**：`interval`（每 1–168 小时）、`daily`（每日 `HH:MM`）、`weekly`（每周指定星期几 `HH:MM`），可选指定账号子集及是否强制绕过 OpenList 缓存（`force_refresh`）。
- **跨事件循环安全**：在 FastAPI `lifespan` 启动时于当前运行 loop 内新鲜创建 `asyncio.Event`，配置热更新通过 `loop.call_soon_threadsafe(ev.set)` 即时唤醒重算下次触发时间，无需重启服务。
- **自愈容错**：若 `data/scheduler.json` 损坏或字段越界，`normalize_scheduler_config` 自动裁剪并回退安全默认值；支持「立即执行一次」且内置防并发重入锁（`is_running_batch`）。

### 5.6 独立隐私沙盒一键登录捕获（`core/auth_capture.py`）

为彻底消除用户手动打开授权网页、复制粘贴长串 Refresh Token / Cookie 及填参数的繁琐步骤，设计了短生命周期子进程捕获机制：

1. **彻底的账号沙盒隔离**：每次点击「添加网盘账号」时由 `server.py` 拉起独立子进程，并以 `webview.start(..., gui="edgechromium", private_mode=True)` 启动全新隐私模式 WebView2，连续登录同一网盘 5 个账号也绝不串号。
2. **OpenList 会话无缝桥接（零中间页闪烁）**：
   - 窗口启动时对百度/阿里设置 `hidden=True`，后台静默访问 `api.oplist.org` 写入 `driver_txt` 与 `server_use=true` 会话 Cookie，并通过同源 `fetch(..., credentials="include")` 获取官方 OAuth 链接，避免直接裸调 API 出现 `{"text": "No Cookies"}`。
   - 一旦跳转到网盘官方登录域名才调用 `window.show()`；授权回跳至 `oplist.org` 域名瞬间立刻 `window.hide()`，并在后台从 URL 查询参数或 DOM（`OPLIST_DOM_TOKEN_JS`）中提取 `refresh_token`，用户全程看不到任何中间参数页或 Token 页面闪烁。
   - 严格通过 `is_oplist_host(url)` 检查主机名而非整段 URL 字符串，防止 OAuth 链接中 `redirect_uri=https://api.oplist.org/...` 参数引起误判死循环。
3. **百度网盘微信/QQ/手机号扫码增强（Passport SSO 桥接）**：
   - 百度原生 `openapi.baidu.com` 授权页仅显示老式账密框；本模块先从 OpenList 解析出最终 `baidu_oauth_url` 缓存起来，优先导航至现代版百度通行证 `passport.baidu.com/v2/?login&tpl=netdisk`（支持百度 App 扫码、微信扫码、QQ 扫码/账密、手机验证码）。
   - 注入 `STAY_IN_WEBVIEW_JS` 拦截 `window.open` 与 `<a target="_blank">`，强制 QQ/微信第三方登录页留在 WebView2 窗口内完成，不逃逸到系统默认浏览器。
   - 一旦检测到 `BDUSS` / `BDUSS_BFESS` / `STOKEN` 会话 Cookie 或进入 `pan.baidu.com/disk/`，自动平滑跳转至缓存的 `baidu_oauth_url` 完成一键授权，授权后自动捕获 `refresh_token` 并关闭窗口。
4. **夸克网盘 Cookie 自动提取**：打开 `pan.quark.cn`，监听登录完成信号（`QUARK_LOGGED_IN_JS`），通过 `window.get_cookies()` 读取包含 `__pus` 与 `__puus`/`b-user-id` 等关键鉴权字段的完整 Cookie 串返回。

### 5.7 FastAPI 服务层与 REST API 全览（`server.py`）

应用内置可选鉴权依赖 `_verify_optional_auth`（支持环境变量配置 Basic Auth 或 Bearer Token，默认本机免登），提供 25 个 REST API：

| 分组 | 方法与路径 | 核心职责 |
| :--- | :--- | :--- |
| **基础** | `GET /`、`GET /api/health` | 返回前端 SPA 页面与健康检查 |
| **浏览与检索** | `GET /api/accounts` | 账号全景统计、冷却倒计时、任务状态 |
| | `GET /api/tree` | 按 `account_tag + path` 分页查询目录树 |
| | `GET /api/search` | FTS5 / LIKE 跨盘全局与号内检索（支持平台/账号/类型/分类/路径前缀过滤） |
| | `GET /api/analytics` | 存储资产分析（分类占比、账号占比、Top 扩展名、大文件榜） |
| **重复与导出** | `GET /api/duplicates` | 跨账号/全量重复文件分组及保留建议 |
| | `GET /api/duplicates/export.csv` | 防公式注入 UTF-8 BOM 流式 CSV 导出 |
| **扫描控制** | `POST /api/accounts/{tag}/rescan` | 触发全量或指定子目录增量重扫（409 防重入 + 根路径越界校验） |
| | `POST /api/accounts/{tag}/cancel` | 优雅中止进行中的账号扫描 |
| | `GET /api/scan-status` | 前端轮询的实时扫描进度与运行账号集合 |
| **一键向导** | `POST /api/wizard/start-auth` | 自动分配不冲突的 `tag`/`display_name`/`root_path` 并启动沙盒登录子进程 |
| | `GET /api/wizard/status/{session_id}` | 查询登录/挂载/启动扫描状态机进度 |
| | `POST /api/wizard/cancel/{session_id}` | 取消并终止登录子进程 |
| | `POST /api/wizard/mount-manual` | 备用手动粘贴 Token/Cookie 一键挂载并扫描 |
| **网关与账号设置** | `GET / PUT /api/settings/gateway` | 读取/热更新 OpenList 地址与凭据（持久化至 `.env`） |
| | `POST /api/settings/gateway/test` | 测试连通性与凭据有效性（兼容 0 挂载新库） |
| | `POST /api/settings/alist/discover` | 从 OpenList 自动发现已有挂载点并标记是否已导入 |
| | `GET / POST /api/settings/accounts` | 列出/新增或修改账号配置（热更新 `accounts.json`） |
| | `POST /api/settings/accounts/import` | 批量导入自动发现的挂载点 |
| | `DELETE /api/settings/accounts/{tag}` | 删除账号配置（可选同步清空本地索引 `purge_data` 与删除 OpenList 挂载 `delete_storage`） |
| **定时重扫** | `GET / PUT /api/settings/scheduler` | 读取/热更新定时自动重扫策略 |
| | `POST /api/settings/scheduler/run-now` | 立即触发一次批量重扫 |

### 5.8 零构建模块化前端（`templates/index.html`、`static/*`）

- **六大功能视图**：`账号全景 (overview)`、`目录浏览 (browse)`、`关键词搜索 (search)`、`资产分析 (analytics)`、`重复对比 (duplicates)`、`网关与账号 (settings)`。
- **URL Hash 状态同步**：`parseHashState` / `serializeHashState` 将当前视图、选中账号、目录路径、搜索条件同步到 Hash，支持刷新恢复与托盘直达 `#settings`。
- **浅色/深色双主题**：`<head>` 内联同步脚本在首帧渲染前读取 `localStorage.hub_theme` 或 `prefers-color-scheme` 写入 `data-theme`，彻底消除白屏闪烁；支持顶栏一键切换。
- **无阻塞实时状态轮询**：存在活跃扫描任务时自动缩短轮询周期刷新进度胶囊，任务结束后自动刷新全景和当前视图。
- **桌面关闭确认模态框**：注册全局 `window.__hubShowClosePrompt()`，响应点击窗口 `X` 弹出适配深浅色主题的 3 选项弹窗（最小化到托盘 / 直接退出 / 取消），通过 `window.pywebview.api` 与原生壳异步通信。

### 5.9 Windows 原生桌面壳与系统托盘（`desktop_app.py`）

1. **冻结态多用途入口分发**：打包后只有一个 `CloudIndexHub.exe`，文件最顶部拦截 `--auth-capture` 参数直接转入 `core.auth_capture.main()`，不加载主窗口与 FastAPI，实现冻结环境下的干净子进程拉起。
2. **Win32 命名互斥量单实例保护**：通过 `CreateMutexW("Local\\CloudIndexHubDesktopMutex")` 阻止用户重复双开导致 8000/5244 端口冲突，并友好提示从右下角托盘恢复主界面。
3. **首次启动全自动自举（`_bootstrap_install_dir`）**：
   - 在新安装目录首次运行时自动创建 `data/`、`logs/`、`accounts.json`。
   - 检测 `openlist/data/data.db` 不存在时，随机生成强密码并通过 `OPENLIST_ADMIN_PASSWORD` 静默执行 `openlist.exe admin` 初始化，将监听地址锁定为 `127.0.0.1`（禁止局域网裸奔），并自动将匹配凭据写入 `APP_DIR/.env`，做到**真正开箱即用**。
4. **静默内嵌服务托管与优雅退出**：以 `CREATE_NO_WINDOW` 拉起内嵌 OpenList，守护线程内嵌运行 Uvicorn；主窗口销毁退出时按序停止托盘、通知 Uvicorn 退出、终止 OpenList 子进程并释放互斥量句柄。
5. **WebView2 防死锁异步交互架构（关键修复）**：
   - **根因**：WinForms `FormClosing` 回调和 `pywebview` JS-API RPC 回调均运行在与 WebView2 消息泵耦合的线程中，若在回调内同步执行 `win.evaluate_js()` 或 `win.hide()`，会导致 UI 消息泵互等卡死。
   - **解法**：
     - `on_window_closing` 立即返回 `False` 拦截关闭，并在独立后台线程中异步执行 `evaluate_js` 打开前端确认框（若页面尚未加载则回退 Win32 原生 `MessageBoxW`）。
     - JS-API 的 `minimize_to_tray` / `quit_app` 通过 `threading.Timer(0.05, ...)` 先返回 `True` 让前端 Promise 立即完成，50ms 后在独立线程安全隐藏或销毁窗口。
     - `pystray` 托盘右键菜单（「显示主界面」「设置」「退出」）全部派发到独立守护线程执行，丝滑无卡顿。

---

## 6. Windows 打包与便携安装方案

### 6.1 两阶段构建流水线

1. **阶段一：PyInstaller 打包独立程序**（`packaging/CloudIndexHub.spec`）
   - 使用 `collect_all("webview") + collect_all("pythonnet") + collect_all("clr_loader")` 完整收集 WebView2 Loader DLL（`WebView2Loader.dll`、`Microsoft.Web.WebView2.WinForms.dll`）与 .NET 桥接组件。
   - 显式声明 `uvicorn` 动态协议/循环模块、`pystray._win32` 与 `core.*` 全部隐藏导入；排除 `pytest` 减小体积；`console=False` 无黑框运行；绑定 `assets/app.ico`。
   - 产物：`dist/CloudIndexHub/CloudIndexHub.exe`（9.79 MB）+ `_internal/` 运行时。
2. **阶段二：Inno Setup 6 编译标准安装包**（`packaging/CloudIndexHub.iss`）
   - 脚本以 **UTF-8 BOM** 保存，保证向导中文提示无乱码。
   - `DisableDirPage=no` + `PrivilegesRequired=lowest`：默认用户态安装无需管理员提权，并允许自由选择任意安装目录（如 `D:\Tools\CloudIndexHub`）。
   - `[Dirs]` 显式为 `{app}\data`、`{app}\logs`、`{app}\openlist`、`{app}\openlist\data` 赋予 `Permissions: users-full`，即便用户选装到受限目录也能稳定写入数据库与缓存。
   - `[Files]` 一并打入 `dist/CloudIndexHub/*` 与 `openlist/openlist.exe`，LZMA2 固实压缩后最终安装包体积 **63.28 MB**。

### 6.2 用户安装后目录结构（全数据内聚）

```text
<用户选定的安装目录>/
├── CloudIndexHub.exe          # 桌面主程序（双击启动）
├── _internal/                 # Python 3.12 运行时、静态前端资源与 WebView2 依赖
├── openlist/
│   ├── openlist.exe           # 内嵌 OpenList v4.2.10
│   └── data/                  # OpenList 挂载配置与数据库（首次启动自动生成）
├── data/
│   ├── index.sqlite3          # 本地多网盘元数据索引库（WAL + FTS5）
│   ├── scheduler.json         # 定时重扫配置
│   └── desktop_webview/       # Edge WebView2 用户缓存与 Cookie
├── logs/
│   └── indexer.log            # 运行日志
├── .env                       # 自动生成的本机网关凭据与扫描配置
└── accounts.json              # 已添加网盘账号列表
```

---

## 7. 测试体系、压测与缺陷复盘

### 7.1 自动化测试矩阵

项目构建了涵盖单元测试、集成测试、对抗性安全测试、大规模性能压测及冻结成品冒烟测试的完整 QA 体系，全部测试无需连接真实外网网盘（通过 `httpx.MockTransport` 与临时 SQLite 隔离运行）：

| 测试套件 | 用例数 | 覆盖重点 | 结果 |
| :--- | :---: | :--- | :---: |
| `tests/test_api.py` | 20 | 全部 REST API 契约、可选鉴权、路径越界拦截、账号配置热更新、自动发现、一键向导与失败回滚、**同平台多账号隔离（独立 Token/错误/重复检测）**、资产分析、定时重扫 | **20 / 20 通过** |
| `tests/test_scanner.py` | 4 | 递归建索引、远端删除后差量清理、目录扫描失败保留旧数据不误删、跨进程文件锁防重入、429 限流退避冷却 | **4 / 4 通过** |
| `tests/test_qa_edge_cases.py` | 10 | 空库/零账号全接口容错；**19 组对抗性 FTS5 注入/特殊字符**（`"""`、`***`、`((()))`、`AND OR NOT NEAR`、`file_name:foo`、`%`、`_`、`C++`、`\x00` 等）；点文件与首尾空格文件名；多页目录扫描与第 2 页失败回滚；404 子树清理与根目录 `/` 清理；`exclude_paths` 兄弟目录防误排；**20,000 行 + 550 组跨盘重复压测（`limit=500`）**；损坏 `scheduler.json` 恢复；桌面便携自举与托盘/关闭弹窗状态机 | **10 / 10 通过**（总计 34 项 pytest 耗时 **4.97s**） |
| `tests/test_utils.js` + `node --check` | 1 套件 + 2 语法检查 | 前端 `HubUtils` 全部工具函数（HTML 转义、保留建议、CSV 防公式注入、文件分类徽标、面包屑、Hash 路由）与 `app.js`/`utils.js` 语法校验 | **全部通过** |
| 冻结 EXE 冒烟测试 | 1 | 直接拉起打包后的 `dist/CloudIndexHub/CloudIndexHub.exe --auth-capture --platform invalid_test ...`，验证冻结入口分发与参数校验（返回退出码 `2`） | **通过** |

### 7.2 QA 深度测试发现并闭环修复的 6 个典型缺陷

| 编号 | 严重级别 | 涉及模块 | 缺陷根因 | 修复方案与回归验证 |
| :---: | :---: | :--- | :--- | :--- |
| **BUG-01** | **严重**（数据丢失风险） | `core/scanner.py` | `_fetch_all_pages` 只要单页返回条数 `< per_page` 即提前中止翻页而未核对 `total`；上游返回短首页时会漏扫后续页，继而触发 `purge_missing_children` 误删索引。 | 改为以 `total` 为终止基准（仅当空批、达到 `total`、或 `total==0` 且短页时结束，并设 10,000 页保护上限）；新增 3 页扫描与第 2 页失败回滚用例验证。 |
| **BUG-02** | 中等（资源泄漏） | `core/scanner.py` | `AccountFileLock.acquire()` 以 `"a+"` 打开并 `seek(0)` 后判断 `tell() == 0`（恒真），每次扫描均向锁文件追加 1 字节导致持续膨胀。 | 改为 `"a+b"` + `seek(0, os.SEEK_END)` 判断真实长度，空文件仅写 1 字节占位；新增连续扫描锁文件体积断言。 |
| **BUG-03** | 中等（链接 404） | `core/db.py`、`core/config.py` | 入库与路径标准化直接 `.strip()`，导致真实网盘中含首尾空格的文件名被篡改，生成的 `alist_url` 与远端不匹配。 | 仅剔除 `\r`/`\n` 并过滤纯空白名称，完整保留合法文件名的首尾空格。 |
| **BUG-04** | 中等（清理失效） | `core/db.py` | `purge_subtree(conn, tag, "/")` 构造 `LIKE '//%'`，对根目录级清理实际删除 0 条记录。 | 显式分支处理 `norm_dir == "/"`，精确删除该账号全部记录。 |
| **BUG-05** | 低-中（统计偏差） | `core/config.py`、`core/db.py` | 后端把无主文件名的 `.pdf` 归为 `document`，而前端 `utils.js` 归为 `other`，导致图表统计与徽标不一致。 | 后端统一要求 `dot_idx > 0` 且 SQL 排除 `LOWER(col) = '.ext'`，与前端严格对齐。 |
| **BUG-06** | 中等（大图崩溃 & 路径冲突） | `core/db.py`、`server.py` | `get_duplicates` 在 `limit=500` 时单条 SQL 拼装超 1,000 个参数，可能触发 SQLite 变量上限；向导自动分配路径未校验 `existing_roots`。 | 详情回查改为 100 组/批分块执行（通过 20,000 行 + 550 组压测）；`_allocate_account_identity` 新增挂载根路径冲突检测。 |

*(注：在桌面软件化迭代阶段还同步根治了本地代理 `502`、OpenList 首次无 `admin`、0 挂载报错、跨 EventLoop 调度异常、OAuth 回调死循环/弹窗外跳、以及 WebView2 最小化托盘死锁等问题。)*

---

## 8. 构建、运行与扩展指南

### 8.1 本地开发与测试命令（PowerShell）

```powershell
# 1. 进入项目并激活虚拟环境
Set-Location d:\vscode_code\personal_diy\cloud-index-hub
.\.venv\Scripts\Activate.ps1

# 2. 运行全部自动化测试（后端 + 边界/压测 + 前端工具）
.\.venv\Scripts\python.exe -m pytest -v
node tests\test_utils.js
node --check static\app.js; node --check static\utils.js

# 3. 写入模拟数据并直接体验 Web 服务（可选）
.\.venv\Scripts\python.exe seed_demo.py
.\.venv\Scripts\uvicorn.exe server:app --host 127.0.0.1 --port 8000 --workers 1

# 4. 启动原生桌面版（开发态）
.\.venv\Scripts\python.exe desktop_app.py

# 5. CLI 手动扫描示例
.\.venv\Scripts\python.exe indexer.py --account baidu_1 --mode rescan --force-refresh
```

### 8.2 重新打包 Windows 安装包

```powershell
# 方式一：运行一键构建脚本
.\packaging\build_installer.ps1

# 方式二：分步执行
.\.venv\Scripts\pyinstaller.exe --noconfirm --clean packaging\CloudIndexHub.spec
& "C:\Users\26064\AppData\Local\Programs\Inno Setup 6\ISCC.exe" "packaging\CloudIndexHub.iss"
# 输出产物：release\CloudIndexHub-Setup-v2.1.0.exe
```

### 8.3 扩展支持新网盘平台的标准步骤

如需在一键向导中接入新网盘（如 OneDrive、123 云盘、UC 网盘等），仅需改动 4 处：

1. **`core/alist_client.py`**：在 `build_storage_addition()` 中新增该平台对应的 OpenList 驱动名与 `addition` JSON 模板。
2. **`core/auth_capture.py`**：在 `PLATFORM_AUTH_META` 中注册入口 URL 与捕获策略（OAuth 回调或登录态 Cookie 提取），并在 `argparse` 的 `choices` 中加入平台标识。
3. **`server.py`**：在 `_allocate_account_identity()` 的允许平台列表与中文名映射中补充该平台。
4. **`templates/index.html`**：在一键添加弹窗的平台卡片区新增选项按钮，并在 `tests/test_api.py` 中补充对应回归测试。

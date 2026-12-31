# Cloud Index Hub — 多网盘/多账号元数据索引与浏览系统

基于 AList + FastAPI + SQLite（WAL + `parent_path` 索引 + FTS5 `trigram`）+ 零构建原生前端的多网盘元数据索引、检索与重复文件分析系统。

## 快速开始

### 1. 准备虚拟环境与依赖
```bash
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# Linux / macOS
# source .venv/bin/activate

pip install -r requirements.txt
```

### 2. 配置环境与账号
1. 复制 `.env.example` 为 `.env`，填写 AList 地址与只读账号凭据。
2. 编辑 `accounts.json`，将 `root_path` 对应到 AList 中各网盘的挂载路径。

### 3. 首次建库（CLI）
```bash
# 全量扫描所有启用账号（同平台串行错峰）
python indexer.py

# 仅扫描单个账号或指定子目录（穿透 AList 缓存）
python indexer.py --account baidu_main --path /baidu_main/工作 --force-refresh
```

### 4. 软件桌面版启动（推荐，零黑框、内置一键扫码添加网盘）
- **无黑框桌面软件启动**：双击 `CloudIndexHub.vbs`（或右键发送到桌面快捷方式）
  - 自动在后台静默拉起内置 OpenList 引擎与后端服务，弹出原生 Windows 桌面窗口；关闭窗口时自动清理全部后台进程。
  - 在软件内点击 **「+ 添加网盘账号」** 即可弹出独立隐私窗口扫码登录百度/阿里/夸克网盘，自动抓取凭证、自动挂载验证并启动扫描。
- **调试启动（带终端日志）**：双击 `CloudIndexHub.bat`
- **浏览器模式一键启动 / 停止**：双击 `start-all.bat` / `stop-all.bat`

### 5. 手动启动 Web 服务（单 Worker）
```bash
uvicorn server:app --host 127.0.0.1 --port 8000 --workers 1
```

### 6. 运行测试
```bash
pytest -q
```

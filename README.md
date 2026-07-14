# Blackcat Scraper

面向黑猫投诉公开页面的低频、可恢复采集器。当前配置以 iPhone 16 系列为例，URL 发现与详情抓取彼此独立；SQLite 是唯一运行状态库，JSONL 是稳定的数据交换格式。

采集器不做业务清洗或分类。详情写入前会脱敏手机号、订单号和设备标识，不保存 Cookie、Token、账号信息、未脱敏 HTML 或截图。

本项目基于 [Wpandios/HeimaoData](https://github.com/Wpandios/HeimaoData) 改造；原项目未随仓库提供许可证，因此保留来源说明，不对原有代码重新授权。

## 安装与配置

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config\blackcat-scraper.example.json config\blackcat-scraper.local.json
Copy-Item config\browser_profiles.example.json config\browser_profiles.local.json
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

在两个独立 Edge profile 中手工登录后，将认证快照路径填入本地配置。认证文件只保存在用户 AppData，不进入仓库。

验证默认登录快照：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py login-check --headed
```

## URL 发现

单账号发现指定关键词：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py discover --keyword "iPhone 16" --page-budget 30 --headed
```

双账号分别领取不同关键词并运行到全部完成：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py dual-discover `
  --profiles blackcat-control,blackcat2-control `
  --min-interval 8 `
  --until-complete `
  --headed
```

一个关键词同一时间只归属一个账号。每确认一页便写入投诉 ID、URL、命中关键词和页面检查点；进程重启后从检查点安全重放，投诉 ID 全局去重。

## 详情抓取

单账号最多成功写入 100 条：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py fetch --limit 100 --headed
```

双账号合计最多成功写入 1000 条：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py dual-fetch `
  --profiles blackcat-control,blackcat2-control `
  --limit 1000 `
  --min-interval 6 `
  --headed
```

`--limit` 是一次命令中所有 worker 合计的成功写入上限。每个 worker 每次只原子领取一个 URL；抓取成功后先提交 SQLite，再立即追加并 fsync 统一 JSONL。启动和安全停止时会从 SQLite 重建 JSONL，因此中断不会造成缺行或重复。

`resume --limit N` 可继续未完成的搜索进度并抓取最多 N 条详情。遇登录跳转、验证码、结构失配或连续失败时，所有 worker 一并停止，不绕过访问控制。

## 输出与恢复

默认输出目录为 `data/iphone16_after_sales/`：

- `collection_state.sqlite3`：URL、任务状态、检查点、错误和运行审计。
- `iphone16_urls.jsonl` / `iphone16_urls.manifest.json`：全局去重 URL 与命中词。
- `iphone16_details.jsonl` / `iphone16_details.manifest.json`：完整脱敏详情。
- `collector.log`：不含正文和认证信息的运行日志。

手工重建两个稳定导出文件：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py export
```

保留 URL 和搜索进度、清空全部详情并重新排队：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py reset-raw --confirm
```

真实数据、SQLite、本地配置、认证快照和日志均由 `.gitignore` 排除。版本变化见 [CHANGELOG.md](CHANGELOG.md)。

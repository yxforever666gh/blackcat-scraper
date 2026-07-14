# Blackcat Scraper

一个低频、可恢复的黑猫投诉公开页面采集器，当前配置用于采集 iPhone 16 系列相关投诉。采集器遵循页面正常交互流程，不调用或重建站点的内部签名 API。

本项目基于 [Wpandios/HeimaoData](https://github.com/Wpandios/HeimaoData) 改造；原项目未随仓库提供许可证，因此保留来源说明，不对原有代码重新授权。

## 安装与本机配置

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config\blackcat-scraper.example.json config\blackcat-scraper.local.json
Copy-Item config\browser_profiles.example.json config\browser_profiles.local.json
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

编辑两个 `.local.json` 文件，填入本机 Playwright 登录状态文件与浏览器 Profile 路径。它们以及采集数据均被 `.gitignore` 排除，不能提交到仓库。

## 运行

先检查登录状态：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py login-check
```

发现候选投诉并抓取详情：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py discover --keyword "iPhone 16" --page-budget 3 --headed
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py fetch --limit 100 --headed
```

持续采集与安全恢复：

```powershell
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py resume --limit 100 --headed
.\.venv\Scripts\python.exe scripts\blackcat_scraper.py export-raw
```

## 数据与边界

- 运行状态和导出数据保存在 `data/iphone16_after_sales/`，不会提交到 Git。
- 公开详情在入库和落盘前会脱敏手机号、订单号和设备标识。
- 遇到登录跳转、验证码、页面结构变化或连续失败时，采集器会安全停止；不会绕过访问控制。
- 同一站点的请求并发始终为 1，请遵守站点规则并仅采集允许访问的公开信息。

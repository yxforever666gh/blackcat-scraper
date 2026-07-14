# Changelog

## v1.1 — 2026-07-14

- 移除详情批次分配、编号文件和相关 CLI。
- 新增单条原子领取与流式 JSONL 持久化，成功一条立即写入一条。
- 新增 `dual-fetch --limit N`，限制两个账号合计的成功写入数。
- 输出文件固定为 `iphone16_urls.jsonl` 和 `iphone16_details.jsonl`，支持从 SQLite 自动校准和重建。
- 完善双账号停止策略、崩溃恢复、测试和运行文档。

## v1.0 — 2026-07-14

- 支持黑猫公开搜索页 URL 发现、详情抓取、SQLite 状态和脱敏 JSONL。
- 支持独立 Edge 认证快照、双账号关键词发现、断点恢复和全局投诉 ID 去重。

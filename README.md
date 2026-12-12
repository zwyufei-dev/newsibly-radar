# Newsibly Radar

大鱼新闻雷达的自动采集程序。Newsibly 仍然是唯一新闻入口；本程序负责抓取、原文发布时间识别、历史去重、24 小时归档和运行健康记录。

## 数据文件

- `newsibly_latest50.json`：最近抓取到的 50 条新闻快照。
- `newsibly_archive24h.json`：媒体原文发布时间在滚动 24 小时内的新闻；无法确认发布时间的条目单独放入 `uncertain_items`。
- `newsibly_seen_index.json`：所有来源新闻元数据保留 20 天，用于近期去重；到期记录从当前索引中清除。
- `newsibly_health.json`：最近一次尝试、成功时间、数量、分页停止原因及错误信息。

以上四个运行数据文件由 GitHub Release `newsibly-data-latest` 保存并滚动覆盖，不再作为每轮抓取的 Git 提交。采集器恢复状态时从 Release 下载资产；新闻雷达读取时则使用 GitHub Releases API 中的 UTF-8 文本镜像，避免读取工具无法下载二进制 Release 资产的问题：

- 24 小时归档 API：`https://api.github.com/repos/zwyufei-dev/newsibly-radar/releases/tags/newsibly-data-latest`（解析返回 JSON 的 `body` 字段，即完整归档 JSON）
- 最近 50 条辅助 API：`https://api.github.com/repos/zwyufei-dev/newsibly-radar/releases/tags/newsibly-latest50-readable`（解析返回 JSON 的 `body` 字段，即完整 latest50 JSON）
- 24 小时归档下载资产：`https://github.com/zwyufei-dev/newsibly-radar/releases/download/newsibly-data-latest/newsibly_archive24h.json`
- 最近 50 条下载资产：`https://github.com/zwyufei-dev/newsibly-radar/releases/download/newsibly-data-latest/newsibly_latest50.json`
- 去重索引：`https://github.com/zwyufei-dev/newsibly-radar/releases/download/newsibly-data-latest/newsibly_seen_index.json`
- 运行状态：`https://github.com/zwyufei-dev/newsibly-radar/releases/download/newsibly-data-latest/newsibly_health.json`
- The Press 正文仅保留 5 天；正文过期后清除正文内容，标题、链接、发布时间和作者等元数据仍按 20 天规则保留。

## 运行

```bash
python -m pip install playwright beautifulsoup4 lxml
python -m playwright install chromium
python newsibly_reader.py --limit 1000 --max-scroll-rounds 120 --stagnant-rounds 6 --retries 3
```

## 测试

```bash
python -m unittest discover -s tests -v
```

## 自动运行

GitHub Actions 每 6 小时 UTC 运行一次，保留手动运行入口，并通过 concurrency 避免并行抓取。采集器代码、工作流或测试变更也会触发验证运行；数据文件提交不会触发二次抓取。

GitHub 的 schedule 属于尽力调度，任何 cron 都不能保证平台永不漏跑。健康文件用于识别最近一次运行状态；如需真正的漏跑告警，还需要独立于 GitHub Actions 的外部监控。

## 时间语义与限制

`published_at_utc` 来自媒体原文页面的发布时间元数据（优先使用 `datePublished`、`article:published_time` 等原始发布日期字段），是 24 小时归档的唯一时间依据。 `first_seen_at_utc` 和 `last_seen_at_utc` 仅表示采集器观察时间，不得用于判断新闻是否属于过去 24 小时。无法从原文提取可靠发布时间的条目进入 `uncertain_items`，不进入正式 24 小时新闻列表。

采集器失败时保留上一轮 latest、archive 和 history 数据，只更新 health 错误记录。滚动抓取通过页面滚动和连续无新增轮数判断结束；如果达到抓取上限，会在健康记录中标注停止原因，不把它伪装成已完整翻页。

## 仓库维护

Python 字节码、测试缓存、虚拟环境和本地临时文件均由 `.gitignore` 排除，不应提交到仓库。运行数据从固定 GitHub Release 下载；采集器每轮先恢复上一份快照，再更新并覆盖 Release 资产。首次迁移运行会从旧版 `main` JSON 文件引导初始化。

## 大鱼交通视频雷达（独立模块）

交通视频发现与 Newsibly 新闻采集完全独立，不改变现有新闻入口、频率或数据文件。

- 程序：`traffic_radar.py`
- 工作流：`.github/workflows/traffic-radar.yml`
- 频率：每 6 小时一次，另支持手动运行
- 数据：`traffic_latest.json`、`traffic_archive24h.json`、`traffic_seen_index.json`、`traffic_health.json`
- 当前来源：Google News RSS 公开检索索引，按新西兰、澳大利亚及交通视频关键词组合搜索
- 当前阶段：素材发现与候选筛选；不下载视频，不绕过登录，不虚构播放量、点赞量或授权状态
- 注意：RSS 发布时间仅代表检索索引所给出的原文发布时间；Google News 可能返回媒体报道而非原始视频。正式选题前需打开链接核验视频画面、事件地点和转载许可。

手动运行：GitHub → Actions → Traffic Video Radar → Run workflow。

测试：`python -m unittest discover -s tests -p 'test_traffic_radar.py' -v`


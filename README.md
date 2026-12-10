# Newsibly Radar

大鱼新闻雷达的自动采集程序。Newsibly 仍然是唯一新闻入口；本程序负责抓取、原文发布时间识别、历史去重、24 小时归档和运行健康记录。

## 数据文件

- `newsibly_latest50.json`：最近抓取到的 50 条新闻快照。
- `newsibly_archive24h.json`：媒体原文发布时间在滚动 24 小时内的新闻；无法确认发布时间的近期条目单独放入 `uncertain_items`，不会用首次发现时间代替原文发布时间。
- `newsibly_seen_index.json`：365 天历史去重索引，防止旧新闻在离开 24 小时归档后再次被识别为新新闻。
- `newsibly_health.json`：最近一次尝试、成功时间、数量、分页停止原因及错误信息。

## 运行

```bash
python -m pip install playwright beautifulsoup4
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

`published_at_utc` 来自媒体原文页面的发布时间元数据（优先使用 `datePublished`、`article:published_time` 等原始发布日期字段），是 24 小时归档的唯一时间依据。`first_seen_at_utc` 和 `last_seen_at_utc` 仅表示采集器观察时间，不得用于判断新闻是否属于过去 24 小时。每次运行都会为新抓取新闻提取原文发布时间，并回溯检查最近 48 小时内尚未确认发布时间的历史新闻；已经确认的记录和超过 48 小时的未知记录不会重复回查。无法从原文提取可靠发布时间的条目继续进入 `uncertain_items`，不进入正式 24 小时新闻列表。健康文件记录回溯检查、补齐和剩余未知数量。

采集器失败时保留上一轮 latest、archive 和 history 数据，只更新 health 错误记录。滚动抓取通过页面滚动和连续无新增轮数判断结束；如果达到抓取上限，会在健康记录中标注停止原因，不把它伪装成已完整翻页。

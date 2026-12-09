# Newsibly Radar

大鱼新闻雷达的自动采集程序。Newsibly 仍然是唯一新闻入口；本程序负责抓取、首次发现时间、历史去重、24 小时归档和运行健康记录。

## 数据文件

- `newsibly_latest50.json`：最近抓取到的 50 条新闻快照。
- `newsibly_archive24h.json`：首次被采集器发现时间在滚动 24 小时内的全部新闻。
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

GitHub Actions 每小时 UTC 第 37 分钟运行一次，保留手动运行入口，并通过 concurrency 避免并行抓取。采集器代码、工作流或测试变更也会触发验证运行；数据文件提交不会触发二次抓取。

GitHub 的 schedule 属于尽力调度，任何 cron 都不能保证平台永不漏跑。健康文件用于识别最近一次运行状态；如需真正的漏跑告警，还需要独立于 GitHub Actions 的外部监控。

## 时间语义与限制

`first_seen_at_utc` 是本采集器第一次在 Newsibly 页面观察到该链接的时间，不等同于媒体原文的发布时间。迁移时优先保留旧归档中已有的首次发现时间；旧 latest 快照中没有首次发现时间的链接，以该快照抓取时间作为保守起点，避免把迁移前已经存在的全部新闻重新算作新新闻。

采集器失败时保留上一轮 latest、archive 和 history 数据，只更新 health 错误记录。滚动抓取通过页面滚动和连续无新增轮数判断结束；如果达到抓取上限，会在健康记录中标注停止原因，不把它伪装成已完整翻页。

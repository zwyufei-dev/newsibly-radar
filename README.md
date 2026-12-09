# Newsibly Radar

大鱼新闻雷达的自动采集程序。Newsibly 仍然是唯一新闻入口；本程序负责抓取、标题去重、首次发现时间记录、24 小时归档和运行健康记录。

## 数据文件

- `newsibly_latest50.json`：最近抓取到的 50 条新闻快照。
- `newsibly_archive24h.json`：首次抓取入库时间在滚动 24 小时内的新闻；无法确认首次入库时间的历史条目单独放入 `uncertain_items`。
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

## 标题去重与时间语义

新闻标题是唯一去重依据，不使用网址或网页发布时间判断是否为同一条新闻。程序会对标题做大小写、空格和标点标准化，并使用标题相似度比较；相似度达到 0.90 即合并为同一条新闻。合并时保留最早一次抓取入库时间，并保存标题变体，后续再次抓到相同或高度相似标题不会刷新首次入库时间，也不会重复入库。

`first_seen_at_utc` 是新闻第一次被雷达抓取并入库的时间，也是滚动 24 小时归档的唯一时间依据。`published_at_utc` 不参与去重和归档筛选。相同或高度相似的标题，即使网址不同、网页发布时间不同，也只算一条新闻。标题差异明显的新闻分别入库。

采集器失败时保留上一轮 latest、archive 和 history 数据，只更新 health 错误记录。滚动抓取通过页面滚动和连续无新增轮数判断结束；如果达到抓取上限，会在健康记录中标注停止原因，不把它伪装成已完整翻页。

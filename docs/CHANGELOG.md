<!--
维护规则：
- 本文件遵循 Keep a Changelog 1.1.0 与 Semantic Versioning 2.0.0。
- [未发布] 在最上面；已发布版本按新到旧排列，必须带日期（YYYY-MM-DD）。
- 只记录用户可见的改动，分组为 Added / Changed / Deprecated / Removed / Fixed / Security，只显示非空分组。
- 发布时：把 [未发布] 改为“[X.Y.Z] - 日期”，再在最上面新建空的 [未发布]，并补版本对比链接。
- 因严重 bug 撤下的版本标 [YANKED]，不要删掉条目。
- 版本号不带 v，git tag 带 v；compare 链接里的版本号与实际 tag 名逐字一致。
- 本仓库此前没有 changelog，从本条开始记录；首个版本发布时再补 compare 链接。
-->

# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/lang/zh-CN/).

## [未发布]

### Added

- 双击缩略图查看的大图会缓存到 `data/thumbs/`，再次查看（包括重启程序后）直接从本地读取，不用每次重新下载。
- 选中商品右键「查看价格走势…」：价格折线与成交量柱叠在同一张图，左轴价格、右轴笔数；绿色本机最低价，粉色官方均价折线，蓝色官方成交量柱，灰色为官方尚未公布时的本机推算；同一天有官方数据就以官方为准，可切换 30/90/全部范围。
- 表格新增「价格走势」列，每行点「查看」即可打开该商品的价格走势窗口。
- 走势图鼠标悬停时显示吸附到当天的竖虚线，并在鼠标旁弹出日期、最低价、成交量与均价的明细提示。
- 走势图新增一条绿色横向虚线，标出缓存里「史低价」列记录的本机历次最低价，切换 30/90/全部范围时保持不变。
- 总表「链接」列里的「打开」改成蓝色，跟「价格走势」列里的「查看」一样看得出可点；两列位置互换，「价格走势」在前、「链接」在后。
- 历史数据单独存进 `data/history.db`，不随清单同步、不被清缓存带走；走势窗口内可清除单件或全部历史（需确认）。

### Changed

- 表头「近30天均价」改成「30日均价」，列宽从 90 调到 80；「近期趋势」改成「价格走势」，列宽保持 70（四个字需要 70px 才放得下）。

### Fixed

- 预期价一列的货币符号改用半角 `¥`，去掉了它跟数字之间看着像空格的空隙。

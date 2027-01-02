# 更新 README 与 GitHub 仓库描述

## 背景 / 目标

Alpha 已完成 PostgreSQL 16 全量存储迁移、百倍性能提速、180 日打板与情绪周期数据丰富度扩展、`LoopSupervisor` 稳定性加固，以及 React 19 + TradingView Lightweight Charts 暗色金融终端重构，并彻底移除了 Kronos 模块。但当前仓库 [README.md](../../README.md) 仍引用 2026-06 旧版界面截图（含已废弃的 `07-predict.png`），部分统计数字与章节排版落后于代码现状，且 GitHub 仓库 `Shadowell/Alpha` 的 Description 与 Topics 仍残留 `Kronos` / `kronos`。

本计划目标：
1. 将已通过 V2 视觉审计的 React 19 金融终端高清截图压缩优化（1440×900 PNG）并替换至 `docs/screenshots/`。
2. 全面精修 `README.md`，保持中英文门面、性能基准、架构数字、截图展示与当前代码 100% 一致，清零 `kronos` 残留并理顺末尾章节顺序。
3. 通过 `gh repo edit` 更新 GitHub 仓库 Description 与 Topics，移除 `kronos` 并补齐核心技术栈标签。
4. 完成本地文档校验与轻量守卫测试后，提交并推送至 `origin/main`（不部署远程 `tokyo` 服务器）。

## 任务分解（checklist）

- [x] 创建本计划文件 `.cursor/plans/20270102-20_更新README与GitHub仓库描述.plan.md`
- [x] 删除旧版 `docs/screenshots/*.png`，使用 Pillow `LANCZOS` 将 9 张 V2 2880×1800 截图缩放优化为 1440×900 PNG 写入 `docs/screenshots/`
- [x] 精修 `README.md`：更新标题/双语 Slogan/徽章/Hero 图、中英文简介、15 领域 Router 数字、全部工作区截图路径、整合末尾打板研究层章节、修正 E2E 描述并清零 `kronos`
- [x] 更新 GitHub 仓库 `Shadowell/Alpha` Description 与 Topics（移除 `kronos`，添加 `postgresql`、`react`、`typescript`、`tradingview`、`lightweight-charts`）并回查确认
- [x] 校验 `kronos` 零匹配、本地图片与文档链接完整性、无孤儿截图，运行轻量守卫 pytest 与本地 `/api/health` 检查
- [x] 仅暂存计划文件、`README.md`、`docs/screenshots/` 并提交推送至 `origin/main`

## 验收标准

1. `docs/screenshots/` 仅保留 9 张新版 1440×900 PNG 截图，且全部被 `README.md` 引用、无旧版残余或孤儿文件。
2. `grep -in "kronos" README.md` 返回 0 匹配。
3. `README.md` 中所有本地相对链接与图片路径均有效；架构图准确标注 `111 条路由，15 领域 Router`、`1 条 /ws/realtime`、`20 个 MCP 工具`、`Python 3.11+`。
4. `gh repo view Shadowell/Alpha` 显示最新 Description（无 `Kronos`）与 14 个规范 Topics（无 `kronos`）。
5. 轻量守卫测试通过、`git status` 无未预期改动、commit 已推送至 `origin/main`，且未触发或操作远程 `tokyo` 服务器。

## 风险与回滚

- **风险**：高分辨率 PNG 直接入库会导致仓库体积膨胀。
  - **缓解**：使用 Pillow `Image.Resampling.LANCZOS` 缩放为 `1440×900` 并开启 `optimize=True`。
- **风险**：误触远程部署或误提交 `.env`。
  - **缓解**：已确认仓库 Actions 均为 `disabled_manually`；`git add` 显式指定目标路径，不执行 `git add .`。
- **回滚**：如文档或截图有误，可通过 `git revert <commit>` 回退并重新 `gh repo edit` 恢复元数据。

## 关键决策记录

1. **保留 `scripts/migrate_sqlite_to_pg.py` 历史迁移文档**：该脚本仍在仓库中，属于合法的历史升级说明；仅清零 `kronos` 并确保当前架构描述为 PostgreSQL 16 + React 19。
2. **Hero 图与第 1 节避免重复贴图**：`01-market.png` 作为顶部 Hero 展示，第 1 节「市场总览与情绪雷达」用导语承接，保持 README 阅读节奏紧凑。
3. **移除旧版 `04-notice.png` 截图引用**：公告选股子视图未保留独立 V2 精选截图，保持清晰文字说明，避免新旧视觉风格混搭。

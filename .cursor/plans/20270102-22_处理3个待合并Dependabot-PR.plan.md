# 实施计划：处理 3 个待合并 Dependabot PR（#73、#70、#63）与依赖兼容收尾

## 背景 / 目标

当前仓库 `Shadowell/Alpha` 存在 3 个 Open 状态的 Dependabot PR：

1. **[PR #63](https://github.com/Shadowell/Alpha/pull/63)**：`build(deps): update torch requirement from >=2.14.1 to >=2.15.0`
   - 状态为 `CONFLICTING` / `DIRTY`，仅修改已删除的 `requirements-kronos.txt`。Kronos 模块与该文件此前已彻底移除，当前 `requirements*.txt` 不再含 `torch`。
2. **[PR #70](https://github.com/Shadowell/Alpha/pull/70)**：`build(deps-dev): bump @playwright/test from 1.65.0 to 1.66.1 in /tests/e2e`
   - 状态为 `MERGEABLE` / `CLEAN`，仅更新 `tests/e2e/package.json` 与 `tests/e2e/package-lock.json`（+13/-13）。
3. **[PR #73](https://github.com/Shadowell/Alpha/pull/73)**：`build(deps): bump the python-minor-patch group across 1 directory with 13 updates`
   - 状态为 `MERGEABLE` / `CLEAN`，更新 `requirements-base.txt`（10 项）、`requirements-ci.txt`（2 项）、`requirements-mcp.txt`（1 项）。
   - 预检发现两处必须同步收尾的兼容点：
     - `numpy==2.6.0` 要求 `Python>=3.12`（`akshare==1.21.3` 要求 `>=3.11.5`），而 `.github/workflows/{tests,e2e,model-tests}.yml`、`pyproject.toml` 与 `README.md` 仍标为 `Python 3.11`（`Dockerfile` 已为 `python:3.12-slim`），需统一对齐至 `Python 3.12`。
     - `app/mcp_server.py` 仍使用 `mcp 1.x` 的 `from mcp.server.fastmcp import FastMCP`，在 `mcp==2.4.1` 下会抛出 `ModuleNotFoundError`（v2 重命名为 `from mcp.server.mcpserver import MCPServer`），需改为双版本兼容导入。

目标：安全清理 3 个 Open PR，完成本地 `main` 同步与上述两处兼容收尾，并通过依赖解析、静态检查、导入测试、守卫单测与本机服务健康检查；全程不触碰或部署远程 `tokyo` 服务器。

## 任务分解（checklist）

- [x] 关闭 PR #63 并删除远端分支（附上简短自然的原因说明）。
- [x] 按仓库既有 `--merge` 策略合并 PR #70 与 PR #73 并删除对应远端分支。
- [x] 拉取最新 `origin/main` 并清理已删除远端分支引用，确认 Open PR 清零。
- [x] 对齐 Python 3.12 基准配置（`.github/workflows/tests.yml`、`e2e.yml`、`model-tests.yml`、`pyproject.toml`、`README.md`）。
- [x] 修复 `app/mcp_server.py` 对 `mcp 2.x`（`MCPServer`）与 `mcp 1.x`（`FastMCP`）的双版本兼容导入。
- [x] 执行本地验证：`uv pip compile`（Python 3.12 / 3.14）、`ruff==0.17.8` 检查与格式检查、`mypy==2.5.0`、`mcp==2.4.1` 与本地 `mcp` 实测导入、`pytest` 守卫与依赖测试、本机 `http://127.0.0.1:18890/api/health`。
- [x] 提交收尾改动并推送至 `origin/main`，确认工作区洁净且与远端一致。

## 验收标准

- `gh pr list --state open` 返回空（0 个 Open PR）。
- Python `3.12` 与 `3.14` 下 `requirements.txt` + `requirements-ci.txt` 均可通过 `uv pip compile` 无冲突解析。
- `ruff==0.17.8` 检查与 12 文件格式检查全绿，`mypy==2.5.0` 9 文件全绿。
- `app/mcp_server.py` 在 `mcp==2.4.1` 与本机既有 `mcp` 环境下均可正常导入。
- `tests/test_dependency_profiles.py`、`tests/test_secret_hygiene.py`、`tests/test_hermes_removed.py` 全部通过。
- 本机运行服务 `http://127.0.0.1:18890/api/health` 返回健康状态，未被破坏。
- 未对远程 `tokyo` 服务器执行任何操作，GitHub Actions workflows 保持原有禁用状态。

## 风险与回滚

- **风险**：本次不修改本机全局 Python 环境包版本，降低对线上本地运行进程的影响；若 `mcp 2.x` 的 `MCPServer` 在构造参数或装饰器行为上与 `FastMCP` 存在差异，则需回退重新评估。
- **回滚**：PR #70 与 PR #73 均为独立的 merge commit，若后续出现异常，可在 `main` 上执行 `git revert -m 1 <merge-commit>` 回滚对应合并，或回滚本次兼容收尾 commit。

## 关键决策记录

1. **PR #63 直接关闭**：其唯一变更文件 `requirements-kronos.txt` 随 Kronos 模块已从 `main` 移除，无保留意义。
2. **PR #70 / #73 采用 `--merge` 合并**：与历史已合并 Dependabot PR（#59、#60）风格保持一致。
3. **Python 基准升级至 3.12**：因 `numpy==2.6.0` 要求 `Python>=3.12`，且 `Dockerfile` 已是 `python:3.12-slim`，同步更新 CI workflow、`pyproject.toml` 与 `README.md` 消除版本不一致。
4. **`app/mcp_server.py` 双版本兼容**：优先导入 `mcp.server.mcpserver.MCPServer`，`ImportError` 时回退 `mcp.server.fastmcp.FastMCP`，确保在 `mcp 2.4.1` 和本机现有 `mcp 1.x` 环境下都能正常运行。

## 变更说明 / Description

<!-- 请描述这个 PR 做了什么 / Describe what this PR does -->

## 需求与边界 / Scope

<!-- 对照 docs/zh/architecture.md#boundaries 或 docs/en/architecture.md#boundaries，按需填写。 -->
- 场景与可观察结果 / Use case and observable outcome
- 保持不变的边界、宿主策略 / Unchanged behaviour and host policy
- 失败或取消如何回收、对应测试 / Cleanup on failure or cancellation and regression tests
- 若改动热路径，记录基线、命令与结果 / For hot paths, include baseline, command and results

## 变更类型 / Type of change

- [ ] 🐛 Bug 修复 / Bug fix
- [ ] ✨ 新功能 / New feature
- [ ] 📝 文档 / Documentation
- [ ] ♻️ 重构 / Refactor
- [ ] 🧪 测试 / Tests
- [ ] 🔧 配置/工具 / Chore

## 检查清单 / Checklist

- [ ] `uv run ruff check src/ tests/ benchmarks/` 通过 / passes
- [ ] `uv run ruff format --check src/ tests/ benchmarks/` 通过 / passes
- [ ] `uv run mypy` 通过 / passes
- [ ] 已添加/更新测试 / Tests added or updated
- [ ] `uv run pytest` 全部通过 / All tests pass
- [ ] 文档已更新（如需要）/ Documentation updated (if needed)

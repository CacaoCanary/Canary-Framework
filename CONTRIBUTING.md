# Contributing / 贡献指南

感谢你对 Canary Framework 的关注！欢迎贡献代码、文档、测试或提出 bug。
Thank you for your interest in Canary Framework! Contributions of code, docs, tests, and
bug reports are all welcome.

提问请到 [Discussions · Q&A](https://github.com/CacaoCanary/Canary-Framework/discussions/categories/q-a)；
新 API 或行为变化请先到 [Discussions · Ideas](https://github.com/CacaoCanary/Canary-Framework/discussions/categories/ideas)
讨论，再写代码（见 [项目治理](https://github.com/CacaoCanary/Canary-Framework/blob/main/.github/GOVERNANCE.md)）。
Ask questions in Discussions · Q&A. Propose new APIs or behaviour changes in Discussions · Ideas
before writing code (see [Governance](https://github.com/CacaoCanary/Canary-Framework/blob/main/.github/GOVERNANCE.md)).

## 需求边界 / Scope

先对照 [Context、Client 与 Runtime 的设计边界](https://cacaocanary.github.io/Canary-Framework/zh/architecture/#boundaries)。
在 PR 中写清使用场景、可观察的验收结果和留给宿主的决定。变更资源归属或退出顺序时，补充失败和取消路径的回归测试。

Check the [design boundaries](https://cacaocanary.github.io/Canary-Framework/architecture/#boundaries).
Describe the use case, observable acceptance criteria and decisions left to the host in the PR.
Cover failure and cancellation when ownership or shutdown order changes.

## 环境搭建 / Development setup

```bash
git clone https://github.com/CacaoCanary/Canary-Framework.git
cd Canary-Framework
uv sync --all-extras
uv run pre-commit install
```

只开发和测试代码可用 `uv sync --extra dev`。构建文档时再加 `--extra docs`。
Use `uv sync --extra dev` for code and tests. Add `--extra docs` to build the documentation.

## 开发流程 / Workflow

1. Fork 本仓库，从 `main` 创建分支 / Fork the repo and branch from `main`
2. 编写代码与测试 / Write code and tests
3. 本地跑通全部检查 / Run all checks locally:

```bash
uv run ruff check src/ tests/                         # lint
uv run ruff format --check src/ tests/                # 格式检查 / format check
uv run mypy                                          # 类型检查 / type check
uv run pytest --cov=src/canary_framework --cov-fail-under=95   # 测试 + 覆盖率 / tests + coverage
uv run mkdocs build --strict                          # 改了文档时 / when docs changed
```

4. 提交 PR。行为变化须同时更新中英文文档与 `CHANGELOG.md` 的 `[Unreleased]` 一节。
   Open a PR. Behaviour changes must update the English and Chinese docs and the
   `[Unreleased]` section of `CHANGELOG.md`.

Ruff 和严格模式的 mypy 检查源码与测试。提交钩子使用已同步的项目环境。
改动热路径时，请在 PR 中记录基线版本、测试负载、复测命令和结果。

Ruff and strict mypy check the library and tests. The hooks use the synced project environment.
For hot-path changes, include the baseline revision, workload, command and results in the PR.

## 文档结构 / Documentation structure

入门指南以一项可以完成的任务为线索，写明运行条件、完整代码和预期结果。参考章节应能独立查阅，
先说明概念及其适用范围，再用小例子解释行为、默认值和限制。多个章节涉及同一条规则时，
在定义该规则的章节详细说明，其他章节链接到那里。中英文文档使用相同的示例和显式锚点。

A getting started guide takes the reader through a task, including prerequisites, complete code,
and expected results. Reference sections should stand on their own. Introduce the concept and
its scope, then use focused examples to explain behavior, defaults, and limitations. Document
a rule in the section that defines it and link to it from other sections. Keep examples and
explicit anchors consistent across both languages.

## 可运行的文档示例 / Runnable documentation examples

完整示例应在中英文页面中都提供。参照 `docs/zh/extensions/openapi.md`，在带有 `title="main.py"`
的 Python 代码块前单独写一行 `<!-- verify -->`，紧接一个标题为 `python main.py` 的
`text` 代码块，写入程序的标准输出。运行 `uv run pytest tests/test_docs.py` 验证。
每个程序都在独立的临时目录运行，使用固定输入，避免打印随机端口、耗时或对象地址。

Provide complete programs in both languages. Follow `docs/en/extensions/openapi.md`. Put
`<!-- verify -->` on its own line above a Python block titled `main.py`, followed by a
`text` block titled `python main.py` containing stdout. Run `uv run pytest tests/test_docs.py`
to check the examples in fresh directories. Use deterministic inputs and avoid printing
random ports, durations or object addresses.

如果示例导入了前面章节的文件，在 `<!-- verify -->` 上一行写 `<!-- uses: quickstart.md#library.py -->`。
路径相对于当前语言的文档目录。测试会把所指的完整示例放在新脚本旁边。

If a program imports an earlier example, put `<!-- uses: quickstart.md#library.py -->` on the line
above `<!-- verify -->`. The path is relative to the current language's docs. The test copies
that example beside the new script.

## 分支与合并 / Branches and merging

- `main` 受保护：只能通过 PR 合并，CI（测试矩阵、无扩展依赖环境下的核心测试、文档构建、PR 标题检查）须全部通过，
  并经维护者审查。
  `main` is protected: changes land through pull requests only, after CI (test matrix, the core tests in an
  environment without the extensions' dependencies, docs build, PR title check) passes and the maintainer reviews.
- 只使用 squash 合并，**PR 标题即 main 上的提交信息**。
  Squash merge only — **the PR title becomes the commit message on `main`**.
- `N.x`（如 `1.x`）是维护分支，仅在需要给旧 major 打补丁时创建。
  `N.x` (e.g. `1.x`) are maintenance branches, created only when an older major needs a fix.

## PR 标题 / PR titles

遵循 [Conventional Commits](https://www.conventionalcommits.org/)，由 CI 检查并据此打 label：
Follow Conventional Commits; CI checks the title and labels the PR from it:

```
类型(可选范围)!: 简述
type(optional-scope)!: summary
```

| 类型 / Type | 用途 / Use | Label |
|---|---|---|
| `feat` | 新功能 / New feature | `enhancement` |
| `fix` | 缺陷修复 / Bug fix | `bug` |
| `perf` | 性能 / Performance | `performance` |
| `docs` | 文档 / Documentation | `documentation` |
| `refactor` / `test` / `build` / `ci` / `chore` / `revert` | 其他 / Other | `maintenance` |

`!` 表示破坏性变更，会额外打上 `breaking`。面向 2.x 的 PR 必须保持核心的稳定公开 API 兼容。
暂行扩展包的 API 可在次版本中调整，详见[版本与兼容性](https://cacaocanary.github.io/Canary-Framework/zh/versioning/)。
`!` marks a breaking change and adds `breaking`. PRs for 2.x must preserve the stable public API
of the core. Provisional extension APIs may change in minor releases. See the
[compatibility policy](https://cacaocanary.github.io/Canary-Framework/versioning/).

## 代码风格 / Code style

- 使用 Python 3.12+ 语法 / Python 3.12+ syntax
- 格式与 lint 交给 ruff / Formatting and linting are handled by ruff
- 类型注解完整，mypy strict 通过 / Complete type annotations; mypy strict passes
- 注释用中文，docstring 首行英文 / Comments in Chinese; docstrings open with an English summary line

## 发布 / Releasing（维护者 / maintainers）

1. 开一个 `chore: 发布 X.Y.Z` 的 PR：更新 `pyproject.toml` 与 `src/canary_framework/__init__.py`
   的版本号，把 `CHANGELOG.md` 的 `[Unreleased]` 改为 `[X.Y.Z] — 日期`。
   Open a `chore: 发布 X.Y.Z` PR that bumps the version in `pyproject.toml` and
   `src/canary_framework/__init__.py`, and renames `[Unreleased]` in `CHANGELOG.md` to
   `[X.Y.Z] — date`.
2. 合并后在 main 上打 tag 并推送 / After merging, tag `main` and push:

   ```bash
   git switch main && git pull
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

3. `Release & Publish` workflow 校验版本、测试、构建；在 Actions 页面批准 `publish`
   环境后发布到 PyPI，并创建 GitHub Release。
   The `Release & Publish` workflow verifies, tests and builds; approve the `publish`
   environment in Actions to publish to PyPI and create the GitHub Release.

## 许可证 / License

贡献的代码将采用 Apache 2.0 许可证。
Contributions are licensed under Apache 2.0.

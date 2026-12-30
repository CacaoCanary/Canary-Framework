# 版本与兼容性

从 1.0.0 起，Canary Framework 对[核心的稳定公开 API](#public-api)采用[语义化版本](https://semver.org/lang/zh-CN/)。
[扩展包](#extensions)与核心共用版本号，API 目前是暂行的，可能在次版本中调整。
1.0 之前的版本没有兼容性承诺。

## 版本号的含义

| 版本 | 可能包含 |
|---|---|
| 修订版 `2.0.x` | 缺陷修复与文档。不新增公开名字。 |
| 次版本 `2.x.0` | 新增功能或弃用旧接口，保持核心的稳定公开 API 兼容。 |
| 主版本 `x.0.0` | 破坏性变更，每一项都在变更日志中列出并给出迁移方式。 |

### 从 1.0 升级时的例外

1.1 有两处破坏性变更，影响直接驱动引擎的代码。`advance()` 和 `unwind()` 分别改为
`enter()` 和 `leave()`。对仍被使用的单元调用 `stop()` 时，引擎会跳过该单元，不再回收整张图。
签名变化和迁移示例见 [1.1 新特性](whats-new-1.1.md)。

### 2.0 生命周期兼容性例外 {#entry-result}

2.0 直接移除公开的 `enter()`、`leave()`，结束同实例重启和子图独立启停，未提前一个次版本发出弃用警告。
这是仅适用于此次主版本迁移的例外。请在升级前阅读 [1.x → 2.0 迁移指南](whats-new.md)。

## 公开 API {#public-api}

稳定性承诺覆盖：

- 从 `canary_framework` 导出的全部名字（即 `__all__`），以及本文档描述的签名与行为；
- 文档所描述情形下抛出的异常类型；
- 生命周期规则：依赖顺序、每个单元的每个阶段只运行一次、`init` 与 `start` 之间的栅栏、
  逆序回收、单根驱动及 `stop()` 后不可重入。

**不**覆盖：

- `canary_framework.common.*` 和 `canary_framework.core.*` 下未从 `canary_framework` 重新导出的内容；
- 以下划线开头的名字；
- 异常消息与 note 的文字；
- `Scope.graph` 与 `phase_results()` 的诊断数据格式。公开的实例访问与替换接口仍受兼容性承诺保护。

## 扩展包 {#extensions}

`canary_framework.test`、`canary_framework.config`、`canary_framework.cloud`（含 `cloud.client`）
与 `canary_framework.web`（含 `web.asgi`、`web.asgi.app`、`web.asgi.server`）和核心一起发布、
共用一个版本号，但目前是**暂行**的：在各自被宣布稳定之前，它们的 API 可能在次版本中调整，
每一项都记录在变更日志中。上面的稳定性承诺只覆盖核心。

核心不依赖任何扩展包，`import canary_framework` 也不会带入它们或它们的第三方依赖。

## 弃用

除上文列明的例外，Canary 只在主版本升级时移除核心稳定公开 API 中的名字或行为，并至少提前一个次版本将其标记为弃用。
在弃用期间，使用该 API 会触发 `DeprecationWarning`，提示替代方式。每一项弃用都记录在变更日志中。

## 支持的版本

只有最新的次版本接收修复，包括安全修复。使用暂行扩展包时，升级前请查看
[变更日志](https://github.com/CacaoCanary/Canary-Framework/blob/main/CHANGELOG.md)中的 API 变化。

## Python 版本

每个版本支持的 Python 版本以 PyPI 上列出的为准（目前为 3.12 至 3.15）。已到生命周期终点的
Python 版本可能在次版本中停止支持，并在变更日志中说明。

## 发布

发布由在 `main` 上推送 `vX.Y.Z` tag 触发。每个版本的说明取自
[变更日志](https://github.com/CacaoCanary/Canary-Framework/blob/main/CHANGELOG.md)中对应的
一节，后附已合并的 PR 列表。

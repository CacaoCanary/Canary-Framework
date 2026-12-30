---
lab: architecture
---

# 架构

假设 `Service` 同时使用数据库和缓存，它们又共用一份配置。启动它只需一行 `async with Service()`。
背后有三个决定需要解释。为什么不用字符串查找依赖？为什么有的任务能并行，有的必须等待？
为什么缓存启动失败后，调用方还要等数据库清理完才能收到错误？

## 分层

从上往下读，箭头表示核心模块可依赖的方向。展开一层，可以看到它在这次启动里负责的工作。

<div class="cf-layers" markdown="1">

??? abstract "canary　公开入口"
    `dep(Config)` 将依赖放在类上。`async with Service()` 依次调用 `init()`、`start()`，
    正常退出或业务代码抛错时调用 `stop()`。宿主只需要知道这些公开动作。

??? abstract "flow　调度与回收"
    调度器按编译好的阶段链推进，每个单元等待自己的依赖就绪。停机时按相反顺序等待使用者退出。

??? abstract "context　一次执行"
    `Context` 登记对入口单元的借用，保存本次执行的值与截止时间，并在退出时逆序归还资源。

??? abstract "graph　依赖图与实例"
    `Plan` 记录依赖边和阶段顺序。`Scope` 只属于一个根，持有实例、执行进度与各阶段的 `Entry`。

??? abstract "meta　声明与解析"
    `@start` 给方法留下标记，`dep()` 返回持有类型的描述符。内核按类的继承顺序收集声明。
    所以覆盖同名属性就能替换声明，无需额外的注册表。

??? abstract "common　错误与日志"
    `CanaryError` 让调用方按异常类型处理失败。`CanaryLog` 将日志交给宿主配置的 Python 日志器。
    两者都只依赖标准库。

</div>

`canary → flow → context → graph → meta → common` 表示分层约束，允许跨层向下引用。
`tests/test_layering.py` 解析模块的 import，反向引用会让测试失败。
因此核心无须认识 HTTP，扩展可以使用同一套生命周期规则。

## 设计与需求边界 {#boundaries}

考虑一条订单请求。`Server` 监听，`App` 为请求建立 `Context`，`Client` 从自己的连接池发起调用。
请求完成就归还借用的流，连接池留给下一个请求。即使监听任务在这期间结束，仍要先让在途工作收尾。
修改任何一层时，先明确谁拥有资源、谁能等待结果、谁有权结束工作。

| 责任 | 需要保证的行为 | 留给调用方或宿主的决定 |
| --- | --- | --- |
| [Context](context.md) | 一次执行、一个写入者。子执行继承绑定和更早的截止时间。先等子执行退出，再在原任务中逆序释放借用。 | 是否开启子执行，预算到期时是否取消工作。绑定只在本地可见。 |
| [Client](extensions/client.md) | 每个启动的客户端单元拥有一个原生 HTTPX 连接池。调用方借用 `http` 和响应流。请求独立，响应 Cookie 不跨请求积累。 | 服务地址、认证、重试与幂等策略。按上游显式启用同源请求标识和预算传播。 |
| [Runtime](lifecycle.md#entry) | 一次阶段进入分别报告就绪与本地工作结束。取消观察者不取消工作。离开时等本地任务结束后才能释放依赖。 | 进程信号、重启、故障隔离、多个单元的退出策略。根单元的 `Entry` 只观察自身。 |

### 哪些机制可以省去

| 设计 | 收尾决定 | 依据 |
| --- | --- | --- |
| 给空作用域指定根、查表时顺便构造依赖 | 移除 `Scope.adopt`、`Scope.instance`。读 `dep` 只查已经登记的实例。 | 只有可达计划能说明为什么要构造某个单元。 |
| 登记替身就取得所有权 | `provide` 只提出替换。校验通过后一次接管，失败或提前停止则放弃候选。 | 替身会改变可达图，单次声明无法证明最终会使用它。 |
| 按返回值类型接管管理器 | `return` 传值。只由 `yield` 或显式 `Context.enter` 登记归还。 | 借来的池和刚获取的句柄可能实现完全相同的协议。 |
| 观察快照时创建根、每个路由表另存接口清单 | 空闲监控直接返回空快照。只有 `App.endpoints` 保留有序接口清单。 | 观察不需要驱动权。分发与文档共享冻结的 `Endpoint` 和 `Param`。 |
| 跨任务保存剩余中间件链 | `call_next` 只在当前层和任务内可用，消费或退出时放弃引用。 | 请求结束后重放会绕开准入和资源登记。 |
| 再造一套探针依赖与超时生命周期 | 每个检查进入 `Context(scope.root)`。线程与普通同步处理器共用等待逻辑。 | 同一个根覆盖兄弟单元。代价是慢检查会延迟整张图的回收。 |

`Guard` 复用两种协议的拒绝规则，`OpenAPI` 组合文档与路由，`request_id()` 读取同一个键，
`running` 和 `unit` 服务测试。它们只保留为扩展层的便捷写法。HTTP 方法和参数来源共享各自的
声明与编译过程。它们都不拥有独立的资源账本或调度器。

### 哪些顺序不能合并

一个 `Worker` 在 `@start` 交出 `Running`，工作任务在 `finally` 刷盘。退出时先运行
`Worker.@stop` 通知它收尾，再等任务结束，最后才能由 `dep(Storage)` 关闭存储。
若把存储写成 `Worker` 的字段并在同一个 `@stop` 中关闭，刷盘就可能晚于关闭。
即使有 `dep`，若存储在更晚的阶段获取、更早的阶段归还，也不能供这个任务全程使用。
让任务自己持有文件，或让存储的配对阶段覆盖任务的整个使用期。

### 改动怎样验收

| 条件 | 可观察结果 | 回归测试 |
| --- | --- | --- |
| 父预算 5 秒，子预算 30 秒 | 两者截止时间相同。无预算的执行不读取时钟，准入只检查入口单元。 | `tests/core/test_budget.py`、`test_context.py` |
| 两个请求共用一个池，另一个源收到重定向 | 两个请求的绑定独立。启用传播时拒绝跨源发送。网络各阶段超时只会收紧。 | `tests/cloud/test_client.py`、`tests/test_downstream.py` |
| 上传只发一半，收到首块响应后断开 | 未读和读过一块两条路径都关闭响应流，资源收到 `ClientDisconnect`。显式保留的输入超时走 `TimeoutError`。 | `tests/web/asgi/server/test_protocol.py`、`app/test_http.py` |
| 接口和嵌套提供者校验同一个参数 | 实际生效的上下限都进入文档。不同取值方式在导出时给出声明位置。 | `tests/web/asgi/app/test_openapi.py` |
| 自定义阶段随依赖嵌入 | 根选择最深的兼容目标。冲突在首个钩子前报错。 | `tests/core/test_plan.py` |
| 两个使用者共享资源 | 只有根可以停机。两者退出后才释放共享资源，关闭后不得重入。 | `tests/core/test_stop.py`、`test_restart.py` |
| 停机时 WebSocket 仍在接收 | 先通知长连接关闭，等待执行归还，随后释放应用的自定义阶段。 | `tests/web/asgi/app/test_integration.py` |
| 监听器在注册过程中结束 | 直接依赖者与阶段栅栏检查持续工作，启动失败后整图回收。 | `tests/web/asgi/server/test_server.py` |
| 同一单元的两项持续工作先后结束 | 第一项结束就关闭本单元的新准入。`wait()` 等两项都结束。停机后保留的句柄仍有效。 | `tests/core/test_entry.py` |
| 替身不可达、同一任务被两个根接管 | 前者在钩子前拒绝且不认领替身。后者拒绝第二个所有者，原任务继续运行。 | `tests/core/test_provide.py`、`test_entry.py` |
| 最后一位停机等待者取消 | 迟到的清理错误只报给事件循环一次。仍有等待者时由等待者接收。 | `tests/core/test_stop.py` |
| 归还中途取消 | 在原任务退出一次，外层看见取消。可独立归还的操作见[完整示例](context.md)。 | `tests/core/test_context.py`、`tests/test_docs.py` |
| 返回的管理器已显式进入，或检查线程超时 | 管理器只退出一次。线程结束前保持借用。 | `tests/web/asgi/app/test_injection.py`、`test_observability.py` |
| 中间件短路、文档读取计划 | 过期的下一步无法执行。公开字段无法改写分发。 | `tests/web/asgi/app/test_middleware.py`、`test_endpoints.py` |
| 增加协议或依赖 | 核心保持零第三方依赖。HTTPX 只由 `cloud.client.http` 引入，Web 与 Cloud 可独立安装。 | `tests/test_layering.py` |

新增需求先写一个可重现的场景和失败结果。如果现有声明、阶段和上下文已经能表达它，
优先组合现有能力。涉及身份、传播范围、资源归属或退出顺序的变化，需同步修改这张表、
对应回归测试与兼容性说明。请求路径改动要用相同解释器、依赖和工作量对照基线。

## 设计选择的代价 {#tradeoffs}

| 决定 | 解决的问题 | 对使用者的约束 |
| --- | --- | --- |
| 用类对象作依赖键 | 同名类不会冲突，类型检查器能跟踪属性。 | 同一类型在一个作用域只对应一个实例。固定的读写库需[分别建模](patterns.md#several-instances-of-one-kind)。 |
| 在运行前检查整张依赖图 | 配置分支出错时，另一侧还没打开套接字。 | `@init` 较慢时，即使无关分支已经准备好，也要等它结束才能 `@start`。 |
| 让独立任务完成再回收 | 一个分支失败时，另一个分支有机会完成获取并按相同协议释放。 | 启动报错可能被慢分支推迟。连接超时应设置在真正执行 I/O 的地方。 |
| 让根单元持有自己的作用域 | 同一进程里的两个应用或两条测试可独立运行。 | 想共享连接池的服务应从同一张图启动。请求数据应交给 [Inject](extensions/injection.md)。 |

## 并行能快多少？ {#timing}

假设配置已经就绪，只计算 `Database` 和 `Cache` 的两个异步等待。黄色代表数据库，
蓝色代表缓存。先把缓存调到比数据库慢，再缩短数据库的等待时间，观察总耗时。

<!-- canary-timing -->

串行等待为 `D + C`，并行等待为 `max(D, C)`。数据库耗时 80 ms、缓存耗时 40 ms 时，
把缓存优化到 10 ms，服务仍要等数据库的 80 ms。要缩短启动时间，先找最长的依赖链。

这是简化模型，忽略调度成本和其他节点，不能当作实测基准。两个同步阻塞的钩子占用同一事件循环，
等待时间无法重叠。参见[如何处理阻塞工作](patterns.md#blocking-work-in-hooks)和
[如何解释单元耗时](extensions/observability.md)。

## 模块

| 模块 | 内容 |
|---|---|
| `common/error.py` | 五个异常，全部继承 `CanaryError` |
| `common/log.py` | 可继承的标准库日志适配器 [CanaryLog](logging.md) |
| `core/meta/phase.py` | `Phase` 与 `init` / `start` / `stop` |
| `core/meta/dep.py` | `Dep` 描述符 |
| `core/meta/introspect.py` | 一次 MRO 遍历读出依赖与钩子，按类缓存 |
| `core/context/execution.py` | 单次执行的登记、绑定、子执行与资源回收 |
| `core/graph/entry.py` | 持续工作的声明、本地执行结果与任务回收 |
| `core/graph/scope.py` | 实例身份、执行进度、借用与观测数据 |
| `core/graph/plan.py` | 编译依赖图及阶段链，检查声明冲突 |
| `core/flow/invoke.py` | 调用钩子，接管持续任务 |
| `core/flow/enter.py` | 逐层推进到初始化屏障或就绪目标 |
| `core/flow/leave.py` | 封闭准入，按阶段逆序回收 |
| `core/canary.py` | `Canary` 基类与 `dep()` |

## 扩展包

`test`、`config`、`web` 和 `cloud` 与 `core` 平级。

| 包 | 内容 | 建在谁之上 | 第三方依赖 |
|---|---|---|---|
| `test/` | `running` 与 `unit` | `core` | 无 |
| `config/` | `Settings` | `core` | pydantic-settings |
| `cloud/client/` | [HTTP 客户端](extensions/client.md)与出站传播 | `core` | httpx |
| `web/` | 读取请求标识与入站预算头约定 | `core` | 无 |
| `web/asgi/` | 协议层的 `Application`、`connection_context` 和 `dispatch` | `core` | 无 |
| `web/asgi/app/` | 应用单元、接口表与请求处理 | `core`、`web`、`web.asgi` | pydantic、python-multipart |
| `web/asgi/server/` | 服务器单元：`Server` | `core`、`web.asgi` | uvicorn, h11, wsproto |

`web/asgi/app/` 内部按职责分组。`http/` 负责请求、响应、表单和连接，
`injection/` 把签名编译成参数绑定计划，`routing/` 负责路由表、中间件和分发。
`metrics/` 让访问日志与 `Monitor` 共用一次请求的收发记录，`openapi/` 从接口表生成契约。
应用代码统一从 `canary_framework.web.asgi.app` 导入。

Web 和 Cloud 只通过核心的 `Context`、`REQUEST_ID` 和剩余预算共享执行信息。
`Monitor` 在入站时绑定标识，`Client` 在出站时按需读取。后台任务可以自行绑定同一个键。
请求头的编码和解析分别由发送方和接收方负责，跨服务测试校验两端的协议约定。
`dep(Client)` 管理本地连接池的生命周期，远程服务有自己的根。

`web/asgi` 按协议的两侧分成两个子包。`app` 是应用一侧：应用单元自己就是一个 ASGI 应用，可以
交给任何 ASGI 服务器。`server` 是服务器一侧：它服务任何 ASGI 应用。两者互不依赖，只共用父包
里的协议层，所以"本框架的应用配别人的服务器""别人的应用配本框架的服务器"都成立，中间不需要
适配层。

三条约束同样由 `tests/test_layering.py` 断言：

- 扩展包只 import 别人的公开导出：`canary_framework.core`，不伸手进 `core.flow` /
  `core.meta`；
- 目录就是依赖关系：子包可以依赖父包（`web.asgi.app → web.asgi`、
  `web.asgi.server → web.asgi`），父包不 import 子包，兄弟包之间互不依赖，同样只到包为止；
- 顶层包不 import 任何扩展包，因此 `import canary_framework` 始终不带入第三方包。

两个扩展包需要同一样东西时，把它提取成它们共同的父包，而不是让一个依赖另一个——`dispatch`
就是这样放在 `web/asgi` 里的。

## 为什么只登记入口单元

`Context(unit)` 只增加入口单元的借用数。退出时，每个依赖都要等待其使用者，已有的图边自然保护整条链。
登记和归还只需常数次字典访问，另计入口自身的持续任务检查。请求不遍历依赖图或阶段链。
只有显式的子执行才延长父执行，复制上下文变量只允许读取绑定。关闭期间禁止新的借用，取消等待也不会重开准入。

## 一次请求如何执行

`App` 在 `@init` 阶段按挂载路径生成接口表，解析参数来源、提供者依赖和中间件顺序。
[OpenAPI](extensions/openapi.md) 读取同一份接口表，生成文档时不会调用提供者。

1. 如果应用启用了 [`Monitor.wrap`](extensions/observability.md)，它在路由匹配前建立请求标识。
2. 路由匹配后，从应用到路由再到接口执行 [`@use`](extensions/middleware.md)。
   拦截器提前拒绝时，接口的提供者不会运行。
3. 框架校验所有外部输入，按依赖顺序解析 [`Inject`](extensions/injection.md)，再调用接口。
   按需校验响应后，中间件逐层返回。
4. 先退出 `call` 作用域，再发送 HTTP 响应。流式发送结束或断开后退出 `request` 作用域、
   关闭上传文件。最后由监控层记录结果和总耗时。

ASGI 用同一个 `receive` 传递上传块和断开通知。多个读取者会抢走彼此的消息，预读一块又会
在上传更长时停住。因此默认在 `call` 结束时把读取权交给断开监听任务。只有显式取得
[跨阶段的上传流](extensions/http.md) 才把这次移交延后到读完、关闭或预算耗尽。
截止时间来自 `Context`，由 HTTP 层执行。发送和监听任务都退出后，进入 `request` 的任务才释放资源。

WebSocket 在握手阶段绑定参数。两种作用域都覆盖接口中的收发循环，缓存按连接隔离。

## 标记，而非改造

装饰器只在方法上写一个标记，从不改造类。单元因此保持普通类的一切性质：可继承、可混入、
可嵌套。

| 标记 | 由谁写入 | 由谁读取 |
|---|---|---|
| `__canary_phases__` | 阶段装饰器 | `introspect`（哪些方法属于哪个阶段） |
| `__canary_target__` | 单元类的 `target=` 参数 | 计划编译器（最低就绪阶段） |
| `_canary_scope` | 作用域登记实例时 | `Dep.__get__`（从哪里取回依赖） |

依赖不用标记表达，它就是一个类属性（`Dep` 描述符），因此持有的是类对象本身而不是名字。

## 依赖与钩子的解析

一次 MRO 遍历同时收集依赖与带标记的属性名，结果按类缓存——声明在类创建之后不再变化。

依赖与钩子都按**属性名**解析，因此语义与普通属性、普通方法完全一致：

- 子类覆盖同名钩子即替换，需要叠加时使用 `super()`。
- 子类覆盖但不再标记时，该钩子不再运行。
- 不同名的混入钩子各自成立，基类在前。
- 子类用同名属性再写一条 `dep()` 即替换那条依赖；覆盖成不是 `dep()` 的值，这条依赖就没有了。

## 从声明到执行计划

以 `Host → Daemon → Worker` 为例。`Host` 只认识自己的直接依赖，`Daemon` 要在 `start` 后进入 `serving`，
`Worker` 需要一直运行到 `drain` 完成。只覆写 `Daemon.start()` 无法表达这个需求，因为嵌套时只有根调用宿主方法。
`target=serving` 让需求跟随声明，直接运行和嵌套运行采用同一顺序。

| 层 | 先后顺序 |
|---|---|
| `init` | Worker → Daemon → Host |
| `start` | Worker → Daemon → Host |
| `serving` | Worker → Daemon → Host |
| `drain` | Host → Daemon → Worker |
| `stop` | Host → Daemon → Worker |

`dep` 约束同一层的顺序。若 Host 需要 Daemon 在 `serving` 中创建的资源，它也应在 `serving` 或更晚的钩子中使用。
同一层中，彼此独立的分支并发执行。

## 为什么只有根能驱动

假设 A、B 共享连接池。允许 A 先停再启动时，池在 B 结束之前可能重新获得使用者。
单根一旦开始关闭，使用者集合只会缩小。池只要等待 A、B 的退出任务各一次，就能安全关闭。
需要独立启停时创建两个根，代价是放弃同一作用域内的实例共享。

## 状态、结果与资源

Scope 记录已完成的层数和是否已经开始退出。只有正在变化的一层需要记录哪些单元已开始获取资源、哪些已经就绪。
进入钩子开始前就登记清理责任。失败和取消后按同一顺序回收，未开始获取的单元不执行退出钩子。

`ready` 表示整图启动完成。`entry_of(unit, phase)` 可以更早观察到局部阶段结果。
`Entry.wait()` 只观察该阶段的本地持续工作，任务结束不会触发自动重启。
监控保留各层的耗时和结果，不保留任务、异常或 traceback，也不参与调度。

## 算法成本

设 V 为单元数，E 为依赖边数，P 为不同的阶段数。迭代 DFS 生成拓扑序和反向边，沿唯一前驱链记忆化深度，
再验证最深目标覆盖所有目标。排除类声明扫描，编译耗时 O(V + E + P)。发现环和冲突时尚未调用钩子。

每个调度层遍历节点和边一次，成本 O(V + E)，另计钩子、持续任务检查与实际等待。
计划和当前层调度空间为 O(V + E + P)。单独保留已执行的各单元各阶段观测数据，最坏 O(VP)。

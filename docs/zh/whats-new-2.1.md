# Canary 2.1 新特性

从 2.0 升级时，原有公开导入和生命周期用法保持不变。
从 1.x 升级请先看 [2.0 迁移指南](whats-new.md)。

## 用 Python 日志观察一次请求

在应用入口配置好 Python `logging` 后，打开 Canary 的 INFO 日志。

```python
import logging

logging.basicConfig()
logging.getLogger("canary_framework").setLevel(logging.INFO)
```

现在可以看到每个单元的阶段结果、服务器监听地址，以及 HTTP 请求和 WebSocket 连接的完成记录。
访问日志使用路由模板。启用 [Monitor](extensions/observability.md) 后，记录还会带上同一次请求的标识和耗时。

业务模块可以继续使用 `logging.getLogger(__name__)`。需要给日志添加共享字段或业务方法时，
可以继承 [CanaryLog](logging.md)。核心仍然只依赖标准库。

## 找到合适的文件

[项目目录示例](quickstart.md#layout)用一个订单服务展示如何拆分入口、路由、业务单元和出站客户端。
如果你维护框架扩展，[架构指南](architecture.md)列出了内核和 ASGI 应用调整后的模块职责。

# A6 Dispatch Console

面向 A6 模型市场和 Sub2API 的采购调度工作台。下游客户端用原模型名直接访问 Sub2API。控制器读取 A6 商户报价、认证、近期可用性和首字延迟，再结合 Sub2API 的实际用量、缓存和 A6 结算，计算每个商户应承担的新请求份额。生效策略由 Sub2API 网关执行。[配套 Sub2API fork](https://github.com/HansBug/sub2api/tree/a6-dispatch-v4)

## 在本机打开工作台

在仓库根目录运行 Docker Compose v2。

```sh
docker compose build init
docker compose up -d --wait
docker compose exec -T api cat /run/workspace/api/admin.password
```

打开 <http://127.0.0.1:8000/>，使用 `workspace-owner` 和上面命令取出的本机初始密码登录。首次启动会生成独立的 PostgreSQL 数据库、会话凭据和观察服务令牌。默认工作台包含一个示例模型。连接真实采集器后，相应页面会显示行情、已发布的份额和采购账单。[工作台配置与验证](docs/workspace.md)

## 接入自己的号池

每个账户对应一枚固定到商户、渠道和挂牌的上游 key。控制器使用 Sub2API 管理 API 先准备各账号的权重，再提交该模型的渠道版本。已建立的会话由网关按绑定账号续接。A6 的专用凭据、原生管理凭据和本地状态保存在操作者自己的部署中。[配置控制器](docs/controller.md) · [网关配置与会话亲和](https://github.com/HansBug/sub2api/blob/a6-dispatch-v4/docs/a6-account-dispatch.md)

一个工作台可以同时观察多个模型。当前控制器实例向一个精确模型对应的专属组和渠道发布权重。在界面添加观察模型后，该模型会进入行情轮询。接入原生派单还需要配置它对应的网关和号池。[模型工作区](docs/workspace.md)

| 在工作台看什么 | 如何解读 |
| --- | --- |
| 商户和挂牌 | 查看认证、首字延迟、近期完成率、缓存与挂牌价格。散点默认按目标采购份额显示圆面积。 |
| 采购演算 | 查看买方报价、估算的每次请求成本、工作负载、集中度约束和故障接管方案。 |
| 首派与账单 | 目标首派是新独立请求的分配比例。实际首派来自网关的路由记录，采购金额来自可匹配的 A6 账单。 |
| 模型工作区 | 使用 Vue 工作台管理观察模型、商户颜色和登录权限，FastAPI 与 PostgreSQL 保留配置和操作记录。 |

前端源代码位于 [live/dashboard/web](live/dashboard/web)，登录与权限服务位于 [live/workspace_api](live/workspace_api)。从 [连续采购控制器](live/procurement/continuous.py) 和 [原生权重发布器](live/console/publish.py) 可以追踪一轮采购决策如何生效。

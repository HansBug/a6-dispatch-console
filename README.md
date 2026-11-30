# A6 Dispatch Console

A6 与 Sub2API 的采购调度工作台。登录后登记模型，系统按模型和协议计算各商户的新会话采购份额。真实流量产生后，原生用量、首字延迟、缓存读取、失败和 A6 结算会参与后续计算。管理员可按模型决定是否向 Sub2API 下游开放。[系统架构](docs/architecture.md) · [配套 Sub2API 网关](https://github.com/HansBug/sub2api)

## 本机启动

在仓库根目录运行 Docker Compose v2。

```sh
docker compose build init
docker compose up -d --wait
docker compose exec -T api cat /run/workspace/api/admin.password
```

打开 <http://127.0.0.1:8000/>，使用初始账号 `workspace-owner` 和上述命令读取的密码登录。新实例从空目录开始，可以直接登记第一个模型。已有实例沿用原管理员和模型。连接原生号池与真实账单时，再配置发布和采样服务。[运行工作台](docs/workspace.md) · [接入 A6 与 Sub2API](docs/controller.md)

## 从登记模型到原生派单

1. 在模型工作台输入 A6 的原模型名，系统用精确挂牌识别协议，也可显式选择 Responses、Chat Completions 或 Anthropic Messages。首轮计算和以后的定时更新共用同一套算法。
2. 查看商户配比、挂牌与有效成本、首字、可用性、缓存和样本量。采购比例表示独立新会话的目标首派比例。系统会标出当前供给能承受的负载和超出目标的集中度。实际请求量和结算金额还受会话长度与商户价格影响。[采购公式与容错](docs/procurement.md)
3. 开放模型后，发布器核验固定商户的 A6 key 和对应的 Sub2API 账号，提交渠道并回读状态。下游直接请求 Sub2API 的原生端点和原模型名。工作台展示期望状态和生效状态。

| 路径 | 内容 |
| --- | --- |
| [backend/app](backend/app) | FastAPI、PostgreSQL ORM、登录、模型目录、计划与发布任务 |
| [backend/dispatch](backend/dispatch) | 行情、采购算法、A6 固定商户、原生发布与计量采样 |
| [frontend](frontend) | Vue 工作台、交互图表和前端测试 |
| [deploy](deploy) | 镜像、初始化和采样/发布的 Compose 扩展 |

[贡献指南](CONTRIBUTING.md) · [维护说明](CLAUDE.md)

本项目采用 [Apache License 2.0](LICENSE)。

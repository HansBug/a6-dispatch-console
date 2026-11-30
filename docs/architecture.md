# 工作台架构

工作台的两个动作有各自的完成条件。登记模型后，系统从 A6 读取该精确模型和协议的行情，计算一份带时间和来源的采购方案。管理员选择向下游开放后，发布器把同一份方案交给 Sub2API，在原生渠道回读生效版本后更新工作台。

| 部分 | 职责 | 可以核对的结果 |
| --- | --- | --- |
| Vue 工作台 | 登录、登记模型、查看采购份额、管理开放状态 | 显示模型、计划时间、实测依据和网关生效状态 |
| FastAPI 和 PostgreSQL | 检查会话、权限和修订版本，持久化模型、计划、任务和操作历史 | 注册和任务可从进程重启中恢复 |
| 采购计算 | 读取 A6 全商户报价及可用性、首字延迟和缓存信号，用同模型实测逐步校准 | 每个商户占比、候选资格和不可行原因 |
| 发布器 | 核验商户固定密钥、原生组和账号，分阶段更新账号和渠道 | 从原生管理接口读取的实际状态与版本 |
| Sub2API | 对真实请求鉴权、首派、续接、转发和计量 | 实际账号、供应商、原模型、用量及逐笔审计 |

## 为什么采用这个目录

FastAPI 官方全栈模板把 `backend/`、`frontend/`、Compose 和 CI 放在同一个仓库，接口变更、前端消费者与测试可以随一个提交发布。本项目保留 Vue、Vite 和 ECharts，复用已有图表与商户配色。[FastAPI 全栈模板](https://github.com/fastapi/full-stack-fastapi-template)

后端按业务域拆路由，数据库会话和授权用依赖注入。Netflix Dispatch 将认证、数据库和各业务域分开维护，其组织方式也适用于把采购计算与账户管理分开测试。[FastAPI 大型应用指南](https://fastapi.tiangolo.com/tutorial/bigger-applications/) · [Netflix Dispatch](https://github.com/Netflix/dispatch/tree/main/src/dispatch)

SQLAlchemy 负责对象映射和事务。Alembic 记录迁移版本，生产升级可以在现有数据的副本上先走一遍相同迁移。[SQLAlchemy Session](https://docs.sqlalchemy.org/en/20/orm/session_basics.html) · [Alembic](https://alembic.sqlalchemy.org/en/latest/tutorial.html)

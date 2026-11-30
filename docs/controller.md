# 接入 A6 与 Sub2API

每个模型独立保存采购计划。行情和计划计算使用精确模型名及协议。在没有原生绑定时即可计算报价和目标份额。开启发布后，Sub2API 的专属组和渠道使用同一份可执行方案。下游继续使用自己的 Sub2API 密钥。

## 行情与真实用量

公开行情、买方与模型接口默认使用 `https://api.a6api.vip`。运营者可以通过 `A6_MARKET_ORIGIN` 单独配置行情源。采集器核对 A6 的新鲜度标记、时间和分页完整性。工作台按协议、价格、缓存计价、首字延迟、近期成功率和认证信息评估挂牌。发布和对账服务使用部署方私有的管理凭据。[A6 网站](https://a6api.vip)

真实用量按模型、协议、原生账号与固定商户归集。匹配到的 A6 消费记录提供采购成本。下游账单仍保留 Sub2API 自己的计量值。少量样本沿用更多行情先验，积累后逐步提高实测的影响。缺失值及真实测得的零值应分开解读。[计算及采集源码](../backend/dispatch)

## 开放与关闭

新增模型可直接取得采购方案。开启“向 Sub2API 开放”后，发布器核验原生网关的调度能力，登记模型专属组、渠道及商户原生账号，核验固定商户 token，分阶段写入原生配置并回读。需要下游密钥时在 Sub2API 中按正常流程把密钥分配给对应分组。供应商密钥只保存在实例私有配置中。

| 客户端协议 | 下游路径 |
| --- | --- |
| Responses | `POST /v1/responses` |
| Chat Completions | `POST /v1/chat/completions` |
| Anthropic Messages | `POST /v1/messages` |

客户端保留原模型名。原生账号上的首派份额作用于新的独立会话，已有亲和由网关续接。关闭的动作和重新开放的动作都应在工作台核对原生回读状态。异步任务会显示等待、失败或已应用。[配套网关](https://github.com/HansBug/sub2api)

管理员分组详情中的 `a6_procurement_gate_version` 由运行中的网关二进制返回。版本 1 可以执行三协议开关与首派配置。多副本部署应先完成所有承载下游流量的网关升级，再启用发布；一次管理员回读只证明应答的那台实例具备该能力。

## 供应商设置

每个原生账号使用固定到对应商户、渠道与挂牌的专用 A6 key。发布器采用不限单 key 额度，并设置 A6 买方绑定支持的最高自动接受涨价比例 `100000 bps`（上涨 1000%）。遇到超出平台自动接受区间的变价，重新核实当前挂牌和计划，仅对匹配的绑定处理。A6 账户余额仍决定可用总资金。Sub2API 的原生并发、人工设置的安全阀和正常首派份额分别记录。后续会话沿用仍可服务的原账号。[发布器](../backend/dispatch/exposure) · [买方绑定](../backend/dispatch/procurement/spot_a6.py)

新商户的准备有两个可核验的结果。批量签发先返回专用令牌，随后发布器为精确模型设置固定商户，关闭该绑定的智能路由回退。A6 的令牌详情可以显示默认允许回退。对这个模型，发布器还会回读 pin 的实际回退状态与令牌路由列表，确认只会送往选定商户和渠道，再将该账号纳入可派范围。遇到签发超时，发布器保留原交易的幂等键和令牌名称供恢复。工作台按挂牌显示准备回执，并显示当前仍在原生网关生效的方案号。[A6 用户开发接口](https://a6api.vip/#/docs?topic=user-dev-api)

## 连接部署

只计算行情和份额时，基础 Compose 即可启动。需要实际发布和采样的部署使用下列配置。将凭据放在仓库之外，权限设为所属后台用户可读。模板中的主机端口绑定回环地址。

| 配置 | 使用方与内容 |
| --- | --- |
| `A6_APP_ROOT` | 挂载控制器的持久 `state/` 与 `private/` 目录。`private/exposure/` 保存发布事务，`state/procurement-scopes/` 保存回读过的绑定。 |
| `A6_BROKER_NATIVE_ORIGIN` | 从该部署网络可达的 Sub2API 管理源站，支持 HTTPS 或回环 HTTP。读取服务与发布 worker 分别用自己的凭据访问。 |
| `private/sub2-read.env`、`private/sub2.env` | 前者是工作台与内部读取服务之间的认证，后者是读取服务访问 Sub2API 的凭据。 |
| `A6_EXPOSURE_CREDENTIALS_FILE` | 独立发布 worker 使用 `A6_USER_ID`、`A6_SYSTEM_ACCESS_TOKEN` 和 `SUB2API_ADMIN_KEY` 或 `SUB2API_ADMIN_TOKEN`。文件格式为每行一个 `KEY=value`。 |
| `A6_SAMPLING_CREDENTIALS_FILE` | `sampling` 配置的采样服务使用原生 `usage.read` 与 `ops.errors.read` 权限；需要实际采购金额时同时提供 A6 买方凭据。默认宿主文件为 `private/sampling.env`。 |
| `private/portfolio.json`、`private/policy.json`、`private/portfolio-preferences.json` | 用于行情和采购求解的模型配置、基础政策和采购偏好。`merchant_cap` 以 0 到 1 的份额表示。可在精确模型及协议的 `analysis_overrides` 调整策略。[计算规则](procurement.md) |

确保 `private/` 输入文件已配置，且持久目录允许容器工作用户读写，然后在仓库根目录运行：

```sh
docker compose -f compose.yaml -f deploy/observer.compose.yaml -f deploy/exposure.compose.yaml \
  --profile sampling build init reader
docker compose -f compose.yaml -f deploy/observer.compose.yaml -f deploy/exposure.compose.yaml \
  --profile sampling up -d --wait
```

从历史单模型控制器升级时，先在数据副本上验证原 group/channel/account、会话和数据库迁移，用原状态目录完成独占写入权交接。保留工作台和网关数据库、Redis、采购日志、密钥与当前镜像以便恢复。[部署工作台](workspace.md) · [读取与采样部署](../deploy/observer.compose.yaml) · [发布部署](../deploy/exposure.compose.yaml)

已有固定 Responses 组的实例可以额外为 `collector` 配置下面的挂载。`A6_APP_ROOT` 指向当前运行实例的数据根目录。先停止旧采购写进程并保留其原始状态文件；新发布器通过同一组文件锁核对旧账号、商户、密钥、在途签发和渠道版本，写入所有者记录。首次安装可直接使用上面的常规发布流程。[历史采购交接](../backend/dispatch/exposure/legacy.py)

```yaml
services:
  collector:
    environment:
      A6_EXPOSURE_LEGACY_ROOT: /run/a6-legacy
    volumes:
      - ${A6_APP_ROOT}/state:/run/a6-legacy/state
      - ${A6_APP_ROOT}/private/procurement:/run/a6-legacy/private/procurement:ro
```

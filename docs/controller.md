# 接入自己的 A6 和 Sub2API

工作台可以先独立启动。要在自己的原生分组执行连续派单，需要 A6 买方账号、Sub2API 管理接口，以及带 A6 原生调度功能的 Sub2API。模型推理、流式响应和请求续接由 Sub2API 直接处理。这里的 Python 进程读取市场、账单、原生用量和健康信号，在受管分组发布首派与故障切换权重。[原生调度分支](https://github.com/HansBug/sub2api/tree/a6-dispatch-v4)

## 安装与作用域

下列命令从本仓库根目录运行。参考环境为 Linux 和 Python 3.10。先在自己的 Sub2API 管理台创建一个启用的 OpenAI 专属组，只放行要调度的精确模型，关闭 OAuth-only、额外模型映射、消息协议分发与回退组。为它创建独占的启用渠道，命名为 `A6 Dispatch <精确模型名>`，计费模型来源选上游，关闭模型转换和渠道模型限制。记录管理台返回的两个 ID。若已有首批计划，`python native_pool.py group --plan "$PLAN" --out "$PRIVATE/group.json"` 能离线生成建组 API 的请求体。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt

umask 077
export A6_APP_ROOT="$HOME/.local/share/a6-dispatch"
read -rp '精确模型名 ' A6_ACTIVE_MODEL
read -rp 'Sub2API 专属组 ID ' A6_GROUP_ID
read -rp 'Sub2API 专属渠道 ID ' A6_CHANNEL_ID
export A6_ACTIVE_MODEL A6_GROUP_ID A6_CHANNEL_ID
export A6_ACTIVE_VENDOR=openai

export A6_API_ORIGIN=https://api.a6api.vip
export A6_MARKET_ORIGIN=https://a6api.vip
export A6_INFERENCE_BASE_URL=https://api.a6api.vip/v1
export SUB2API_ADMIN_URL=http://127.0.0.1:8080

python -m live.monitor.configure --root "$A6_APP_ROOT"
PRIVATE="$A6_APP_ROOT/private"
STATE="$A6_APP_ROOT/state"
python live/monitor/runner.py --config "$PRIVATE/monitor.json" status
```

| 设置 | 用途 |
| --- | --- |
| `A6_APP_ROOT` | 部署自己的数据目录，独立于源码。初始化会生成仅文件所有者可读写的 `private/` 和 `state/`。 |
| `A6_ACTIVE_MODEL`、`A6_GROUP_ID`、`A6_CHANNEL_ID` | 工作台、读代理、组合观察器和控制器共用的绑定。原生网关的 `A6_NATIVE_GROUP_ID`、`A6_NATIVE_CHANNEL_ID` 使用同一组值。 |
| `A6_ACTIVE_VENDOR` | 工作台初始目录和行情观察器的厂商标签。允许 `openai`、`anthropic` 和 `other`。受管派单组使用 Responses。 |
| `A6_API_ORIGIN` | A6 买方鉴权、pin、账单以及按商户定向查询的源站。公开模板默认指向 `https://api.example.invalid`。 |
| `A6_MARKET_ORIGIN` | 公开挂牌全量搜索的源站，省略时使用 `A6_API_ORIGIN`。 |
| `A6_INFERENCE_BASE_URL` | 写入和核对原生账号的推理地址。省略时为 `A6_API_ORIGIN` 加 `/v1`。该网关分支在生产 A6 路径验证 `https://api.a6api.vip/v1`。 |
| `SUB2API_ADMIN_URL` | 下游原生管理接口的源站。可用 HTTPS 或回环 HTTP。指向本机实际管理端口，省略时为 `http://127.0.0.1:8080`。 |

初始化仅写本地配置和独立的读代理凭据，可重复执行并保留已有设置。可编辑 `private/policy.json` 的负载、商户上限、质量门槛和切换阈值。`private/continuous-preferences.json` 提供连续性、缓存、延迟的取舍，`private/portfolio-preferences.json` 单独控制行情研究。知道买方账户的真实单位换算率后，可在 `private/monitor.json` 写入 `quota_units_per_usd` 用于账单换算。首次 `status` 的策略状态应为 `missing`。[基础策略](../policy.json) · [监控配置模板](../live/monitor/monitor.example.json)

## 首批商户与凭据

用自己的市场快照产生候选清单。`solve` 在本地计算，结果保存在私有目录。查看 `review/plan.json` 的 `feasible`、商户、渠道、挂牌、价格单位及五项报价，再选择要接入的商户。控制器至少需要一个已核验的首批绑定。

```bash
python pool.py fetch --model "$A6_ACTIVE_MODEL" --out "$PRIVATE/market.json.gz"
python pool.py solve --policy "$PRIVATE/policy.json" --snapshot "$PRIVATE/market.json.gz" --out "$PRIVATE/review"
PLAN="$PRIVATE/review/plan.json"
python a6_provision.py "$PLAN" --pay-as-used --expire-at -1 --out "$PRIVATE/a6-keys"
```

也可提供自己的首批计划。顶层含 `model`、`protocol`（取值 `responses`）和 `accounts`。每个账户填写已审核的 `supplier_id`、`channel_id`、`listing_id`、`charge_type`、`pricing_currency`、`pricing_unit` 和 `price_micros`。最后一项含 `input_price_micros`、`output_price_micros`、`cache_read_price_micros`、`cache_write_price_micros`、`per_request_price_micros` 五个非负整数。

从有权管理此 A6 买方账号和 Sub2API 实例的凭据进入管理模式。下列读取方式避免把值直接写入 shell 历史。原生管理可使用 `SUB2API_ADMIN_KEY` 或 `SUB2API_ADMIN_TOKEN` 其中一个。下面示范管理 key。

```bash
read -rp 'A6 买方用户 ID ' A6_USER_ID
read -rsp 'A6 管理访问令牌 ' A6_SYSTEM_ACCESS_TOKEN
echo
read -rsp 'Sub2API 管理 key ' SUB2API_ADMIN_KEY
echo
export A6_USER_ID A6_SYSTEM_ACCESS_TOKEN SUB2API_ADMIN_KEY
```

准备首批绑定有三个步骤。

1. 使用已有的专用 token 时，准备两个 0600 JSON 对象。它们都以十进制商户 ID 字符串为键，`token-map.json` 的值为 A6 数字 token ID，`inference-keys.json` 的值为该 token 的完整推理 key。需要新建时，先审阅上述 `a6_provision.py` 的离线输出，再对同一命令显式加入 `--apply`。它为每个审核过的商户创建一个只允许此模型、使用主钱包的专用 token，保存两个映射及幂等回执。
2. 在 A6 买方管理页面把每个专用 token 的此模型固定到批准的供应商和渠道，关闭智能回退，核对没有重叠的订阅路由。连续现货模式使用按量结算，pin 的自动接受范围为 `percentage_bps` 的 `100000`（相对基准价最多上涨 1000%）。核对自己的预算及该价格规则，再启用这一模式。所有首批 pin 都需能实际解析到批准的渠道。
3. 使用原生 admin 导入专用账号。可以先运行离线 `render` 查看导入文件，随后 `install` 会写入本实例、逐个回读账号和分组归属。导入包包含推理凭据，保存在私有目录中。

```bash
KEYS="$PRIVATE/a6-keys/inference-keys.json"
TOKENS="$PRIVATE/a6-keys/token-map.json"
python native_pool.py render --plan "$PLAN" --keys "$KEYS" --out "$PRIVATE/native-import.json"
python native_pool.py install --admin-url "$SUB2API_ADMIN_URL" --group-id "$A6_GROUP_ID" \
    --plan "$PLAN" --keys "$KEYS" --out "$PRIVATE/native-inventory.json"
```

安装本地所有权登记前，控制器会重新核验买方身份、可执行价格、pin、实际路由、完整 key、原生组和渠道、原生私有导出中的对应凭据。A6 的 key 回读接口使用 POST。两次命令都只读取远端，第二次的 `--apply` 将核验结果写入本地。

```bash
python -m live.procurement.bootstrap --config "$PRIVATE/monitor.json" --plan "$PLAN" \
    --token-map "$TOKENS" --keys "$KEYS"
python -m live.procurement.bootstrap --config "$PRIVATE/monitor.json" --plan "$PLAN" \
    --token-map "$TOKENS" --keys "$KEYS" --apply
```

## 启动和运行

从完成核验的部署环境启动控制器。`once` 会执行完整周期并尝试发布原生策略。`watch` 持续运行，独立轮询原生健康和 A6 报价。当完整行情、双端用量、预算以及供应商资格均满足条件时，控制器能增购新的固定商户。它先登记幂等操作，回读买方 key、pin 和原生账号，再将账号纳入可发布范围。主钱包余额适用于整个 A6 买方账号，账户自身的消费限制由运营者设置。

```bash
python live/monitor/runner.py --config "$PRIVATE/monitor.json" once
python live/monitor/runner.py --config "$PRIVATE/monitor.json" watch
```

在另一个终端可运行 `status` 查看当前策略、健康和原生提交回执。`state/status.json` 记录各阶段结果，`state/policy.json` 和 `state/health.json` 都带版本、采样时间与有效期。持久恢复依赖 `private/procurement/current` 的完整私有代际和同目录中的未完成交易记录。应把 `private/` 和 `state/` 一并纳入有访问控制的备份，实际交易与账单写入这些运行目录。

采用 systemd 用户服务时，可安装仓库中的 unit，并在 `~/.config/a6-dispatch/controller.env` 设置上文的环境变量及 `A6_PYTHON`、`A6_RUNNER`、`A6_MONITOR_CONFIG`。这三项分别填写虚拟环境解释器、`live/monitor/runner.py` 和生成的 `private/monitor.json` 的绝对路径，文件模式设为 0600。[systemd 用户服务](../live/monitor/a6-dispatch-monitor.service)

## 行情、工作台和只读接入

行情进程自己的 API 请求只访问公开目录和报价。下列命令将行情写入工作台使用的 `state/portfolio`。将工作台的 registry 导出目录对准 `state/workspace-config` 后，观察列表的启用、暂停和新增都会反映到轮询计划中。仅使用静态观察列表时可省略 `--registry` 参数。

```bash
python live/portfolio/worker.py --config "$PRIVATE/portfolio.json" \
    --state "$STATE/portfolio" --registry "$STATE/workspace-config/models.json" watch
```

只读代理在 `127.0.0.1:8002` 监听，`A6_READ_BROKER_PORT` 可改端口。它从 `$A6_APP_ROOT/private/sub2.env` 读取 `SUB2API_ADMIN_KEY`，从 `private/sub2-read.env` 读取独立的观察凭据，从 `state/procurement-scope/owned.json` 限定可观测分组、渠道及账号。初始化已生成观察凭据。首次启用代理时，可在当前私有目录创建仅所有者可读的原生管理凭据文件。

```bash
( set -o noclobber; umask 077; printf 'SUB2API_ADMIN_KEY=%s\n' "$SUB2API_ADMIN_KEY" > "$PRIVATE/sub2.env" )
python live/stack/read_broker.py
```

使用工作台的 Docker Compose 时，可直接加入[只读接入配置](../live/stack/observer.compose.yaml)。它让代理与 observer 共享回环网络，把工作台模型目录卷直接挂给行情进程。镜像使用 UID/GID 1000。宿主机的控制器文件要归同一映射用户所有。给 `A6_BROKER_NATIVE_ORIGIN` 填写从容器可访问的原生管理 HTTPS 源站；当原生管理服务也在这个网络命名空间里时，可填写它的回环地址。先完成上文的本地登记，并确保 `private/sub2.env` 已存在。

```bash
read -rp '容器可达的 Sub2API 管理源站 ' A6_BROKER_NATIVE_ORIGIN
export A6_BROKER_NATIVE_ORIGIN
docker compose -f compose.yaml -f live/stack/observer.compose.yaml build init reader
docker compose -f compose.yaml -f live/stack/observer.compose.yaml up -d
docker compose -f compose.yaml -f live/stack/observer.compose.yaml exec reader python -m live.stack.read_broker --probe
```

选择宿主机原生部署时，在共享同一回环网络的另一终端运行 `python live/stack/read_broker.py --probe` 可验证实际分组投影。给工作台 observer 传 `--broker-key-file` 时使用独立的 `sub2-read.env`，挂载 `state/` 供其读取。容器方案中，代理和 observer 须能通过同一个网络命名空间的回环地址通信。观察器只需要状态文件与代理的只读凭据。工作台和 PostgreSQL 的启动步骤见[项目说明](../README.md)。

可选的原生采购页读取 observer 的 `/api/model` 快照，默认 `A6_OBSERVER_ORIGIN=http://127.0.0.1:8001`，使用工作台生成的 `WORKSPACE_OBSERVER_TOKEN_FILE`。把 `A6_NATIVE_PAGES` 指向原生系统受管理员鉴权的 Markdown 页面目录，运行 `python live/console/procurement_page.py --once` 可生成一份，去掉 `--once` 会每分钟更新。菜单 SQL 在原生数据库内注册该页面，保留已有菜单项。[采购页生成器](../live/console/procurement_page.py) · [原生管理菜单 SQL](../live/console/install_purchase_menu.sql)

## 本地验证

这些测试使用临时私有目录和进程内的模拟 API，覆盖价格和额度核验、首次注册、幂等恢复、求解、原生发布、密钥隔离和失败状态。

```bash
python -m unittest discover -s live/procurement
python -m unittest discover -s live/monitor
python -m unittest discover -s live/portfolio
python -m unittest discover -s live/console
python -m unittest discover -s live/stack
```

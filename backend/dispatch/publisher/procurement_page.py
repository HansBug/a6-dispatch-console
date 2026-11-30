"""Publish a read-only purchase ledger for Sub2API's authenticated custom Markdown page."""

import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dispatch.dispatch_config import ACTIVE_MODEL as MODEL, CHANNEL_ID, GROUP_ID, origin
SLUG = "a6-purchase-budget"
SOURCE = origin(os.environ.get("A6_OBSERVER_ORIGIN", "http://127.0.0.1:8001")) + "/api/model?" + urlencode(
    {"model": MODEL, "hours": 24}
)
ZONE = timezone(timedelta(hours=8))
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())
LOG = logging.getLogger("a6.native.purchase")
TITLE = "# A6 采购与派单"
MISSING = "待核验"


def number(value):
    if type(value) not in (int, float) or not Decimal(str(value)).is_finite():
        return None
    return Decimal(str(value))


def money(value):
    amount = number(value) if not isinstance(value, Decimal) else value
    if amount is None:
        return MISSING
    return ("-" if amount < 0 else "") + f"${abs(amount):.6f}"


def pct(value):
    if value is None:
        return MISSING
    if 0 < value < Decimal("0.01"):
        return "<0.01%"
    return f"{value:.2f}".rstrip("0").rstrip(".") + "%"


def stamp(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("timestamp without timezone")
    return t


def local(t):
    return t.astimezone(ZONE).strftime("%Y-%m-%d %H:%M:%S")


def units(value, rate):
    return money(Decimal(value) / rate) if type(value) is int else MISSING


def projected_spend(merchants, decision, routing):
    """Compute spend percentages and weighted cost for one standard workload."""
    shares, average, _ = spend_forecast(merchants, decision, routing)
    return shares, average


def spend_forecast(merchants, decision, routing):
    revision = routing.get("revision")
    if not revision or routing.get("serving") is not True:
        return {}, None, "当前首派配置尚未核验"
    if not decision.get("revision"):
        return {}, None, "尚未读取当前首派版本的决策评分"
    if decision.get("revision") != revision:
        return {}, None, "决策评分与当前首派配置的版本不同"
    identity_fields = ("account_id", "supplier_id", "channel_id", "listing_id")
    scores = {}
    for row in decision.get("accounts", []):
        identity = tuple(row.get(k) for k in identity_fields)
        if all(type(v) is int and v > 0 for v in identity):
            if identity in scores:
                return {}, None, "决策评分中存在重复的账号和挂牌身份"
            scores[identity] = number(row.get("cost_per_attempt"))
    amounts = {}
    total_share = Decimal(0)
    for m in merchants:
        share = number(m.get("effective_share"))
        if share is None or not 0 <= share <= 100:
            return {}, None, "当前账号的首派份额尚未完整核验"
        if share > 0:
            identity = tuple(m.get(k) for k in identity_fields)
            cost = scores.get(identity)
            if cost is None or cost < 0:
                supplier = m.get("supplier_id")
                account = f"S{supplier} 的已绑定账号" if type(supplier) is int and supplier > 0 else "生效商户账号"
                return {}, None, f"{account}缺少已核验的预计单笔采购费"
            amounts[m["account_id"]] = share * cost
            total_share += share
    total = sum(amounts.values())
    if abs(total_share - 100) > Decimal("0.01"):
        return {}, None, "已核验的目标首派份额合计与 100% 不符"
    if total <= 0:
        return {}, None, "已核验的预计采购费合计为零"
    return {
        m["account_id"]: 100 * amounts.get(m["account_id"], 0) / total
        for m in merchants
    }, total / total_share, None


def render(doc, now):
    if (doc["model"], doc["group_id"], doc["channel_id"]) != (MODEL, GROUP_ID, CHANNEL_ID):
        raise ValueError("unexpected pool")
    o = doc["overview"]
    procurement, routing = o.get("procurement") or {}, o["routing"]
    if procurement.get("profile") == "continuous" or routing.get("continuity_first") is True:
        return continuous_page(doc, now)
    before, as_of = stamp(procurement["as_of"]), stamp(doc["as_of"])
    if any(t > now + timedelta(seconds=10) for t in (before, as_of)):
        raise ValueError("future observation")
    rate = o["budget"]["quota_per_usd"]
    if type(rate) is not int or rate <= 0:
        raise ValueError("invalid quota conversion")
    pool = procurement["a6_budget"]
    if not isinstance(pool.get("accounts"), dict):
        raise TypeError("missing funding accounts")
    fresh = (now - before) <= timedelta(minutes=10)
    live = (
        (now - as_of) <= timedelta(minutes=2)
        and routing.get("serving") is True
        and all(stamp(routing[k]) > now for k in ("expires_at", "health_expires_at"))
    )
    members = o["merchants"]
    decision = doc["insights"].get("decision") or {}
    mix, weighted_cost = (
        projected_spend(members, decision, routing) if live else ({}, None)
    )
    policy = decision.get("policy") or {}
    profile_in, profile_out = (
        number(policy.get(k)) for k in ("input_million", "output_million")
    )
    rows = sorted(
        members,
        key=lambda m: (
            -(m.get("effective_share") or 0),
            m.get("role") != "standby",
            m["supplier_id"],
        ),
    )
    stats = o.get("stats") or {}
    native = procurement.get("native_quotas") or {}
    data = [
        TITLE,
        "",
        f"原生分组 #{GROUP_ID} · 渠道 #{CHANNEL_ID} · `{MODEL}`　双端观测 {local(as_of)}（北京时间）。",
        f"A6 资金记录 {local(before)}（北京时间）{'' if fresh else '，记录已过期，仅供回顾'}。本页每分钟生成，刷新可读取最新一版。",
        "",
        "| 实验池总预算 | 已授权给专用 key | A6 累计已用 | 各 key 净剩余 | 可新分配 |",
        "| ---: | ---: | ---: | ---: | ---: |",
        "| "
        + " | ".join(
            units(pool.get(k), rate)
            for k in (
                "hard_units",
                "allocated_lifetime_units",
                "used_units",
                "remaining_units",
                "available_to_allocate_units",
            )
        )
        + " |",
        "",
        f"1 美元 = {rate:,} A6 单位。净剩余按带符号余额合计，单笔结算可以让一把 key 短时超出授权。",
        (
            f"近 24 小时已匹配 {stats.get('verified_completed_count', MISSING)} 笔完成回执，合计 {money(stats.get('verified_completed_spend_usd'))}。"
            f"原生账号内部计量上限合计 {money(native.get('native_account_quota_usd'))}。"
        ),
        "",
        "## 各商户的采购与派单",
        "",
        "| 商户 / 原生账号 | 生效首派份额 | 预计支出占比¹ | A6 授权上限 | A6 累计已用 | A6 剩余 | 近 24h 已核采购费 | 账号并发上限 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for m in rows:
        aid, sid = m["account_id"], m["supplier_id"]
        if type(aid) is not int or type(sid) is not int:
            raise ValueError("invalid merchant binding")
        key = pool["accounts"].get(str(sid), {})
        # A missing observation must not look like zero dollars.
        remaining = key.get("remaining_units")
        role = (
            " · 额度耗尽"
            if type(remaining) is int and remaining <= 0
            else " · 备用"
            if live and m.get("role") == "standby"
            else ""
        )
        share = pct(number(m.get("effective_share"))) if live else MISSING
        allocation = [
            units(key.get(k), rate)
            for k in ("allocated_lifetime_units", "used_units", "remaining_units")
        ]
        spend = money(m.get("spend_usd")) if m.get("spend_complete") else MISSING
        data.append(
            "| "
            + " | ".join(
                [
                    f"S{sid} / #{aid}{role}",
                    share,
                    pct(mix.get(aid)),
                    *allocation,
                    spend,
                    str(m.get("concurrency") or MISSING),
                ]
            )
            + " |"
        )
    data += [
        "",
        "¹ 用当前生效首派份额 × 该商户标准负载的预计 A6 采购费，再除以全部商户该项的合计。估算包含报价与缓存假设，已核采购费取 A6 账单。",
    ]
    if weighted_cost is not None and profile_in is not None and profile_out is not None:
        data += [
            f"本轮统一计价基准为 {profile_in * 1_000_000:,.0f} 个输入和 {profile_out * 1_000_000:,.0f} 个输出 token，按当前派单组合预计 {money(weighted_cost)}。单笔实付随实际 token 用量变化。"
        ]
    data += [
        "",
        "## 限额如何生效",
        "",
        "- 首派份额用于新独立请求的加权调度。会话续接沿用已有账号，账号并发上限限制同一时刻的在途数量。",
        "- A6 授权上限是专用 key 的资金授权。实际采购消耗随 token、缓存和商户报价结算。",
        "- 原生账号列表的“原生额度”是 Sub2API 自己的计量上限。下游用户余额、下游 API key 限额另行计算。",
        "",
        f"[查看原生账号](/admin/accounts?group={GROUP_ID}) · [查看原生渠道](/admin/channels)",
    ]
    return "\n".join(data) + "\n"


def continuous_page(doc, now):
    overview = doc["overview"]
    routing = overview["routing"]
    procurement = overview.get("procurement") or {}
    budget = procurement.get("a6_budget") or {}
    decision = (doc.get("insights") or {}).get("decision") or {}
    stats = overview.get("stats") or {}
    merchants = sorted(overview.get("merchants") or [], key=lambda m: (
        -(m.get("effective_share") or 0), m.get("role") != "standby", m["supplier_id"]))
    snapshot_time = stamp(doc["as_of"])
    recent = timedelta(seconds=-10) <= now - snapshot_time <= timedelta(minutes=2)
    active = routing.get("serving") is True and recent
    price_mix, average, forecast_reason = (
        spend_forecast(merchants, decision, routing) if active else ({}, None, "当前首派快照尚未确认在服或已过期")
    )
    rate = budget.get("quota_per_usd") or (overview.get("budget") or {}).get("quota_per_usd")
    if type(rate) is not int or rate <= 0:
        rate = None
    wallet = money(budget.get("global_balance_usd"))
    wallet_at = budget.get("wallet_verified_at")
    wallet_check = local(stamp(wallet_at)) if wallet_at else MISSING
    if wallet_at and (budget.get("wallet_read_unavailable") or now - stamp(wallet_at) > timedelta(minutes=10)):
        wallet_check += "（上次观测）"
    used = units(budget.get("used_units"), rate) if rate else MISSING
    state = routing.get("continuity_state")
    status = {"protected": "有单商户故障接管能力", "degraded": "冗余降级，继续按可用容量派单"}.get(state)
    status = (status or "正在派单") if active else ("当前暂停首派" if recent and routing.get("serving") is False else MISSING)
    data = [TITLE, "", f"分组 #{GROUP_ID} · 渠道 #{CHANNEL_ID} · `{MODEL}`　{local(snapshot_time)}（北京时间）　{status}", "",
            "| A6 主账户余额 | 余额观测时间 | 受管 key 累计实扣 | 近 24 小时已对账 |",
            "| ---: | --- | ---: | ---: |",
            f"| {wallet} | {wallet_check} | {used} | {money(stats.get('verified_completed_spend_usd'))} |", "",
            "## 商户首派和结算", "",
            "| 商户 / 账号 | 目标首派 | 实际首派¹ | 预计支出占比 | 近 24h 已核采购费 | A6 key | 自动接受涨价 |",
            "| --- | ---: | ---: | ---: | ---: | --- | --- |"]
    for row in merchants:
        aid, sid = row["account_id"], row["supplier_id"]
        key = (budget.get("accounts") or {}).get(str(sid)) or {}
        if key.get("account_id") not in (None, aid):
            key = {}
        role = " · 备用" if row.get("role") == "standby" and active and not row.get("effective_share") else ""
        unlimited = key.get("unlimited_quota")
        if unlimited is True:
            funding = "不限额"
        elif unlimited is False and rate is not None:
            funding = "限额 · " + units(key.get("remaining_units"), rate)
        else:
            funding = MISSING
        band = number(key.get("auto_accept_bps"))
        acceptance = {True: "已开启", False: "未开启"}.get(key.get("auto_accept"), MISSING)
        if key.get("auto_accept") is True and band is not None:
            acceptance += " · +" + pct(band / 100)
        data.append("| " + " | ".join((
            f"S{sid} / #{aid}{role}", pct(number(row.get("effective_share"))) if active else MISSING,
            pct(number(row.get("observed_new_share"))), pct(price_mix.get(aid)),
            money(row.get("spend_usd")) if row.get("spend_complete") else MISSING, funding, acceptance
        )) + " |")
    count = stats.get("native_new_attempts")
    sample = f"{count} 笔" if type(count) is int else MISSING
    data += ["", f"¹ 实际首派来自过去 24 小时的原生新请求，样本 {sample}。续接请求沿用已有账号。",
             "", "预计支出占比根据各商户首派份额与预计单笔成本计算，实际费用以 A6 账单为准。"]
    if average is not None:
        data += [f"按本轮输入、输出和缓存结构，平均每个新请求预计采购费 {money(average)}。"]
    elif forecast_reason:
        data += [f"预计支出占比暂缺。{forecast_reason}。"]
    data += ["", f"[查看原生账号](/admin/accounts?group={GROUP_ID}) · [查看渠道配置](/admin/channels)"]
    return "\n".join(data) + "\n"


def save(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.read_text() == text:
            return
    except FileNotFoundError:
        pass
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as tmp:
        pending = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.chmod(pending, 0o644)
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def main(path, interval):
    last = ""
    while True:
        now = datetime.now(timezone.utc)
        try:
            token = Path(os.environ["WORKSPACE_OBSERVER_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
            if not token or not token.isascii() or any(c.isspace() for c in token):
                raise ValueError("invalid observer credential")
            req = Request(SOURCE, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
            with HTTP.open(req, timeout=12) as resp:
                payload = resp.read((8 << 20) + 1)
            if len(payload) > 8 << 20:
                raise ValueError("snapshot too large")
            last = render(json.loads(payload), now)
            text = last
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
            LOG.warning("Purchase snapshot unavailable (%s)", type(exc).__name__)
            if not last and path.exists():
                old = path.read_text()
                if old.startswith(TITLE + "\n") and "本次读取失败" not in old:
                    last = old
            body = (
                last.removeprefix(TITLE).lstrip()
                if last
                else "资金与调度记录尚待核验。"
            )
            text = f"{TITLE}\n\n> 本次读取失败（{local(now)}）。以下为最近可用记录。\n\n{body}"
        save(path, text)
        if not interval:
            return
        time.sleep(interval)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main(Path(os.environ.get("A6_NATIVE_PAGES", "/pages")) / (SLUG + ".md"), 0 if "--once" in sys.argv else 60)

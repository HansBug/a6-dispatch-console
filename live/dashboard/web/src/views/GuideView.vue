<script setup lang="ts">
import Card from 'primevue/card'
import { BookOpen, Database, Layers3, LockKeyhole } from '@lucide/vue'
</script>
<template>
  <div class="workspace-stack guide-layout">
    <Card class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>登记与采样</h2>
            <p>精确型号、协议和数据来源</p>
          </div>
          <Layers3 :size="21" /></div></template
      ><template #content>
        <ol>
          <li>
            在模型设置中填入 A6
            挂牌使用的精确型号和协议，点击“核验型号与协议”。核验结果包含具体商户、渠道、挂牌和采样时间。
          </li>
          <li>
            保存显示名称、厂商、采样间隔和有效期。新登记的型号进入市场观察。原生服务的分组、渠道和已核验用量显示在各模型工作台。
          </li>
          <li>观察模型可暂停采样。行情保留原始采样时间和有效期，采集失败时显示最近一次可用的独立快照。</li>
        </ol>
        <a href="#settings" class="card-next">打开模型设置 →</a></template
      ></Card
    >
    <Card class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>行情与真实用量</h2>
            <p>读懂价格、首字、可用率与缓存</p>
          </div>
          <BookOpen :size="21" /></div
      ></template>
      <template #content
        ><dl class="guide-facts">
          <div>
            <dt>公开报价</dt>
            <dd>
              输入、输出和缓存价格使用 USD / 百万
              token。行情与分布均来自所选精确型号；样本数随挂牌范围与披露情况变动。
            </dd>
          </div>
          <div>
            <dt>时间窗口</dt>
            <dd>
              1、6、24 小时控制本地用量和采样历史。A6 的 24 小时指标与三个已完成四小时窗口使用各自的市场时间。
            </dd>
          </div>
          <div>
            <dt>市场散点</dt>
            <dd>
              选择两轴、缩放或查看全量。点击挂牌可查看商户与官方报价。市场、采购和原生视图共用商户登记颜色与编号。
            </dd>
          </div>
          <div>
            <dt>空值</dt>
            <dd>“—”表示待核或无样本。实际零值和已记录零次分别保留。</dd>
          </div>
        </dl></template
      ></Card
    >
    <Card class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>采购与核账</h2>
            <p>模型预测、风险场景与账本</p>
          </div>
          <Database :size="21" /></div
      ></template>
      <template #content
        ><dl class="guide-facts">
          <div>
            <dt>采购演算</dt>
            <dd>
              检查单个商户的标准负载、缓存读占比、完成概率及首字时间。求解器在质量、容量和集中度约束下评估每次成功交付的现金与时延等值。
            </dd>
          </div>
          <div>
            <dt>单故障预案</dt>
            <dd>可切换已保存的停供场景。无可行解时，查看合格故障域数量、所需数量及适用的风险条件。</dd>
          </div>
          <div>
            <dt>支出来源</dt>
            <dd>原生核账记录按已匹配回执计算。采购账本另列上游累计实耗和完整账本窗口的未关联记录。</dd>
          </div>
        </dl>
        <a href="#ledger" class="card-next">打开采购与账本 →</a></template
      ></Card
    >
    <Card class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>账号与权限</h2>
            <p>登记表和颜色配置由 PostgreSQL 持久保存</p>
          </div>
          <LockKeyhole :size="21" /></div
      ></template>
      <template #content
        ><dl class="guide-facts">
          <div>
            <dt>查看者</dt>
            <dd>查看运行信息和配置。</dd>
          </div>
          <div>
            <dt>运维员</dt>
            <dd>核验、登记和维护市场观察型号。</dd>
          </div>
          <div>
            <dt>管理员</dt>
            <dd>管理模型、用户、角色及全局商户颜色。</dd>
          </div>
          <div>
            <dt>并发编辑</dt>
            <dd>保存操作校验配置版本。若其他人先提交，可载入最新配置，再检查并提交自己的草稿。</dd>
          </div>
        </dl>
        <a class="card-next" href="#account">账号与登录 →</a></template
      ></Card
    >
  </div>
</template>

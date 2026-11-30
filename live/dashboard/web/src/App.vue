<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElConfigProvider } from 'element-plus/es/components/config-provider/index'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import Button from 'primevue/button'
import Menu from 'primevue/menu'
import SelectButton from 'primevue/selectbutton'
import Drawer from 'primevue/drawer'
import type { MenuItem } from 'primevue/menuitem'
import {
  BookOpen,
  Settings2,
  UserRound,
  UsersRound,
  Activity,
  ArrowUpRight,
  Boxes,
  ChartNoAxesCombined,
  ChevronRight,
  CircleDollarSign,
  Gauge,
  Layers3,
  LayoutDashboard,
  Menu as MenuIcon,
  Network,
  PanelLeftClose,
  RadioTower,
  RefreshCw,
  Server,
  WalletCards,
  Waypoints,
} from '@lucide/vue'
import { useFeed } from './feed'
import { checkSession, isAdmin, sessionReady, sessionLoading, sessionError, signedIn } from './control'
import { nativeLink, timeText } from './presentation'
import { identity, nativeState, poolName, proto } from './modelDisplay'
import { modelHref, modelTabs, parseRoute, type Route } from './navigation'
import type { Listing } from './schema'
import PortfolioView from './views/PortfolioView.vue'
import LoadState from './components/LoadState.vue'
import ReadFailure from './components/ReadFailure.vue'
import { lazyView } from './lazyView'
const ModelOverview = lazyView(() => import('./views/ModelOverview.vue'), '模型概览')
const AccountView = lazyView(() => import('./views/AccountView.vue'), '工作区账号')
const SettingsView = lazyView(() => import('./views/SettingsView.vue'), '模型与商户设置')
const UsersView = lazyView(() => import('./views/UsersView.vue'), '用户管理')
const GuideView = lazyView(() => import('./views/GuideView.vue'), '使用文档')
const MarketView = lazyView(() => import('./views/MarketView.vue'), '市场分析')
const ProcurementView = lazyView(() => import('./views/ProcurementView.vue'), '采购演算')
const UsageView = lazyView(() => import('./views/UsageView.vue'), '用量与结算')
const NativeView = lazyView(() => import('./views/NativeView.vue'), '原生配置')
const GlobalView = lazyView(
  () => import('./views/GlobalView.vue'),
  () => names[route.value.section] ?? '全局运行记录',
)
const MarketProcurement = lazyView(() => import('./views/MarketProcurement.vue'), '市场采购试算')
const MerchantDrawer = lazyView(() => import('./components/MerchantDrawer.vue'), '商户详情', true)
const PublicOfferDrawer = lazyView(() => import('./components/PublicOfferDrawer.vue'), '挂牌详情', true)
const route = ref<Route>(parseRoute(location.hash))
const { registry, details, selected, visibleWindow, hours, errors, loading, auto, refresh } = useFeed(route)
const chosen = ref<number | null>(null),
  quote = ref<Listing | null>(null),
  focus = ref<number | null>(null),
  mobileOpen = ref(false)
const globals = [
  { key: 'portfolio', label: '运营总览', glyph: LayoutDashboard, url: '#portfolio' },
  { key: 'ledger', label: '采购与账本', glyph: WalletCards, url: '#ledger' },
  { key: 'infrastructure', label: '基础设施', glyph: Network, url: '#infrastructure' },
  { key: 'pressure', label: '压力验证', glyph: Gauge, url: '#pressure' },
]
const names: Record<string, string> = {
  portfolio: '运营总览',
  ledger: '采购与账本',
  infrastructure: '基础设施',
  pressure: '压力验证',
  settings: '模型与商户设置',
  users: '用户管理',
  guide: '使用文档',
  account: '工作区账号',
}
const subtitles: Record<string, string> = {
  portfolio: '市场供给、原生服务与采购支出的统一视图',
  ledger: '跨模型查看实际采购费、客户计费与共享预算',
  infrastructure: 'Sub2API 原生容量、服务状态与控制面观测',
  pressure: '隔离压力场景与原生在线容量的核验记录',
  settings: '市场观察型号、采样计划与跨模型商户配色',
  users: '账号、角色与登录状态',
  guide: '接入型号、阅读行情与核对采购记录',
  account: '登录状态与账号安全',
}
const mainMenu = computed<MenuItem[]>(() => globals)
const configMenu = computed<MenuItem[]>(() => [
  { key: 'settings', label: '模型与商户设置', url: '#settings', glyph: Settings2 },
  ...(isAdmin.value ? [{ key: 'users', label: '用户管理', url: '#users', glyph: UsersRound }] : []),
  { key: 'guide', label: '使用文档', url: '#guide', glyph: BookOpen },
  { key: 'account', label: signedIn.value ? '我的账号' : '账号登录', url: '#account', glyph: UserRound },
])
const operational = computed(() => !['settings', 'account', 'users', 'guide'].includes(route.value.section))
const modelMenu = computed<MenuItem[]>(
  () =>
    registry.value?.models.map((m) => ({
      key: m.model,
      label: poolName(m),
      url: modelHref(m.model),
      glyph: identity(m.model, m.vendor ?? m.provider).icon,
      color: identity(m.model, m.vendor ?? m.provider).color,
    })) ?? [],
)
const summary = computed(
  () =>
    registry.value?.models.find((m) => m.model === route.value.model) ??
    registry.value?.archived_models?.find((m) => m.model === route.value.model) ??
    null,
)
const title = computed(() =>
  route.value.section === 'model'
    ? summary.value
      ? poolName(summary.value)
      : route.value.model
    : names[route.value.section],
)
const globalDataReady = computed(
  () =>
    !!registry.value &&
    registry.value.models
      .filter((m) => m.group_id != null && m.native_status !== 'not_onboarded')
      .every((m) => details.value.get(m.model)?.hours === registry.value?.hours),
)
const dataReady = computed(() => {
  if (!registry.value) return false
  if (route.value.section === 'model')
    return !!selected.value && selected.value.hours === registry.value.hours
  if (['ledger', 'infrastructure', 'pressure'].includes(route.value.section)) return globalDataReady.value
  return true
})
const sourceName = computed(() =>
  route.value.section === 'model'
    ? (summary.value ? poolName(summary.value) : route.value.model) +
      ' · ' +
      (modelTabs.find((t) => t.id === route.value.tab)?.name ?? '模型记录')
    : names[route.value.section],
)
const loadingLabel = computed(() => (dataReady.value ? '正在更新' : '正在读取') + sourceName.value)
const windowNote = computed(() =>
  dataReady.value && visibleWindow.value != null
    ? '当前显示 ' + visibleWindow.value + ' 小时已读数据。此次读取 ' + hours.value + ' 小时窗口。'
    : '正在获取 ' + hours.value + ' 小时本地窗口和对应来源快照。',
)
const needsSession = computed(() => ['account', 'settings', 'users'].includes(route.value.section))
const period = [
  { label: '1 小时', value: 1 },
  { label: '6 小时', value: 6 },
  { label: '24 小时', value: 24 },
]
function onHash() {
  const next = parseRoute(location.hash)
  if (next.model !== route.value.model) focus.value = null
  const checkAccess =
    next.section !== route.value.section && ['account', 'settings', 'users'].includes(next.section)
  route.value = next
  if (checkAccess) void checkSession()
  mobileOpen.value = false
  chosen.value = null
  quote.value = null
  window.scrollTo(0, 0)
}
function closeMerchant() {
  chosen.value = null
  quote.value = null
}
function openMerchant(id: number, l?: Listing) {
  chosen.value = id
  quote.value = l ?? null
}
function calculate(id: number) {
  focus.value = id
  chosen.value = null
  quote.value = null
  if (route.value.model) location.hash = modelHref(route.value.model, 'procurement')
}
function toggleAuto() {
  auto.value = !auto.value
  if (auto.value) void refresh()
}
watch(
  title,
  (v) => {
    document.title = (v ?? '运营总览') + ' · A6 调度台'
  },
  { immediate: true },
)
onMounted(() => {
  window.addEventListener('hashchange', onHash)
})
onBeforeUnmount(() => window.removeEventListener('hashchange', onHash))
</script>
<template>
  <el-config-provider :locale="zhCn"
    ><div class="ops-shell">
      <a href="#main" class="skip" @click.prevent="($refs.main as HTMLElement)?.focus()">跳到主要内容</a>
      <aside class="ops-sidebar" aria-label="控制台侧栏">
        <a href="#portfolio" class="ops-brand"
          ><span class="brand-glyph"><Layers3 :size="25" :stroke-width="2" /></span
          ><span><b>A6 调度台</b><small>Sub2API 控制平面</small></span></a
        >
        <div class="sidebar-scroll">
          <div class="side-caption">工作区</div>
          <Menu :model="mainMenu" class="ops-nav" aria-label="工作区导航"
            ><template #item="{ item, props }"
              ><a
                v-bind="props.action"
                :href="item.url"
                :aria-current="route.section === item.key ? 'page' : undefined"
                :class="{ active: route.section === item.key }"
                ><component :is="item.glyph" :size="18" /><span>{{ item.label }}</span></a
              ></template
            ></Menu
          >
          <div class="side-caption">模型工作台</div>
          <Menu :model="modelMenu" class="ops-nav" aria-label="模型导航"
            ><template #item="{ item, props }"
              ><a
                v-bind="props.action"
                :href="item.url"
                :aria-current="route.model === item.key ? 'page' : undefined"
                :class="{ active: route.model === item.key }"
                ><span class="side-model-icon" :class="'model-' + item.color"
                  ><component :is="item.glyph" :size="16" /></span
                ><span>{{ item.label }}</span></a
              ></template
            ></Menu
          >
          <div class="side-caption">管理与帮助</div>
          <Menu :model="configMenu" class="ops-nav" aria-label="管理与帮助"
            ><template #item="{ item, props }"
              ><a
                v-bind="props.action"
                :href="item.url"
                :aria-current="route.section === item.key ? 'page' : undefined"
                :class="{ active: route.section === item.key }"
                ><component :is="item.glyph" :size="17" /><span>{{ item.label }}</span></a
              ></template
            ></Menu
          >
        </div>
        <div class="side-footer">
          <span class="link-symbol"><Server :size="17" /></span
          ><a v-if="nativeLink('channels')" :href="nativeLink('channels')" target="_blank" rel="noopener noreferrer"
            >Sub2API 管理台 <ArrowUpRight :size="15"
          /></a>
        </div>
      </aside>
      <Drawer v-model:visible="mobileOpen" header="A6 调度台" position="left" class="compact-nav"
        ><div class="mobile-links">
          <a v-for="i in mainMenu" :href="i.url" :key="i.key" @click="mobileOpen = false"
            ><component :is="i.glyph" :size="19" />{{ i.label }}</a
          >
          <hr />
          <a v-for="i in modelMenu" :href="i.url" :key="i.key" @click="mobileOpen = false"
            ><component :is="i.glyph" :size="19" />{{ i.label }}</a
          >
          <hr />
          <a v-for="i in configMenu" :href="i.url" :key="i.key" @click="mobileOpen = false"
            ><component :is="i.glyph" :size="17" />{{ i.label }}</a
          >
        </div></Drawer
      >
      <div class="ops-main">
        <header class="topline">
          <div class="breadcrumbs">
            <Button class="mobile-trigger" text rounded aria-label="打开导航" @click="mobileOpen = true"
              ><MenuIcon :size="21" /></Button
            ><span class="crumb-symbol"><Boxes :size="16" /></span><a href="#portfolio">控制中心</a
            ><ChevronRight :size="13" /><b>{{ route.section === 'model' ? '模型工作台' : title }}</b>
          </div>
          <div class="top-status">
            <span class="live-dot" :class="{ stopped: !auto }"></span
            ><button
              type="button"
              role="switch"
              :aria-checked="auto"
              aria-label="自动刷新"
              @click="toggleAuto"
            >
              {{ auto ? '自动刷新' : '刷新已暂停' }}</button
            ><span class="top-divider"></span><time>{{ timeText(registry?.as_of, 'clock') }}</time
            ><span class="tz">北京时间</span
            ><a
              class="top-account"
              href="#account"
              :aria-label="
                sessionLoading ? '正在核验登录状态' : signedIn ? '我的账号 ' + signedIn.username : '账号登录'
              "
              ><span v-if="sessionLoading" class="top-session-busy" role="status" aria-busy="true"
                ><span class="load-ring" aria-hidden="true"></span>核验会话</span
              >
              <template v-else
                ><UserRound :size="15" /><span>{{ signedIn?.username ?? '登录' }}</span></template
              ></a
            >
          </div>
        </header>
        <main ref="main" tabindex="-1" class="workspace">
          <div class="work-header">
            <div>
              <div class="title-with-badge">
                <span
                  v-if="summary && route.section === 'model'"
                  class="heading-model-icon"
                  :class="'model-' + identity(summary.model, summary.vendor ?? summary.provider).color"
                  ><component
                    :is="identity(summary.model, summary.vendor ?? summary.provider).icon"
                    :size="29"
                /></span>
                <h1>{{ title }}</h1>
                <span
                  v-if="summary && route.section === 'model'"
                  class="state-pill"
                  :class="summary.native_status === 'serving' ? 'good' : 'neutral'"
                  >{{ nativeState(summary.native_status) }}</span
                >
              </div>
              <p v-if="route.section === 'model' && summary">
                <code>{{ summary.model }}</code
                ><i>·</i>{{ proto(summary.protocol) }}
              </p>
              <p v-else>{{ subtitles[route.section] }}</p>
            </div>
            <div v-if="operational" class="time-controls">
              <span class="window-legend">本地用量与历史</span
              ><SelectButton
                v-model="hours"
                :options="period"
                :allow-empty="false"
                option-label="label"
                option-value="value"
                aria-label="本地用量与历史时间窗"
              /><Button
                outlined
                severity="secondary"
                class="refresh-now"
                aria-label="立即刷新"
                title="立即刷新"
                @click="refresh"
                ><RefreshCw :size="16" :class="{ spins: loading }"
              /></Button>
            </div>
          </div>
          <ReadFailure
            v-if="(operational || route.section === 'settings') && (errors.registry || errors.detail)"
            label="观测读取失败"
            :note="
              [
                errors.registry,
                errors.detail,
                dataReady && visibleWindow != null
                  ? '当前显示最近成功读取的 ' + visibleWindow + ' 小时窗口。'
                  : '可以重新读取当前视图。',
              ]
                .filter(Boolean)
                .join(' · ')
            "
            @retry="refresh"
          />
          <LoadState
            v-if="operational && loading"
            :label="loadingLabel"
            :note="windowNote"
            :compact="dataReady"
          />
          <ReadFailure
            v-if="needsSession && sessionError"
            label="登录状态读取失败"
            :note="sessionError"
            @retry="checkSession"
          />
          <LoadState
            v-if="needsSession && sessionLoading"
            label="正在检查登录状态与操作权限"
            :compact="sessionReady"
          />
          <template v-if="needsSession && (!sessionReady || sessionLoading || sessionError)" />
          <AccountView v-else-if="route.section === 'account'" />
          <template v-else-if="route.section === 'settings'">
            <LoadState
              v-if="loading"
              label="正在更新设置的公开观测记录"
              :compact="!!registry || !!signedIn"
            />
            <SettingsView
              :registry="registry"
              :public-busy="loading"
              :public-error="!!errors.registry"
              @changed="refresh"
            />
          </template>
          <UsersView v-else-if="route.section === 'users'" /><GuideView
            v-else-if="route.section === 'guide'"
          />
          <template v-else-if="registry">
            <PortfolioView v-if="route.section === 'portfolio'" :registry="registry" />
            <template v-else-if="route.section !== 'model'">
              <GlobalView v-if="dataReady" :registry="registry" :details="details" :section="route.section" />
            </template>
            <template v-else-if="summary">
              <nav class="model-tabs" aria-label="模型视图">
                <a
                  v-for="t in modelTabs"
                  :key="t.id"
                  :href="modelHref(summary.model, t.id)"
                  :aria-current="route.tab === t.id ? 'page' : undefined"
                  >{{ t.name }}</a
                >
              </nav>
              <template v-if="dataReady && selected">
                <ModelOverview
                  v-if="route.tab === 'overview'"
                  :summary="summary"
                  :detail="selected"
                  @merchant="openMerchant"
                />
                <MarketView
                  v-else-if="route.tab === 'market'"
                  :key="summary.model"
                  :model="summary.model"
                  :data="selected.overview ?? null"
                  :insights="selected.insights ?? null"
                  :market="selected.market ?? null"
                  @merchant="openMerchant"
                />
                <template v-else-if="route.tab === 'procurement'">
                  <ProcurementView
                    v-if="selected.overview"
                    :data="selected.overview"
                    :insights="selected.insights ?? null"
                    :focus-id="focus"
                    @merchant="openMerchant"
                  />
                  <MarketProcurement v-else :summary="summary" :detail="selected" />
                </template>
                <UsageView
                  v-else-if="route.tab === 'usage' && selected.overview"
                  :data="selected.overview"
                  @merchant="openMerchant"
                />
                <NativeView
                  v-else-if="route.tab === 'native' && selected.overview"
                  :data="selected.overview"
                />
                <div v-else class="honest-empty">
                  <span class="empty-symbol"><Server :size="28" /></span>
                  <h2>
                    {{
                      summary.native_status === 'not_onboarded' ? '该模型尚未接入原生服务' : '原生记录待核验'
                    }}
                  </h2>
                  <p>
                    {{
                      summary.native_status === 'not_onboarded'
                        ? '该型号保留独立的市场行情和采购试算。接入原生分组后可查看实际用量、账单与发布历史。'
                        : '请参考该模型的数据源状态和最近一次采样时间。'
                    }}
                  </p>
                  <a class="tiny-link" :href="modelHref(summary.model, 'market')">查看该模型市场 →</a>
                </div>
              </template>
            </template>
            <div v-else-if="!loading && !errors.registry && !errors.detail" class="honest-empty">
              <h2>未登记的模型</h2>
              <p>当前登记表中没有这个精确型号。</p>
              <a class="tiny-link" href="#portfolio">返回运营总览 →</a>
            </div>
          </template>
          <footer class="workspace-footer">
            <span>Sub2API · A6</span><span>数据读取 {{ timeText(registry?.as_of) }} · 北京时间</span>
          </footer>
        </main>
      </div>
      <MerchantDrawer
        v-if="chosen != null && selected?.overview"
        :id="chosen"
        :quoted="quote"
        :data="selected.overview"
        :insights="selected.insights ?? null"
        @close="closeMerchant"
        @calculate="calculate"
      />
      <PublicOfferDrawer
        v-else-if="chosen != null && quote && route.model"
        :offer="quote"
        :model="route.model"
        :as-of="summary?.market_as_of"
        @close="closeMerchant"
      /></div
  ></el-config-provider>
</template>

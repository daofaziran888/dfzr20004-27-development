<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-if="pipelineLabels[meta.key]"
              class="link"
              type="button"
              :data-testid="`progress-${row.id}`"
              @click="loadPipeline(row)"
            >
              {{ pipelineLabels[meta.key].label }}
            </button>
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <section v-if="showPipeline && pipelineData" class="pipeline-panel" data-testid="pipeline-panel">
      <header class="page-actions">
        <strong>{{ pipelineLabels[meta.key]?.label }}</strong>
        <button class="btn ghost" type="button" data-testid="pipeline-close" @click="closePipeline">
          收起
        </button>
      </header>
      <pre class="pipeline-body">{{ JSON.stringify(pipelineData, null, 2) }}</pre>
    </section>

    <div v-if="actionPrompt" class="modal-backdrop" data-testid="action-modal">
      <form class="modal" @submit.prevent="submitActionPrompt">
        <h3>{{ actionPrompt.action }} · {{ actionPrompt.row.id }}</h3>
        <label v-for="field in actionParamFields[meta.key] ?? []" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-model="actionValues[field]"
            :data-testid="`action-param-${field}`"
            :placeholder="field === 'manifest_id' ? '留空表示签收全部待接转运单' : `填写${field}`"
          />
        </label>
        <p class="page-desc">
          装船重量留空按托运重量整票装船；“装船状态”可填装船中或已装船。
        </p>
        <div class="page-actions">
          <button class="btn" type="button" @click="closeActionPrompt">取消</button>
          <button class="btn primary" data-testid="submit-action" type="submit">确认</button>
        </div>
      </form>
    </div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <!-- 跨模块引用字段输入 -->
        <label v-for="ref in refFields" :key="ref" class="create-field">
          <span>{{ ref }}</span>
          <input v-model="createValues[ref]" :data-testid="`create-${ref}`" :placeholder="`关联${ref}`" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import { fetchJson } from '@/api/client'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

// 跨模块引用字段（从模块配置读取）
const refFieldMap: Record<string, string[]> = {
  vessel: [],
  crew: ['vessel_id'],
  route: [],
  voyage: ['vessel_id', 'route_id'],
  lock_booking: ['voyage_id'],
  cargo_manifest: ['voyage_id'],
  cargo_transfer: ['original_voyage_id', 'replacement_voyage_id', '接转运单'],
  load_plan: ['voyage_id', 'cargo_manifest_id'],
  fuel_supply: ['vessel_id', 'voyage_id'],
  port_berth: ['vessel_id', 'voyage_id'],
  water_gauge: ['route_id'],
  weather_alert: ['route_id'],
  cargo_damage: ['voyage_id', 'cargo_manifest_id'],
  maintenance: ['vessel_id'],
  toll_fee: ['voyage_id', 'vessel_id'],
  ais_track: ['voyage_id', 'vessel_id'],
  incident_log: ['voyage_id', 'route_id'],
  discharge: ['voyage_id', 'cargo_manifest_id'],
  season_ban: ['route_id'],
}
const refFields = computed(() => refFieldMap[meta.key] ?? [])

// Pipeline 面板
const pipelineLabels: Record<string, { label: string; path: string; suffix: string }> = {
  voyage: { label: '航次全程跟踪', path: '/api/pipeline/voyage/', suffix: '/full-track' },
  vessel: { label: '船舶运营全景', path: '/api/pipeline/vessel/', suffix: '/panorama' },
  cargo_damage: { label: '货损追溯链', path: '/api/pipeline/damage/', suffix: '/trace' },
  route: { label: '航线安全状态', path: '/api/pipeline/route/', suffix: '/safety' },
  cargo_manifest: { label: '运单接转视图', path: '/api/pipeline/manifest/', suffix: '/transfer' },
  cargo_transfer: { label: '接转交割全程', path: '/api/pipeline/transfer/', suffix: '/full-track' },
}
const pipelineData = ref<Record<string, unknown> | null>(null)
const showPipeline = ref(false)

async function loadPipeline(row: EntryRow) {
  const info = pipelineLabels[meta.key]
  if (!info) return
  try {
    pipelineData.value = await fetchJson<Record<string, unknown>>(
      `${info.path}${row.id}${info.suffix}`,
    )
    showPipeline.value = true
  } catch {
    pipelineData.value = null
  }
}

function closePipeline() {
  showPipeline.value = false
  pipelineData.value = null
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

// 部分动作需要补充参数：装船重量、接替航次、签收哪一票。
const actionParamFields: Record<string, string[]> = {
  cargo_manifest: ['已装重量', '装船状态', '接替航次'],
  cargo_transfer: ['manifest_id'],
}
const actionPrompt = ref<{ action: string; row: EntryRow } | null>(null)
const actionValues = ref<Record<string, string>>({})

function needsParams(action: string): boolean {
  if (meta.key === 'cargo_manifest') {
    return action === '确认装船' || action === '申请接转'
  }
  if (meta.key === 'cargo_transfer') {
    return action === '接替船签收'
  }
  return false
}

function openActionPrompt(action: string, row: EntryRow) {
  if (!needsParams(action)) {
    void executeAction(action, row, {})
    return
  }
  actionValues.value = Object.fromEntries(
    (actionParamFields[meta.key] ?? []).map((field) => [field, '']),
  )
  if (meta.key === 'cargo_manifest' && action === '确认装船') {
    actionValues.value['装船状态'] = '已装船'
  }
  if (meta.key === 'cargo_transfer') {
    const items = Array.isArray(row.items) ? (row.items as Record<string, unknown>[]) : []
    const signable = items
      .filter((item) => item.status === '待接转')
      .map((item) => String(item.manifest_id))
    if (signable.length) actionValues.value['manifest_id'] = signable.join(',')
  }
  errorMessage.value = ''
  actionPrompt.value = { action, row }
}

function closeActionPrompt() {
  actionPrompt.value = null
  actionValues.value = {}
}

async function submitActionPrompt() {
  if (!actionPrompt.value) return
  const { action, row } = actionPrompt.value
  const values = Object.fromEntries(
    Object.entries(actionValues.value).filter(([, value]) => String(value).trim() !== ''),
  )
  const remark = values['manifest_id']
  const payload = { ...values }
  delete payload['manifest_id']
  await executeAction(action, row, payload, remark)
}

async function executeAction(
  action: string,
  row: EntryRow,
  values: Record<string, string>,
  remark?: string,
) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action, values, remark)
    if (!result.ok) throw new Error(result.message)
    closeActionPrompt()
    // 执行成功后尝试刷新 pipeline 数据
    if (pipelineLabels[meta.key]) {
      await loadPipeline(row)
    }
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

// 覆盖原 runAction 以显示 pipeline 提示
async function runAction(action: string, row: EntryRow) {
  openActionPrompt(action, row)
}

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === meta.statuses[meta.statuses.length - 1]).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>

<style scoped>
</style>
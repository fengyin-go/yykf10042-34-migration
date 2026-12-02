<template>
  <section class="page" data-module="voyages">
    <header class="page-head">
      <div>
        <h2>航次迁移</h2>
        <p class="page-desc">
          船舶轨迹整表 JSON 与独立航次记录的迁移/回退入口。回退后仍通过旧入口查看，
          已受理的切换期更正不丢失。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="voyage-migrate" type="button" :disabled="Boolean(busy)" @click="migrate">
          {{ busy === 'migrate' ? '迁移中…' : '迁移航次记录' }}
        </button>
        <button class="btn" data-testid="voyage-rollback" type="button" :disabled="Boolean(busy)" @click="rollback">
          {{ busy === 'rollback' ? '回退中…' : '回退到旧入口' }}
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in cards" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend" data-testid="voyage-state">
      <span class="legend-item">当前存储：{{ status?.state === 'migrated' ? '独立航次记录' : '旧整表 JSON' }}</span>
      <span class="legend-item">最近迁移批次：{{ status?.last_migration?.batch ?? '—' }}</span>
      <span class="legend-item">最近回退：{{ status?.last_rollback?.batch ?? '—' }}</span>
      <span v-if="errorMessage" class="error-text" role="alert">{{ errorMessage }}</span>
    </p>

    <h3>航次记录（可逐航次更新）</h3>
    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th>航次编号</th><th>船舶名称</th><th>轨迹时间</th><th>途经航段</th>
          <th>办理状态</th><th>修订序号</th><th>迁出批次</th><th>航次迁移校验</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="row in status?.records ?? []"
          :key="row.voyage_id"
          :data-testid="`voyage-${row.voyage_id}`"
        >
          <td>{{ row.航次编号 }}</td>
          <td>{{ row.船舶名称 }}</td>
          <td>{{ row.轨迹时间 }}</td>
          <td>{{ row.途经航段 }}</td>
          <td>{{ row.办理状态 }}</td>
          <td>{{ row.修订序号 }}</td>
          <td>{{ row.迁出批次 || '—' }}</td>
          <td class="credential" :data-testid="`credential-${row.voyage_id}`">{{ row.航次迁移校验 }}</td>
        </tr>
        <tr v-if="!status?.records.length">
          <td :colspan="8" class="empty-state">尚未迁移，旧整表入口仍然可用</td>
        </tr>
      </tbody>
    </table></div>

    <h3>按回退校验凭据找回航次</h3>
    <form class="filter-bar" @submit.prevent="lookup">
      <label class="filter-item">
        <span>航次迁移校验凭据</span>
        <input v-model="credential" data-testid="credential-input" placeholder="VMP-…" />
      </label>
      <label class="filter-item">
        <span>航次编号（可选）</span>
        <input v-model="voyage" data-testid="voyage-input" placeholder="V28 / V29" />
      </label>
      <button class="btn primary" data-testid="credential-lookup" type="submit">找回航次</button>
    </form>
    <p v-if="lookupResult" class="status-legend" data-testid="credential-result">
      <span class="legend-item">{{ lookupResult['航次编号'] }}</span>
      <span class="legend-item">{{ lookupResult['船舶名称'] }}</span>
      <span class="legend-item">{{ lookupResult['轨迹时间'] }}</span>
      <span class="legend-item">{{ lookupResult['办理状态'] }}</span>
      <span class="legend-item">{{ lookupResult['档案来源'] }}</span>
    </p>
    <p v-if="lookupError" class="error-text" role="alert">{{ lookupError }}</p>

    <h3>回退归档（切换期已受理的更正）</h3>
    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr><th>航次编号</th><th>船舶名称</th><th>轨迹时间</th><th>办理状态</th><th>归档原因</th><th>归档时间</th></tr>
      </thead>
      <tbody>
        <tr v-for="row in archiveRows" :key="`${row['航次编号']}-${row['归档时间']}-${row['归档原因']}`">
          <td>{{ row['航次编号'] }}</td>
          <td>{{ row['船舶名称'] }}</td>
          <td>{{ row['轨迹时间'] }}</td>
          <td>{{ row['办理状态'] }}</td>
          <td>{{ row['归档原因'] }}</td>
          <td>{{ row['归档时间'] }}</td>
        </tr>
        <tr v-if="!archiveRows.length">
          <td :colspan="6" class="empty-state">暂无归档，迁移记录仍在线</td>
        </tr>
      </tbody>
    </table></div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  loadVoyageStatus,
  lookupCredential,
  migrateVoyages,
  rollbackVoyages,
} from '@/api/voyages'
import type { VoyageStatus } from '@/api/voyages'

const status = ref<VoyageStatus | null>(null)
const busy = ref<'' | 'migrate' | 'rollback'>('')
const errorMessage = ref('')
const credential = ref('')
const voyage = ref('')
const lookupResult = ref<Record<string, unknown> | null>(null)
const lookupError = ref('')

const cards = computed(() => [
  { label: '航次记录', value: status.value?.voyages ?? 0 },
  { label: '历史修订', value: status.value?.revisions ?? 0 },
  { label: '审核待办', value: status.value?.review_tasks ?? 0 },
  { label: '归档行', value: status.value?.archive.length ?? 0 },
])
const archiveRows = computed(() =>
  (status.value?.archive ?? []),
)

async function reload() {
  errorMessage.value = ''
  try {
    status.value = await loadVoyageStatus()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '航次状态读取失败'
  }
}

async function migrate() {
  busy.value = 'migrate'
  errorMessage.value = ''
  try {
    const result = await migrateVoyages()
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '迁移失败'
  } finally {
    busy.value = ''
  }
}

async function rollback() {
  busy.value = 'rollback'
  errorMessage.value = ''
  try {
    const result = await rollbackVoyages()
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '回退失败'
  } finally {
    busy.value = ''
  }
}

async function lookup() {
  lookupError.value = ''
  lookupResult.value = null
  try {
    lookupResult.value = await lookupCredential(credential.value.trim(), voyage.value.trim())
  } catch (error) {
    lookupError.value = error instanceof Error ? error.message : '凭据查找失败'
  }
}

onMounted(reload)
</script>

/** 航次迁移管理：迁移/回退入口、回退校验凭据与迁移结果同步的路线审核待办。 */
import { request } from './client'

export type VoyageRecord = {
  voyage_id: string
  ['航次编号']: string
  ['航次迁移校验']: string
  ['登记编号']: string
  ['船舶名称']: string
  ['轨迹时间']: string
  ['途经航段']: string
  ['办理状态']: string
  ['修订序号']: number
  ['迁出批次']: string
  ['迁出时间']: string
}

export type ArchiveRecord = Record<string, unknown> & {
  ['归档原因']?: string
  ['归档时间']?: string
}

export type VoyageStatus = {
  module: string
  state: 'migrated' | 'legacy'
  voyages: number
  revisions: number
  review_tasks: number
  records: VoyageRecord[]
  archive: ArchiveRecord[]
  last_migration: { batch: string; migrated: number; kept: number; review_tasks: number } | null
  last_rollback: { batch: string | null; rows_archived: number; voyages_withdrawn: number } | null
  journal: Record<string, string>
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(payload?.detail ?? `接口返回 ${response.status}`)
  return payload as T
}

export function loadVoyageStatus(): Promise<VoyageStatus> {
  return call('/api/vessel/voyages/status')
}

export function migrateVoyages(): Promise<{ ok: boolean; message: string }> {
  return call('/api/vessel/voyages/migrate', { method: 'POST' })
}

export function rollbackVoyages(): Promise<{ ok: boolean; message: string }> {
  return call('/api/vessel/voyages/rollback', { method: 'POST' })
}

export function lookupCredential(
  credential: string,
  voyage = '',
): Promise<Record<string, unknown>> {
  const query = new URLSearchParams({ credential })
  if (voyage) query.set('voyage', voyage)
  return call(`/api/vessel/voyages/credential?${query}`)
}

import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import type { GraphStatus } from '../graphTypes'
import GraphBuildPage from './GraphBuildPage.vue'

vi.mock('../api', () => ({ graphApi: { failures: vi.fn(), events: vi.fn(), skipPreview: vi.fn(), requests: vi.fn(), requestBuilds: vi.fn(), requestDetail: vi.fn() } }))
const status: GraphStatus = { available: false, active_version: null, configured: true, error_code: null, model_name: 'test', source_characters: 100, estimated_extraction_units: 1, ontology: { entity_types: [], relation_types: [] }, job: { job_id: 'j', graph_version: 'v', status: 'failed', phase: 'linking', stop_requested: false, can_resume: true, error_code: 'graph_units_pending', extraction: { completed: 1, total: 1 }, resolution: { completed: 1, total: 2 }, catalog: { completed: 1, total: 1 }, binding: { completed: 0, total: 1, failed: 1 }, events: [], elapsed_seconds: 1, entity_count: 0, relation_count: 0, usage: { request_count: 2, failed_request_count: 1, reported_input_tokens: 0, reported_output_tokens: 0, unknown_request_count: 0 } } }
const attempt = { attempt_id: 'a', job_id: 'j', graph_version: 'v', unit_id: 'link:1', phase: 'linking', status: 'failed' as const, unit_status: 'pending', disposition: 'pending', started_at: null, finished_at: null, elapsed_ms: 100, error_code: 'graph_model_content_rejected', http_status: 400, provider_code: null, request_id: null, error_summary: '请求被拒绝', usage: null, content_origin: 'captured' }
beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(graphApi.failures).mockResolvedValue({ items: [], total: 0, offset: 0, limit: 20 })
  vi.mocked(graphApi.events).mockResolvedValue({ items: [], total: 0, offset: 0, limit: 20 })
  vi.mocked(graphApi.requests).mockResolvedValue({ items: [attempt], total: 1, offset: 0, limit: 20 })
  vi.mocked(graphApi.requestBuilds).mockResolvedValue({ items: [], total: 0, offset: 0, limit: 20 })
  vi.mocked(graphApi.requestDetail).mockResolvedValue({ attempt, request: null, response: null, error: { summary: '请求被拒绝' }, content_origin: 'unavailable', reconstruction_limits: [], decisions: [], can_skip: true, can_undo: false, location: null })
  vi.mocked(graphApi.skipPreview).mockResolvedValue({ graph_version: 'v', unit_count: 1, message: '仅跳过当前批次', items: [{ unit_id: 'link:1', input_hash: 'h', phase: 'linking' }] })
})

describe('stage diagnostics navigation', () => {
  it('opens the selected stage failures from progress and opens system logs for saving', async () => {
    const wrapper = mount(GraphBuildPage, { props: { status, busy: false, running: false, novelId: 'n' } })
    await wrapper.find('button[aria-label="查看提及绑定错误"]').trigger('click'); await flushPromises()
    expect(graphApi.failures).toHaveBeenLastCalledWith('n', 'j', 0, false, 'linking')
    await wrapper.find('button[aria-label="查看保存图谱的错误与日志"]').trigger('click'); await flushPromises()
    expect(graphApi.events).toHaveBeenLastCalledWith('n', 'j', 'materializing', '', 0)
    expect(wrapper.find('.build-event-details').attributes('open')).toBeDefined()
    expect(wrapper.text()).toContain('此阶段为必要系统步骤，不支持跳过')
    wrapper.unmount()
  })

  it('routes a skip from historical request details into the current batch preview', async () => {
    const wrapper = mount(GraphBuildPage, { props: { status, busy: false, running: false, novelId: 'n' } })
    await wrapper.findAll('button').find(b => b.text() === '请求日志')!.trigger('click'); await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '查看请求与返回')!.trigger('click'); await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '预览跳过此批次')!.trigger('click'); await flushPromises()
    expect(graphApi.skipPreview).toHaveBeenCalledExactlyOnceWith('n', 'j', { graph_version: 'v', unit_ids: ['link:1'], reason: '' })
    expect(wrapper.text()).toContain('确认跳过 1 个批次')
    expect(wrapper.find('.build-diagnostic-filters select').element).toHaveProperty('value', 'linking')
    wrapper.unmount()
  })
})

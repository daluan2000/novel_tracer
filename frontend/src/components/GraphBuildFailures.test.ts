import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import type { GraphBuildFailure, GraphJob } from '../graphTypes'
import GraphBuildFailures from './GraphBuildFailures.vue'

vi.mock('../api', () => ({ graphApi: { failures: vi.fn() } }))
const job: GraphJob = {
  job_id: 'j1', graph_version: 'v1', status: 'failed', phase: 'extracting', stop_requested: false,
  can_resume: true, error_code: 'graph_units_pending', extraction: { completed: 4, total: 5 },
  resolution: { completed: 0, total: 0 }, entity_count: 0, relation_count: 0, elapsed_seconds: 1,
  usage: { request_count: 6, failed_request_count: 2, reported_input_tokens: 0, reported_output_tokens: 0, unknown_request_count: 0 },
  events: [], failed_unit_count: 1,
}
const failure: GraphBuildFailure = {
  unit_id: 'extract:261:0', phase: 'extracting', attempts: 5, round: 1, updated_at: '2026-11-29T08:35:52Z',
  location: { section_title: '第六十章', start_char: 100, end_char: 400 },
  error: { code: 'graph_model_content_rejected', summary: '供应商拒绝处理此片段。', http_status: 400,
    provider_code: 'data_inspection_failed', request_id: 'request-123', fatal: false, retryable: false },
}

describe('graph build failure diagnostics', () => {
  beforeEach(() => vi.resetAllMocks())
  it('loads only when visible and displays safe actionable diagnostics', async () => {
    vi.mocked(graphApi.failures).mockResolvedValue({ items: [failure], total: 1, offset: 0, limit: 20 })
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job, active: false } })
    expect(graphApi.failures).not.toHaveBeenCalled()
    await wrapper.setProps({ active: true })
    await flushPromises()
    expect(graphApi.failures).toHaveBeenCalledWith('n', 'j1', 0)
    expect(wrapper.text()).toContain('extract:261:0')
    expect(wrapper.text()).toContain('data_inspection_failed')
    expect(wrapper.text()).toContain('第六十章')
    expect(wrapper.text()).toContain('此错误不会自动重试')
    wrapper.unmount()
  })

  it('paginates and resets the page when switching jobs', async () => {
    vi.mocked(graphApi.failures).mockImplementation(async (_novel, _job, offset = 0) =>
      ({ items: [{ ...failure, unit_id: `unit-${offset}` }], total: 21, offset, limit: 20 }))
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job, active: true } })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    await flushPromises()
    expect(graphApi.failures).toHaveBeenLastCalledWith('n', 'j1', 20)
    await wrapper.setProps({ job: { ...job, job_id: 'j2' } })
    await flushPromises()
    expect(graphApi.failures).toHaveBeenLastCalledWith('n', 'j2', 0)
    wrapper.unmount()
  })

  it('ignores an outdated response after a job switch', async () => {
    let resolveOld!: (value: { items: GraphBuildFailure[]; total: number; offset: number; limit: number }) => void
    vi.mocked(graphApi.failures).mockReturnValueOnce(new Promise(resolve => { resolveOld = resolve }))
      .mockResolvedValue({ items: [], total: 0, offset: 0, limit: 20 })
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job, active: true } })
    await wrapper.setProps({ job: { ...job, job_id: 'j2' } })
    await flushPromises()
    resolveOld({ items: [failure], total: 1, offset: 0, limit: 20 })
    await flushPromises()
    expect(wrapper.text()).not.toContain('extract:261:0')
    expect(wrapper.text()).toContain('暂无待处理的失败批次')
    wrapper.unmount()
  })
})

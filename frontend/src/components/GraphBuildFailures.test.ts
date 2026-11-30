import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import type { GraphBuildFailure, GraphJob } from '../graphTypes'
import GraphBuildFailures from './GraphBuildFailures.vue'

vi.mock('../api', () => ({ graphApi: { failures: vi.fn(), skipPreview: vi.fn(), skipUnits: vi.fn(), requestDetail: vi.fn() } }))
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
  it('previews an explicit multi-unit selection and saves once without starting a build', async () => {
    const second = { ...failure, unit_id: 'extract:262:0', can_skip: true }
    vi.mocked(graphApi.failures).mockResolvedValueOnce({ items: [{ ...failure, can_skip: true }, second], total: 2, offset: 0, limit: 20 })
      .mockResolvedValue({ items: [], total: 0, offset: 0, limit: 20 })
    vi.mocked(graphApi.skipPreview).mockResolvedValue({ graph_version: 'v1', unit_count: 2, message: '允许发布有缺失范围的图谱', items: [] })
    vi.mocked(graphApi.skipUnits).mockResolvedValue({ job, coverage: { source_complete: false, skipped_unit_count: 2, skipped_characters: 100 } })
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job, active: true } })
    await flushPromises()
    await wrapper.find('input[aria-label="选择 extract:261:0"]').setValue(true)
    await wrapper.find('input[aria-label="选择 extract:262:0"]').setValue(true)
    await wrapper.findAll('button').find(b => b.text() === '预览跳过所选 2 批')!.trigger('click')
    await flushPromises()
    expect(graphApi.skipUnits).not.toHaveBeenCalled()
    await wrapper.find('textarea').setValue('已查看原文')
    await wrapper.findAll('button').find(b => b.text() === '确认跳过 2 个批次')!.trigger('click')
    await flushPromises()
    expect(graphApi.skipUnits).toHaveBeenCalledExactlyOnceWith('n', 'j1', { graph_version: 'v1', unit_ids: ['extract:261:0', 'extract:262:0'], reason: '已查看原文' }, false)
    expect(wrapper.text()).toContain('点击“继续构建”处理剩余内容')
    expect(wrapper.emitted('changed')).toHaveLength(1)
    wrapper.unmount()
  })

  it('discards a late skip preview after switching novels', async () => {
    let resolve!: (value: { graph_version: string; unit_count: number; message: string; items: [] }) => void
    vi.mocked(graphApi.failures).mockResolvedValue({ items: [{ ...failure, can_skip: true }], total: 1, offset: 0, limit: 20 })
    vi.mocked(graphApi.skipPreview).mockReturnValue(new Promise(done => { resolve = done }))
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job, active: true } })
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '预览跳过此批次')!.trigger('click')
    await wrapper.setProps({ novelId: 'other', job: { ...job, job_id: 'other' } })
    resolve({ graph_version: 'v1', unit_count: 1, message: 'OLD-NOVEL-PREVIEW', items: [] })
    await flushPromises()
    expect(wrapper.text()).not.toContain('OLD-NOVEL-PREVIEW')
    wrapper.unmount()
  })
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

  it('includes skipped batches on demand and can inspect history or undo a skip', async () => {
    const skipped = { ...failure, disposition: 'skipped' as const, can_skip: false, can_undo: true }
    vi.mocked(graphApi.failures).mockResolvedValueOnce({ items: [], total: 0, offset: 0, limit: 20 })
      .mockResolvedValueOnce({ items: [skipped], total: 1, offset: 0, limit: 20 })
      .mockResolvedValue({ items: [{ ...failure, can_skip: true }], total: 1, offset: 0, limit: 20 })
    vi.mocked(graphApi.skipUnits).mockResolvedValue({ job, coverage: { source_complete: true, skipped_unit_count: 0, skipped_characters: 0 } })
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job, active: true } })
    await flushPromises()
    expect(wrapper.find('h3').text()).toContain('失败批次')
    await wrapper.find('input[type="checkbox"]').setValue(true)
    await flushPromises()
    expect(graphApi.failures).toHaveBeenLastCalledWith('n', 'j1', 0, true)
    expect(wrapper.find('h3').text()).toContain('失败与已跳过批次')
    expect(wrapper.find('input[aria-label="选择 extract:261:0"]').exists()).toBe(false)
    await wrapper.findAll('button').find(button => button.text() === '该批次历史请求')!.trigger('click')
    expect(wrapper.emitted('history')).toEqual([['extract:261:0']])
    await wrapper.findAll('button').find(button => button.text() === '撤销跳过')!.trigger('click')
    await flushPromises()
    expect(graphApi.skipUnits).toHaveBeenCalledExactlyOnceWith('n', 'j1', { graph_version: 'v1', unit_ids: ['extract:261:0'], reason: '' }, true)
    expect(wrapper.text()).toContain('已撤销跳过，批次恢复为待处理。')
    expect(wrapper.find('input[aria-label="选择 extract:261:0"]').exists()).toBe(true)
    expect(wrapper.emitted('changed')).toHaveLength(1)
    wrapper.unmount()
  })

  it('offers a retry after failure loading fails', async () => {
    vi.mocked(graphApi.failures).mockRejectedValueOnce(new Error('诊断服务暂时不可用'))
      .mockResolvedValue({ items: [failure], total: 1, offset: 0, limit: 20 })
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job, active: true } })
    await flushPromises()
    expect(wrapper.find('[role="alert"]').text()).toContain('诊断服务暂时不可用')
    await wrapper.find('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain(failure.unit_id)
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

  it('previews a binding failure without inventing a character range', async () => {
    const binding = { ...failure, unit_id: 'link:1', phase: 'linking' as const, location: null, can_skip: true }
    vi.mocked(graphApi.failures).mockResolvedValue({ items: [binding], total: 1, offset: 0, limit: 20 })
    vi.mocked(graphApi.skipPreview).mockResolvedValue({ graph_version: 'v1', unit_count: 1, skipped_characters: 0, message: '仅跳过此请求', items: [{ unit_id: 'link:1', input_hash: 'h', phase: 'linking', affected_mention_count: 16, impact_summary: '相关提及保留为待确认。' }] })
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job: { ...job, phase: 'linking' }, phase: 'linking', active: true } })
    await flushPromises()
    expect(graphApi.failures).toHaveBeenCalledWith('n', 'j1', 0, false, 'linking')
    await wrapper.findAll('button').find(button => button.text() === '预览跳过此批次')!.trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('涉及 16 处提及')
    expect(wrapper.text()).toContain('相关提及保留为待确认')
    expect(wrapper.text()).not.toContain('核心字符')
    expect(wrapper.text()).not.toContain('undefined')
    wrapper.unmount()
  })

  it('explains why a pending batch cannot be skipped', async () => {
    vi.mocked(graphApi.failures).mockResolvedValue({ items: [{ ...failure, can_skip: false, skip_blocked_reason: '构建仍在运行，请先停止构建。' }], total: 1, offset: 0, limit: 20 })
    const wrapper = mount(GraphBuildFailures, { props: { novelId: 'n', job: { ...job, status: 'building' }, active: true } })
    await flushPromises()
    expect(wrapper.find('input[aria-label="选择 extract:261:0"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('无法跳过：构建仍在运行，请先停止构建。')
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

import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import type { GraphRequestDetail as Detail } from '../graphTypes'
import GraphRequestDetail from './GraphRequestDetail.vue'
vi.mock('../api', () => ({ graphApi: { requestDetail: vi.fn() } }))
const detail: Detail = {
  attempt: { attempt_id: 'a', job_id: 'j', graph_version: 'v', unit_id: 'extract:261:0', phase: 'extracting', status: 'failed', unit_status: 'pending', disposition: 'pending', started_at: null, finished_at: null, elapsed_ms: 600, error_code: 'graph_model_content_rejected', http_status: 400, provider_code: 'data_inspection_failed', request_id: 'request-123', error_summary: '请求被拒绝', usage: null, content_origin: 'captured' },
  request: { model: 'test', messages: [{ role: 'system', content: '系统提示词' }, { role: 'user', content: JSON.stringify({ spans: [{ span_id: 'core', text: '<script>malicious()</script>' }, { span_id: 'before', text: '前文' }] }) }], tools: [] },
  response: { content: 'model result' }, error: { provider_message: 'Input rejected by provider' }, content_origin: 'captured', reconstruction_limits: [], decisions: [], can_skip: true, can_undo: false, location: null,
}
describe('request detail', () => {
  beforeEach(() => vi.resetAllMocks())
  it('loads lazily, displays source as plain text and shows response and provider details', async () => {
    vi.mocked(graphApi.requestDetail).mockResolvedValue(detail)
    const wrapper = mount(GraphRequestDetail, { props: { novelId: 'n', attemptId: 'a', open: false } })
    expect(graphApi.requestDetail).not.toHaveBeenCalled()
    await wrapper.setProps({ open: true }); await flushPromises()
    expect(wrapper.text()).toContain('应用层快照')
    expect(wrapper.text()).toContain('<script>malicious()</script>')
    expect(wrapper.findAll('script')).toHaveLength(0)
    await wrapper.findAll('button').find(b => b.text() === '完整请求')!.trigger('click')
    expect(wrapper.text()).toContain('系统提示词')
    await wrapper.findAll('button').find(b => b.text() === '模型返回')!.trigger('click')
    expect(wrapper.text()).toContain('model result')
    await wrapper.findAll('button').find(b => b.text() === '错误原因')!.trigger('click')
    expect(wrapper.text()).toContain('Input rejected by provider')
    wrapper.unmount()
  })
  it('clearly labels reconstructed content and ignores old responses', async () => {
    let resolve!: (value: Detail) => void
    vi.mocked(graphApi.requestDetail).mockReturnValueOnce(new Promise(done => { resolve = done }))
      .mockResolvedValue({ ...detail, content_origin: 'reconstructed', reconstruction_limits: ['当时参数未保存'] })
    const wrapper = mount(GraphRequestDetail, { props: { novelId: 'n', attemptId: 'old', open: true } })
    await wrapper.setProps({ attemptId: 'new' }); await flushPromises()
    resolve({ ...detail, core_text: 'OLD RESPONSE', content_origin: 'captured' }); await flushPromises()
    expect(wrapper.text()).toContain('依据原文和当前模板还原')
    expect(wrapper.text()).toContain('当时参数未保存')
    expect(wrapper.text()).not.toContain('OLD RESPONSE')
    wrapper.unmount()
  })
})

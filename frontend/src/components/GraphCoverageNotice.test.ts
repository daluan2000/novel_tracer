import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import GraphCoverageNotice from './GraphCoverageNotice.vue'

vi.mock('../api', () => ({ graphApi: { coverage: vi.fn() } }))
describe('graph processing coverage', () => {
  beforeEach(() => vi.resetAllMocks())
  it('distinguishes missing identity processing from missing source extraction', async () => {
    const coverage = { source_complete: true, processing_complete: false, skipped_by_phase: { linking: 1 }, skipped_unit_count: 1, skipped_characters: 0 }
    vi.mocked(graphApi.coverage).mockResolvedValue({ ...coverage, items: [{ unit_id: 'link:1', input_hash: 'h', phase: 'linking', impact_summary: '相关提及保留为待确认。' }], total: 1, offset: 0, limit: 20 })
    const wrapper = mount(GraphCoverageNotice, { props: { novelId: 'n', version: 'v', coverage, active: true } })
    expect(wrapper.text()).toContain('1 个身份处理批次未完成')
    expect(wrapper.text()).not.toContain('未完成抽取')
    expect(graphApi.coverage).not.toHaveBeenCalled()
    await wrapper.find('aside button').trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('提及绑定')
    expect(wrapper.text()).toContain('相关提及保留为待确认')
    expect(wrapper.text()).not.toContain('undefined')
    expect(wrapper.text()).not.toContain('字符')
    wrapper.unmount()
  })

  it('preserves extraction warnings for older coverage payloads', () => {
    const wrapper = mount(GraphCoverageNotice, { props: { novelId: 'n', version: 'v', coverage: { source_complete: false, skipped_unit_count: 1, skipped_characters: 123 } } })
    expect(wrapper.text()).toContain('123 个核心字符未完成抽取')
    expect(wrapper.text()).not.toContain('身份处理批次未完成')
    wrapper.unmount()
  })
})

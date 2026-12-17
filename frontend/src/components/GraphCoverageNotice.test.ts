import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import GraphCoverageNotice from './GraphCoverageNotice.vue'

vi.mock('../api', () => ({ graphApi: { coverage: vi.fn() } }))
describe('graph processing coverage', () => {
  beforeEach(() => vi.resetAllMocks())
  it('lists skipped extraction ranges on demand', async () => {
    const coverage = { source_complete: false, skipped_by_phase: { extracting: 1 }, skipped_unit_count: 1, skipped_characters: 23 }
    vi.mocked(graphApi.coverage).mockResolvedValue({ ...coverage, items: [{ unit_id: 'extract:1:0', input_hash: 'h', phase: 'extracting', impact_summary: '不加入此范围的抽取结果。' }], total: 1, offset: 0, limit: 20 })
    const wrapper = mount(GraphCoverageNotice, { props: { novelId: 'n', version: 'v', coverage, active: true } })
    expect(wrapper.text()).toContain('23 个核心字符未完成抽取')
    expect(graphApi.coverage).not.toHaveBeenCalled()
    await wrapper.find('aside button').trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('原文抽取')
    expect(wrapper.text()).toContain('不加入此范围的抽取结果')
    expect(wrapper.text()).not.toContain('undefined')
    wrapper.unmount()
  })

  it('shows the count of skipped characters', () => {
    const wrapper = mount(GraphCoverageNotice, { props: { novelId: 'n', version: 'v', coverage: { source_complete: false, skipped_unit_count: 1, skipped_characters: 123 } } })
    expect(wrapper.text()).toContain('123 个核心字符未完成抽取')
    wrapper.unmount()
  })
})

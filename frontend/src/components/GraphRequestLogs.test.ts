import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import GraphRequestLogs from './GraphRequestLogs.vue'
vi.mock('../api', () => ({ graphApi: { requests: vi.fn(), requestBuilds: vi.fn(), requestDetail: vi.fn() } }))
describe('request history logs', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(graphApi.requestBuilds).mockResolvedValue({ items: [], total: 0, offset: 0, limit: 20 })
    vi.mocked(graphApi.requests).mockResolvedValue({ items: [], total: 21, offset: 0, limit: 20 })
  })
  it('loads only when active, filters failures and paginates', async () => {
    const wrapper = mount(GraphRequestLogs, { props: { novelId: 'n', active: false } })
    expect(graphApi.requests).not.toHaveBeenCalled()
    await wrapper.setProps({ active: true }); await flushPromises()
    await wrapper.findAll('select')[1]!.setValue('failed')
    await wrapper.find('form').trigger('submit'); await flushPromises()
    expect(graphApi.requests).toHaveBeenLastCalledWith('n', expect.objectContaining({ status: 'failed' }), 0)
    await wrapper.findAll('button').find(b => b.text() === '下一页')!.trigger('click'); await flushPromises()
    expect(graphApi.requests).toHaveBeenLastCalledWith('n', expect.objectContaining({ status: 'failed' }), 20)
    await wrapper.setProps({ novelId: 'other' }); await flushPromises()
    expect(graphApi.requests).toHaveBeenLastCalledWith('other', {}, 0)
    wrapper.unmount()
  })
  it('opens an explicitly selected batch history and rejects inverted dates', async () => {
    const wrapper = mount(GraphRequestLogs, { props: { novelId: 'n', active: true, unitId: 'extract:261:0' } })
    await flushPromises()
    expect(graphApi.requests).toHaveBeenLastCalledWith('n', expect.objectContaining({ unit_id: 'extract:261:0' }), 0)
    const dates = wrapper.findAll('input[type="datetime-local"]')
    await dates[0]!.setValue('2026-11-30T12:00'); await dates[1]!.setValue('2026-11-29T12:00')
    const calls = vi.mocked(graphApi.requests).mock.calls.length
    await wrapper.find('form').trigger('submit'); await flushPromises()
    expect(wrapper.text()).toContain('起始时间不能晚于结束时间')
    expect(graphApi.requests).toHaveBeenCalledTimes(calls)
    wrapper.unmount()
  })
})

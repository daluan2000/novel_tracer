import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { graphApi } from '../api'
import type { GraphEventPage } from '../graphTypes'
import GraphStageLogs from './GraphStageLogs.vue'

vi.mock('../api', () => ({ graphApi: { events: vi.fn() } }))
const page: GraphEventPage = { items: [{ event_id: 1, phase: 'materializing', code: 'graph_build_failed', level: 'error', created_at: '2026-11-29T12:00:00Z', details: { summary: '图谱保存失败', exception_type: 'ValueError', trace: ['storage.py:1:materialize'] } }], total: 21, offset: 0, limit: 20 }
const props = { novelId: 'n', jobId: 'j', phase: '', active: true, revision: '1', label: () => '构建处理发生异常' }

describe('graph stage logs', () => {
  beforeEach(() => vi.resetAllMocks())
  it('loads on opening, displays local error details, and resets pagination for filters', async () => {
    vi.mocked(graphApi.events).mockResolvedValue(page)
    const wrapper = mount(GraphStageLogs, { props: { ...props, active: false } })
    expect(graphApi.events).not.toHaveBeenCalled()
    await wrapper.setProps({ active: true }); await flushPromises()
    expect(wrapper.text()).toContain('图谱保存失败')
    expect(wrapper.find('pre').text()).toContain('ValueError')
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click'); await flushPromises()
    expect(graphApi.events).toHaveBeenLastCalledWith('n', 'j', '', '', 20)
    await wrapper.setProps({ phase: 'materializing' }); await flushPromises()
    await wrapper.find('select').setValue('error'); await flushPromises()
    expect(graphApi.events).toHaveBeenLastCalledWith('n', 'j', 'materializing', 'error', 0)
    wrapper.unmount()
  })

  it('does not let a previous phase response replace the current phase', async () => {
    let resolve!: (value: GraphEventPage) => void
    vi.mocked(graphApi.events).mockReturnValueOnce(new Promise(done => { resolve = done }))
      .mockResolvedValue({ ...page, total: 0, items: [] })
    const wrapper = mount(GraphStageLogs, { props })
    await wrapper.setProps({ phase: 'materializing' }); await flushPromises()
    resolve(page); await flushPromises()
    expect(wrapper.text()).not.toContain('图谱保存失败')
    expect(wrapper.text()).toContain('暂无符合条件的阶段日志')
    wrapper.unmount()
  })

  it('can retry a failed log read', async () => {
    vi.mocked(graphApi.events).mockRejectedValueOnce(new Error('日志服务不可用')).mockResolvedValue(page)
    const wrapper = mount(GraphStageLogs, { props }); await flushPromises()
    await wrapper.find('[role="alert"] button').trigger('click'); await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('图谱保存失败')
    wrapper.unmount()
  })
})

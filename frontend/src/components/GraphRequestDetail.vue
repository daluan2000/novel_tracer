<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { graphApi } from '../api'
import type { GraphRequestDetail } from '../graphTypes'
import PanelDrawer from './PanelDrawer.vue'
const props = defineProps<{ novelId: string; attemptId: string; open: boolean; allowActions?: boolean }>()
const emit = defineEmits<{ close: []; history: [unit: string]; skip: [unit: string]; undo: [unit: string] }>()
const detail = ref<GraphRequestDetail | null>(null), loading = ref(false), error = ref(''), notice = ref(''), tab = ref('source')
let sequence = 0
const pretty = (value: unknown) => typeof value === 'string' ? value : JSON.stringify(value, null, 2)
const originLabels = { captured: '已保存的实际调用内容（应用层快照）', unavailable: '此请求未保存调用快照' }
const sourceText = computed(() => {
  if (detail.value?.core_text !== undefined) return detail.value.core_text
  const message = detail.value?.request?.messages.find(m => m.role === 'user')
  if (typeof message?.content !== 'string') return ''
  try {
    const segments = JSON.parse(message.content)?.segments
    return Array.isArray(segments) ? segments.map(segment => segment.text).join('\n') : ''
  } catch { return '' }
})
watch(() => [props.open, props.novelId, props.attemptId], async () => {
  const current = ++sequence
  detail.value = null; error.value = ''; notice.value = ''; tab.value = 'source'
  if (!props.open || !props.novelId || !props.attemptId) { loading.value = false; return }
  loading.value = true
  try { const value = await graphApi.requestDetail(props.novelId, props.attemptId); if (current === sequence) detail.value = value }
  catch (reason) { if (current === sequence) error.value = reason instanceof Error ? reason.message : '请求详情加载失败。' }
  finally { if (current === sequence) loading.value = false }
}, { immediate: true })
async function copy() {
  try { await navigator.clipboard.writeText(pretty(detail.value)); notice.value = '已复制请求详情。' }
  catch { notice.value = '复制失败，请使用导出 JSON。' }
}
function download() {
  if (!detail.value) return
  const url = URL.createObjectURL(new Blob([JSON.stringify(detail.value, null, 2)], { type: 'application/json;charset=utf-8' }))
  const link = document.createElement('a'); link.href = url; link.download = `graph-request-${props.attemptId}.json`; link.click()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}
onBeforeUnmount(() => { sequence++ })
</script>
<template>
  <PanelDrawer :open="open" title="模型请求详情" @close="emit('close')">
    <p v-if="loading" role="status">正在读取请求内容…</p><p v-if="error" class="field-error" role="alert">{{ error }}</p>
    <section v-if="detail" class="request-detail">
      <p class="notice">{{ originLabels[detail.content_origin] }}</p><p v-if="detail.location_error" class="muted-caption">{{ detail.location_error }}</p>
      <dl class="request-facts"><div><dt>批次</dt><dd>{{ detail.attempt.unit_id }}</dd></div><div><dt>请求 ID</dt><dd>{{ detail.attempt.request_id || detail.attempt.attempt_id }}</dd></div><div><dt>模型</dt><dd>{{ detail.request?.model || '未记录' }}</dd></div><div><dt>开始时间</dt><dd>{{ detail.attempt.started_at ? new Date(detail.attempt.started_at).toLocaleString('zh-CN') : '历史时间未知' }}</dd></div><div><dt>耗时</dt><dd>{{ detail.attempt.elapsed_ms === null ? '未知' : `${(detail.attempt.elapsed_ms / 1000).toFixed(2)} 秒` }}</dd></div></dl>
      <div class="request-actions"><button class="button secondary" @click="copy">复制详情</button><button class="button secondary" @click="download">导出 JSON</button><button class="text-button" @click="emit('history', detail.attempt.unit_id)">查看该批次历史</button></div><p v-if="notice" role="status">{{ notice }}</p>
      <nav class="segmented-tabs" aria-label="请求详情内容"><button v-for="item in [{id:'source',label:'抽取正文'},{id:'request',label:'完整请求'},{id:'response',label:'模型返回'},{id:'error',label:'错误原因'}]" :key="item.id" :aria-current="tab === item.id ? 'page' : undefined" @click="tab = item.id">{{ item.label }}</button></nav>
      <div v-if="tab === 'source'"><pre v-if="sourceText">{{ sourceText }}</pre><p v-else>没有可查看的请求正文。</p></div>
      <div v-if="tab === 'request'"><h3>消息、工具 Schema 与生成参数</h3><pre v-if="detail.request">{{ pretty(detail.request) }}</pre><p v-else>此请求没有调用快照。</p></div>
      <div v-if="tab === 'response'"><pre v-if="detail.response !== null">{{ pretty(detail.response) }}</pre><p v-else>此请求没有已保存的模型返回。</p></div>
      <div v-if="tab === 'error'"><p>{{ detail.error.summary || detail.attempt.error_summary || detail.attempt.error_code || '没有记录错误。' }}</p><blockquote v-if="detail.error.provider_message">{{ detail.error.provider_message }}</blockquote><dl class="request-facts"><div v-if="detail.error.http_status"><dt>HTTP 状态</dt><dd>{{ detail.error.http_status }}</dd></div><div v-if="detail.error.provider_code"><dt>供应商错误码</dt><dd>{{ detail.error.provider_code }}</dd></div><div v-if="detail.error.parameter"><dt>相关参数</dt><dd>{{ detail.error.parameter }}</dd></div><div v-if="detail.error.exception_type"><dt>异常类型</dt><dd>{{ detail.error.exception_type }}</dd></div></dl><p class="muted-caption">仅展示供应商实际返回的信息；未说明的审核规则无法推断。</p></div>
      <section v-if="detail.decisions.length"><h3>人工处理记录</h3><p v-for="decision in detail.decisions" :key="decision.decision_id">{{ new Date(decision.created_at).toLocaleString('zh-CN') }} · {{ decision.action === 'skip' ? '人工跳过' : '撤销跳过' }} · {{ decision.reason || '未填写备注' }}</p></section>
      <button v-if="allowActions && detail.can_skip" class="button" @click="emit('skip', detail.attempt.unit_id)">预览跳过此批次</button><button v-if="allowActions && detail.can_undo" class="button secondary" @click="emit('undo', detail.attempt.unit_id)">撤销跳过此批次</button><p v-if="!allowActions && (detail.can_skip || detail.can_undo)" class="muted-caption">可在“错误请求”中选择此批次，预览并保存人工处理决定。</p>
      <p v-if="!detail.can_skip && detail.attempt.disposition !== 'skipped' && detail.skip_blocked_reason" class="muted-caption">无法跳过：{{ detail.skip_blocked_reason }}</p><p v-if="detail.attempt.disposition === 'skipped' && !detail.can_undo && detail.undo_blocked_reason" class="muted-caption">无法撤销：{{ detail.undo_blocked_reason }}</p>
    </section>
  </PanelDrawer>
</template>
<style scoped>
.request-detail { min-width: 0; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #f6f8f3; padding: 1rem; border-radius: .5rem; font-size: .85rem; line-height: 1.7; max-height: 55vh; overflow-y: auto; }
.request-facts { display: grid; gap: .6rem; }
.request-facts div { display: grid; grid-template-columns: 6rem minmax(0,1fr); gap: .5rem; }
dd { margin: 0; overflow-wrap: anywhere; }
.request-actions { display: flex; flex-wrap: wrap; gap: .5rem; margin: 1rem 0; }
.segmented-tabs { overflow-x: auto; }
.segmented-tabs button { white-space: nowrap; }
</style>

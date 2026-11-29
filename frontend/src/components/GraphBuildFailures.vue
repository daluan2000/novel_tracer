<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { graphApi } from '../api'
import type { GraphFailurePage, GraphJob, GraphSkipPreview, GraphSkipRequest } from '../graphTypes'
import GraphRequestDetail from './GraphRequestDetail.vue'
import PanelDrawer from './PanelDrawer.vue'

const props = defineProps<{ novelId: string; job: GraphJob | null; active: boolean }>()
const emit = defineEmits<{ changed: []; history: [unit: string] }>()
const page = ref<GraphFailurePage | null>(null), offset = ref(0), loading = ref(false), error = ref('')
const showSkipped = ref(false), selected = ref(new Set<string>()), busy = ref(false), attemptId = ref('')
const preview = ref<GraphSkipPreview | null>(null), decision = ref<GraphSkipRequest | null>(null), reason = ref(''), success = ref('')
const phases: Record<string, string> = { extracting: '原文抽取', cataloging: '身份目录', linking: '提及绑定', auditing: '身份复核' }
let sequence = 0, decisionSequence = 0
const identity = computed(() => `${props.novelId}/${props.job?.job_id || ''}`)
watch(identity, () => { sequence++; decisionSequence++; busy.value = false; offset.value = 0; page.value = null; error.value = ''; loading.value = false; selected.value = new Set(); attemptId.value = ''; preview.value = null; success.value = '' })
async function load() {
  const current = ++sequence
  if (!props.active || !props.job || !props.novelId) { loading.value = false; return }
  loading.value = true; error.value = ''
  try {
    const result = showSkipped.value ? await graphApi.failures(props.novelId, props.job.job_id, offset.value, true) : await graphApi.failures(props.novelId, props.job.job_id, offset.value)
    if (current !== sequence) return
    if (offset.value > 0 && offset.value >= result.total) {
      offset.value = Math.max(0, Math.floor((result.total - 1) / 20) * 20)
    } else page.value = result
  } catch (reason) {
    if (current === sequence) error.value = reason instanceof Error ? reason.message : '失败批次加载失败。'
  } finally { if (current === sequence) loading.value = false }
}
watch(() => [identity.value, props.active, props.job?.failed_unit_count, props.job?.usage.request_count, props.job?.coverage?.skipped_unit_count, offset.value, showSkipped.value], load, { immediate: true })
function toggle(unit: string, checked: boolean) {
  const next = new Set(selected.value)
  if (checked && next.size < 100) next.add(unit); else next.delete(unit)
  selected.value = next
}
async function review(units = [...selected.value]) {
  if (!props.job || !units.length) return
  const current = ++decisionSequence
  busy.value = true; error.value = ''; success.value = ''; attemptId.value = ''; reason.value = ''
  decision.value = { graph_version: props.job.graph_version, unit_ids: [...new Set(units)], reason: '' }
  try { const result = await graphApi.skipPreview(props.novelId, props.job.job_id, decision.value); if (current === decisionSequence) preview.value = result }
  catch (cause) { if (current === decisionSequence) { error.value = cause instanceof Error ? cause.message : '跳过预览失败。'; emit('changed') } }
  finally { if (current === decisionSequence) busy.value = false }
}
async function save(undoUnit?: string) {
  if (!props.job || busy.value) return
  const body = undoUnit ? { graph_version: props.job.graph_version, unit_ids: [undoUnit], reason: '' } : decision.value
  if (!body) return
  const current = ++decisionSequence
  busy.value = true; error.value = ''; attemptId.value = ''
  try {
    await graphApi.skipUnits(props.novelId, props.job.job_id, { ...body, reason: undoUnit ? '' : reason.value }, !!undoUnit)
    if (current !== decisionSequence) return
    selected.value = new Set(); preview.value = null
    success.value = undoUnit ? '已撤销跳过，批次恢复为待处理。' : '已保存跳过决定。点击“继续构建”处理剩余内容。'
    emit('changed'); await load()
  } catch (cause) { if (current === decisionSequence) { error.value = cause instanceof Error ? cause.message : '保存失败。'; emit('changed') } }
  finally { if (current === decisionSequence) busy.value = false }
}
onBeforeUnmount(() => { sequence++; decisionSequence++ })
</script>

<template>
  <section class="build-failures" aria-label="失败批次">
    <h3>待处理批次<span v-if="page">（{{ page.total }}）</span></h3>
    <p class="muted-caption">自动补跑仍失败的原文抽取批次，可查看内容后人工跳过，并接受该范围缺少抽取结果。历史失败记录仍保留。</p>
    <div class="failure-tools"><label><input v-model="showSkipped" type="checkbox"> 显示已跳过批次</label><button class="button secondary" :disabled="!selected.size || busy" @click="review()">预览跳过所选 {{ selected.size }} 批</button><button v-if="selected.size" class="text-button" @click="selected = new Set()">清空选择</button><small>每次最多 100 批</small></div>
    <p v-if="success" class="success-notice" role="status">{{ success }}</p>
    <p v-if="error" class="field-error" role="alert">{{ error }} <button class="text-button" @click="load">重新加载</button></p>
    <p v-else-if="loading && !page" role="status">正在加载失败批次…</p>
    <p v-else-if="page && !page.total" class="muted-caption">暂无待处理的失败批次。历史请求失败见下方事件记录。</p>
    <ol v-if="page?.items.length" class="failure-list">
      <li v-for="failure in page.items" :key="failure.unit_id">
        <div><label v-if="failure.can_skip"><input type="checkbox" :aria-label="`选择 ${failure.unit_id}`" :checked="selected.has(failure.unit_id)" :disabled="busy || (selected.size >= 100 && !selected.has(failure.unit_id))" @change="toggle(failure.unit_id, ($event.target as HTMLInputElement).checked)"> 选择</label> <strong>{{ phases[failure.phase] || failure.phase }}</strong> · <code>{{ failure.unit_id }}</code> <span v-if="failure.disposition === 'skipped'" class="status-pill">人工跳过</span></div>
        <p>{{ failure.error.summary }}</p>
        <p v-if="failure.location" class="muted-caption">原文位置：{{ failure.location.section_title || failure.location.section_id || '当前片段' }}<template v-if="failure.location.start_char !== undefined"> · 字符 {{ failure.location.start_char }}<template v-if="failure.location.end_char !== undefined">—{{ failure.location.end_char }}</template></template></p>
        <dl><div><dt>累计请求</dt><dd>{{ failure.attempts }} 次</dd></div><div><dt>最近失败</dt><dd>{{ new Date(failure.updated_at).toLocaleString('zh-CN') }}</dd></div>
          <div v-if="failure.error.http_status"><dt>HTTP 状态</dt><dd>{{ failure.error.http_status }}</dd></div>
          <div v-if="failure.error.provider_code"><dt>供应商错误码</dt><dd>{{ failure.error.provider_code }}</dd></div>
          <div v-if="failure.error.request_id"><dt>请求 ID</dt><dd>{{ failure.error.request_id }}</dd></div>
          <div v-if="failure.error.exception_type"><dt>异常类型</dt><dd>{{ failure.error.exception_type }}</dd></div></dl>
        <small>{{ failure.error.fatal ? '请先检查模型服务或配置，再继续构建。' : failure.error.retryable ? '自动补跑未恢复时，可处理原因后继续构建。' : '此错误不会自动重试，请先处理供应商拒绝原因。' }}</small>
        <div class="failure-tools"><button v-if="failure.latest_attempt_id" class="text-button" @click="attemptId = failure.latest_attempt_id">查看请求内容与错误</button><button class="text-button" @click="emit('history', failure.unit_id)">该批次历史请求</button><button v-if="failure.can_skip" class="text-button" :disabled="busy" @click="review([failure.unit_id])">预览跳过此批次</button><button v-if="failure.can_undo" class="text-button" :disabled="busy" @click="save(failure.unit_id)">撤销跳过</button></div>
      </li>
    </ol>
    <div v-if="page && page.total > 20" class="failure-pagination">
      <button class="button" :disabled="loading || offset === 0" @click="offset -= 20">上一页</button>
      <span>{{ offset + 1 }}—{{ Math.min(offset + 20, page.total) }} / {{ page.total }}</span>
      <button class="button" :disabled="loading || offset + 20 >= page.total" @click="offset += 20">下一页</button>
    </div>
    <GraphRequestDetail :novel-id="novelId" :attempt-id="attemptId" :open="active && !!attemptId" allow-actions @close="attemptId = ''" @history="unit => { attemptId = ''; emit('history', unit) }" @skip="unit => review([unit])" @undo="save" />
    <PanelDrawer :open="active && !!preview" title="确认人工跳过" @close="!busy && (preview = null)">
      <template v-if="preview"><p>{{ preview.message }}</p><p>所选 {{ preview.unit_count }} 个批次，共 {{ (preview.skipped_characters ?? preview.items.reduce((n, item) => n + item.end_char - item.start_char, 0)) }} 个核心字符。保存后不会自动请求模型。</p><ul><li v-for="item in preview.items" :key="item.unit_id">{{ item.section_title || item.section_id }} · {{ item.unit_id }} · 字符 {{ item.start_char }}—{{ item.end_char }}</li></ul><label class="field"><span>处理备注（可选）</span><textarea v-model="reason" maxlength="1000" rows="3" /></label><p v-if="error" role="alert" class="field-error">{{ error }}</p><button class="button primary" :disabled="busy" @click="save()">{{ busy ? '正在保存…' : `确认跳过 ${preview.unit_count} 个批次` }}</button><button class="text-button" :disabled="busy" @click="preview = null">取消</button></template>
    </PanelDrawer>
  </section>
</template>

<style scoped>
.build-failures { margin-bottom: 2rem; }
.failure-list { list-style: none; padding: 0; }
.failure-list li { padding: 1rem 0; border-bottom: 1px solid var(--border, #dce5d6); overflow-wrap: anywhere; }
.failure-list p { margin: .5rem 0; }
.failure-list dl { display: flex; flex-wrap: wrap; gap: .5rem 1.5rem; font-size: .85rem; }
.failure-list dl div { display: flex; gap: .5rem; }
.failure-list dd { margin: 0; }
.failure-pagination { display: flex; align-items: center; gap: 1rem; }
.failure-tools { display: flex; flex-wrap: wrap; align-items: center; gap: .7rem; margin: .8rem 0; }
</style>

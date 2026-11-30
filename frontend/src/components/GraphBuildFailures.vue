<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { graphApi } from '../api'
import type { GraphFailurePage, GraphJob, GraphSkipPreview, GraphSkipRequest } from '../graphTypes'
import GraphRequestDetail from './GraphRequestDetail.vue'
import PanelDrawer from './PanelDrawer.vue'

const props = defineProps<{ novelId: string; job: GraphJob | null; active: boolean; phase?: string }>()
const emit = defineEmits<{ changed: []; history: [unit: string] }>()
const page = ref<GraphFailurePage | null>(null), offset = ref(0), loading = ref(false), error = ref('')
const showSkipped = ref(false), selected = ref(new Set<string>()), busy = ref(false), attemptId = ref('')
const preview = ref<GraphSkipPreview | null>(null), decision = ref<GraphSkipRequest | null>(null), reason = ref(''), success = ref('')
const phases: Record<string, string> = { extracting: '原文抽取', cataloging: '身份目录', linking: '提及绑定', auditing: '身份复核', resolving: '身份消歧', materializing: '保存图谱', publishing: '发布版本' }
let sequence = 0, decisionSequence = 0
const identity = computed(() => `${props.novelId}/${props.job?.job_id || ''}`)
watch(identity, () => { sequence++; decisionSequence++; busy.value = false; offset.value = 0; page.value = null; error.value = ''; loading.value = false; selected.value = new Set(); attemptId.value = ''; preview.value = null; success.value = '' })
async function load() {
  const current = ++sequence
  if (!props.active || !props.job || !props.novelId) { loading.value = false; return }
  loading.value = true; error.value = ''
  try {
    const result = props.phase ? await graphApi.failures(props.novelId, props.job.job_id, offset.value, showSkipped.value, props.phase)
      : showSkipped.value ? await graphApi.failures(props.novelId, props.job.job_id, offset.value, true) : await graphApi.failures(props.novelId, props.job.job_id, offset.value)
    if (current !== sequence) return
    if (offset.value > 0 && offset.value >= result.total) {
      offset.value = Math.max(0, Math.floor((result.total - 1) / 20) * 20)
    } else {
      page.value = result
      const unavailable = new Set(result.items.filter(item => !item.can_skip).map(item => item.unit_id))
      selected.value = new Set([...selected.value].filter(unit => !unavailable.has(unit)))
    }
  } catch (reason) {
    if (current === sequence) error.value = reason instanceof Error ? reason.message : '失败批次加载失败。'
  } finally { if (current === sequence) loading.value = false }
}
watch(() => props.phase, () => { offset.value = 0; page.value = null; selected.value = new Set() })
watch(() => [identity.value, props.active, props.phase, props.job?.status, props.job?.phase, props.job?.failed_unit_count, props.job?.usage.request_count, props.job?.coverage?.skipped_unit_count, offset.value, showSkipped.value], load, { immediate: true })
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
defineExpose({ review, undo: save })
</script>

<template>
  <section class="build-failures" aria-label="失败批次">
    <header class="failure-heading">
      <h3>{{ showSkipped ? '失败与已跳过批次' : '失败批次' }}<span v-if="page" class="failure-count">{{ page.total }}</span></h3>
      <p>各模型处理阶段的失败批次均可查看请求与错误，停止或失败后可人工跳过当前阶段的批次。历史失败记录仍保留。</p>
    </header>
    <div class="failure-toolbar">
      <label class="failure-filter"><input v-model="showSkipped" type="checkbox">显示已跳过批次</label>
      <div class="failure-bulk-actions">
        <span class="failure-selection" role="status">已选 <strong>{{ selected.size }}</strong> 批<span class="failure-limit"> / 最多 100 批</span></span>
        <button v-if="selected.size" class="text-button" :disabled="busy" @click="selected = new Set()">清空选择</button>
        <button class="button secondary" :disabled="!selected.size || busy" @click="review()">预览跳过所选 {{ selected.size }} 批</button>
      </div>
    </div>
    <p v-if="success" class="failure-notice success-notice" role="status">{{ success }}</p>
    <div v-if="error" class="failure-notice failure-error" role="alert"><span>{{ error }}</span><button class="text-button" @click="load">重新加载</button></div>
    <p v-else-if="loading && !page" class="failure-empty" role="status">正在加载失败批次…</p>
    <div v-else-if="page && !page.total" class="failure-empty">
      <strong>{{ showSkipped ? '暂无失败或已跳过批次' : '暂无待处理的失败批次' }}</strong>
      <p>历史失败请求可在“请求日志”中查看。</p>
      <p v-if="phase === 'materializing' || phase === 'publishing'">此阶段为必要系统步骤，不支持跳过。错误详情见下方阶段日志，处理原因后点击“继续构建”。</p>
    </div>
    <p v-else-if="!job" class="failure-empty">还没有构建任务。构建后的失败批次会显示在这里。</p>
    <ol v-if="page?.items.length" class="failure-list" :aria-busy="loading">
      <li v-for="failure in page.items" :key="failure.unit_id" class="failure-card" :class="{ 'is-selected': selected.has(failure.unit_id), 'is-skipped': failure.disposition === 'skipped' }">
        <div class="failure-card-heading">
          <div class="failure-identity">
            <input v-if="failure.can_skip" class="failure-checkbox" type="checkbox" :aria-label="`选择 ${failure.unit_id}`" :checked="selected.has(failure.unit_id)" :disabled="busy || (selected.size >= 100 && !selected.has(failure.unit_id))" @change="toggle(failure.unit_id, ($event.target as HTMLInputElement).checked)">
            <strong>{{ phases[failure.phase] || failure.phase }}</strong>
            <code>{{ failure.unit_id }}</code>
          </div>
          <span class="failure-status">{{ failure.disposition === 'skipped' ? '人工跳过' : '待处理' }}</span>
        </div>
        <p class="failure-summary">{{ failure.error.summary }}</p>
        <p v-if="failure.location" class="failure-location">原文位置：{{ failure.location.section_title || failure.location.section_id || '当前片段' }}<template v-if="failure.location.start_char !== undefined"> · 字符 {{ failure.location.start_char }}<template v-if="failure.location.end_char !== undefined">—{{ failure.location.end_char }}</template></template></p>
        <dl class="failure-metadata">
          <div><dt>累计请求</dt><dd>{{ failure.attempts }} <span>次</span></dd></div>
          <div><dt>最近失败</dt><dd><time :datetime="failure.updated_at">{{ new Date(failure.updated_at).toLocaleString('zh-CN') }}</time></dd></div>
          <div v-if="failure.error.http_status"><dt>HTTP 状态</dt><dd><code class="failure-http">{{ failure.error.http_status }}</code></dd></div>
          <div v-if="failure.error.provider_code"><dt>供应商错误码</dt><dd><code>{{ failure.error.provider_code }}</code></dd></div>
          <div v-if="failure.error.request_id" class="failure-metadata-wide"><dt>请求 ID</dt><dd><code>{{ failure.error.request_id }}</code></dd></div>
          <div v-if="failure.error.exception_type" class="failure-metadata-wide"><dt>异常类型</dt><dd><code>{{ failure.error.exception_type }}</code></dd></div>
        </dl>
        <p class="failure-advice">
          <svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><circle cx="10" cy="10" r="7.5" stroke="currentColor" stroke-width="1.4"/><path d="M10 9v4m0-6.5v.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>
          <span>{{ failure.error.fatal ? '请先检查模型服务或配置，再继续构建。' : failure.error.retryable ? '自动补跑未恢复时，可处理原因后继续构建。' : '此错误不会自动重试，请先处理供应商拒绝原因。' }}</span>
        </p>
        <p v-if="!failure.can_skip && failure.disposition !== 'skipped' && failure.skip_blocked_reason" class="failure-blocked">无法跳过：{{ failure.skip_blocked_reason }}</p>
        <p v-if="failure.disposition === 'skipped' && !failure.can_undo && failure.undo_blocked_reason" class="failure-blocked">无法撤销：{{ failure.undo_blocked_reason }}</p>
        <div class="failure-card-actions">
          <div class="failure-inspect-actions">
            <button v-if="failure.latest_attempt_id" class="button secondary" @click="attemptId = failure.latest_attempt_id">查看请求内容与错误</button>
            <button class="text-button" @click="emit('history', failure.unit_id)">该批次历史请求</button>
          </div>
          <div v-if="failure.can_skip || failure.can_undo" class="failure-disposition-actions">
            <button v-if="failure.can_skip" class="text-button" :disabled="busy" @click="review([failure.unit_id])">预览跳过此批次</button>
            <button v-if="failure.can_undo" class="text-button" :disabled="busy" @click="save(failure.unit_id)">撤销跳过</button>
          </div>
        </div>
      </li>
    </ol>
    <div v-if="page && page.total > 20" class="failure-pagination">
      <button class="button secondary" :disabled="loading || offset === 0" @click="offset -= 20">上一页</button>
      <span>{{ offset + 1 }}—{{ Math.min(offset + 20, page.total) }} / {{ page.total }}</span>
      <button class="button secondary" :disabled="loading || offset + 20 >= page.total" @click="offset += 20">下一页</button>
    </div>
    <GraphRequestDetail :novel-id="novelId" :attempt-id="attemptId" :open="active && !!attemptId" allow-actions @close="attemptId = ''" @history="unit => { attemptId = ''; emit('history', unit) }" @skip="unit => review([unit])" @undo="save" />
    <PanelDrawer :open="active && !!preview" title="确认人工跳过" @close="!busy && (preview = null)">
      <template v-if="preview">
        <p>{{ preview.message }}</p><p>所选 {{ preview.unit_count }} 个批次。保存后不会自动请求模型，请点击“继续构建”处理剩余内容。</p>
        <p v-if="preview.skipped_characters">其中 {{ preview.skipped_characters.toLocaleString() }} 个核心字符未完成抽取。</p>
        <ul class="skip-preview-items"><li v-for="item in preview.items" :key="item.unit_id">
          <strong>{{ phases[item.phase || 'extracting'] }}</strong> · <code>{{ item.unit_id }}</code>
          <p v-if="item.start_char !== undefined && item.end_char !== undefined">{{ item.section_title || item.section_id }} · 字符 {{ item.start_char }}—{{ item.end_char }}</p>
          <p v-if="item.affected_mention_count !== undefined">涉及 {{ item.affected_mention_count }} 处提及</p><p v-if="item.affected_entity_count !== undefined">涉及 {{ item.affected_entity_count }} 条实体记录</p>
          <p>{{ item.impact_summary || '此范围将缺少抽取结果。' }}</p>
        </li></ul>
        <label class="field"><span>处理备注（可选）</span><textarea v-model="reason" maxlength="1000" rows="3" /></label><p v-if="error" role="alert" class="field-error">{{ error }}</p><button class="button primary" :disabled="busy" @click="save()">{{ busy ? '正在保存…' : `确认跳过 ${preview.unit_count} 个批次` }}</button><button class="text-button" :disabled="busy" @click="preview = null">取消</button>
      </template>
    </PanelDrawer>
  </section>
</template>

<style scoped>
.build-failures { min-width: 0; container-type: inline-size; }
.failure-heading { margin-bottom: 20px; }
.failure-heading h3 { display: flex; align-items: center; gap: 10px; margin: 0 0 8px; font-size: 16px; font-weight: 600; }
.failure-count { min-width: 26px; padding: 2px 8px; border-radius: 6px; color: var(--muted); background: var(--surface-soft); text-align: center; font-size: 12px; font-weight: 500; font-variant-numeric: tabular-nums; }
.failure-heading p { margin: 0; color: var(--muted); font-size: 13px; line-height: 1.8; }
.failure-toolbar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px 24px; margin-bottom: 20px; padding: 12px 16px; border: 1px solid var(--line); border-radius: 10px; background: var(--paper); }
.failure-filter { display: inline-flex; align-items: center; gap: 9px; min-height: 38px; font-size: 13px; cursor: pointer; }
.failure-filter input, .failure-checkbox { flex: 0 0 auto; width: 16px; height: 16px; margin: 0; accent-color: var(--accent); cursor: pointer; }
.failure-bulk-actions, .failure-inspect-actions, .failure-disposition-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; }
.failure-bulk-actions { margin-left: auto; }
.failure-selection { color: var(--muted); font-size: 12px; }
.failure-selection strong { color: var(--ink); font-weight: 600; font-variant-numeric: tabular-nums; }
.failure-limit { color: var(--muted); }
.build-failures .text-button { padding: 6px 0; }
.failure-notice { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; margin: 0 0 20px; padding: 12px 16px; border-radius: 8px; font-size: 13px; line-height: 1.8; overflow-wrap: anywhere; }
.failure-error { color: var(--red); background: var(--red-soft); }
.failure-error .text-button { margin-left: auto; color: inherit; }
.failure-empty { margin: 0; padding: 36px 20px; border: 1px dashed var(--line); border-radius: 12px; color: var(--muted); background: var(--paper); text-align: center; font-size: 13px; line-height: 1.8; }
.failure-empty strong { color: var(--ink); font-size: 14px; font-weight: 500; }
.failure-empty p { margin: 6px 0 0; }
.failure-list { display: grid; gap: 16px; margin: 0; padding: 0; list-style: none; }
.failure-card { min-width: 0; padding: 20px; border: 1px solid var(--line); border-radius: 12px; background: var(--surface); overflow-wrap: anywhere; }
.failure-card.is-selected { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
.failure-card-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px 20px; }
.failure-identity { display: flex; flex-wrap: wrap; align-items: center; min-width: 0; gap: 8px 10px; }
.failure-identity strong { font-size: 13px; font-weight: 600; }
.failure-identity > code { padding: 2px 7px; border: 1px solid var(--line); border-radius: 5px; color: var(--muted); background: var(--paper); font-size: 12px; }
.failure-status { display: inline-flex; flex: 0 0 auto; align-items: center; gap: 6px; padding: 3px 9px; border-radius: 5px; color: var(--amber); background: #fcf0d9; font-size: 12px; }
.failure-status::before { content: ''; width: 5px; height: 5px; border-radius: 50%; background: currentColor; }
.is-skipped .failure-status { color: var(--muted); background: var(--surface-soft); }
.failure-summary { margin: 16px 0 6px; color: var(--ink); font-size: 15px; font-weight: 500; line-height: 1.7; }
.failure-location { margin: 0; color: var(--muted); font-size: 12px; line-height: 1.8; }
.failure-blocked { margin: 12px 0 0; color: var(--amber); font-size: 12px; line-height: 1.8; }
.skip-preview-items { padding-left: 18px; font-size: 13px; overflow-wrap: anywhere; }
.skip-preview-items li { margin: 16px 0; }
.skip-preview-items p { margin: 6px 0; color: var(--muted); }
.failure-metadata { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px 24px; margin: 20px 0 16px; padding: 16px; border-radius: 8px; background: var(--paper); }
.failure-metadata > div { min-width: 0; }
.failure-metadata dt { margin-bottom: 5px; color: var(--muted); font-size: 12px; }
.failure-metadata dd { margin: 0; color: var(--ink); font-size: 13px; line-height: 1.7; font-variant-numeric: tabular-nums; }
.failure-metadata dd > span { color: var(--muted); font-size: 12px; }
.failure-card code { font-family: 'Cascadia Code', Consolas, monospace; }
.failure-metadata code { font-size: 12px; }
.failure-metadata .failure-http { color: var(--red); font-weight: 600; }
.failure-advice { display: flex; align-items: flex-start; gap: 7px; margin: 0; color: var(--muted); font-size: 12px; line-height: 1.8; }
.failure-advice svg { width: 17px; height: 17px; margin-top: 2px; color: var(--amber); }
.is-skipped .failure-advice svg { color: var(--muted); }
.failure-card-actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 24px; margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--line); }
.failure-disposition-actions { margin-left: auto; }
.failure-card-actions .button { min-height: 38px; padding: 7px 12px; }
.failure-pagination { display: flex; flex-wrap: wrap; justify-content: flex-end; align-items: center; gap: 12px; margin-top: 20px; color: var(--muted); font-size: 12px; font-variant-numeric: tabular-nums; }
@container (min-width: 960px) {
  .failure-metadata { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .failure-metadata-wide { grid-column: span 2; }
}
@container (max-width: 540px) {
  .failure-toolbar { padding: 12px; gap: 8px; }
  .failure-bulk-actions { width: 100%; margin-left: 0; gap: 8px 12px; }
  .failure-bulk-actions > .button { width: 100%; }
  .failure-card { padding: 16px; }
  .failure-card-heading { flex-wrap: wrap; gap: 10px; }
  .failure-metadata { grid-template-columns: minmax(0, 1fr); gap: 14px; padding: 14px; }
  .failure-card-actions { align-items: flex-start; gap: 8px; }
  .failure-card-actions .button { min-height: 44px; }
  .failure-inspect-actions { width: 100%; gap: 4px 12px; }
  .failure-disposition-actions { width: 100%; margin-left: 0; }
  .failure-pagination { justify-content: center; }
}
</style>

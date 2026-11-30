<script setup lang="ts">
import { onBeforeUnmount, reactive, ref, watch } from 'vue'
import { graphApi } from '../api'
import type { GraphBuildLogPage, GraphRequestFilters, GraphRequestPage } from '../graphTypes'
import GraphRequestDetail from './GraphRequestDetail.vue'
const props = defineProps<{ novelId: string; active: boolean; unitId?: string; historyKey?: number; requestCount?: number }>()
const emit = defineEmits<{ skip: [unit: string]; undo: [unit: string] }>()
const filters = reactive({ job_id: '', status: '', phase: '', unit_id: '', error_code: '', started_after: '', started_before: '' })
const query = ref<GraphRequestFilters>({}), page = ref<GraphRequestPage | null>(null), offset = ref(0)
const builds = ref<GraphBuildLogPage['items']>([]), buildTotal = ref(0), loading = ref(false), error = ref(''), attempt = ref('')
const states: Record<string, string> = { started: '进行中', completed: '成功', failed: '失败', interrupted: '中断' }
const buildStates: Record<string, string> = { queued: '排队中', building: '构建中', stopping: '正在停止', completed: '已完成', failed: '构建失败', stopped: '已停止' }
const dispositions: Record<string, string> = { pending: '待处理', recovered: '已恢复', skipped: '人工跳过' }
const phases: Record<string, string> = { extracting: '原文抽取', cataloging: '身份目录', linking: '提及绑定', auditing: '身份复核', resolving: '身份消歧' }
let sequence = 0, buildSequence = 0
async function load() {
  const current = ++sequence
  if (!props.active || !props.novelId) { loading.value = false; return }
  loading.value = true; error.value = ''
  try { const result = await graphApi.requests(props.novelId, query.value, offset.value); if (current === sequence) page.value = result }
  catch (cause) { if (current === sequence) error.value = cause instanceof Error ? cause.message : '请求日志加载失败。' }
  finally { if (current === sequence) loading.value = false }
}
async function loadBuilds(more = false) {
  const current = ++buildSequence
  try { const result = await graphApi.requestBuilds(props.novelId, more ? builds.value.length : 0); if (current === buildSequence) { builds.value = more ? [...builds.value, ...result.items] : result.items; buildTotal.value = result.total } }
  catch (cause) { if (current === buildSequence) error.value = cause instanceof Error ? cause.message : '构建历史加载失败。' }
}
function apply() {
  try {
    const after = filters.started_after ? new Date(filters.started_after).toISOString() : undefined
    const before = filters.started_before ? new Date(filters.started_before).toISOString() : undefined
    if (after && before && after > before) { error.value = '起始时间不能晚于结束时间。'; return }
    offset.value = 0; query.value = { ...filters, started_after: after, started_before: before }
  } catch { error.value = '时间格式无效。' }
}
function history(unit: string) { attempt.value = ''; filters.unit_id = unit; apply() }
watch(() => props.novelId, () => { sequence++; buildSequence++; page.value = null; builds.value = []; offset.value = 0; attempt.value = ''; Object.keys(filters).forEach(key => { filters[key as keyof typeof filters] = '' }); query.value = {} })
watch(() => [props.unitId, props.historyKey], () => { if (props.unitId) { filters.unit_id = props.unitId; apply() } }, { immediate: true })
watch(() => [props.active, props.novelId], () => { if (props.active && props.novelId) void loadBuilds() }, { immediate: true })
watch(() => [props.active, props.novelId, query.value, offset.value, props.requestCount], load, { immediate: true })
onBeforeUnmount(() => { sequence++; buildSequence++ })
</script>
<template>
  <section class="request-logs" aria-label="图谱历史请求日志">
    <h3>历史请求日志</h3><p class="muted-caption">每次实际模型调用单独记录，包含成功、失败和中断；重新构建后仍可查看旧任务。查看内容不会调用模型。</p>
    <form class="request-filters" @submit.prevent="apply">
      <label class="field"><span>构建任务</span><select v-model="filters.job_id"><option value="">全部构建历史</option><option v-for="build in builds" :key="build.job_id" :value="build.job_id">{{ new Date(build.created_at).toLocaleString('zh-CN') }} · {{ buildStates[build.status] || build.status }}</option></select></label>
      <label class="field"><span>请求状态</span><select v-model="filters.status"><option value="">全部状态</option><option v-for="(label, state) in states" :key="state" :value="state">{{ label }}</option></select></label>
      <label class="field"><span>构建阶段</span><select v-model="filters.phase"><option value="">全部阶段</option><option v-for="(label, phase) in phases" :key="phase" :value="phase">{{ label }}</option></select></label>
      <label class="field"><span>批次编号</span><input v-model="filters.unit_id" placeholder="例如 extract:261:0"></label><label class="field"><span>错误码</span><input v-model="filters.error_code" placeholder="例如 graph_model_content_rejected"></label>
      <label class="field"><span>起始时间</span><input v-model="filters.started_after" type="datetime-local"></label><label class="field"><span>结束时间</span><input v-model="filters.started_before" type="datetime-local"></label><button class="button secondary" type="submit">筛选</button>
    </form><button v-if="builds.length < buildTotal" class="text-button" @click="loadBuilds(true)">加载更多构建记录</button>
    <p v-if="error" class="field-error" role="alert">{{ error }} <button class="text-button" @click="load">重新加载</button></p><p v-if="loading" role="status">正在读取日志…</p>
    <ol v-if="page" class="request-log-list"><li v-for="row in page.items" :key="row.attempt_id"><div><strong>{{ phases[row.phase] || row.phase }}</strong> · <code>{{ row.unit_id }}</code> · {{ states[row.status] }} <small v-if="row.status !== 'completed'">（{{ dispositions[row.disposition] || row.disposition }}）</small></div><p>{{ row.started_at ? new Date(row.started_at).toLocaleString('zh-CN') : '历史时间未知' }} · {{ row.elapsed_ms === null ? '耗时未知' : `${(row.elapsed_ms / 1000).toFixed(2)} 秒` }} · 输入 {{ row.usage?.input_tokens ?? '未知' }} / 输出 {{ row.usage?.output_tokens ?? '未知' }} Token</p><p v-if="row.error_code">{{ row.error_summary || row.error_code }} <small>{{ row.provider_code }}</small></p><button class="text-button" @click="attempt = row.attempt_id">查看请求与返回</button></li></ol>
    <p v-if="page && !page.total && !loading" class="compact-empty">没有符合条件的请求记录。</p>
    <div v-if="page?.total" class="request-pagination"><button class="button secondary" :disabled="loading || offset === 0" @click="offset -= 20">上一页</button><span>{{ offset + 1 }}—{{ Math.min(offset + 20, page.total) }} / {{ page.total }}</span><button class="button secondary" :disabled="loading || offset + 20 >= page.total" @click="offset += 20">下一页</button></div>
    <GraphRequestDetail :novel-id="novelId" :attempt-id="attempt" :open="active && !!attempt" allow-actions @close="attempt = ''" @history="history" @skip="unit => { attempt = ''; emit('skip', unit) }" @undo="unit => { attempt = ''; emit('undo', unit) }" />
  </section>
</template>
<style scoped>
.request-filters { display: grid; grid-template-columns: repeat(auto-fit,minmax(155px,1fr)); align-items: end; gap: .8rem; margin: 1rem 0; }
.request-filters .field { min-width: 0; }.request-filters input, .request-filters select { width: 100%; min-width: 0; }
.request-log-list { list-style: none; padding: 0; }.request-log-list li { padding: 1rem 0; border-bottom: 1px solid #dce5d6; overflow-wrap: anywhere; }.request-log-list p { margin: .4rem 0; font-size: .9rem; }
.request-pagination { display: flex; flex-wrap: wrap; align-items: center; gap: 1rem; }
</style>

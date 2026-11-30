<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { graphApi } from '../api'
import type { GraphEventPage } from '../graphTypes'

const props = defineProps<{ novelId: string; jobId: string; phase: string; active: boolean; revision: string; label: (code: string) => string }>()
const page = ref<GraphEventPage | null>(null), level = ref(''), offset = ref(0), error = ref(''), loading = ref(false)
const phases: Record<string, string> = { extracting: '原文抽取', cataloging: '身份目录', linking: '提及绑定', auditing: '身份复核', resolving: '身份消歧', materializing: '保存图谱', publishing: '发布版本' }
let sequence = 0
watch(() => [props.novelId, props.jobId, props.phase, level.value], () => { sequence++; offset.value = 0; page.value = null; error.value = '' })
async function load() {
  const current = ++sequence
  if (!props.active || !props.novelId || !props.jobId) { loading.value = false; return }
  loading.value = true; error.value = ''
  try { const result = await graphApi.events(props.novelId, props.jobId, props.phase, level.value, offset.value); if (current === sequence) page.value = result }
  catch (cause) { if (current === sequence) error.value = cause instanceof Error ? cause.message : '阶段日志加载失败。' }
  finally { if (current === sequence) loading.value = false }
}
watch(() => [props.active, props.novelId, props.jobId, props.phase, props.revision, level.value, offset.value], load, { immediate: true })
onBeforeUnmount(() => { sequence++ })
</script>

<template>
  <section class="stage-logs" aria-label="阶段日志">
    <div class="stage-log-tools"><label>日志级别<select v-model="level"><option value="">全部级别</option><option value="error">错误</option><option value="warning">警告</option><option value="info">信息</option></select></label><span v-if="page">共 {{ page.total }} 条</span><button class="text-button" :disabled="loading" @click="load">刷新日志</button></div>
    <p v-if="error" role="alert" class="field-error">{{ error }} <button class="text-button" @click="load">重新加载</button></p>
    <p v-if="loading" role="status" class="muted-caption">正在读取阶段日志…</p>
    <p v-if="page && !page.total && !loading" class="muted-caption">暂无符合条件的阶段日志。未记录阶段的旧日志可在“全部阶段”中查看。</p>
    <ol v-if="page?.items.length" class="stage-log-list" :aria-busy="loading"><li v-for="event in page.items" :key="event.event_id">
      <div class="stage-log-heading"><span class="stage-log-level" :class="event.level">{{ { error: '错误', warning: '警告', info: '信息' }[event.level] || event.level }}</span><strong>{{ event.phase ? phases[event.phase] || event.phase : '阶段未知' }}</strong><time :datetime="event.created_at">{{ new Date(event.created_at).toLocaleString('zh-CN') }}</time></div>
      <p>{{ label(event.code) }}</p><p v-if="event.details.summary && event.details.summary !== label(event.code)">{{ event.details.summary }}</p>
      <details v-if="Object.keys(event.details).some(key => key !== 'phase')"><summary>查看诊断详情</summary><pre>{{ JSON.stringify(event.details, null, 2) }}</pre></details>
    </li></ol>
    <div v-if="page && page.total > 20" class="stage-log-pagination"><button class="button secondary" :disabled="loading || offset === 0" @click="offset -= 20">上一页</button><span>{{ offset + 1 }}—{{ Math.min(offset + 20, page.total) }} / {{ page.total }}</span><button class="button secondary" :disabled="loading || offset + 20 >= page.total" @click="offset += 20">下一页</button></div>
  </section>
</template>

<style scoped>
.stage-logs { min-width: 0; }
.stage-log-tools, .stage-log-tools label, .stage-log-heading, .stage-log-pagination { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
.stage-log-tools { margin-top: 12px; font-size: 12px; color: var(--muted); }
.stage-log-tools select { min-height: 38px; padding: 6px 10px; border: 1px solid var(--line); border-radius: 7px; background: var(--surface); color: var(--ink); }
.stage-log-tools > button { margin-left: auto; }
.stage-log-list { list-style: none; margin: 0; padding: 0; }
.stage-log-list > li { padding: 16px 0; overflow-wrap: anywhere; }
.stage-log-list > li + li { border-top: 1px solid var(--line); }
.stage-log-heading { font-size: 12px; }
.stage-log-heading strong { font-weight: 500; }
.stage-log-heading time { color: var(--muted); margin-left: auto; }
.stage-log-level { padding: 2px 7px; border-radius: 5px; background: var(--surface-soft); color: var(--muted); }
.stage-log-level.error { color: var(--red); background: var(--red-soft); }
.stage-log-level.warning { color: var(--amber); background: #fcf0d9; }
.stage-log-list p { margin: 8px 0 0; font-size: 13px; line-height: 1.8; }
.stage-log-list details { margin-top: 10px; font-size: 12px; }
.stage-log-list summary { cursor: pointer; color: var(--accent); }
.stage-log-list pre { max-height: 300px; overflow: auto; padding: 12px; border-radius: 7px; background: var(--paper); white-space: pre-wrap; overflow-wrap: anywhere; font: 12px/1.8 Consolas, monospace; }
.stage-log-pagination { justify-content: flex-end; margin-top: 12px; font-size: 12px; color: var(--muted); }
</style>

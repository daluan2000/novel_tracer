<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { graphApi } from '../api'
import type { GraphFailurePage, GraphJob } from '../graphTypes'

const props = defineProps<{ novelId: string; job: GraphJob | null; active: boolean }>()
const page = ref<GraphFailurePage | null>(null), offset = ref(0), loading = ref(false), error = ref('')
const phases: Record<string, string> = { extracting: '原文抽取', cataloging: '身份目录', linking: '提及绑定', auditing: '身份复核' }
let sequence = 0
const identity = computed(() => `${props.novelId}/${props.job?.job_id || ''}`)
watch(identity, () => { sequence++; offset.value = 0; page.value = null; error.value = ''; loading.value = false })
async function load() {
  const current = ++sequence
  if (!props.active || !props.job || !props.novelId) { loading.value = false; return }
  loading.value = true; error.value = ''
  try {
    const result = await graphApi.failures(props.novelId, props.job.job_id, offset.value)
    if (current !== sequence) return
    if (offset.value > 0 && offset.value >= result.total) {
      offset.value = Math.max(0, Math.floor((result.total - 1) / 20) * 20)
    } else page.value = result
  } catch (reason) {
    if (current === sequence) error.value = reason instanceof Error ? reason.message : '失败批次加载失败。'
  } finally { if (current === sequence) loading.value = false }
}
watch(() => [identity.value, props.active, props.job?.failed_unit_count, props.job?.usage.request_count, offset.value], load, { immediate: true })
onBeforeUnmount(() => { sequence++ })
</script>

<template>
  <section class="build-failures" aria-label="失败批次">
    <h3>待处理批次<span v-if="page">（{{ page.total }}）</span></h3>
    <p class="muted-caption">先完成当前阶段的其余批次，再有限补跑。仍有失败时保留进度，补齐后才能发布。</p>
    <p v-if="error" class="field-error" role="alert">{{ error }} <button class="text-button" @click="load">重新加载</button></p>
    <p v-else-if="loading && !page" role="status">正在加载失败批次…</p>
    <p v-else-if="page && !page.total" class="muted-caption">暂无待处理的失败批次。历史请求失败见下方事件记录。</p>
    <ol v-if="page?.items.length" class="failure-list">
      <li v-for="failure in page.items" :key="failure.unit_id">
        <div><strong>{{ phases[failure.phase] || failure.phase }}</strong> · <code>{{ failure.unit_id }}</code></div>
        <p>{{ failure.error.summary }}</p>
        <p v-if="failure.location" class="muted-caption">原文位置：{{ failure.location.section_title || failure.location.section_id || '当前片段' }}<template v-if="failure.location.start_char !== undefined"> · 字符 {{ failure.location.start_char }}<template v-if="failure.location.end_char !== undefined">—{{ failure.location.end_char }}</template></template></p>
        <dl><div><dt>累计请求</dt><dd>{{ failure.attempts }} 次</dd></div><div><dt>最近失败</dt><dd>{{ new Date(failure.updated_at).toLocaleString('zh-CN') }}</dd></div>
          <div v-if="failure.error.http_status"><dt>HTTP 状态</dt><dd>{{ failure.error.http_status }}</dd></div>
          <div v-if="failure.error.provider_code"><dt>供应商错误码</dt><dd>{{ failure.error.provider_code }}</dd></div>
          <div v-if="failure.error.request_id"><dt>请求 ID</dt><dd>{{ failure.error.request_id }}</dd></div>
          <div v-if="failure.error.exception_type"><dt>异常类型</dt><dd>{{ failure.error.exception_type }}</dd></div></dl>
        <small>{{ failure.error.fatal ? '请先检查模型服务或配置，再继续构建。' : failure.error.retryable ? '自动补跑未恢复时，可处理原因后继续构建。' : '此错误不会自动重试，请先处理供应商拒绝原因。' }}</small>
      </li>
    </ol>
    <div v-if="page && page.total > 20" class="failure-pagination">
      <button class="button" :disabled="loading || offset === 0" @click="offset -= 20">上一页</button>
      <span>{{ offset + 1 }}—{{ Math.min(offset + 20, page.total) }} / {{ page.total }}</span>
      <button class="button" :disabled="loading || offset + 20 >= page.total" @click="offset += 20">下一页</button>
    </div>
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
</style>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { graphApi } from '../api'
import type { GraphCoverage, GraphCoveragePage } from '../graphTypes'
import PanelDrawer from './PanelDrawer.vue'
const props = defineProps<{ novelId: string; version: string; coverage?: GraphCoverage; compact?: boolean; active?: boolean }>()
const open = ref(false), page = ref<GraphCoveragePage | null>(null), offset = ref(0), error = ref(''), loading = ref(false)
const phases: Record<string, string> = { extracting: '原文抽取', cataloging: '身份目录', linking: '提及绑定', auditing: '身份复核', resolving: '身份消歧' }
const extractionSkips = computed(() => props.coverage?.skipped_by_phase ? props.coverage.skipped_by_phase.extracting || 0 : props.coverage?.source_complete === false ? props.coverage.skipped_unit_count : 0)
const identitySkips = computed(() => Math.max(0, (props.coverage?.skipped_unit_count || 0) - extractionSkips.value))
let sequence = 0
watch(() => [props.novelId, props.version], () => { sequence++; page.value = null; offset.value = 0; open.value = false })
watch(() => [open.value, props.active, offset.value, props.coverage?.skipped_unit_count], async () => {
  const current = ++sequence
  if (!open.value || props.active === false) { loading.value = false; return }
  loading.value = true; error.value = ''
  try { const result = await graphApi.coverage(props.novelId, props.version, offset.value); if (current === sequence) page.value = result }
  catch (cause) { if (current === sequence) error.value = cause instanceof Error ? cause.message : '缺失范围加载失败。' }
  finally { if (current === sequence) loading.value = false }
})
onBeforeUnmount(() => { sequence++ })
</script>
<template>
  <aside v-if="coverage && (coverage.source_complete === false || coverage.processing_complete === false)" :class="compact ? 'coverage-compact' : 'notice warning'" aria-label="图谱原文覆盖情况">
    <span v-if="compact">含人工跳过批次</span><span v-else>此图谱有 {{ coverage.skipped_unit_count }} 个批次经人工跳过。<template v-if="extractionSkips">{{ coverage.skipped_characters.toLocaleString() }} 个核心字符未完成抽取。</template><template v-if="identitySkips">{{ identitySkips }} 个身份处理批次未完成，可能缺少身份绑定或关系。</template>未查到关系不能证明原文不存在该关系。</span>
    <button class="text-button" @click="open = true">查看跳过记录</button>
  </aside>
  <PanelDrawer :open="open && active !== false" title="人工跳过记录" @close="open = false">
    <p v-if="loading" role="status">正在读取…</p><p v-if="error" class="field-error" role="alert">{{ error }}</p>
    <ul v-if="page" class="coverage-items"><li v-for="item in page.items" :key="item.unit_id"><strong>{{ phases[item.phase || 'extracting'] || item.phase }}</strong> · {{ item.unit_id }}<p v-if="item.start_char !== undefined && item.end_char !== undefined">{{ item.section_title || item.section_id }} · 字符 {{ item.start_char }}—{{ item.end_char }}</p><p v-if="item.impact_summary">{{ item.impact_summary }}</p><p>{{ item.reason || '未填写备注' }}</p></li></ul>
    <div v-if="page && page.total > 20" class="coverage-pagination"><button class="button secondary" :disabled="loading || offset === 0" @click="offset -= 20">上一页</button><span>{{ offset + 1 }}—{{ Math.min(offset + 20, page.total) }} / {{ page.total }}</span><button class="button secondary" :disabled="loading || offset + 20 >= page.total" @click="offset += 20">下一页</button></div>
  </PanelDrawer>
</template>
<style scoped>
.coverage-compact { font-size: .85rem; color: #805922; }.coverage-pagination { display: flex; flex-wrap: wrap; align-items: center; gap: .8rem; }
.coverage-items { padding-left: 18px; font-size: 13px; overflow-wrap: anywhere; }.coverage-items li { padding: 10px 0; }.coverage-items p { margin: 6px 0; color: var(--muted); }
</style>

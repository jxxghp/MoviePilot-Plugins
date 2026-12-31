<script setup>
import { computed, onMounted, ref } from 'vue'

const props = defineProps({
  api: { type: Object, required: true },
  hostSdk: { type: Object, default: null },
  standalone: Boolean,
  pluginId: { type: String, default: 'PlaybackTime' },
})
const emit = defineEmits(['close', 'saved', 'layout'])
const snapshot = ref(null)
const draft = ref(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const tab = ref('limits')
const days = ['一', '二', '三', '四', '五', '六', '日']
const tabs = [
  ['limits', '成员规则'],
  ['sessions', '正在播放'],
  ['audit', '操作记录'],
]
const members = computed(() =>
  Object.entries(snapshot.value?.members || {}).map(([id, name]) => ({
    title: name,
    value: Number(id),
  })),
)
const used = computed(() => snapshot.value?.usage[draft.value?.member])
const saved = computed(() => snapshot.value?.rules.find((rule) => rule.member === draft.value?.member))

/** 始终按当前插件实例访问，避免多实例的授权混用。 */
function path(part) {
  return 'plugin/' + (props.pluginId || 'PlaybackTime') + '/' + part
}

/** 默认时段只是未保存的草稿。 */
function windowDraft() {
  return { days: [1, 2, 3, 4, 5, 6, 7], start: '18:00', end: '20:00', minutes: 45 }
}

/** 切换成员时不共享正在编辑的嵌套数组。 */
function select(member) {
  const row = snapshot.value.rules.find((item) => item.member === member)
  draft.value = row
    ? JSON.parse(JSON.stringify(row))
    : { member, timezone: 'Asia/Shanghai', daily: 60, windows: [windowDraft()] }
  error.value = ''
  notice.value = ''
}

/** 把授权毫秒显示为已使用的分秒。 */
function elapsed(ms) {
  const seconds = Math.floor(ms / 1000)
  return Math.floor(seconds / 60) + ' 分 ' + (seconds % 60) + ' 秒'
}

/** 读取受保护的管理数据，权限失效时移除旧内容。 */
async function refresh(reset = false) {
  busy.value = true
  try {
    const result = await props.api.get(path('overview'), { feedback: 'silent' })
    snapshot.value = result.data ?? result
    if (reset || !draft.value) select(draft.value?.member ?? members.value[0]?.value)
    error.value = ''
  } catch {
    snapshot.value = null
    draft.value = null
    error.value = '无法读取播放管理数据，请确认已使用本地管理员账号登录。'
  } finally {
    busy.value = false
  }
}

/** 明确告知改动范围，服务端保存成功后重新读取实际状态。 */
async function submit(part, body, question) {
  if (busy.value) return
  if (question) {
    const title = part.startsWith('stop/') ? '停止播放' : '解除限制'
    const confirm = props.hostSdk?.ui?.confirm
    const approved = confirm
      ? await confirm({ type: 'warn', title, content: question, confirmText: title, cancelText: '取消' })
      : window.confirm(question)
    if (!approved) return
  }
  busy.value = true
  notice.value = ''
  error.value = ''
  try {
    await props.api.post(path(part), body, { feedback: 'silent' })
    if (!part.startsWith('stop/')) emit('saved')
    await refresh(part === 'rule' || part.startsWith('remove/'))
    if (snapshot.value)
      notice.value =
        part === 'rule' ? '播放规则已生效' : part.startsWith('stop/') ? '已停止播放' : '已解除限制'
  } catch (e) {
    if ([401, 403].includes(e?.response?.status)) snapshot.value = null
    error.value =
      e?.response?.data?.detail?.[0]?.msg ||
      e?.response?.data?.message ||
      '操作未完成，请检查时区、时段及额度后重试。'
  } finally {
    busy.value = false
  }
}

/** 选择任意星期，至少保留一个播放日。 */
function toggle(window, day) {
  if (window.days.includes(day)) {
    if (window.days.length > 1) window.days = window.days.filter((n) => n !== day)
  } else window.days.push(day)
}

/** 保留未保存的编辑，刷新会话和审计。 */
function openTab(id) {
  tab.value = id
  notice.value = ''
  refresh()
}

onMounted(() => {
  if (!props.standalone) emit('layout', { maxWidth: '80rem' })
  refresh(true)
})
</script>

<template>
  <VCard flat class="playback-time" :class="{ 'pt-dialog': !standalone }">
    <VCardItem class="py-2 px-4 flex-shrink-0">
      <VCardTitle class="d-flex align-center ga-2">
        <VIcon icon="mdi-clock-outline" />
        <span>播放时间管理</span>
        <VSpacer />
        <div class="d-flex align-center">
          <VBtn
            icon
            variant="text"
            color="default"
            aria-label="刷新"
            title="刷新"
            :loading="busy"
            @click="refresh()"
          >
            <VIcon icon="mdi-refresh" size="24" />
          </VBtn>
          <VDialogCloseBtn v-if="!standalone" inner-class="position-relative" @click="emit('close')" />
        </div>
      </VCardTitle>
    </VCardItem>
    <VDivider />
    <VTabs v-model="tab" class="px-2 flex-shrink-0" color="primary" @update:model-value="openTab">
      <VTab v-for="[id, label] in tabs" :key="id" :value="id">{{ label }}</VTab>
    </VTabs>
    <VDivider />
    <VCardText class="pt-content pa-4 pa-sm-6">
      <VAlert v-if="error" type="error" variant="tonal" density="compact" role="alert" class="mb-4">{{
        error
      }}</VAlert>
      <VAlert
        v-if="notice && snapshot"
        type="success"
        variant="tonal"
        density="compact"
        role="status"
        class="mb-4"
        >{{ notice }}</VAlert
      >
      <template v-if="snapshot">
        <template v-if="tab === 'limits'">
          <div
            v-for="row in snapshot.rules.filter((r) => !snapshot.members[r.member])"
            :key="row.member"
            class="pt-head mb-4"
          >
            成员 #{{ row.member }} 已停用或移除
            <VBtn variant="text" @click="submit('remove/' + row.member, {}, '移除此成员的历史规则？')"
              >清理规则</VBtn
            >
          </div>
          <div v-if="!members.length" class="pt-empty">请先在用户管理中添加普通成员。</div>
          <div v-else class="pt-layout">
            <section class="pt-column">
              <div class="pt-head">
                <h3>成员与额度</h3>
                <VChip size="small" variant="tonal" :color="saved ? 'success' : 'default'">{{
                  saved ? '已启用限制' : '未限制'
                }}</VChip>
              </div>
              <VSelect
                label="家庭成员"
                :items="members"
                :model-value="draft?.member"
                :disabled="busy"
                hide-details
                variant="outlined"
                @update:model-value="select"
              />
              <template v-if="draft?.member && snapshot.members[draft.member]">
                <div v-if="saved && used" class="pt-summary">
                  <div class="pt-head">
                    <strong>今日已用 {{ elapsed(used.daily_ms) }}</strong>
                    <span>共 {{ saved.daily }} 分钟</span>
                  </div>
                  <VProgressLinear
                    :model-value="Math.min(100, used.daily_ms / (600 * saved.daily))"
                    color="primary"
                    rounded
                    height="7"
                  />
                  <span class="text-medium-emphasis">{{
                    used.slot ? used.slot + ' · 已用 ' + elapsed(used.slot_ms) : '当前不在允许时段内'
                  }}</span>
                </div>
                <div class="pt-fields">
                  <VTextField
                    label="每日额度（分钟）"
                    v-model.number="draft.daily"
                    type="number"
                    min="1"
                    max="1440"
                    hide-details
                    variant="outlined"
                  />
                  <VTextField
                    mobile-control-width="56%"
                    label="时区"
                    v-model.trim="draft.timezone"
                    hide-details
                    variant="outlined"
                  />
                </div>
                <p class="text-medium-emphasis">
                  仅对成员有权访问的本地媒体库生效，每日额度按所选时区在零点重置。
                </p>
              </template>
            </section>
            <section v-if="draft?.member && snapshot.members[draft.member]" class="pt-column">
              <div class="pt-head">
                <h3>允许播放的时段</h3>
                <VBtn
                  size="small"
                  variant="tonal"
                  prepend-icon="mdi-plus"
                  color="primary"
                  :disabled="draft.windows.length >= 32"
                  @click="draft.windows.push(windowDraft())"
                  >添加时段</VBtn
                >
              </div>
              <div v-for="(w, i) in draft.windows" :key="i" class="pt-slot">
                <div class="pt-head">
                  <strong>时段 {{ i + 1 }} {{ w.end < w.start ? ' · 次日结束' : '' }}</strong>
                  <VBtn
                    v-if="draft.windows.length > 1"
                    size="small"
                    color="error"
                    variant="text"
                    prepend-icon="mdi-delete-outline"
                    @click="draft.windows.splice(i, 1)"
                    >删除</VBtn
                  >
                </div>
                <div class="pt-days">
                  <button
                    v-for="(label, n) in days"
                    :key="n"
                    type="button"
                    :aria-label="'星期' + label"
                    :aria-pressed="w.days.includes(n + 1)"
                    @click="toggle(w, n + 1)"
                  >
                    {{ label }}
                  </button>
                </div>
                <div class="pt-times">
                  <VTextField label="开始" type="time" v-model="w.start" hide-details variant="outlined" />
                  <VTextField label="结束" type="time" v-model="w.end" hide-details variant="outlined" />
                  <VTextField
                    label="时段额度（分钟）"
                    type="number"
                    v-model.number="w.minutes"
                    min="1"
                    max="1440"
                    hide-details
                    variant="outlined"
                  />
                </div>
              </div>
              <p class="text-medium-emphasis">
                时段不能重叠，跨夜按开始日选择星期。保存后将结束该成员当前的受控播放。
              </p>
            </section>
          </div>
        </template>
        <template v-else-if="tab === 'sessions'">
          <div v-if="!snapshot.sessions.length" class="pt-empty">当前没有受控播放</div>
          <div v-for="s in snapshot.sessions" :key="s.id" class="pt-head pt-row">
            <div>
              <div class="d-flex align-center flex-wrap ga-2">
                <VChip size="small" :color="s.state === 'playing' ? 'success' : 'secondary'">{{
                  { ready: '准备中', playing: '播放中', paused: '已暂停' }[s.state]
                }}</VChip>
                <strong>{{ s.title }}</strong>
              </div>
              <p class="text-medium-emphasis mt-2">
                {{ snapshot.members[s.member] || '#' + s.member }} · 播放位置 {{ elapsed(s.position) }}
                {{ s.platform }}
              </p>
            </div>
            <VBtn
              color="error"
              variant="tonal"
              prepend-icon="mdi-stop"
              :disabled="busy"
              @click="
                submit(
                  'stop/' + s.id,
                  {},
                  '立即停止 ' + (snapshot.members[s.member] || '#' + s.member) + ' 的播放并清空播放器缓冲？',
                )
              "
              >停止播放</VBtn
            >
          </div>
        </template>
        <template v-else>
          <div v-if="!snapshot.audit.length" class="pt-empty">还没有操作记录</div>
          <div v-for="e in snapshot.audit" :key="e.id" class="pt-row pt-log">
            <div class="d-flex align-center ga-3">
              <VChip
                size="small"
                variant="tonal"
                :color="e.actor ? 'primary' : e.action === '拒绝' ? 'warning' : 'success'"
                >{{ e.action }}</VChip
              >
              <strong>{{ snapshot.members[e.member] || '#' + e.member }}</strong>
            </div>
            <span>{{ e.result }}</span>
            <span class="text-medium-emphasis"
              >{{ new Date(e.stamp).toLocaleString() }} ·
              {{ e.actor ? '管理员 #' + e.actor : '自动判定' }}</span
            >
          </div>
        </template>
      </template>
    </VCardText>
    <template v-if="tab === 'limits' && draft?.member && snapshot?.members[draft.member]">
      <VDivider />
      <VCardActions class="app-dialog-actions">
        <VBtn
          v-if="saved"
          color="error"
          variant="text"
          :disabled="busy"
          @click="submit('remove/' + draft.member, {}, '解除此成员的全部播放时间限制？')"
          >解除限制</VBtn
        >
        <VSpacer />
        <VBtn
          color="primary"
          variant="flat"
          prepend-icon="mdi-content-save-outline"
          :loading="busy"
          @click="submit('rule', draft)"
          >保存规则</VBtn
        >
      </VCardActions>
    </template>
  </VCard>
</template>
<style scoped>
.playback-time {
  width: 100%;
  display: flex;
  flex-direction: column;
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
}
.pt-dialog {
  max-height: calc(100dvh - 48px);
  background: transparent;
}
.pt-content {
  container-type: inline-size;
  overflow-y: auto;
  min-height: 0;
}
.playback-time h3 {
  font-size: 1rem;
  font-weight: 600;
}
.playback-time p {
  margin: 0;
  line-height: 1.6;
  font-size: 0.875rem;
}
.pt-head,
.pt-log {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.pt-column > .pt-head {
  min-height: 34px;
}
.pt-layout {
  display: grid;
  grid-template-columns: minmax(290px, 1fr) minmax(0, 2fr);
  gap: 28px;
}
.pt-column {
  display: grid;
  align-content: start;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  min-width: 0;
}
.pt-column + .pt-column {
  border-inline-start: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  padding-inline-start: 28px;
}
.pt-summary,
.pt-slot {
  display: grid;
  gap: 14px;
  padding: 16px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.15);
  border-radius: 14px;
}
.pt-summary {
  gap: 12px;
  background: rgba(var(--v-theme-primary), 0.07);
  border: 0;
}
.pt-fields,
.pt-times,
.pt-days {
  display: grid;
  gap: 14px;
  grid-template-columns: minmax(0, 1fr);
}
.pt-times {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}
.pt-days {
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 8px;
}
.pt-days button {
  background: rgba(var(--v-theme-on-surface), 0.055);
  min-height: 36px;
  border-radius: 8px;
}
.pt-days button[aria-pressed='true'] {
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
}
.pt-empty {
  text-align: center;
  padding: 60px 0;
  opacity: 0.7;
}
.pt-row {
  padding: 16px 0;
  overflow-wrap: anywhere;
}
.pt-row + .pt-row {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.12);
}
.pt-log {
  display: grid;
  grid-template-columns: minmax(135px, 1fr) minmax(0, 2fr) auto;
}
@media (max-width: 959px) {
  .pt-dialog {
    height: 100%;
    max-height: 100dvh;
  }
}
@container (width < 860px) {
  .pt-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 18px;
  }
  .pt-column + .pt-column {
    border-inline-start: 0;
    padding-inline-start: 0;
  }

  .pt-log {
    grid-template-columns: minmax(0, 1fr);
  }
}
@container (width < 610px) {
  .pt-fields,
  .pt-times {
    grid-template-columns: minmax(0, 1fr);
    gap: 0;
  }
  .pt-slot {
    gap: 10px;
  }
}
@container (width < 510px) {
  .pt-days {
    gap: 4px;
  }
  .pt-slot {
    padding: 12px;
  }

  .pt-column {
    gap: 12px;
  }
}
</style>

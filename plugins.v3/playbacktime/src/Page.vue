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
const dayPresets = [
  { key: 'all', label: '每天', days: [1, 2, 3, 4, 5, 6, 7] },
  { key: 'weekday', label: '工作日', days: [1, 2, 3, 4, 5] },
  { key: 'weekend', label: '周末', days: [6, 7] },
]
const timezoneOptions = [
  'Asia/Shanghai',
  'Asia/Hong_Kong',
  'Asia/Taipei',
  'Asia/Tokyo',
  'Asia/Singapore',
  'UTC',
  'Europe/London',
  'America/New_York',
  'America/Los_Angeles',
]
const tabs = [
  ['limits', '成员规则'],
  ['sessions', '正在播放'],
  ['audit', '操作记录'],
]

const members = computed(() =>
  Object.entries(snapshot.value?.members || {}).map(([id, name]) => {
    const memberId = Number(id)
    const rule = snapshot.value?.rules.find((item) => item.member === memberId)
    return {
      title: name,
      value: memberId,
      rule,
    }
  }),
)
const activeRuleCount = computed(
  () => (snapshot.value?.rules || []).filter((rule) => snapshot.value?.members?.[rule.member]).length,
)
const orphanRules = computed(() =>
  (snapshot.value?.rules || []).filter((rule) => !snapshot.value?.members?.[rule.member]),
)
const used = computed(() => snapshot.value?.usage?.[draft.value?.member])
const saved = computed(() => snapshot.value?.rules.find((rule) => rule.member === draft.value?.member))

/** 比较草稿与已保存规则，提示管理员是否仍有未生效修改。 */
function normalizeRule(rule) {
  if (!rule) return ''
  return JSON.stringify({
    member: rule.member,
    timezone: (rule.timezone || '').trim(),
    daily: Number(rule.daily) || 0,
    windows: (rule.windows || []).map((w) => ({
      days: [...(w.days || [])].sort((a, b) => a - b),
      start: w.start || '',
      end: w.end || '',
      minutes: Number(w.minutes) || 0,
    })),
  })
}

const isDirty = computed(() => {
  if (!draft.value || !saved.value) return false
  return normalizeRule(draft.value) !== normalizeRule(saved.value)
})

const dailyProgress = computed(() => {
  if (!saved.value || !used.value || !saved.value.daily) return 0
  return Math.min(100, (used.value.daily_ms / (60000 * saved.value.daily)) * 100)
})

const dailyProgressColor = computed(() => {
  if (dailyProgress.value >= 100) return 'error'
  if (dailyProgress.value >= 80) return 'warning'
  return 'primary'
})

const remainingText = computed(() => {
  if (!saved.value || !used.value) return ''
  const leftMs = Math.max(0, saved.value.daily * 60000 - used.value.daily_ms)
  if (leftMs <= 0) return '今日额度已用完'
  const seconds = Math.floor(leftMs / 1000)
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  return rest ? '剩余 ' + minutes + ' 分 ' + rest + ' 秒' : '剩余 ' + minutes + ' 分钟'
})

/** 始终按当前插件实例访问，避免多实例的授权混用。 */
function path(part) {
  return 'plugin/' + (props.pluginId || 'PlaybackTime') + '/' + part
}

/** 把 HH:MM 转为当天分钟偏移，用于草稿冲突检测和 24 小时时间轴。 */
function toMinutes(value) {
  const match = /^(\d{2}):(\d{2})$/.exec(value || '')
  if (!match) return null
  const hour = Number(match[1])
  const minute = Number(match[2])
  if (hour === 24 && minute === 0) return 1440
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return null
  return hour * 60 + minute
}

/** 计算时段在周分钟轴 [0, 10080) 上占用的区间，用于重叠校验和周视图。 */
function slotSegmentsOnDay(window) {
  const begin = toMinutes(window.start)
  const rawEnd = toMinutes(window.end)
  if (begin === null || rawEnd === null || begin === rawEnd) return []
  const finish = rawEnd < begin ? rawEnd + 1440 : rawEnd
  return (window.days || []).flatMap((day) => {
    const start = (day - 1) * 1440 + begin
    const end = (day - 1) * 1440 + finish
    if (end <= 10080) return [[start, end]]
    return [
      [start, 10080],
      [0, end - 10080],
    ]
  })
}

/** 返回每周 7 天各自的时间轴色带，直观展示当前草稿覆盖的时段。 */
const weeklyTracks = computed(() => {
  const tracks = Array.from({ length: 7 }, () => [])
  for (const w of draft.value?.windows || []) {
    for (const [start, end] of slotSegmentsOnDay(w)) {
      let cursor = start
      while (cursor < end) {
        const dayIndex = Math.floor(cursor / 1440) % 7
        const dayEnd = (dayIndex + 1) * 1440
        const chunkEnd = Math.min(end, dayEnd)
        tracks[dayIndex].push({
          left: ((cursor - dayIndex * 1440) / 1440) * 100 + '%',
          width: Math.max(1.5, ((chunkEnd - cursor) / 1440) * 100) + '%',
        })
        cursor = chunkEnd
      }
    }
  }
  return tracks
})

/** 标出每个时段与其它时段是否存在重叠或起止相同，提交前即可发现错误。 */
const slotIssues = computed(() => {
  const windows = draft.value?.windows || []
  const segments = windows.map((w) => slotSegmentsOnDay(w))
  return windows.map((w, idx) => {
    const begin = toMinutes(w.start)
    const end = toMinutes(w.end)
    if (begin === null || end === null) return '时间格式无效'
    if (begin === end) return '起止时间不能相同'
    const current = segments[idx]
    for (let other = 0; other < windows.length; other++) {
      if (other === idx) continue
      const target = segments[other]
      for (const [a1, a2] of current) {
        for (const [b1, b2] of target) {
          if (a1 < b2 && b1 < a2) return '与时段 ' + (other + 1) + ' 重叠'
        }
      }
    }
    return ''
  })
})

const hasScheduleIssue = computed(() => slotIssues.value.some(Boolean))

/** 返回单个时段在 00:00–24:00 横条上的分段（跨午夜会拆分为首尾两段）。 */
function dayBarSegments(window) {
  const begin = toMinutes(window.start)
  const rawEnd = toMinutes(window.end)
  if (begin === null || rawEnd === null || begin === rawEnd) return []
  if (rawEnd > begin) {
    return [{ left: (begin / 1440) * 100 + '%', width: Math.max(1.5, ((rawEnd - begin) / 1440) * 100) + '%' }]
  }
  return [
    { left: (begin / 1440) * 100 + '%', width: Math.max(1.5, ((1440 - begin) / 1440) * 100) + '%' },
    ...(rawEnd > 0 ? [{ left: '0%', width: Math.max(1.5, (rawEnd / 1440) * 100) + '%' }] : []),
  ]
}

/** 是否跨午夜结束。 */
function isOvernight(window) {
  const begin = toMinutes(window.start)
  const end = toMinutes(window.end)
  return begin !== null && end !== null && end < begin
}

/** 判断某时段是否正好匹配预设星期组合。 */
function isPresetActive(window, preset) {
  if (!Array.isArray(window.days) || window.days.length !== preset.days.length) return false
  return preset.days.every((d) => window.days.includes(d))
}

/** 新增时段时优先建议不与现有草稿重叠的常用时间段，减少保存报错。 */
function windowDraft(existing = []) {
  const candidates = [
    { days: [1, 2, 3, 4, 5, 6, 7], start: '18:00', end: '20:00', minutes: 45 },
    { days: [1, 2, 3, 4, 5, 6, 7], start: '12:00', end: '14:00', minutes: 45 },
    { days: [1, 2, 3, 4, 5, 6, 7], start: '20:00', end: '22:00', minutes: 45 },
    { days: [1, 2, 3, 4, 5, 6, 7], start: '09:00', end: '11:00', minutes: 45 },
    { days: [1, 2, 3, 4, 5, 6, 7], start: '14:00', end: '16:00', minutes: 45 },
    { days: [6, 7], start: '10:00', end: '12:00', minutes: 60 },
  ]
  if (!existing.length) return { ...candidates[0], days: [...candidates[0].days] }
  const occupied = existing.flatMap((w) => slotSegmentsOnDay(w))
  const free = candidates.find((cand) => {
    const segs = slotSegmentsOnDay(cand)
    return segs.every(([a1, a2]) => occupied.every(([b1, b2]) => !(a1 < b2 && b1 < a2)))
  })
  const picked = free || candidates[0]
  return { ...picked, days: [...picked.days] }
}

/** 切换成员时不共享正在编辑的嵌套数组。 */
function select(member) {
  if (!member) {
    draft.value = null
    return
  }
  const row = snapshot.value.rules.find((item) => item.member === member)
  draft.value = row
    ? JSON.parse(JSON.stringify(row))
    : { member, timezone: 'Asia/Shanghai', daily: 60, windows: [windowDraft()] }
  error.value = ''
  notice.value = ''
}

/** 放弃当前草稿，恢复为服务端已保存规则。 */
function resetDraft() {
  if (!draft.value) return
  select(draft.value.member)
}

/** 添加新时段草稿。 */
function addWindow() {
  if (!draft.value || draft.value.windows.length >= 32) return
  draft.value.windows.push(windowDraft(draft.value.windows))
}

/** 把授权毫秒显示为易读的分秒，与每日额度分钟口径保持一致。 */
function elapsed(ms) {
  const seconds = Math.max(0, Math.floor((ms || 0) / 1000))
  return Math.floor(seconds / 60) + ' 分 ' + (seconds % 60) + ' 秒'
}

/** 将 ISO 时间格式化为等宽易读的本地时间字符串。 */
function formatStamp(value) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value || '')
  const pad = (n) => String(n).padStart(2, '0')
  return (
    date.getFullYear() +
    '-' +
    pad(date.getMonth() + 1) +
    '-' +
    pad(date.getDate()) +
    ' ' +
    pad(date.getHours()) +
    ':' +
    pad(date.getMinutes()) +
    ':' +
    pad(date.getSeconds())
  )
}

/** 按审计动作映射语义色彩，便于快速区分系统拦截与管理员修改。 */
function auditColor(entry) {
  if (entry.action === '移除规则' || entry.action === '手动停播') return 'error'
  if (entry.actor) return 'primary'
  if (entry.action === '拒绝' || entry.action === '限时') return 'warning'
  return 'success'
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

/** 选择任意星期，至少保留一个播放日，并保持有序避免误判未保存。 */
function toggle(window, day) {
  if (window.days.includes(day)) {
    if (window.days.length > 1) window.days = window.days.filter((n) => n !== day)
  } else {
    window.days = [...window.days, day].sort((a, b) => a - b)
  }
}

/** 应用星期快捷预设。 */
function applyPreset(window, presetDays) {
  window.days = [...presetDays]
}

/** 保留未保存的编辑，刷新会话和审计。 */
function openTab(id) {
  tab.value = id
  notice.value = ''
  refresh()
}

onMounted(() => {
  if (!props.standalone) emit('layout', { maxWidth: '76rem' })
  refresh(true)
})
</script>

<template>
  <VCard flat class="playback-time" :class="{ 'pt-dialog': !standalone }">
    <VCardItem class="py-3 px-4 px-sm-5 flex-shrink-0">
      <VCardTitle class="d-flex align-center ga-3">
        <span class="pt-title-icon" aria-hidden="true">
          <VIcon icon="mdi-clock-outline" size="20" />
        </span>
        <span class="pt-title-text">播放时间管理</span>
        <VSpacer />
        <div class="d-flex align-center ga-1">
          <VBtn
            icon
            variant="text"
            color="default"
            size="small"
            aria-label="刷新"
            title="刷新"
            :loading="busy"
            @click="refresh()"
          >
            <VIcon icon="mdi-refresh" size="22" />
          </VBtn>
          <VDialogCloseBtn v-if="!standalone" inner-class="position-relative" @click="emit('close')" />
        </div>
      </VCardTitle>
    </VCardItem>
    <VDivider />
    <VTabs v-model="tab" class="px-3 px-sm-4 flex-shrink-0" color="primary" @update:model-value="openTab">
      <VTab v-for="[id, label] in tabs" :key="id" :value="id">
        <span>{{ label }}</span>
        <span v-if="id === 'limits' && snapshot && activeRuleCount > 0" class="pt-tab-badge">
          {{ activeRuleCount }}
        </span>
        <span v-else-if="id === 'sessions' && snapshot && snapshot.sessions.length > 0" class="pt-tab-badge pt-tab-badge--live">
          {{ snapshot.sessions.length }}
        </span>
      </VTab>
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
          <div v-for="row in orphanRules" :key="row.member" class="pt-orphan mb-4">
            <div class="d-flex align-center ga-2">
              <VIcon icon="mdi-account-off-outline" size="18" color="warning" />
              <span>成员 #{{ row.member }} 已停用或移除，仍保留历史播放规则</span>
            </div>
            <VBtn
              size="small"
              color="warning"
              variant="tonal"
              @click="submit('remove/' + row.member, {}, '移除此成员的历史规则？')"
              >清理规则</VBtn
            >
          </div>

          <div v-if="!members.length" class="pt-empty">
            <span class="pt-empty-icon" aria-hidden="true">
              <VIcon icon="mdi-account-group-outline" size="28" />
            </span>
            <strong class="pt-empty-title">暂无普通成员</strong>
            <span class="pt-empty-desc">请先在用户管理中添加本地普通成员，再为其配置播放时间规则。</span>
          </div>

          <div v-else class="pt-layout">
            <!-- 左栏：成员选择、当日用量与基础额度 -->
            <section class="pt-column">
              <div class="pt-head">
                <h3>成员与额度</h3>
                <span class="pt-status-pill" :class="{ 'pt-status-pill--active': saved }">
                  <span class="pt-status-dot" aria-hidden="true" />
                  {{ saved ? '已启用限制' : '未限制' }}
                </span>
              </div>

              <VSelect
                label="家庭成员"
                :items="members"
                :model-value="draft?.member"
                :disabled="busy"
                hide-details
                variant="outlined"
                @update:model-value="select"
              >
                <template #item="{ props: itemProps, item }">
                  <VListItem v-bind="itemProps" :title="item.raw.title">
                    <template #append>
                      <span
                        class="pt-member-tag"
                        :class="{ 'pt-member-tag--active': item.raw.rule }"
                      >
                        {{ item.raw.rule ? item.raw.rule.daily + ' 分/天' : '未限制' }}
                      </span>
                    </template>
                  </VListItem>
                </template>
              </VSelect>

              <template v-if="draft?.member && snapshot.members[draft.member]">
                <div v-if="saved && used" class="pt-summary">
                  <div class="pt-summary-top">
                    <div>
                      <div class="pt-summary-label">今日已用</div>
                      <div class="pt-summary-value pt-tabular">{{ elapsed(used.daily_ms) }}</div>
                    </div>
                    <div class="pt-summary-quota pt-tabular">
                      <span class="pt-summary-pct">{{ Math.round(dailyProgress) }}%</span>
                      <span>共 {{ saved.daily }} 分钟</span>
                    </div>
                  </div>
                  <VProgressLinear
                    :model-value="dailyProgress"
                    :color="dailyProgressColor"
                    rounded
                    height="8"
                  />
                  <div class="pt-summary-foot">
                    <span class="pt-slot-state" :class="{ 'pt-slot-state--open': used.slot }">
                      <span class="pt-status-dot" aria-hidden="true" />
                      {{ used.slot ? used.slot + ' · 已用 ' + elapsed(used.slot_ms) : '当前不在允许时段内' }}
                    </span>
                    <span class="pt-tabular text-medium-emphasis">{{ remainingText }}</span>
                  </div>
                </div>

                <div v-else class="pt-summary pt-summary--idle">
                  <VIcon icon="mdi-shield-off-outline" size="18" class="flex-shrink-0" />
                  <span>当前成员尚未启用播放时间限制，保存规则后立即生效。</span>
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
                    class="pt-tabular"
                  />
                  <VCombobox
                    mobile-control-width="56%"
                    label="时区"
                    :items="timezoneOptions"
                    v-model.trim="draft.timezone"
                    hide-details
                    variant="outlined"
                    :menu-props="{ maxHeight: 260 }"
                  />
                </div>

                <p class="pt-hint">
                  <VIcon icon="mdi-information-outline" size="15" class="flex-shrink-0 mt-05" />
                  <span>仅对成员有权访问的本地媒体库生效，每日额度按所选时区在零点重置。</span>
                </p>
              </template>
            </section>

            <!-- 右栏：每周概览与允许时段编辑器 -->
            <section v-if="draft?.member && snapshot.members[draft.member]" class="pt-column">
              <div class="pt-head">
                <div class="d-flex align-center ga-2">
                  <h3>允许播放的时段</h3>
                  <span class="pt-count-tag pt-tabular">{{ draft.windows.length }} / 32</span>
                </div>
                <VBtn
                  size="small"
                  variant="tonal"
                  prepend-icon="mdi-plus"
                  color="primary"
                  :disabled="draft.windows.length >= 32"
                  @click="addWindow"
                  >添加时段</VBtn
                >
              </div>

              <!-- 每周时间概览条，帮助快速核对各天覆盖区间 -->
              <div class="pt-week-overview" aria-label="每周允许时段概览">
                <div class="pt-week-axis">
                  <span />
                  <div class="pt-week-ticks pt-tabular">
                    <span>00:00</span>
                    <span>06:00</span>
                    <span>12:00</span>
                    <span>18:00</span>
                    <span>24:00</span>
                  </div>
                </div>
                <div v-for="(label, idx) in days" :key="idx" class="pt-week-row">
                  <span class="pt-week-day">周{{ label }}</span>
                  <div class="pt-week-track">
                    <span
                      v-for="(seg, sIdx) in weeklyTracks[idx]"
                      :key="sIdx"
                      class="pt-week-bar"
                      :class="{ 'pt-week-bar--warn': hasScheduleIssue }"
                      :style="{ left: seg.left, width: seg.width }"
                    />
                  </div>
                </div>
              </div>

              <div class="pt-slots">
                <div
                  v-for="(w, i) in draft.windows"
                  :key="i"
                  class="pt-slot"
                  :class="{ 'pt-slot--error': slotIssues[i] }"
                >
                  <div class="pt-head">
                    <div class="d-flex align-center flex-wrap ga-2">
                      <strong>时段 {{ i + 1 }}</strong>
                      <span class="pt-range-pill pt-tabular">{{ w.start || '--:--' }} – {{ w.end || '--:--' }}</span>
                      <span v-if="isOvernight(w)" class="pt-meta-pill pt-meta-pill--info">次日结束</span>
                      <span v-if="slotIssues[i]" class="pt-meta-pill pt-meta-pill--error">{{ slotIssues[i] }}</span>
                      <span
                        v-else-if="Number(draft.daily) > 0 && Number(w.minutes) > Number(draft.daily)"
                        class="pt-meta-pill pt-meta-pill--warn"
                      >
                        超出日额度
                      </span>
                    </div>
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

                  <div class="pt-day-group">
                    <div class="pt-preset-bar">
                      <span class="pt-sub-label">适用星期</span>
                      <div class="pt-presets">
                        <button
                          v-for="preset in dayPresets"
                          :key="preset.key"
                          type="button"
                          class="pt-preset-btn"
                          :class="{ 'pt-preset-btn--active': isPresetActive(w, preset) }"
                          @click="applyPreset(w, preset.days)"
                        >
                          {{ preset.label }}
                        </button>
                      </div>
                    </div>
                    <div class="pt-days">
                      <button
                        v-for="(label, n) in days"
                        :key="n"
                        type="button"
                        class="pt-day-btn"
                        :aria-label="'星期' + label"
                        :aria-pressed="w.days.includes(n + 1)"
                        @click="toggle(w, n + 1)"
                      >
                        {{ label }}
                      </button>
                    </div>
                  </div>

                  <div class="pt-mini-bar" aria-hidden="true">
                    <span
                      v-for="(seg, segIdx) in dayBarSegments(w)"
                      :key="segIdx"
                      class="pt-mini-bar-fill"
                      :class="{ 'pt-mini-bar-fill--error': slotIssues[i] }"
                      :style="{ left: seg.left, width: seg.width }"
                    />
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
                      class="pt-tabular"
                    />
                  </div>
                </div>
              </div>

              <p class="pt-hint">
                <VIcon icon="mdi-information-outline" size="15" class="flex-shrink-0 mt-05" />
                <span>时段不能重叠，跨夜按开始日选择星期。保存后将结束该成员当前的受控播放。</span>
              </p>
            </section>
          </div>
        </template>

        <template v-else-if="tab === 'sessions'">
          <div v-if="!snapshot.sessions.length" class="pt-empty">
            <span class="pt-empty-icon" aria-hidden="true">
              <VIcon icon="mdi-television-play" size="28" />
            </span>
            <strong class="pt-empty-title">当前没有受控播放</strong>
            <span class="pt-empty-desc">已限制成员观看本地媒体库后，可在此实时查看并随时停播。</span>
          </div>
          <div v-else class="pt-list">
            <div v-for="s in snapshot.sessions" :key="s.id" class="pt-session-card">
              <div class="pt-session-main">
                <div class="d-flex align-center flex-wrap ga-2">
                  <VChip
                    size="small"
                    variant="tonal"
                    :color="s.state === 'playing' ? 'success' : 'secondary'"
                    >{{ { ready: '准备中', playing: '播放中', paused: '已暂停' }[s.state] || s.state }}</VChip
                  >
                  <strong class="pt-session-title">{{ s.title }}</strong>
                </div>
                <div class="pt-session-meta pt-tabular">
                  <span>{{ snapshot.members[s.member] || '#' + s.member }}</span>
                  <span aria-hidden="true">·</span>
                  <span>播放位置 {{ elapsed(s.position) }}</span>
                  <template v-if="s.platform">
                    <span aria-hidden="true">·</span>
                    <span>{{ s.platform }}</span>
                  </template>
                </div>
              </div>
              <VBtn
                color="error"
                variant="tonal"
                size="small"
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
          </div>
        </template>

        <template v-else>
          <div v-if="!snapshot.audit.length" class="pt-empty">
            <span class="pt-empty-icon" aria-hidden="true">
              <VIcon icon="mdi-history" size="28" />
            </span>
            <strong class="pt-empty-title">还没有操作记录</strong>
            <span class="pt-empty-desc">保存规则、准入拦截和手动停播记录会自动留存最近 100 条。</span>
          </div>
          <div v-else class="pt-log-list">
            <div v-for="e in snapshot.audit" :key="e.id" class="pt-log-row">
              <div class="pt-log-actor">
                <VChip size="small" variant="tonal" :color="auditColor(e)" class="pt-log-chip">{{
                  e.action
                }}</VChip>
                <strong class="pt-log-member">{{ snapshot.members[e.member] || '#' + e.member }}</strong>
              </div>
              <span class="pt-log-result">{{ e.result }}</span>
              <span class="pt-log-meta pt-tabular">
                {{ formatStamp(e.stamp) }} · {{ e.actor ? '管理员 #' + e.actor : '自动判定' }}
              </span>
            </div>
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
        <VBtn v-if="isDirty" variant="text" color="default" :disabled="busy" @click="resetDraft">
          撤销更改
        </VBtn>
        <VSpacer />
        <span v-if="isDirty" class="pt-dirty-hint">有未保存的更改</span>
        <VBtn
          color="primary"
          variant="flat"
          prepend-icon="mdi-content-save-outline"
          :loading="busy"
          :disabled="hasScheduleIssue"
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
.pt-title-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: 9px;
  background: rgba(var(--v-theme-primary), 0.13);
  color: rgb(var(--v-theme-primary));
  flex-shrink: 0;
}
.pt-title-text {
  font-size: 1.0625rem;
  font-weight: 600;
  line-height: 1.3;
}
.pt-tab-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  margin-inline-start: 6px;
  border-radius: 999px;
  font-size: 0.6875rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  background: rgba(var(--v-theme-on-surface), 0.1);
  color: rgba(var(--v-theme-on-surface), 0.78);
}
.pt-tab-badge--live {
  background: rgba(var(--v-theme-success), 0.16);
  color: rgb(var(--v-theme-success));
}
.pt-content {
  container-type: inline-size;
  overflow-y: auto;
  min-height: 25rem;
}
.pt-tabular {
  font-variant-numeric: tabular-nums;
}
.playback-time h3 {
  font-size: 0.9375rem;
  font-weight: 600;
  letter-spacing: 0.01em;
}
.pt-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.pt-column > .pt-head {
  min-height: 32px;
}
.pt-layout {
  display: grid;
  grid-template-columns: minmax(292px, 340px) minmax(0, 1fr);
  gap: 28px;
  align-items: start;
}
.pt-column {
  display: grid;
  align-content: start;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  min-width: 0;
}
.pt-column + .pt-column {
  border-inline-start: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  padding-inline-start: 28px;
}

/* 状态胶囊 */
.pt-status-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 0.75rem;
  font-weight: 500;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  background: rgba(var(--v-theme-on-surface), 0.05);
  color: rgba(var(--v-theme-on-surface), 0.72);
}
.pt-status-pill--active {
  border-color: rgba(var(--v-theme-success), 0.35);
  background: rgba(var(--v-theme-success), 0.12);
  color: rgb(var(--v-theme-success));
}
.pt-status-dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: currentColor;
  flex-shrink: 0;
}
.pt-member-tag {
  font-size: 0.75rem;
  padding: 2px 8px;
  border-radius: 999px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  background: rgba(var(--v-theme-on-surface), 0.05);
}
.pt-member-tag--active {
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.12);
  font-weight: 500;
}
.pt-count-tag {
  font-size: 0.75rem;
  padding: 1px 7px;
  border-radius: 6px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  background: rgba(var(--v-theme-on-surface), 0.06);
}

/* 左侧额度概览卡片 */
.pt-summary {
  display: grid;
  gap: 12px;
  padding: 15px 16px;
  border-radius: 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  background: rgba(var(--v-theme-on-surface), 0.035);
}
.pt-summary--idle {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  font-size: 0.8125rem;
  line-height: 1.5;
  color: rgba(var(--v-theme-on-surface), 0.68);
  padding: 12px 14px;
}
.pt-summary-top {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 10px;
}
.pt-summary-label {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.64);
  margin-bottom: 2px;
}
.pt-summary-value {
  font-size: 1.1875rem;
  font-weight: 650;
  line-height: 1.25;
}
.pt-summary-quota {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.68);
}
.pt-summary-pct {
  font-size: 0.75rem;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}
.pt-summary-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 0.75rem;
}
.pt-slot-state {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: rgba(var(--v-theme-on-surface), 0.64);
}
.pt-slot-state--open {
  color: rgb(var(--v-theme-success));
  font-weight: 500;
}

/* 失效规则横幅 */
.pt-orphan {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-radius: 10px;
  font-size: 0.8125rem;
  border: 1px solid rgba(var(--v-theme-warning), 0.3);
  background: rgba(var(--v-theme-warning), 0.1);
}

/* 说明文字 */
.pt-hint {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin: 0;
  font-size: 0.8125rem;
  line-height: 1.55;
  color: rgba(var(--v-theme-on-surface), 0.62);
}
.mt-05 {
  margin-top: 2px;
}

/* 每周概览条 */
.pt-week-overview {
  display: grid;
  gap: 6px;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  background: rgba(var(--v-theme-on-surface), 0.028);
}
.pt-week-axis,
.pt-week-row {
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
}
.pt-week-ticks {
  display: flex;
  justify-content: space-between;
  font-size: 0.6875rem;
  line-height: 1;
  color: rgba(var(--v-theme-on-surface), 0.48);
}
.pt-week-day {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.68);
}
.pt-week-track {
  position: relative;
  height: 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.075);
  overflow: hidden;
}
.pt-week-bar {
  position: absolute;
  top: 0;
  bottom: 0;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.65);
  transition: left 0.18s ease, width 0.18s ease;
}
.pt-week-bar--warn {
  background: rgba(var(--v-theme-error), 0.72);
}

/* 时段卡片 */
.pt-slots {
  display: grid;
  gap: 14px;
}
.pt-slot {
  display: grid;
  gap: 14px;
  padding: 16px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.13);
  border-radius: 12px;
  background: rgba(var(--v-theme-on-surface), 0.02);
  transition: border-color 0.18s ease;
}
.pt-slot--error {
  border-color: rgba(var(--v-theme-error), 0.5);
  background: rgba(var(--v-theme-error), 0.04);
}
.pt-range-pill {
  font-size: 0.75rem;
  padding: 2px 8px;
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.065);
  color: rgba(var(--v-theme-on-surface), 0.78);
}
.pt-meta-pill {
  font-size: 0.75rem;
  font-weight: 500;
  padding: 2px 8px;
  border-radius: 999px;
}
.pt-meta-pill--info {
  background: rgba(var(--v-theme-info), 0.14);
  color: rgb(var(--v-theme-info));
}
.pt-meta-pill--warn {
  background: rgba(var(--v-theme-warning), 0.14);
  color: rgb(var(--v-theme-warning));
}
.pt-meta-pill--error {
  background: rgba(var(--v-theme-error), 0.14);
  color: rgb(var(--v-theme-error));
}

/* 星期选择与快捷预设 */
.pt-day-group {
  display: grid;
  gap: 8px;
}
.pt-preset-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.pt-sub-label {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.62);
}
.pt-presets {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.pt-preset-btn {
  appearance: none;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 0.75rem;
  line-height: 1;
  padding: 5px 9px;
  border-radius: 6px;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.pt-preset-btn:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
}
.pt-preset-btn--active {
  background: rgba(var(--v-theme-primary), 0.14);
  border-color: rgba(var(--v-theme-primary), 0.42);
  color: rgb(var(--v-theme-primary));
  font-weight: 500;
}
.pt-days {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 6px;
}
.pt-day-btn {
  appearance: none;
  min-height: 36px;
  border-radius: 8px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  background: rgba(var(--v-theme-on-surface), 0.04);
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: 0.875rem;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease;
}
.pt-day-btn:hover {
  background: rgba(var(--v-theme-on-surface), 0.085);
}
.pt-day-btn[aria-pressed='true'] {
  background: rgba(var(--v-theme-primary), 0.16);
  border-color: rgba(var(--v-theme-primary), 0.55);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}
.pt-day-btn:focus-visible,
.pt-preset-btn:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

/* 单时段 24 小时进度条 */
.pt-mini-bar {
  position: relative;
  height: 4px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.075);
  overflow: hidden;
}
.pt-mini-bar-fill {
  position: absolute;
  top: 0;
  bottom: 0;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.7);
  transition: left 0.18s ease, width 0.18s ease;
}
.pt-mini-bar-fill--error {
  background: rgb(var(--v-theme-error));
}

.pt-fields,
.pt-times {
  display: grid;
  gap: 14px;
  grid-template-columns: minmax(0, 1fr);
}
.pt-times {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

/* 空态 */
.pt-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  gap: 10px;
  min-height: 19rem;
  padding: 40px 20px;
}
.pt-empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 56px;
  height: 56px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.56);
  margin-bottom: 4px;
}
.pt-empty-title {
  font-size: 0.9375rem;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}
.pt-empty-desc {
  max-width: 28rem;
  font-size: 0.8125rem;
  line-height: 1.55;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

/* 正在播放列表 */
.pt-list {
  display: grid;
  gap: 12px;
}
.pt-session-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 16px 18px;
  border-radius: 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  background: rgba(var(--v-theme-on-surface), 0.025);
}
.pt-session-main {
  display: grid;
  gap: 6px;
  min-width: 0;
}
.pt-session-title {
  font-size: 0.9375rem;
  overflow-wrap: anywhere;
}
.pt-session-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 0.8125rem;
  color: rgba(var(--v-theme-on-surface), 0.65);
}

/* 操作记录列表 */
.pt-log-list {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.11);
  border-radius: 12px;
  overflow: hidden;
  background: rgba(var(--v-theme-on-surface), 0.02);
}
.pt-log-row {
  display: grid;
  grid-template-columns: minmax(150px, 190px) minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  padding: 13px 16px;
  font-size: 0.875rem;
  transition: background-color 0.15s ease;
  overflow-wrap: anywhere;
}
.pt-log-row + .pt-log-row {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
}
@media (hover: hover) {
  .pt-log-row:hover {
    background: rgba(var(--v-theme-on-surface), 0.035);
  }
}
.pt-log-actor {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.pt-log-chip {
  flex-shrink: 0;
}
.pt-log-member {
  font-size: 0.875rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pt-log-result {
  color: rgba(var(--v-theme-on-surface), 0.86);
}
.pt-log-meta {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.58);
  white-space: nowrap;
}

/* 底部未保存提示 */
.pt-dirty-hint {
  font-size: 0.75rem;
  color: rgb(var(--v-theme-warning));
  margin-inline-end: 6px;
}

/* 与宿主 _responsive-input.scss 的 < 960px 断点严格对齐，避免平板宽度出现三栏横排与悬浮顶边线 */
@media (max-width: 959px) {
  .pt-dialog {
    height: 100%;
    max-height: 100dvh;
  }
  .pt-content {
    min-height: 0;
  }
  .pt-fields,
  .pt-times {
    grid-template-columns: minmax(0, 1fr);
    gap: 0;
  }
  .pt-slot {
    gap: 10px;
  }
  .pt-mini-bar {
    margin-bottom: 2px;
  }
  .pt-dirty-hint {
    display: none;
  }
}
@container (width < 860px) {
  .pt-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 20px;
  }
  .pt-column + .pt-column {
    border-inline-start: 0;
    padding-inline-start: 0;
    border-top: 1px solid rgba(var(--v-theme-on-surface), 0.1);
    padding-top: 20px;
  }
  .pt-log-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 6px;
  }
  .pt-log-meta {
    white-space: normal;
  }
}
@container (width < 610px) {
  .pt-fields,
  .pt-times {
    grid-template-columns: minmax(0, 1fr);
    gap: 0;
  }
}
@container (width < 510px) {
  .pt-days {
    gap: 4px;
  }
  .pt-day-btn {
    min-height: 34px;
    font-size: 0.8125rem;
  }
  .pt-slot {
    padding: 12px;
  }
  .pt-week-overview {
    padding: 10px 12px;
  }
  .pt-column {
    gap: 12px;
  }
  .pt-session-card {
    padding: 14px;
  }
}
</style>

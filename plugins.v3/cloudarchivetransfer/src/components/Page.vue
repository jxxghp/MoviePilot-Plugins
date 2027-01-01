<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps({
  api: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'CloudArchiveTransfer' },
  show_switch: { type: Boolean, default: true },
})
const emit = defineEmits(['close', 'switch'])

const base = computed(() => `plugin/${props.pluginId || 'CloudArchiveTransfer'}`)

const tab = ref('overview')
const loading = ref(false)
const acting = ref('')
const error = ref('')
const notice = ref('')

const overview = ref({})
const pendingGroups = ref([])
const pendingTotal = ref(0)
const groupOpenMap = ref({})
const collapsedEntries = ref([])

const browsing = ref({ root: '', path: '', parent: null, entries: [] })
const selection = ref([])
const logKeyword = ref('')
const logPage = ref(1)
const LOG_PAGE_SIZE = 20

let timer = null
let ticking = false
// 当前任务标签页里各分组的展开状态，默认全部收起


const task = computed(() => overview.value.task || {})
const taskRunning = computed(() => Boolean(task.value.running))
const taskFiles = computed(() => task.value.files || [])
const queueOpen = ref({})
const queueTotals = computed(() => {
  let total = 0
  let done = 0
  taskFiles.value.forEach(group => {
    const list = group.files || []
    total += list.length
    done += list.filter(file => isFileDone(file.state)).length
  })
  return { total, done }
})

function isFileDone(state) {
  return state === 'ok' || state === 'held' || state === 'fail'
}

/** 正在预检或上传的文件：页面上给个转圈图标，避免看起来像卡死 */
function isFileActive(state) {
  return state === 'precheck' || state === 'upload'
}

function groupActive(group) {
  return (group.files || []).some(file => isFileActive(file.state))
}

function groupDone(group) {
  return (group.files || []).filter(file => isFileDone(file.state)).length
}

function groupPercent(group) {
  const total = (group.files || []).length
  if (!total) return 0
  return Math.round((groupDone(group) / total) * 100)
}

function toggleQueueGroup(index) {
  queueOpen.value = { ...queueOpen.value, [index]: queueOpen.value[index] === false }
}

function fileLabel(state) {
  return {
    wait: '等待',
    precheck: '预检中',
    upload: '上传中',
    ok: '成功',
    held: '入队',
    fail: '失败',
  }[state] || state
}

function fileIcon(state) {
  return {
    wait: 'mdi-clock-outline',
    precheck: 'mdi-loading',
    upload: 'mdi-loading',
    ok: 'mdi-check-circle-outline',
    held: 'mdi-pause-circle-outline',
    fail: 'mdi-alert-circle-outline',
  }[state] || 'mdi-circle-outline'
}

function fileColor(state) {
  return {
    wait: 'grey', precheck: 'info', upload: 'primary', ok: 'success', held: 'warning', fail: 'error',
  }[state] || 'grey'
}

/** 把秒数格式化成「12 秒」「1 分 05 秒」，用于展示任务与当前文件的耗时 */
function fmtDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0))
  if (total < 60) return `${total} 秒`
  const minutes = Math.floor(total / 60)
  const rest = total % 60
  return `${minutes} 分 ${String(rest).padStart(2, '0')} 秒`
}
const config = computed(() => overview.value.config || {})
const counts = computed(() => overview.value.counts || {})
const schedules = computed(() => overview.value.schedules || [])
const logs = computed(() => overview.value.logs || [])
const notifyHint = computed(() => overview.value.notify_hint || '')
const rapidProbe = computed(() => overview.value.rapid || null)
const baseline = computed(() => overview.value.baseline || {})
const pendingConfig = computed(() => overview.value.pending_config || null)

const progress = computed(() => {
  const total = Number(task.value.total) || 0
  const processed = Number(task.value.processed) || 0
  if (!total) return taskRunning.value ? 0 : 100
  return Math.min(100, Math.round((processed / total) * 100))
})

// 秒表：服务端给出「已耗时」，页面每秒按本地时钟补差，避免 3 秒一次的轮询看起来像卡住
const clock = ref(0)
let clockTimer = null
let elapsedAnchor = { base: 0, at: 0 }
let currentAnchor = { base: 0, at: 0 }

const elapsedSeconds = computed(() => {
  clock.value
  if (!taskRunning.value) return 0
  return Math.max(0, elapsedAnchor.base + (Date.now() - elapsedAnchor.at) / 1000)
})

const currentSeconds = computed(() => {
  clock.value
  if (!taskRunning.value) return 0
  return Math.max(0, currentAnchor.base + (Date.now() - currentAnchor.at) / 1000)
})

/** 当前正在做什么：阶段 + 条目 + 文件名，缺哪个就省哪个 */
const liveText = computed(() => {
  const parts = []
  if (task.value.stage) parts.push(task.value.stage)
  if (task.value.item) parts.push(task.value.item)
  if (task.value.current) parts.push(task.value.current)
  return parts.join(' · ')
})

const scopeText = computed(() => {
  const parts = []
  if (config.value.enable_movie) parts.push('电影')
  if (config.value.enable_tv_completed) parts.push('已完结季')
  if (config.value.enable_tv_incomplete) parts.push('未完结季')
  return parts.length ? parts.join(' / ') : '未选择任何范围'
})

const filteredLogs = computed(() => {
  const keyword = logKeyword.value.trim().toLowerCase()
  if (!keyword) return logs.value
  return logs.value.filter(item => (
    `${item.kind}${item.name}${item.detail}`.toLowerCase().includes(keyword)
  ))
})

const pagedLogs = computed(() => {
  const start = (logPage.value - 1) * LOG_PAGE_SIZE
  return filteredLogs.value.slice(start, start + LOG_PAGE_SIZE)
})
const logPages = computed(() => Math.max(1, Math.ceil(filteredLogs.value.length / LOG_PAGE_SIZE)))
watch(logKeyword, () => { logPage.value = 1 })
watch(logPages, pages => { if (logPage.value > pages) logPage.value = pages })

const allBrowsableSelected = computed(() => {
  const items = browsableEntries.value
  return items.length > 0 && selection.value.length === items.length
})
const browsableEntries = computed(() => (browsing.value.entries || []).filter(entry => !entry.blocked))
const breadcrumb = computed(() => {
  const segments = String(browsing.value.path || '').split('/').filter(Boolean)
  const crumbs = [{ name: '源目录', path: '' }]
  let current = ''
  for (const segment of segments) {
    current = current ? `${current}/${segment}` : segment
    crumbs.push({ name: segment, path: current })
  }
  return crumbs
})

function unwrap(response) {
  const body = response && Object.prototype.hasOwnProperty.call(response, 'success')
    ? response
    : (response?.data ?? response)
  if (body?.success === false) {
    throw new Error(body.message || '请求失败')
  }
  return body?.data ?? body ?? {}
}

function fmtSize(bytes) {
  const size = Number(bytes) || 0
  if (!size) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let index = 0
  let value = size
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024
    index += 1
  }
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`
}

function fmtMtime(value) {
  const seconds = Number(value) || 0
  if (!seconds) return ''
  const date = new Date(seconds * 1000)
  const pad = number => String(number).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function kindLabel(kind) {
  return { movie: '电影', tv: '剧集', manual: '手动' }[kind] || '条目'
}

function kindColor(kind) {
  return { movie: 'primary', tv: 'teal', manual: 'grey' }[kind] || 'grey'
}

function stateLabel(state) {
  return { hit: '可秒传', miss: '不可秒传', unavailable: '预检不可用', unknown: '未知' }[state] || state
}

function stateColor(state) {
  return { hit: 'success', miss: 'error', unavailable: 'warning', unknown: 'warning' }[state] || 'grey'
}

function taskLabel(kind) {
  return { scan: '扫描', retry: '重试', manual: '手动上传' }[kind] || '任务'
}

async function loadOverview() {
  const data = unwrap(await props.api.get(`${base.value}/overview`)) || {}
  overview.value = data
  // 记录服务端耗时的基准点，配合本地秒针做平滑跳动
  const snapshot = data.task || {}
  elapsedAnchor = { base: Number(snapshot.elapsed) || 0, at: Date.now() }
  currentAnchor = { base: Number(snapshot.current_elapsed) || 0, at: Date.now() }
}

async function loadPending() {
  const data = unwrap(await props.api.get(`${base.value}/pending`)) || {}
  pendingGroups.value = data.groups || []
  pendingTotal.value = data.total_files || 0
}

async function loadBrowse(path = '') {
  const data = unwrap(await props.api.get(`${base.value}/browse`, { params: { path } })) || {}
  browsing.value = data
}

async function reloadAll() {
  loading.value = true
  error.value = ''
  try {
    await loadOverview()
    await loadPending()
    if (tab.value === 'manual') await loadBrowse(browsing.value.path || '')
  } catch (e) {
    error.value = e.message || String(e)
  } finally {
    loading.value = false
  }
}

async function runAction(key, action, successText) {
  acting.value = key
  error.value = ''
  notice.value = ''
  try {
    const data = await action()
    notice.value = successText || data?.message || '操作已提交'
    await loadOverview()
    return data
  } catch (e) {
    error.value = e.message || String(e)
    return null
  } finally {
    acting.value = ''
  }
}

function runScan() {
  return runAction('scan', async () => unwrap(await props.api.post(`${base.value}/scan`, {})), '已开始扫描源目录')
}

function rebuildBaseline() {
  if (!window.confirm('重建基线会把源目录当前所有文件都视为「已存在」，之后只上传新增内容。确定继续？')) return
  return runAction('baseline',
    async () => unwrap(await props.api.post(`${base.value}/baseline/rebuild`, {})),
    '已重建增量基线')
}

function stopTask() {
  return runAction('stop', async () => unwrap(await props.api.post(`${base.value}/task/stop`, {})),
    '已发送中断指令')
}

function notifyTest() {
  return runAction('notify', async () => unwrap(await props.api.post(`${base.value}/notify/test`, {})),
    '模拟通知已发送')
}

async function restoreConfig() {
  if (!window.confirm('恢复上次安装保留的配置会覆盖当前默认配置，确定继续？')) return
  await runAction('config:restore',
    async () => unwrap(await props.api.post(`${base.value}/config/restore`, {})),
    '已恢复旧配置；请重载或重启插件让定时任务按新配置生效')
}

async function discardConfig() {
  await runAction('config:discard',
    async () => unwrap(await props.api.post(`${base.value}/config/discard`, {})),
    '已忽略旧配置，继续保持默认配置')
}

async function resetPlugin() {
  if (!window.confirm('确定清空插件配置、已搬运记录、待重试队列与运行日志？此操作不可撤销，但不会删除网盘或本地文件。')) {
    return
  }
  const done = await runAction('reset', async () => unwrap(await props.api.post(`${base.value}/reset`, {})),
    '已清空配置与运行状态，插件回到停用状态，建议重启插件')
  if (done) {
    selection.value = []
    pendingGroups.value = []
    pendingTotal.value = 0
    groupOpenMap.value = {}
    collapsedEntries.value = []
  }
}

async function clearPending() {
  if (!window.confirm('确定清空整个待重试队列？已搬运记录不受影响，也不会删除网盘或本地文件。')) return
  const done = await runAction('clearPending',
    async () => unwrap(await props.api.post(`${base.value}/pending/clear`, {})),
    '已清空待重试队列')
  if (done) {
    pendingGroups.value = []
    pendingTotal.value = 0
    groupOpenMap.value = {}
    collapsedEntries.value = []
  }
}

async function clearLogs() {
  if (!window.confirm('确定清空运行日志？不影响已搬运记录与待重试队列。')) return
  const done = await runAction('clearLogs',
    async () => unwrap(await props.api.post(`${base.value}/logs/clear`, {})),
    '已清空运行日志')
  if (done) {
    logPage.value = 1
    await loadOverview()
  }
}

function retryKeys(keys, files, force, label) {
  const key = `retry:${keys.join(',')}:${(files || []).join(',')}:${force}`
  return runAction(key, async () => unwrap(await props.api.post(`${base.value}/retry`, {
    keys,
    files: files || [],
    force: Boolean(force),
  })), label)
}

function retryGroup(group, force) {
  return retryKeys(
    group.entries.map(entry => entry.key), [],
    force,
    force ? `已开始强制上传：${group.title}` : `已开始整项重试：${group.title}`,
  )
}

function retryEntry(entry, force, title) {
  return retryKeys([entry.key], [], force, force ? `已开始强制上传：${title}` : `已开始重试：${title}`)
}

function retryFile(entry, file, force) {
  return retryKeys(
    [entry.key], [file.name], force,
    force ? `已开始强制上传：${file.name}` : `已开始重试：${file.name}`,
  )
}

function removeKeys(keys, files) {
  const key = `remove:${keys.join(',')}:${(files || []).join(',')}`
  return runAction(key, async () => {
    const data = unwrap(await props.api.post(`${base.value}/pending/remove`, { keys, files: files || [] }))
    await loadPending()
    return data
  }, '已移出待重试队列')
}

function removeGroup(group) {
  return removeKeys(group.entries.map(entry => entry.key), [])
}

function removeEntry(entry) {
  return removeKeys([entry.key], [])
}

function removeFile(entry, file) {
  return removeKeys([entry.key], [file.name])
}

function toggleGroup(group) {
  groupOpenMap.value = { ...groupOpenMap.value, [group.group]: !isGroupOpen(group) }
}

function isGroupOpen(group) {
  // 待重试列表默认全部收起，由用户按需展开
  return groupOpenMap.value[group.group] === true
}

function toggleEntry(entry) {
  collapsedEntries.value = collapsedEntries.value.includes(entry.key)
    ? collapsedEntries.value.filter(item => item !== entry.key)
    : [...collapsedEntries.value, entry.key]
}

function isEntryOpen(entry) {
  // 季层默认展开，展开分组后即可直接看到分集；单点收起
  return !collapsedEntries.value.includes(entry.key)
}

function isSelected(path) {
  return selection.value.includes(path)
}

function toggleSelect(path) {
  selection.value = selection.value.includes(path)
    ? selection.value.filter(item => item !== path)
    : [...selection.value, path]
}

function toggleSelectAll() {
  selection.value = allBrowsableSelected.value ? [] : browsableEntries.value.map(entry => entry.path)
}

function clearSelection() {
  selection.value = []
}

async function openDir(entry) {
  if (!entry || entry.type !== 'dir') return
  try {
    await loadBrowse(entry.path)
    clearSelection()
  } catch (e) {
    error.value = e.message || String(e)
  }
}

async function goPath(path) {
  try {
    await loadBrowse(path === null ? browsing.value.parent || '' : path)
    clearSelection()
  } catch (e) {
    error.value = e.message || String(e)
  }
}

function uploadEntry(entry, force) {
  const key = `upload-entry:${entry.path}:${force}`
  return runAction(key, async () => unwrap(await props.api.post(`${base.value}/upload`, {
    paths: [entry.path],
    force,
  })), `${force ? '强制上传' : '秒传上传'}已提交`)
}

function uploadSelection(force) {
  if (!selection.value.length) return
  const key = `upload:${force}`
  return runAction(key, async () => unwrap(await props.api.post(`${base.value}/upload`, {
    paths: selection.value,
    force: Boolean(force),
  })), force ? '已开始强制上传所选内容' : '已开始上传所选内容（仅秒传）')
}

async function poll() {
  if (ticking) return
  ticking = true
  const wasRunning = taskRunning.value
  try {
    await loadOverview()
    if (taskRunning.value || tab.value === 'pending') {
      await loadPending()
    }
    if (wasRunning && !taskRunning.value) {
      await loadPending()
      notice.value = '任务已结束，可在运行日志中查看结果'
    }
  } catch (e) {
    // 轮询失败不打断界面，交给下一次刷新
  } finally {
    ticking = false
  }
}

function switchTab(value) {
  tab.value = value
  if (value === 'pending') loadPending().catch(() => {})
  if (value === 'manual' && !browsing.value.root) {
    loadBrowse('').catch(e => { error.value = e.message || String(e) })
  }
}

onMounted(async () => {
  await reloadAll()
  timer = setInterval(poll, 3000)
  clockTimer = setInterval(() => { clock.value += 1 }, 1000)
})

onUnmounted(() => {
  if (timer) clearInterval(timer)
  if (clockTimer) clearInterval(clockTimer)
})
</script>

<template>
  <div class="cat-page">
    <VToolbar density="comfortable" class="cat-page__toolbar">
      <VIcon icon="mdi-cloud-upload-outline" class="me-2" />
      <div class="cat-page__title">115 网盘秒传助手</div>
      <VChip size="small" variant="tonal" class="ms-3"
             :color="overview.enabled ? 'success' : 'grey'">
        {{ overview.enabled ? '已启用' : '未启用' }}
      </VChip>
      <VSpacer />
      <VBtn icon="mdi-refresh" variant="text" :loading="loading" aria-label="刷新" @click="reloadAll" />
      <VBtn v-if="props.show_switch" icon="mdi-cog-outline" variant="text"
            aria-label="插件设置" @click="emit('switch')" />
      <VBtn icon="mdi-close" variant="text" aria-label="关闭" @click="emit('close')" />
    </VToolbar>
    <VDivider />

    <VTabs :model-value="tab" density="comfortable" class="cat-page__tabs" @update:model-value="switchTab">
      <VTab value="overview" prepend-icon="mdi-view-dashboard-outline">概览</VTab>
      <VTab value="pending" prepend-icon="mdi-flash-alert-outline">
        待重试
        <VChip v-if="pendingTotal" size="x-small" color="warning" variant="flat" class="ms-2">
          {{ pendingTotal }}
        </VChip>
      </VTab>
      <VTab value="manual" prepend-icon="mdi-folder-search-outline">手动上传</VTab>
      <VTab value="logs" prepend-icon="mdi-text-box-search-outline">运行日志</VTab>
    </VTabs>
    <VDivider />

    <div class="cat-page__body">
      <VAlert v-if="error" type="error" variant="tonal" density="comfortable" closable class="mb-3"
              @click:close="error = ''">{{ error }}</VAlert>
      <VAlert v-if="notice" type="success" variant="tonal" density="comfortable" closable class="mb-3"
              @click:close="notice = ''">{{ notice }}</VAlert>
      <VAlert v-if="!overview.enabled" type="warning" variant="tonal" density="comfortable" class="mb-3">
        插件处于停用状态：定时扫描与待重试复查都不会执行，手动上传也会被拒绝。请到插件设置里开启。
      </VAlert>

      <VAlert v-if="pendingConfig" type="warning" variant="tonal" density="comfortable" class="cat-confirm mb-3">
        <div class="cat-confirm__title">检测到上次安装保留的插件配置</div>
        <div class="cat-confirm__body">
          源目录 {{ pendingConfig.source_path || '未设置' }} ·
          目标 {{ pendingConfig.target_storage || '-' }} → {{ pendingConfig.target_path || '-' }} ·
          上次为{{ pendingConfig.enabled ? '启用' : '停用' }}状态（共 {{ pendingConfig.keys }} 项）。
          恢复会覆盖当前默认配置，忽略则继续使用默认值。
        </div>
        <div class="cat-confirm__actions">
          <VBtn size="small" color="warning" variant="flat" :loading="acting === 'config:restore'"
                @click="restoreConfig">恢复配置</VBtn>
          <VBtn size="small" variant="text" :loading="acting === 'config:discard'"
                @click="discardConfig">保持默认</VBtn>
        </div>
      </VAlert>

      <VCard v-if="taskRunning" variant="tonal" class="cat-task mb-3">
        <div class="cat-task__head">
          <VIcon :icon="taskRunning ? 'mdi-loading' : 'mdi-check-circle-outline'"
                 :color="taskRunning ? 'primary' : 'success'" :class="{ 'cat-spin': taskRunning }"
                 class="me-2" />
          <span class="cat-task__label">{{ task.label || taskLabel(task.kind) }}</span>
          <VChip v-if="task.force" size="x-small" color="warning" variant="flat" class="ms-2">强制</VChip>
          <VChip v-if="task.stopping" size="x-small" color="error" variant="flat" class="ms-2">正在中断</VChip>
          <VChip v-if="task.queued" size="x-small" color="info" variant="flat" class="ms-2">
            排队 {{ task.queued }}
          </VChip>
          <VSpacer />
          <span class="cat-task__counters">
            上传 {{ task.uploaded || 0 }} · 暂缓 {{ task.held || 0 }} · 失败 {{ task.failed || 0 }}
          </span>
          <VBtn v-if="taskRunning" size="small" color="error" variant="tonal"
                prepend-icon="mdi-stop-circle-outline" class="ms-3" :loading="acting === 'stop'"
                @click="stopTask">中断任务</VBtn>
        </div>
        <VProgressLinear :model-value="progress" :indeterminate="taskRunning && !task.total"
                         :color="taskRunning ? 'primary' : 'success'" height="6" rounded class="mt-2" />
        <div v-if="taskRunning" class="cat-task__live">
          <VIcon icon="mdi-progress-upload" size="15" class="cat-task__live-icon" />
          <span class="cat-task__live-text">{{ liveText || '准备中…' }}</span>
          <VChip size="x-small" variant="tonal" color="primary" class="cat-task__live-timer">
            已用 {{ fmtDuration(elapsedSeconds) }}
          </VChip>
          <span v-if="task.current_elapsed" class="cat-task__live-step">
            当前文件 {{ fmtDuration(currentSeconds) }}
          </span>
        </div>
        <div class="cat-task__foot">
          <span v-if="taskRunning">{{ task.processed || 0 }} / {{ task.total || '?' }} 个文件</span>
          <span v-else>{{ task.started }} → {{ task.finished }}</span>
          <span v-if="task.note" class="cat-task__note">{{ task.note }}</span>
          <span v-if="task.queue && task.queue.length" class="cat-task__note">
            排队：{{ task.queue.join('、') }}
          </span>
        </div>
      </VCard>

      <div v-if="taskRunning && taskFiles.length" class="cat-queue mb-3">
        <VCard variant="outlined" class="cat-queue__overall">
          <div class="cat-queue__overall-head">
            <VIcon icon="mdi-loading" size="16" color="primary" class="cat-spin" />
            <span class="cat-queue__overall-title">整体进度</span>
            <span class="cat-queue__overall-count">
              {{ queueTotals.done }} / {{ queueTotals.total }} 个文件
            </span>
            <span class="cat-queue__overall-percent">{{ Math.round(progress) }}%</span>
            <span class="cat-queue__overall-live">{{ liveText || '准备中…' }}</span>
            <VSpacer />
            <VBtn size="small" color="error" variant="tonal" prepend-icon="mdi-stop-circle-outline"
                  :loading="acting === 'stop'" @click="stopTask">全部停止</VBtn>
          </div>
          <VProgressLinear :model-value="progress" :indeterminate="!task.total" color="primary"
                           height="6" rounded class="mt-2" />
        </VCard>

        <div class="cat-queue__list">
          <VCard v-for="(group, index) in taskFiles" :key="`${group.folder}-${index}`"
                 variant="outlined" class="cat-queue__card"
                 :class="{ 'cat-queue__card--active': groupActive(group) }">
            <div class="cat-queue__cover">
              <VIcon :icon="group.kind === 'tv' ? 'mdi-television-classic' : 'mdi-filmstrip'"
                     size="30" class="cat-queue__cover-icon" />
              <span class="cat-queue__cover-percent">{{ groupPercent(group) }}%</span>
              <span v-if="groupActive(group)" class="cat-queue__cover-badge">
                <VIcon icon="mdi-loading" size="13" class="cat-spin" />
              </span>
            </div>
            <div class="cat-queue__panel">
              <div class="cat-queue__head" @click="toggleQueueGroup(index)">
                <div class="cat-queue__titles">
                  <div class="cat-queue__title">{{ group.title || group.folder }}</div>
                  <div class="cat-queue__sub">
                    {{ group.files.length }} 个文件 · 共 {{ fmtSize(group.size) }} ·
                    已完成 {{ groupDone(group) }}
                  </div>
                </div>
                <VSpacer />
                <VIcon :icon="queueOpen[index] === false ? 'mdi-chevron-down' : 'mdi-chevron-up'" size="18" />
              </div>
              <div v-if="queueOpen[index] !== false" class="cat-queue__rows">
                <div class="cat-queue__row cat-queue__row--head">
                  <span>文件名</span><span>大小</span><span>状态</span><span>进度</span>
                </div>
                <div v-for="file in group.files" :key="file.name" class="cat-queue__row"
                     :class="{ 'cat-queue__row--active': isFileActive(file.state) }">
                  <span class="cat-queue__name">
                    <span class="cat-queue__filename">{{ file.name }}</span>
                    <span v-if="file.reason" class="cat-queue__reason">{{ file.reason }}</span>
                  </span>
                  <span class="cat-queue__size">{{ fmtSize(file.size) }}</span>
                  <span class="cat-queue__state" :class="`cat-queue__state--${file.state}`">
                    <VIcon :icon="fileIcon(file.state)" size="13" :color="fileColor(file.state)"
                           :class="{ 'cat-spin': isFileActive(file.state) }" class="me-1" />
                    {{ fileLabel(file.state) }}
                  </span>
                  <span class="cat-queue__bar">
                    <span class="cat-queue__bar-fill" :class="`cat-queue__bar-fill--${file.state}`" />
                  </span>
                </div>
              </div>
            </div>
          </VCard>
        </div>
      </div>

      <!-- 概览 -->
      <div v-if="tab === 'overview'" class="cat-overview">
        <div class="cat-overview__cards">
          <VCard variant="outlined" class="cat-metric">
            <div class="cat-metric__value">{{ counts.done || 0 }}</div>
            <div class="cat-metric__label">已搬运条目</div>
          </VCard>
          <VCard variant="outlined" class="cat-metric">
            <div class="cat-metric__value">{{ counts.pending_items || 0 }}</div>
            <div class="cat-metric__label">待重试条目</div>
          </VCard>
          <VCard variant="outlined" class="cat-metric">
            <div class="cat-metric__value">{{ counts.pending_files || 0 }}</div>
            <div class="cat-metric__label">待重试文件</div>
          </VCard>
          <VCard variant="outlined" class="cat-metric">
            <div class="cat-metric__value">{{ config.retry_interval_minutes || 10 }}</div>
            <div class="cat-metric__label">复查间隔（分钟）</div>
          </VCard>
        </div>

        <VCard variant="outlined" class="cat-block">
          <div class="cat-block__head">
            <div class="cat-block__title">运行</div>
            <VSpacer />
            <VBtn size="small" variant="tonal" color="primary" prepend-icon="mdi-magnify-scan"
                  :loading="acting === 'scan'" :disabled="taskRunning" @click="runScan">
              立即扫描
            </VBtn>
            <VBtn size="small" variant="tonal" color="info" prepend-icon="mdi-bell-ring-outline"
                  class="ms-2" :loading="acting === 'notify'" @click="notifyTest">测试通知</VBtn>
            <VBtn size="small" variant="text" prepend-icon="mdi-restore-clock"
                  class="ms-2" :loading="acting === 'baseline'" :disabled="taskRunning"
                  @click="rebuildBaseline">重建基线</VBtn>
          </div>
          <div class="cat-block__lines">
            <div class="cat-line"><span class="cat-line__key">增量基线</span>
              <span v-if="baseline.time">
                {{ baseline.time }} · {{ baseline.count }} 个文件
                <template v-if="!baseline.matches">（源目录已变更，下次扫描会重建）</template>
              </span>
              <span v-else>尚未建立，下次扫描会先记录存量再只处理新增</span>
            </div>
            <div class="cat-line"><span class="cat-line__key">上次运行</span>
              <span>{{ overview.last_run?.time || '暂无' }}
                <template v-if="overview.last_run?.trigger">（{{ overview.last_run.trigger }}）</template>
              </span>
            </div>
            <div v-if="overview.last_run?.error" class="cat-line cat-line--error">
              <span class="cat-line__key">上次错误</span><span>{{ overview.last_run.error }}</span>
            </div>
            <div class="cat-line"><span class="cat-line__key">搬运范围</span><span>{{ scopeText }}</span></div>
            <div class="cat-line">
              <span class="cat-line__key">目标</span>
              <span>{{ config.target_storage || '未配置' }} · {{ config.target_path || '未配置' }}</span>
            </div>
            <div class="cat-line">
              <span class="cat-line__key">源目录</span><span>{{ config.source_path || '未配置' }}</span>
            </div>
            <div class="cat-line">
              <span class="cat-line__key">禁传后缀</span>
              <span>{{ config.block_exts || '不限制格式' }}</span>
            </div>
            <div class="cat-line">
              <span class="cat-line__key">TMDB</span>
              <span>{{ config.tmdb_key_custom ? '使用插件自定义 Key' : '沿用 MoviePilot 全局配置' }}</span>
            </div>
          </div>
        </VCard>

        <VAlert v-if="notifyHint" type="warning" variant="tonal" density="comfortable" class="mt-3">
          {{ notifyHint }}
        </VAlert>

        <VAlert v-if="rapidProbe" :type="rapidProbe.available ? 'success' : 'warning'"
                variant="tonal" density="comfortable" class="cat-rapid mt-3">
          <div class="cat-rapid__title">秒传预检：{{ rapidProbe.available ? '可用' : '不可用' }}</div>
          <div class="cat-rapid__body">{{ rapidProbe.reason }}</div>
          <div class="cat-rapid__body">
            未命中表示 115 云端没有相同内容（SHA1）的文件，只能真实上传；插件按秒传策略中断并记入待重试。
          </div>
        </VAlert>

        <VCard variant="outlined" class="cat-block mt-3">
          <div class="cat-block__head">
            <div class="cat-block__title">调度</div>
            <VSpacer />
            <span class="cat-block__hint">秒传预检常开，不可秒传即入队列</span>
          </div>
          <VTable density="compact" class="cat-table">
            <thead>
              <tr><th>Cron</th><th>说明</th><th>接下来 3 次</th></tr>
            </thead>
            <tbody>
              <tr v-for="row in schedules" :key="row.expr">
                <td class="cat-table__mono">{{ row.expr }}</td>
                <td>{{ row.label || '-' }}</td>
                <td>
                  <span v-if="row.error" class="cat-table__error">{{ row.error }}</span>
                  <template v-else>
                    <div v-for="next in row.next" :key="next" class="cat-table__next">{{ next }}</div>
                  </template>
                </td>
              </tr>
              <tr v-if="!schedules.length">
                <td colspan="3" class="cat-table__empty">尚未配置触发时间</td>
              </tr>
            </tbody>
          </VTable>
        </VCard>

        <VCard variant="outlined" class="cat-block mt-3">
          <div class="cat-block__head">
            <div class="cat-block__title">维护</div>
            <VSpacer />
            <VBtn size="small" variant="text" color="error" prepend-icon="mdi-broom"
                  :loading="acting === 'reset'" @click="resetPlugin">
              清空配置与运行状态
            </VBtn>
          </div>
          <p class="cat-block__note">
            清空后恢复默认配置并停用插件，同时删除已搬运记录、待重试队列与运行日志；不会删除网盘或本地文件。
            升级或重装都不会自动覆盖你的本地配置：重装后只要检测到上一轮保留的配置，页面顶部会询问是否恢复。
          </p>
        </VCard>
      </div>

      <!-- 待重试 -->
      <div v-if="tab === 'pending'" class="cat-pending">
        <div class="cat-pending__toolbar">
          <span class="cat-pending__summary">
            共 {{ pendingGroups.length }} 个条目 / {{ pendingTotal }} 个文件
          </span>
          <VSpacer />
          <VBtn size="small" variant="text" prepend-icon="mdi-refresh" @click="loadPending">刷新</VBtn>
          <VBtn size="small" variant="text" color="error" prepend-icon="mdi-delete-sweep-outline"
                :disabled="!pendingTotal || taskRunning" class="ms-1" @click="clearPending">清空队列</VBtn>
        </div>

        <VAlert v-if="!pendingGroups.length" type="info" variant="tonal" density="comfortable">
          没有待重试文件。剧集里某个分集不能秒传时会整条中断（命中与剩余文件一起入队）；
          电影多版本各自独立，只有不可秒传的那个版本入队。可整项、按季、按集重试或强制上传。
        </VAlert>

        <VCard v-for="group in pendingGroups" :key="group.group" variant="outlined" class="cat-pending__card">
          <div class="cat-pending__head" @click="toggleGroup(group)">
            <VIcon :icon="isGroupOpen(group) ? 'mdi-chevron-down' : 'mdi-chevron-right'"
                   size="20" class="cat-pending__chevron" />
            <VChip size="small" variant="tonal" :color="kindColor(group.kind)" class="me-2">
              {{ kindLabel(group.kind) }}
            </VChip>
            <span class="cat-pending__title">{{ group.title }}</span>
            <span v-if="group.tmdb" class="cat-pending__tmdb">TMDB {{ group.tmdb }}</span>
            <span class="cat-pending__meta">{{ group.total_files }} 个文件 · {{ fmtSize(group.total_size) }}</span>
            <span class="cat-pending__time">{{ group.latest }}</span>
            <div class="cat-pending__actions">
              <VBtn size="small" variant="tonal" color="primary" prepend-icon="mdi-flash"
                    :loading="acting.startsWith('retry:')" @click.stop="retryGroup(group, false)">
                整项重试
              </VBtn>
              <VBtn size="small" variant="tonal" color="warning" prepend-icon="mdi-cloud-upload"
                    :disabled="taskRunning" @click.stop="retryGroup(group, true)">
                强制上传
              </VBtn>
              <VBtn size="small" variant="text" color="error" icon="mdi-trash-can-outline"
                    aria-label="移出队列" @click.stop="removeGroup(group)" />
            </div>
          </div>

          <template v-if="isGroupOpen(group)">
            <VDivider />
            <div class="cat-pending__body">
              <div v-for="entry in group.entries" :key="entry.key" class="cat-pending__entry">
                <div v-if="entry.season_label || group.entries.length > 1" class="cat-pending__entry-head"
                     @click="toggleEntry(entry)">
                  <VIcon :icon="isEntryOpen(entry) ? 'mdi-chevron-down' : 'mdi-chevron-right'" size="18" />
                  <span class="cat-pending__entry-title">{{ entry.season_label || entry.key }}</span>
                  <span class="cat-pending__meta">{{ entry.files.length }} 个文件</span>
                  <div class="cat-pending__actions">
                    <VBtn size="x-small" variant="text" prepend-icon="mdi-flash"
                          @click.stop="retryEntry(entry, false, `${group.title} ${entry.season_label}`)">
                      本项重试
                    </VBtn>
                    <VBtn size="x-small" variant="text" color="warning" prepend-icon="mdi-cloud-upload"
                          @click.stop="retryEntry(entry, true, `${group.title} ${entry.season_label}`)">
                      强制
                    </VBtn>
                    <VBtn size="x-small" variant="text" color="error" icon="mdi-trash-can-outline"
                          aria-label="移出本项" @click.stop="removeEntry(entry)" />
                  </div>
                </div>

                <VTable v-if="isEntryOpen(entry)" density="compact" class="cat-table cat-pending__table">
                  <thead>
                    <tr>
                      <th class="cat-pending__col-ep">集</th>
                      <th>文件</th>
                      <th class="cat-pending__col-size">大小</th>
                      <th class="cat-pending__col-time">记录时间</th>
                      <th class="cat-pending__col-action">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="file in entry.files" :key="file.name">
                      <td>
                        <VChip v-if="file.episode" size="x-small" variant="tonal" color="primary">
                          E{{ String(file.episode).padStart(2, '0') }}
                        </VChip>
                        <span v-else class="cat-table__muted">-</span>
                      </td>
                      <td class="cat-pending__file">
                        <span class="cat-pending__filename">{{ file.name }}</span>
                        <span v-if="file.reason" class="cat-pending__reason">{{ file.reason }}</span>
                      </td>
                      <td>{{ fmtSize(file.size) }}</td>
                      <td class="cat-table__muted">{{ file.time || '-' }}</td>
                      <td>
                        <VBtn size="x-small" variant="text" prepend-icon="mdi-flash"
                              @click="retryFile(entry, file, false)">重试</VBtn>
                        <VBtn size="x-small" variant="text" color="warning" prepend-icon="mdi-cloud-upload"
                              @click="retryFile(entry, file, true)">强制</VBtn>
                        <VBtn size="x-small" variant="text" color="error" icon="mdi-trash-can-outline"
                              aria-label="移出该文件" @click="removeFile(entry, file)" />
                      </td>
                    </tr>
                  </tbody>
                </VTable>
              </div>
            </div>
          </template>
        </VCard>
      </div>

      <!-- 手动上传 -->
      <div v-if="tab === 'manual'" class="cat-manual">
        <div class="cat-manual__bar">
          <VBtn size="small" icon="mdi-arrow-up" variant="text" aria-label="上级目录"
                :disabled="browsing.parent === null" @click="goPath(null)" />
          <div class="cat-manual__crumbs">
            <template v-for="(crumb, index) in breadcrumb" :key="crumb.path">
              <VBtn size="small" variant="text" class="cat-manual__crumb px-1"
                    @click="goPath(crumb.path)">{{ crumb.name }}</VBtn>
              <VIcon v-if="index < breadcrumb.length - 1" icon="mdi-chevron-right" size="14" />
            </template>
          </div>
          <VSpacer />
          <VBtn size="small" variant="text" :disabled="!browsableEntries.length" @click="toggleSelectAll">
            {{ allBrowsableSelected ? '取消全选' : '全选本页' }}
          </VBtn>
        </div>

        <VCard variant="outlined" class="cat-block">
          <VTable density="compact" class="cat-table cat-manual__table">
            <thead>
              <tr>
                <th class="cat-manual__col-check"></th>
                <th>名称</th>
                <th>信息</th>
                <th class="cat-manual__col-action">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="entry in browsing.entries" :key="entry.path"
                  :class="{ 'cat-manual__row--blocked': entry.blocked }">
                <td>
                  <VCheckboxBtn :model-value="isSelected(entry.path)" :disabled="entry.blocked"
                                density="compact" hide-details
                                @update:model-value="toggleSelect(entry.path)" />
                </td>
                <td>
                  <div class="cat-manual__name">
                    <VIcon :icon="entry.type === 'dir'
                      ? (entry.season_dirs ? 'mdi-folder-star-outline' : 'mdi-folder-outline')
                      : (entry.video ? 'mdi-filmstrip' : 'mdi-file-outline')"
                           size="18" class="me-2" />
                    <button v-if="entry.type === 'dir'" type="button" class="cat-manual__link"
                            @click="openDir(entry)">{{ entry.name }}</button>
                    <span v-else>{{ entry.name }}</span>
                  </div>
                </td>
                <td class="cat-manual__info">
                  <VChip v-if="entry.tmdb" size="x-small" variant="tonal" color="primary" class="me-1">
                    TMDB {{ entry.tmdb }}
                  </VChip>
                  <VChip v-if="entry.season" size="x-small" variant="tonal" color="teal" class="me-1">
                    S{{ String(entry.season).padStart(2, '0') }}
                  </VChip>
                  <VChip v-if="entry.season_dirs" size="x-small" variant="tonal" class="me-1">
                    {{ entry.season_dirs }} 季
                  </VChip>
                  <span v-if="entry.type === 'dir'" class="cat-table__muted">{{ entry.file_count }} 个可上传文件</span>
                  <span v-else class="cat-table__muted">{{ fmtSize(entry.size) }}</span>
                  <span class="cat-table__mtime">{{ fmtMtime(entry.mtime) }}</span>
                  <VChip v-if="entry.blocked" size="x-small" variant="flat" color="error" class="ms-1">禁传</VChip>
                  <VChip v-else-if="entry.episode" size="x-small" variant="tonal" class="ms-1">
                    E{{ String(entry.episode).padStart(2, '0') }}
                  </VChip>
                </td>
                <td class="cat-manual__actions">
                  <VBtn v-if="entry.type === 'dir'" size="x-small" variant="text"
                        prepend-icon="mdi-folder-open-outline" @click="openDir(entry)">进入</VBtn>
                  <VBtn v-else size="x-small" variant="text" :disabled="entry.blocked"
                        prepend-icon="mdi-checkbox-multiple-marked-outline"
                        @click="toggleSelect(entry.path)">选择</VBtn>
                  <VBtn size="x-small" variant="text" color="primary" :disabled="entry.blocked"
                        prepend-icon="mdi-cloud-upload-outline"
                        class="ms-1" @click="uploadEntry(entry, false)">仅秒传</VBtn>
                  <VBtn size="x-small" variant="text" color="warning" :disabled="entry.blocked"
                        prepend-icon="mdi-rocket-launch-outline"
                        class="ms-1" @click="uploadEntry(entry, true)">强制上传</VBtn>
                </td>
              </tr>
              <tr v-if="!browsing.entries.length">
                <td colspan="4" class="cat-table__empty">当前目录没有可展示的内容</td>
              </tr>
            </tbody>
          </VTable>
        </VCard>

        <VCard variant="outlined" class="cat-block mt-3">
          <div class="cat-block__head">
            <div class="cat-block__title">
              已选 {{ selection.length }} 项
            </div>
            <VSpacer />
            <VBtn size="small" variant="text" :disabled="!selection.length" @click="clearSelection">清空</VBtn>
            <VBtn size="small" variant="tonal" color="primary" prepend-icon="mdi-cloud-upload-outline"
                  class="ms-2" :disabled="!selection.length"
                  :loading="acting === 'upload:false'" @click="uploadSelection(false)">上传（仅秒传）</VBtn>
            <VBtn size="small" variant="tonal" color="warning" prepend-icon="mdi-rocket-launch-outline"
                  class="ms-2" :disabled="!selection.length"
                  :loading="acting === 'upload:true'" @click="uploadSelection(true)">强制上传</VBtn>
          </div>
          <div class="cat-manual__selection">
            <VChip v-for="path in selection" :key="path" size="small" variant="tonal" closable
                   class="mb-1 me-1" @click:close="toggleSelect(path)">{{ path || '源目录' }}</VChip>
            <span v-if="!selection.length" class="cat-table__muted">
              可直接点每行的按钮单条上传，也可以勾选多个目录/文件后批量提交
            </span>
          </div>
          <p class="cat-manual__hint">
            每行可直接「仅秒传」或「强制上传」单个目录/文件，也可勾选后批量提交；
            「仅秒传」遇到不可秒传会中断该条目并记入待重试，「强制上传」跳过预检直接传。
            已有任务在跑时新任务会排队，按提交顺序依次执行，可随时在任务条「中断任务」并清空排队。
          </p>
        </VCard>

      </div>

      <!-- 运行日志 -->
      <div v-if="tab === 'logs'" class="cat-logs">
        <div class="cat-logs__bar">
          <VTextField v-model="logKeyword" density="compact" hide-details clearable
                      prepend-inner-icon="mdi-magnify" label="按类型 / 名称 / 说明过滤"
                      class="cat-logs__search" />
          <VSpacer />
          <VBtn size="small" variant="text" prepend-icon="mdi-refresh" @click="loadOverview">刷新</VBtn>
          <VBtn size="small" variant="text" color="error" prepend-icon="mdi-delete-sweep-outline"
                :disabled="!logs.length || taskRunning" class="ms-1" @click="clearLogs">清空日志</VBtn>
        </div>
        <VCard variant="outlined" class="cat-block">
          <VTable density="compact" class="cat-table">
            <thead>
              <tr><th>时间</th><th>类型</th><th>名称</th><th>结果</th><th>说明</th></tr>
            </thead>
            <tbody>
              <tr v-for="(item, index) in pagedLogs" :key="`${item.time}-${index}`">
                <td class="cat-table__mono">{{ item.time || '-' }}</td>
                <td>{{ item.kind || '-' }}</td>
                <td>{{ item.name || '-' }}</td>
                <td>
                  <VChip size="x-small" variant="tonal" :color="item.ok ? 'success' : 'error'">
                    {{ item.ok ? '成功' : '失败' }}
                  </VChip>
                </td>
                <td class="cat-logs__detail">
                  {{ item.detail }}<span v-if="item.count > 1" class="cat-logs__count">×{{ item.count }}</span>
                </td>
              </tr>
              <tr v-if="!filteredLogs.length">
                <td colspan="5" class="cat-table__empty">暂无运行记录</td>
              </tr>
            </tbody>
          </VTable>
          <div v-if="filteredLogs.length" class="cat-logs__pager">
            <span class="cat-logs__total">共 {{ filteredLogs.length }} 条 · 第 {{ logPage }} / {{ logPages }} 页</span>
            <VSpacer />
            <VBtn size="x-small" variant="text" prepend-icon="mdi-chevron-left"
                  :disabled="logPage <= 1" @click="logPage -= 1">上一页</VBtn>
            <VBtn size="x-small" variant="text" append-icon="mdi-chevron-right"
                  :disabled="logPage >= logPages" @click="logPage += 1">下一页</VBtn>
          </div>
        </VCard>
      </div>
    </div>
  </div>
</template>

/* 非 scoped：所有规则都以 .cat- 前缀命名，天然不会污染主程序 */
<style>
.cat-page {
  display: flex;
  flex-direction: column;
  min-height: 100%;
  color: rgb(var(--v-theme-on-surface));

  .cat-page__toolbar {
    position: sticky;
    top: 0;
    z-index: 5;
    background: rgb(var(--v-theme-surface));
  }

  .cat-page__title {
    font-size: 1.05rem;
    font-weight: 600;
  }

  .cat-page__tabs {
    background: rgb(var(--v-theme-surface));
  }

  .cat-page__body {
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
}

.cat-queue {
  display: flex;
  flex-direction: column;
  gap: 10px;

  .cat-queue__overall {
    padding: 10px 12px;
  }

  .cat-queue__overall-head {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: nowrap;
  }

  .cat-queue__overall-title {
    font-weight: 600;
    font-size: 0.9rem;
  }

  .cat-queue__overall-count {
    font-size: 0.78rem;
    opacity: 0.7;
    white-space: nowrap;
  }

  .cat-queue__overall-percent {
    font-size: 0.8rem;
    color: rgb(var(--v-theme-primary));
    white-space: nowrap;
  }

  .cat-queue__overall-live {
    flex: 1 1 auto;
    min-width: 0;
    font-size: 0.75rem;
    opacity: 0.7;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .cat-queue__list {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .cat-queue__card {
    display: flex;
    align-items: stretch;
    overflow: hidden;

    /* 正在处理的那一卡片描边高亮，一眼能看出进度停在哪 */
    &.cat-queue__card--active {
      border-color: rgb(var(--v-theme-primary));
    }
  }

  .cat-queue__cover {
    flex: 0 0 96px;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 6px;
    background: linear-gradient(160deg, rgba(var(--v-theme-primary), 0.35), rgba(var(--v-theme-primary), 0.06));

    .cat-queue__cover-badge {
      display: inline-flex;
      align-items: center;
      color: rgb(var(--v-theme-primary));
    }
  }

  .cat-queue__cover-percent {
    font-size: 0.75rem;
    font-weight: 600;
  }

  .cat-queue__panel {
    flex: 1 1 auto;
    min-width: 0;
    display: flex;
    flex-direction: column;
  }

  .cat-queue__head {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 8px 12px;
    cursor: pointer;
  }

  .cat-queue__titles {
    min-width: 0;
  }

  .cat-queue__title {
    font-weight: 600;
    font-size: 0.9rem;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .cat-queue__sub {
    font-size: 0.75rem;
    opacity: 0.65;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .cat-queue__rows {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 4px 12px 10px;
    border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  }

  .cat-queue__row {
    display: grid;
    grid-template-columns: minmax(0, 2.4fr) 90px 68px 120px;
    align-items: center;
    gap: 8px;
    font-size: 0.78rem;
    white-space: nowrap;

    /* 正在预检/上传的那一行轻微底色，配合转圈图标说明「在动」 */
    &.cat-queue__row--active {
      background: rgba(var(--v-theme-primary), 0.08);
      border-radius: 4px;
    }
  }

  .cat-queue__row--head {
    font-size: 0.72rem;
    opacity: 0.55;
    background: transparent;
  }

  .cat-queue__name {
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 1px;

    .cat-queue__filename {
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .cat-queue__reason {
      font-size: 0.7rem;
      opacity: 0.6;
      overflow: hidden;
      text-overflow: ellipsis;
    }
  }

  .cat-queue__size {
    opacity: 0.75;
  }

  .cat-queue__state {
    display: inline-flex;
    align-items: center;
  }

  .cat-queue__state--ok {
    color: rgb(var(--v-theme-success));
  }

  .cat-queue__state--held {
    color: rgb(var(--v-theme-warning));
  }

  .cat-queue__state--fail {
    color: rgb(var(--v-theme-error));
  }

  .cat-queue__state--precheck {
    color: rgb(var(--v-theme-info));
  }

  .cat-queue__state--upload {
    color: rgb(var(--v-theme-primary));
  }

  .cat-queue__bar {
    position: relative;
    display: block;
    height: 6px;
    border-radius: 3px;
    background: rgba(var(--v-border-color), 0.45);
    overflow: hidden;
  }

  .cat-queue__bar-fill {
    position: absolute;
    top: 0;
    bottom: 0;
    left: 0;
    width: 0;
    border-radius: 3px;
    background: rgba(var(--v-border-color), 0.6);
  }

  .cat-queue__bar-fill--upload {
    width: 45%;
    background: rgb(var(--v-theme-primary));
    animation: cat-queue-sweep 1.4s ease-in-out infinite;
  }

  .cat-queue__bar-fill--precheck {
    width: 45%;
    background: rgb(var(--v-theme-info));
    animation: cat-queue-sweep 1.4s ease-in-out infinite;
  }

  .cat-queue__bar-fill--ok {
    width: 100%;
    background: rgb(var(--v-theme-success));
  }

  .cat-queue__bar-fill--held {
    width: 100%;
    background: rgb(var(--v-theme-warning));
  }

  .cat-queue__bar-fill--fail {
    width: 100%;
    background: rgb(var(--v-theme-error));
  }
}

@media (max-width: 640px) {
  .cat-queue {
    .cat-queue__card {
      flex-direction: column;
    }

    .cat-queue__cover {
      flex: 0 0 54px;
      flex-direction: row;
      gap: 8px;
    }

    .cat-queue__row {
      grid-template-columns: minmax(0, 1.8fr) 70px 62px;
    }

    .cat-queue__row > :last-child {
      display: none;
    }
  }
}

.cat-task {
  padding: 12px 14px;

  .cat-task__head {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .cat-task__label {
    font-weight: 600;
  }

  .cat-task__counters {
    font-size: 0.8rem;
    opacity: 0.75;
  }

  .cat-task__live {
    display: flex;
    align-items: center;
    gap: 6px;
    margin-top: 8px;
    padding: 6px 10px;
    border-radius: 6px;
    background: rgba(var(--v-theme-primary), 0.08);
    font-size: 0.78rem;
    min-width: 0;

    .cat-task__live-icon {
      color: rgb(var(--v-theme-primary));
      flex: 0 0 auto;
    }

    .cat-task__live-text {
      flex: 1 1 auto;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .cat-task__live-timer {
      flex: 0 0 auto;
      font-variant-numeric: tabular-nums;
    }

    .cat-task__live-step {
      flex: 0 0 auto;
      font-size: 0.72rem;
      opacity: 0.65;
      font-variant-numeric: tabular-nums;
    }
  }

  .cat-task__foot {
    display: flex;
    gap: 12px;
    margin-top: 6px;
    font-size: 0.78rem;
    opacity: 0.7;
    flex-wrap: wrap;

    .cat-task__note {
      color: rgb(var(--v-theme-warning));
    }
  }
}

.cat-overview {
  .cat-overview__cards {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px;
    margin-bottom: 12px;
  }

  .cat-metric {
    padding: 14px 16px;

    .cat-metric__value {
      font-size: 1.6rem;
      font-weight: 600;
      line-height: 1.2;
    }

    .cat-metric__label {
      font-size: 0.78rem;
      opacity: 0.65;
      margin-top: 2px;
    }
  }
}

.cat-block {
  padding: 12px 14px;

  .cat-block__head {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 10px;
  }

  .cat-block__title {
    font-weight: 600;
    font-size: 0.92rem;
  }

  .cat-block__hint {
    font-size: 0.75rem;
    opacity: 0.6;
  }

  .cat-block__note {
    font-size: 0.75rem;
    line-height: 1.5;
    opacity: 0.65;
    margin: 0;
  }

  .cat-block__lines {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .cat-line {
    display: flex;
    gap: 12px;
    font-size: 0.82rem;

    .cat-line__key {
      width: 84px;
      flex: none;
      opacity: 0.6;
    }

    &.cat-line--error {
      color: rgb(var(--v-theme-error));
    }
  }
}

.cat-table {
  font-size: 0.82rem;
  overflow-x: auto;

  .cat-table__mono {
    font-family: ui-monospace, Menlo, monospace;
    white-space: nowrap;
  }

  .cat-table__muted {
    opacity: 0.6;
  }

  .cat-table__mtime {
    margin-left: 8px;
    font-size: 0.75rem;
    opacity: 0.5;
  }

  .cat-table__error {
    color: rgb(var(--v-theme-error));
  }

  .cat-table__next {
    white-space: nowrap;
    opacity: 0.8;
  }

  .cat-table__empty {
    text-align: center;
    opacity: 0.6;
    padding: 12px 0;
  }
}

/* 表格：长文本不换行，窄屏横向滚动而不是把列挤变形 */
/* 作用域改用 cat- 前缀命名自带隔离，不再依赖 Vue scoped 属性，
   避免宿主联邦加载链路未注入 data-v 时整页样式失效 */
.cat-table table {
  min-width: 100%;
}

.cat-table th,
.cat-table td {
  white-space: nowrap;
}

.cat-rapid {
  .cat-rapid__title {
    font-weight: 600;
    font-size: 0.88rem;
    margin-bottom: 4px;
  }

  .cat-rapid__body {
    font-size: 0.8rem;
    line-height: 1.5;
    opacity: 0.85;
  }
}

.cat-confirm {
  .cat-confirm__title {
    font-weight: 600;
    font-size: 0.88rem;
    margin-bottom: 4px;
  }

  .cat-confirm__body {
    font-size: 0.8rem;
    line-height: 1.5;
  }

  .cat-confirm__actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 8px;
  }
}

.cat-pending {
  display: flex;
  flex-direction: column;
  gap: 10px;

  .cat-pending__toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: nowrap;
  }

  .cat-pending__summary {
    font-size: 0.82rem;
    opacity: 0.7;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .cat-pending__card {
    overflow: hidden;
  }

  .cat-pending__head {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 10px 12px;
    cursor: pointer;

    &:hover {
      background: rgba(var(--v-theme-primary), 0.04);
    }
  }

  .cat-pending__chevron {
    opacity: 0.7;
  }

  .cat-pending__title {
    font-weight: 600;
    font-size: 0.9rem;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .cat-pending__tmdb {
    font-size: 0.74rem;
    opacity: 0.55;
    flex: 0 0 auto;
  }

  .cat-pending__meta,
  .cat-pending__time {
    font-size: 0.75rem;
    opacity: 0.65;
    white-space: nowrap;
    flex: 0 0 auto;
  }

  /* 操作按钮固定靠右、不换行；由自身撑开剩余空间 */
  .cat-pending__actions {
    display: flex;
    align-items: center;
    gap: 4px;
    margin-left: auto;
    flex: 0 0 auto;
    white-space: nowrap;
  }

  .cat-pending__body {
    padding: 4px 12px 10px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .cat-pending__entry {
    border-left: 2px solid rgba(var(--v-theme-primary), 0.25);
    padding-left: 10px;

    .cat-pending__entry-head {
      display: flex;
      align-items: center;
      gap: 6px;
      padding: 4px 0;
      cursor: pointer;
      flex-wrap: nowrap;
      min-width: 0;

      .cat-pending__entry-title {
        font-size: 0.85rem;
        font-weight: 600;
      }
    }

    .cat-pending__table {
      margin-bottom: 8px;
    }
  }

  .cat-pending__col-ep {
    width: 64px;
  }

  .cat-pending__col-size {
    width: 90px;
  }

  .cat-pending__col-time {
    width: 160px;
  }

  .cat-pending__col-action {
    width: 230px;
  }

  .cat-pending__file {
    display: flex;
    flex-direction: column;
    gap: 2px;

    .cat-pending__filename {
      word-break: break-all;
    }

    .cat-pending__reason {
      font-size: 0.72rem;
      opacity: 0.55;
    }
  }
}

.cat-manual {
  display: flex;
  flex-direction: column;
  gap: 12px;

  .cat-manual__bar {
    display: flex;
    align-items: center;
    gap: 4px;
  }

  .cat-manual__crumbs {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 2px;

    .cat-manual__crumb {
      text-transform: none;
      min-width: 0;
    }
  }

  .cat-manual__table {
    .cat-manual__col-check {
      width: 44px;
    }

    .cat-manual__col-action {
      width: 300px;
      white-space: nowrap;
    }

    .cat-manual__actions {
      white-space: nowrap;
      text-align: right;

      .v-btn {
        min-width: 0;
      }
    }

    .cat-manual__row--blocked {
      opacity: 0.55;
    }

    .cat-manual__name {
      display: flex;
      align-items: center;
    }

    .cat-manual__link {
      background: none;
      border: none;
      padding: 0;
      font: inherit;
      color: rgb(var(--v-theme-primary));
      cursor: pointer;
      text-align: left;
      word-break: break-all;

      &:hover {
        text-decoration: underline;
      }
    }

    .cat-manual__info {
      font-size: 0.78rem;
    }
  }

  .cat-manual__selection {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px;
    font-size: 0.8rem;
    margin-top: 8px;
  }

  .cat-manual__hint {
    font-size: 0.75rem;
    opacity: 0.6;
    margin: 8px 0 0;
  }
}

.cat-logs {
  display: flex;
  flex-direction: column;
  gap: 12px;

  .cat-logs__bar {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .cat-logs__search {
    max-width: 320px;
  }

  .cat-logs__pager {
    display: flex;
    align-items: center;
    flex-wrap: nowrap;
    gap: 4px;
    padding: 6px 10px;
    border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  }

  .cat-logs__total {
    font-size: 0.78rem;
    opacity: 0.7;
    white-space: nowrap;
  }

  .cat-logs__detail {
    word-break: break-all;
  }

  .cat-logs__count {
    margin-left: 4px;
    opacity: 0.6;
  }
}

/* 窄屏（手机/竖屏平板）：整体改为纵向堆叠，表格交给横向滚动 */
@media (max-width: 960px) {
  .cat-page .cat-page__body {
    padding: 10px;
  }

  .cat-page .cat-page__title {
    font-size: 0.95rem;
  }

  .cat-overview .cat-overview__cards {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
  }

  .cat-task .cat-task__head,
  .cat-block .cat-block__head,
  .cat-manual .cat-manual__bar,
  .cat-pending .cat-pending__head {
    flex-wrap: wrap;
    row-gap: 6px;
  }

  .cat-block .cat-block__head .cat-block__title {
    flex: 1 1 100%;
  }

  .cat-manual .cat-manual__crumbs {
    flex-wrap: nowrap;
    overflow-x: auto;
    max-width: 100%;
  }

  .cat-logs .cat-logs__search {
    max-width: none;
  }
}

@media (max-width: 640px) {
  .cat-pending .cat-pending__meta,
  .cat-pending .cat-pending__time {
    display: none;
  }

  .cat-overview .cat-overview__cards {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .cat-overview .cat-metric {
    padding: 10px 12px;
  }

  .cat-overview .cat-metric .cat-metric__value {
    font-size: 1.3rem;
  }
}

/* 转圈与进度条扫动：全部以 cat- 前缀命名，避免和主程序动画重名 */
.cat-spin {
  animation: cat-spin 1s linear infinite;
}

@keyframes cat-spin {
  from {
    transform: rotate(0deg);
  }

  to {
    transform: rotate(360deg);
  }
}

@keyframes cat-queue-sweep {
  0% {
    transform: translateX(-100%);
  }

  100% {
    transform: translateX(240%);
  }
}
</style>

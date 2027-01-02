<script setup>
import { computed, ref, watch } from 'vue'

const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'CloudArchiveTransfer' },
})
const emit = defineEmits(['save', 'close'])

const DEFAULTS = {
  enabled: false,
  source_path: '/media/link',
  target_storage: 'u115',
  target_path: '/CMS/待整理/',
  enable_movie: true,
  enable_tv_completed: true,
  enable_tv_incomplete: false,
  schedules: '0 3 * * *',
  block_exts: 'jpg, jpeg, png, nfo, webp',
  retry_interval_minutes: 10,
  tmdb_api_key: '',
  notify: true,
}

const form = ref({ ...DEFAULTS })
const message = ref('')

function normalize(config) {
  const merged = { ...DEFAULTS, ...(config || {}) }
  for (const key of ['enabled', 'enable_movie', 'enable_tv_completed', 'enable_tv_incomplete', 'notify']) {
    merged[key] = Boolean(merged[key])
  }
  merged.retry_interval_minutes = Number(merged.retry_interval_minutes) || DEFAULTS.retry_interval_minutes
  merged.block_exts = String(merged.block_exts ?? '')
  merged.schedules = String(merged.schedules ?? '')
  merged.tmdb_api_key = String(merged.tmdb_api_key ?? '')
  return merged
}

watch(
  () => props.initialConfig,
  value => { form.value = normalize(value) },
  { immediate: true, deep: true },
)

/** 逐行解析 Cron：返回 {expr, label, error} 列表，供表单实时提示；纯注释行直接忽略。 */
const scheduleRows = computed(() => {
  return form.value.schedules
    .split('\n')
    .map(line => line.trim())
    .filter(Boolean)
    .map(line => {
      let expr = line
      let label = ''
      if (line.includes('#')) {
        const parts = line.split('#')
        expr = parts[0].trim()
        label = parts.slice(1).join('#').trim()
      }
      return { expr, label }
    })
    .filter(row => row.expr)
    .map(row => {
      const segments = row.expr.split(/\s+/).filter(Boolean)
      let error = ''
      if (segments.length !== 5) error = '需要 5 段：分 时 日 月 周'
      else if (segments.some(segment => !/^[0-9*/,:-]+$/.test(segment))) error = '只能使用数字与 * , - / 符号'
      return { ...row, error }
    })
})

const cronError = computed(() => scheduleRows.value.find(row => row.error)?.error || '')

function save() {
  message.value = ''
  const payload = normalize(form.value)
  if (!payload.source_path.trim()) {
    message.value = '请填写源目录'
    return
  }
  if (!payload.target_storage.trim()) {
    message.value = '请填写目标存储标识（如 u115）'
    return
  }
  if (!payload.target_path.trim()) {
    message.value = '请填写目标目录'
    return
  }
  if (!scheduleRows.value.length) {
    message.value = '请至少配置一条触发时间的 Cron 表达式'
    return
  }
  if (cronError.value) {
    message.value = `Cron 表达式有误：${cronError.value}`
    return
  }
  payload.retry_interval_minutes = Math.max(1, Math.min(1440, Number(payload.retry_interval_minutes) || 10))
  payload.source_path = payload.source_path.trim()
  payload.target_storage = payload.target_storage.trim()
  payload.target_path = payload.target_path.trim()
  payload.tmdb_api_key = payload.tmdb_api_key.trim()
  emit('save', payload)
}
</script>

<template>
  <VForm class="cat-config" @submit.prevent="save">
    <VCard variant="flat" class="cat-config__card">
      <VToolbar density="comfortable" color="transparent" class="cat-config__toolbar">
        <VIcon icon="mdi-cloud-upload-outline" class="me-2" />
        <div class="text-h6">115 网盘秒传助手</div>
        <VSpacer />
        <VBtn icon="mdi-close" variant="text" aria-label="关闭设置" @click="emit('close')" />
      </VToolbar>
      <VDivider />

      <VCardText class="cat-config__body">
        <VAlert type="info" variant="tonal" density="comfortable" class="mb-4">
          上传前一律先调用 115 秒传预检：能秒传就直接上传；不能秒传的文件会中断并记入待重试队列，按下面的间隔自动复查补传。
          需要绕开预检时，可在详情页对条目做「强制上传」，并随时中断。
        </VAlert>

        <section class="cat-section">
          <div class="cat-section__title">基本</div>
          <VRow>
            <VCol cols="12" sm="6" md="4">
              <VSwitch v-model="form.enabled" color="primary" label="启用插件" hide-details />
            </VCol>
            <VCol cols="12" sm="6" md="4">
              <VSwitch v-model="form.notify" color="primary" label="搬运成功后发送入库通知" hide-details />
            </VCol>
          </VRow>
        </section>

        <section class="cat-section">
          <div class="cat-section__title">路径</div>
          <VRow>
            <VCol cols="12" md="4">
              <VTextField v-model="form.source_path" label="源目录" density="comfortable"
                          placeholder="/media/link"
                          hint="本地媒体库根目录，内含「电影」「电视剧」两个子目录" persistent-hint />
            </VCol>
            <VCol cols="12" md="4">
              <VTextField v-model="form.target_storage" label="目标存储" density="comfortable"
                          placeholder="u115"
                          hint="MoviePilot 存储设置里的 115 实例标识或名称" persistent-hint />
            </VCol>
            <VCol cols="12" md="4">
              <VTextField v-model="form.target_path" label="目标目录" density="comfortable"
                          placeholder="/CMS/待整理/"
                          hint="上传到网盘的目标路径，不存在时由存储实现创建" persistent-hint />
            </VCol>
          </VRow>
        </section>

        <section class="cat-section">
          <div class="cat-section__title">搬运范围</div>
          <VRow>
            <VCol cols="12" sm="4">
              <VSwitch v-model="form.enable_movie" color="primary" label="电影" hide-details />
            </VCol>
            <VCol cols="12" sm="4">
              <VSwitch v-model="form.enable_tv_completed" color="primary" label="已完结季" hide-details />
            </VCol>
            <VCol cols="12" sm="4">
              <VSwitch v-model="form.enable_tv_incomplete" color="primary" label="未完结季（按现有集数增量）"
                       hide-details />
            </VCol>
          </VRow>
          <p class="cat-hint">
            已完结季按 TMDB 季集信息判断：集数与已播出集数对齐且本地集数齐全时整季上传；
            未完结季勾选后按现有集数逐集上传，后续新增集数会在下次扫描时补传。
          </p>
        </section>

        <section class="cat-section">
          <div class="cat-section__title">调度</div>
          <VTextarea v-model="form.schedules" rows="3" auto-grow density="comfortable"
                     label="触发时间（每行一条 Cron：分 时 日 月 周，可用 # 写说明）"
                     placeholder="0 3 * * * # 每天凌晨 3 点扫描新增" />
          <div class="cat-schedules">
            <div v-for="(row, index) in scheduleRows" :key="index" class="cat-schedules__row">
              <VIcon :icon="row.error ? 'mdi-alert-circle-outline' : 'mdi-check-circle-outline'"
                     :color="row.error ? 'error' : 'success'" size="16" />
              <span class="cat-schedules__expr">{{ row.expr }}</span>
              <span class="cat-schedules__label">{{ row.label || '未命名' }}</span>
              <span v-if="row.error" class="cat-schedules__error">{{ row.error }}</span>
            </div>
            <div v-if="!scheduleRows.length" class="cat-schedules__empty">还没有配置触发时间</div>
          </div>
          <ul class="cat-hint cat-hint--list">
            <li>每行会触发一次完整流程：遍历源目录 → 比对增量基线 → 判断季是否完结 → 秒传搬运。</li>
            <li>多条 Cron 是并列关系，各自到点各跑一次，互不覆盖；忙时会跳过，不会重复跑同一个任务。</li>
            <li><code>#</code> 之后是说明文字，可以整行只写注释，不影响解析；纯注释行会被忽略。</li>
            <li>周按宿主调度器语义：0=周一、6=周日，也可写 mon/tue/sun。</li>
            <li>秒传失败的复查由下方「秒传复查间隔」控制（默认每 10 分钟），片源整理完成后约 2 分钟还会补扫一次，都不需要在这里另写 Cron。</li>
            <li>
              常见写法：
              <code>0 3 * * *</code> 每天 3:00 ·
              <code>0 */6 * * *</code> 每 6 小时 ·
              <code>*/30 * * * *</code> 每 30 分钟 ·
              <code>0 9 * * mon-fri</code> 工作日 9:00
            </li>
          </ul>
        </section>

        <section class="cat-section">
          <div class="cat-section__title">秒传与黑名单</div>
          <VRow>
            <VCol cols="12" md="4">
              <VTextField v-model.number="form.retry_interval_minutes" type="number" min="1" max="1440"
                          label="待重试复查间隔（分钟）" density="comfortable"
                          hint="1~1440，默认 10 分钟检查一次待重试队列" persistent-hint />
            </VCol>
            <VCol cols="12" md="8">
              <VTextField v-model="form.block_exts" label="禁传后缀（逗号分隔）" density="comfortable"
                          placeholder="jpg, jpeg, png, nfo, webp"
                          hint="命中后缀的文件不参与扫描与手动上传；清空表示不限制格式" persistent-hint />
            </VCol>
          </VRow>
        </section>

        <section class="cat-section">
          <div class="cat-section__title">TMDB</div>
          <VTextField v-model="form.tmdb_api_key" label="TMDB API Key（留空使用 MoviePilot 全局配置）"
                      density="comfortable" autocomplete="off" class="cat-tmdb"
                      hint="填写后判断剧集是否完结会改用这把 Key 直连 TMDB，可解决全局 Key 受限或额度不足"
                      persistent-hint />
        </section>

        <VAlert v-if="message" type="error" variant="tonal" density="comfortable" class="mt-4">
          {{ message }}
        </VAlert>
      </VCardText>

      <VDivider />
      <VCardActions class="cat-config__actions">
        <VSpacer />
        <VBtn variant="text" @click="emit('close')">取消</VBtn>
        <VBtn color="primary" variant="flat" prepend-icon="mdi-content-save-outline" @click="save">保存</VBtn>
      </VCardActions>
    </VCard>
  </VForm>
</template>

/* 非 scoped：所有规则都以 .cat- 前缀命名，天然不会污染主程序 */
<style>
.cat-config {
  .cat-config__card {
    background: transparent;
  }

  .cat-config__toolbar {
    position: sticky;
    top: 0;
    z-index: 2;
    background: rgb(var(--v-theme-surface));
  }

  .cat-config__body {
    max-height: 70vh;
    overflow-y: auto;
  }

  .cat-section {
    margin-bottom: 20px;

    .cat-section__title {
      font-size: 0.95rem;
      font-weight: 600;
      margin-bottom: 8px;
      opacity: 0.9;
    }
  }

  .cat-hint {
    font-size: 0.78rem;
    line-height: 1.5;
    opacity: 0.7;
    margin: 6px 0 0;
  }

  .cat-hint--list {
    padding-left: 18px;
    list-style: disc;

    li {
      margin-bottom: 3px;
    }

    code {
      padding: 0 4px;
      border-radius: 3px;
      font-size: 0.74rem;
      background: rgba(var(--v-border-color), 0.35);
      white-space: nowrap;
    }
  }

  .cat-schedules {
    margin-top: 8px;
    display: flex;
    flex-direction: column;
    gap: 4px;

    .cat-schedules__row {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 0.8rem;
    }

    .cat-schedules__expr {
      font-family: ui-monospace, Menlo, monospace;
      opacity: 0.9;
    }

    .cat-schedules__label {
      opacity: 0.65;
    }

    .cat-schedules__error {
      color: rgb(var(--v-theme-error));
    }

    .cat-schedules__empty {
      font-size: 0.8rem;
      opacity: 0.6;
    }
  }

  .cat-tmdb {
    max-width: 560px;
  }

  .cat-config__actions {
    position: sticky;
    bottom: 0;
    background: rgb(var(--v-theme-surface));
  }
}
</style>

<script setup>
import { reactive } from 'vue'

const props = defineProps({ initialConfig: { type: Object, default: () => ({}) }, api: { type: Object, default: () => ({}) }, pluginId: { type: String, default: 'MalSync' } })
const emit = defineEmits(['save', 'close', 'switch'])
const config = reactive({ ...props.initialConfig })
const statuses = [{ title: '想看（Plan to Watch）', value: 6 }, { title: '在看（Watching）', value: 1 }]
</script>

<template>
  <v-card>
    <v-card-item><v-card-title>MAL 列表同步订阅</v-card-title></v-card-item>
    <v-card-text>
      <v-row>
        <v-col cols="6" md="3"><v-switch v-model="config.enabled" label="启用" color="primary" /></v-col>
        <v-col cols="6" md="3"><v-switch v-model="config.dry_run" label="自动同步只预览" color="primary" /></v-col>
        <v-col cols="6" md="3"><v-switch v-model="config.notify" label="订阅成功发通知" color="primary" /></v-col>
        <v-col cols="6" md="3"><v-switch v-model="config.onlyonce" label="保存后立即同步" color="primary" /></v-col>
        <v-col cols="12" md="6"><v-select v-model="config.statuses" :items="statuses" label="同步哪些状态" multiple chips /></v-col>
        <v-col cols="12" md="3"><v-text-field v-model="config.cron" label="多久同步一次（cron）" /></v-col>
        <v-col cols="12" md="3"><v-text-field v-model.number="config.max_new" type="number" min="1" label="每次最多新增几部" /></v-col>
        <v-col cols="12"><v-textarea v-model="config.overrides" rows="3" label="手动指定（每行一个，一般不用填）" placeholder="MAL编号=TMDB编号:S季数&#10;MAL编号=TMDB编号:S季数:E从第几集开始&#10;MAL编号=movie:TMDB编号&#10;MAL编号=skip" /></v-col>
      </v-row>
      <p class="text-medium-emphasis">MAL 用户名在侧栏「新番订阅」页面右上角填。</p>
    </v-card-text>
    <v-card-actions><v-btn @click="emit('switch')">同步结果</v-btn><v-spacer /><v-btn @click="emit('close')">关闭</v-btn><v-btn color="primary" variant="flat" @click="emit('save', { ...config })">保存</v-btn></v-card-actions>
  </v-card>
</template>

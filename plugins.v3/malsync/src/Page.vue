<script setup>
import { onMounted, ref } from 'vue'
import { messageOf, useApi } from './api.js'

const props = defineProps({ api: { type: Object, default: () => ({}) }, pluginId: { type: String, default: 'MalSync' } })
const emit = defineEmits(['action', 'switch', 'close'])
const http = useApi(props)
const data = ref(null)
const error = ref('')
onMounted(async () => {
  try {
    data.value = await http.get('result')
  } catch (e) {
    error.value = messageOf(e)
  }
})
</script>

<template>
  <v-card>
    <v-card-item>
      <v-card-title>MAL 同步结果</v-card-title>
      <v-card-subtitle v-if="data">{{ data.time ? `${data.time}　${data.message}` : '还没有运行过' }}</v-card-subtitle>
    </v-card-item>
    <v-card-text>
      <v-alert v-if="error" type="error">{{ error }}</v-alert>
      <v-table v-if="data?.items.length" density="comfortable" hover>
        <thead><tr><th>结果</th><th>MAL 条目</th><th>对应到</th><th>说明</th></tr></thead>
        <tbody>
          <tr v-for="x in data.items" :key="x.url"><td class="text-no-wrap">{{ x.label }}</td><td><a :href="x.url" target="_blank" rel="noopener noreferrer">{{ x.title }}</a></td><td>{{ x.target }}</td><td>{{ x.reason }}</td></tr>
        </tbody>
      </v-table>
    </v-card-text>
    <v-card-actions><v-spacer /><v-btn @click="emit('switch')">设置</v-btn><v-btn @click="emit('close')">关闭</v-btn></v-card-actions>
  </v-card>
</template>

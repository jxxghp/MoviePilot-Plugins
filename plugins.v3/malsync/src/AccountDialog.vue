<script setup>
import { onMounted, ref } from 'vue'
import { messageOf, useApi } from './api.js'

const props = defineProps({ api: { type: Object, default: () => ({}) }, pluginId: { type: String, default: 'MalSync' } })
const emit = defineEmits(['close', 'saved', 'say'])
const http = useApi(props)
const dialog = ref(null)
const username = ref('')
const busy = ref(true)
const error = ref('')

async function run(task) {
  busy.value = true
  error.value = ''
  try {
    await task()
  } catch (e) {
    error.value = messageOf(e)
  } finally {
    busy.value = false
  }
}
const save = () => run(async () => {
  const data = await http.post('account', { username: username.value })
  emit('saved', data)
  emit('say', data.message)
  emit('close')
})

onMounted(async () => {
  dialog.value.showModal()
  await run(async () => {
    username.value = (await http.get('account')).username
  })
})
</script>

<template>
  <dialog ref="dialog" class="mal-dlg" @close="emit('close')">
    <form @submit.prevent="save">
      <h3>MAL 账号</h3>
      <p>填你的 MyAnimeList 用户名，不用密码。列表要设为公开。</p>
      <input v-model="username" class="mal-in" type="text" autocomplete="off" placeholder="用户名或个人页地址" aria-label="MAL 用户名">
      <p class="mal-hint">标成「想看」或「在看」的番会自动订阅；只看新番页面的话可以不填。</p>
      <p v-if="error" class="mal-err" role="alert">{{ error }}</p>
      <div class="mal-act">
        <button class="mal-btn" type="button" @click="emit('close')">关闭</button>
        <button class="mal-btn go" type="submit" :disabled="busy || !username.trim()">保存</button>
      </div>
    </form>
  </dialog>
</template>

<style>
.mal .mal-dlg{border:1px solid var(--line);border-radius:14px;padding:22px;width:min(460px,calc(100vw - 32px));max-height:calc(100dvh - 40px);overflow:auto;background:rgb(var(--s));color:inherit;margin:auto}
.mal .mal-dlg::backdrop{background:rgba(0,0,0,.45)}.mal-dlg h3{margin:0 0 10px;font-size:18px;font-weight:650}
.mal-dlg p{margin:0 0 12px}.mal-dlg .mal-in{width:100%}.mal-dlg .mal-hint{margin:10px 0 0;color:var(--mut);font-size:13px}
.mal .mal-btn.go{background:rgb(var(--p));color:rgb(var(--v-theme-on-primary));border-color:transparent;font-weight:600}
.mal-dlg .mal-err{margin:12px 0 0;color:rgb(var(--v-theme-error))}.mal-act{display:flex;justify-content:flex-end;gap:8px;margin-top:18px}
</style>

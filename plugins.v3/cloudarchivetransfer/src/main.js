import { createApp } from 'vue'
import Page from './components/Page.vue'

// 本地开发入口：宿主内实际通过联邦组件挂载
createApp(Page).mount('#app')

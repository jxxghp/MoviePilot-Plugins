<script setup>
import { computed, inject, onActivated, onBeforeUnmount, onDeactivated, onMounted, reactive, ref, watch } from 'vue'
import AccountDialog from './AccountDialog.vue'
import { messageOf, useApi } from './api.js'

const props = defineProps({
  api: { type: Object, default: () => ({}) },
  hostSdk: { type: Object, default: null },
  subscriptionManager: { type: Function, default: null },
  pluginId: { type: String, default: 'MalSync' },
  navKey: { type: String, default: 'main' },
})
defineEmits(['action'])

const SEASONS = ['winter', 'spring', 'summer', 'fall']
const SEASON_NAMES = { winter: '冬季', spring: '春季', summer: '夏季', fall: '秋季' }
const SECTIONS = ['TV 新番', 'TV 续播', '网络动画', '剧场版', 'OVA', '特别篇']
const ADAPTED = ['漫画', '轻小说', '网络漫画', '网络小说', '小说', '游戏', '视觉小说', '四格漫画', '绘本', '书籍']
const PREF = 'malsync:page'

const http = useApi(props)
const toast = inject('moviepilot:toast', null)
const confirm = inject('moviepilot:confirm', null)
const say = (text, kind = 'success') => (toast?.[kind] ? toast[kind](text) : (notice.value = text))

const saved = (() => {
  try {
    return JSON.parse(localStorage.getItem(PREF) || '{}')
  } catch {
    return {}
  }
})()
const view = reactive({ section: 'TV 新番', state: 'all', tag: '', sort: saved.sort || 'members', wall: !!saved.wall, q: '', allTags: false })
const board = ref({ year: 0, season: '', items: [], busy: true, message: '' })
const account = ref(null)
const accountOpen = ref(false)
const loading = ref(true)
const failed = ref('')
const notice = ref('')
const acting = reactive(new Set())
const opened = reactive(new Set())
let timer = 0
let token = 0
let alive = true

watch(() => [view.sort, view.wall], () => {
  try {
    localStorage.setItem(PREF, JSON.stringify({ sort: view.sort, wall: view.wall }))
  } catch { /* 隐私模式下存不了就算了 */ }
})

async function load(year, season, refresh = false) {
  const mine = ++token
  clearTimeout(timer)
  try {
    const data = await http.get(`season?year=${year || 0}&season=${season || ''}&refresh=${refresh}`)
    if (mine !== token) return
    board.value = data
    failed.value = ''
    if (!data.items.some(x => x.section === view.section)) view.section = SECTIONS.find(s => data.items.some(x => x.section === s)) || view.section
  } catch (error) {
    if (mine !== token) return
    failed.value = messageOf(error)
  }
  loading.value = false
  // 后台还在补中文名和简介时，每隔几秒取一次；没有数据时取得勤一点
  if (alive && !failed.value && board.value.busy) timer = setTimeout(() => load(board.value.year, board.value.season), board.value.items.length ? 6000 : 2000)
}

function go(step) {
  const at = board.value.year * 4 + SEASONS.indexOf(board.value.season) + step
  const year = Math.floor(at / 4)
  const season = SEASONS[at % 4]
  Object.assign(view, { tag: '', q: '' })
  board.value = { year, season, items: [], busy: true, message: '' }
  loading.value = true
  load(year, season)
}

async function loadAccount() {
  try {
    account.value = await http.get('account')
  } catch { /* 账号状态读不到不影响选番 */ }
}

const seasonName = computed(() => (board.value.year ? `${board.value.year} 年${SEASON_NAMES[board.value.season]}` : '加载中'))
const accountText = computed(() => (account.value?.username ? `MAL：${account.value.username}` : 'MAL：还没填用户名'))
const subscribed = item => ['on', 'wait', 'have'].includes(item.state)
const sections = computed(() => SECTIONS.map(name => ({ name, n: board.value.items.filter(x => x.section === name).length })).filter(x => x.n))
const base = computed(() => board.value.items.filter(x => view.section === '全部' || x.section === view.section))
const onCount = computed(() => base.value.filter(subscribed).length)
const tags = computed(() => {
  const count = new Map()
  for (const item of base.value) for (const tag of item.tags) count.set(tag, (count.get(tag) || 0) + 1)
  return [...count].sort((a, b) => b[1] - a[1]).map(([name, n]) => ({ name, n }))
})
const shownTags = computed(() => {
  const list = view.allTags ? tags.value : tags.value.slice(0, 18)
  return view.tag && !list.some(t => t.name === view.tag) ? [...list, tags.value.find(t => t.name === view.tag) || { name: view.tag, n: 0 }] : list
})
const list = computed(() => {
  const q = view.q.trim().toLowerCase()
  return base.value
    .filter(x => (view.state === 'all' || (view.state === 'yes') === subscribed(x)) && (!view.tag || x.tags.includes(view.tag)) &&
      (!q || `${x.name}\n${x.native}\n${x.title}`.toLowerCase().includes(q)))
    .sort((a, b) => view.sort === 'date' ? (a.date || '9999').localeCompare(b.date || '9999') || b.members - a.members
      : view.sort === 'score' ? b.score - a.score || b.members - a.members
        : b.members - a.members)
})

const fans = n => (n >= 1e4 ? `${(n / 1e4).toFixed(1)} 万` : n.toLocaleString())
function day(text) {
  if (!text) return '日期未定'
  const d = new Date(`${text}T00:00`)
  if (Number.isNaN(d.getTime())) return '日期未定'
  const year = d.getFullYear() === board.value.year ? '' : `${d.getFullYear()}年`
  return `${year}${d.getMonth() + 1}月${d.getDate()}日 周${'日一二三四五六'[d.getDay()]}`
}
const facts = x => [x.source && x.source + (ADAPTED.includes(x.source) ? '改编' : ''), x.studios[0], x.episodes && x.section !== '剧场版' && `${x.episodes} 集`].filter(Boolean)
const buttonText = x => (acting.has(x.mal_id) ? '处理中' : { on: '已订阅', wait: '等待中', have: '已入库' }[x.state] || (x.section === '剧场版' ? '订阅' : '订阅整季'))
function note(x) {
  if (x.state === 'wait') return x.reason ? `先记下了：${x.reason}，有了自动订` : '先记下了，TMDB 收录后自动订阅'
  if (x.state !== 'on' || x.movie) return ''
  const total = x.guess ? '总集数还没公布' : `共 ${x.episodes_total} 集`
  const progress = `整季订阅，${x.episodes_have ? `已有 ${x.episodes_have} 集，` : ''}${total}`
  return x.start > 1 ? `${progress}（MP 里是第 ${x.season} 季第 ${x.start} 集起）` : progress
}

const patch = (id, change) => {
  const row = board.value.items.find(x => x.mal_id === id)
  if (row) Object.assign(row, change)
}
async function forget(item) {
  await http.post('forget', { mal_id: item.mal_id })
  patch(item.mal_id, { state: '', reason: '' })
}
async function press(item) {
  if (acting.has(item.mal_id) || item.state === 'have') return
  acting.add(item.mal_id)
  try {
    if (item.state === 'on') {
      const manage = props.hostSdk?.subscriptions?.manage || props.subscriptionManager
      if (!manage) return say('请到「电视剧订阅」里取消', 'info')
      // 使用 MP 自己的取消确认，确认后才会回调
      const result = await manage({ action: 'delete', subscriptionId: item.sub_id, onChanged: () => forget(item) })
      if (result && !result.success && !result.cancelled) say(result.message || '取消失败', 'error')
    } else if (item.state === 'wait') {
      const ok = confirm ? await confirm({ type: 'info', title: '取消等待', content: `不再等待《${item.name}》？`, confirmText: '取消等待', cancelText: '继续等' }) : true
      if (ok) await forget(item)
    } else {
      const data = await http.post('subscribe', { mal_id: item.mal_id })
      patch(item.mal_id, data.item)
      say(data.message, data.item.state === 'on' ? 'success' : 'info')
    }
  } catch (error) {
    say(messageOf(error), 'error')
  } finally {
    acting.delete(item.mal_id)
  }
}
const toggle = id => (opened.has(id) ? opened.delete(id) : opened.add(id))
const pickTag = tag => (view.tag = view.tag === tag ? '' : tag)
const accountSaved = data => (account.value = data)

onMounted(() => {
  load(0, '')
  loadAccount()
})
onActivated(() => {
  if (alive) return
  alive = true
  load(board.value.year, board.value.season)
})
onDeactivated(() => {
  alive = false
  clearTimeout(timer)
})
onBeforeUnmount(() => {
  alive = false
  token++
  clearTimeout(timer)
})
</script>

<template>
  <div class="mal">
    <header class="mal-head">
      <h1>新番订阅</h1>
      <div class="mal-season">
        <button class="mal-btn mal-icon" aria-label="上一季" :disabled="!board.year" @click="go(-1)">‹</button>
        <strong>{{ seasonName }}</strong>
        <button class="mal-btn mal-icon" aria-label="下一季" :disabled="!board.year" @click="go(1)">›</button>
      </div>
      <span class="mal-sp" />
      <button class="mal-btn" :disabled="board.busy" @click="load(board.year, board.season, true)">{{ board.busy ? '更新中' : '更新数据' }}</button>
      <button class="mal-btn" @click="accountOpen = true">{{ accountText }}</button>
    </header>

    <div class="mal-bar">
      <div class="mal-seg" role="group" aria-label="类型">
        <button v-for="s in sections" :key="s.name" :aria-pressed="view.section === s.name" @click="Object.assign(view, { section: s.name, tag: '' })">{{ s.name }}<i>{{ s.n }}</i></button>
        <button :aria-pressed="view.section === '全部'" @click="Object.assign(view, { section: '全部', tag: '' })">全部<i>{{ board.items.length }}</i></button>
      </div>
      <div class="mal-seg" role="group" aria-label="订阅状态">
        <button :aria-pressed="view.state === 'all'" @click="view.state = 'all'">不限</button>
        <button :aria-pressed="view.state === 'no'" @click="view.state = 'no'">没订阅<i>{{ base.length - onCount }}</i></button>
        <button :aria-pressed="view.state === 'yes'" @click="view.state = 'yes'">已订阅<i>{{ onCount }}</i></button>
      </div>
      <span class="mal-sp" />
      <select v-model="view.sort" class="mal-in" aria-label="排序">
        <option value="members">按 MAL 关注人数</option>
        <option value="score">按 MAL 评分</option>
        <option value="date">按首播日期</option>
      </select>
      <div class="mal-seg" role="group" aria-label="显示方式">
        <button :aria-pressed="!view.wall" @click="view.wall = false">详细</button>
        <button :aria-pressed="view.wall" @click="view.wall = true">海报</button>
      </div>
      <input v-model="view.q" class="mal-in mal-q" type="search" placeholder="搜中文名、日文名" aria-label="搜索">
    </div>

    <div v-if="tags.length" class="mal-tags">
      <button v-for="t in shownTags" :key="t.name" :aria-pressed="view.tag === t.name" @click="pickTag(t.name)">{{ t.name }}</button>
      <button v-if="tags.length > 18" class="mal-more" @click="view.allTags = !view.allTags">{{ view.allTags ? '收起' : `全部 ${tags.length} 个` }}</button>
    </div>

    <p v-if="failed || board.message || notice" class="mal-tip" role="status">{{ failed || board.message || notice }}
      <button v-if="failed" class="mal-link" @click="load(board.year, board.season)">重试</button>
    </p>

    <div v-if="!list.length" class="mal-empty">{{ loading || (board.busy && !board.items.length) ? '正在读取 MAL 的新番，第一次要十几秒…' : board.items.length ? '没有符合条件的番' : failed ? '' : '这一季还没有内容' }}</div>
    <div v-else class="mal-grid" :class="{ wall: view.wall }">
      <article v-for="x in list" :key="x.mal_id" class="mal-card" :class="{ on: x.state === 'on' }">
        <a class="mal-pic" :href="`https://myanimelist.net/anime/${x.mal_id}`" target="_blank" rel="noopener noreferrer" :aria-label="`在 MAL 查看 ${x.name}`">
          <img v-if="x.image" :src="x.image" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">
        </a>
        <div class="mal-body">
          <h2 :title="x.name">{{ x.name }}</h2>
          <div v-if="x.native && x.native !== x.name" class="mal-jp" lang="ja" :title="x.native">{{ x.native }}</div>
          <div class="mal-meta"><b>{{ day(x.date) }}</b><template v-for="f in facts(x)" :key="f"> · <span>{{ f }}</span></template></div>
          <div v-if="x.tags.length" class="mal-tg">
            <button v-for="t in x.tags.slice(0, 9)" :key="t" :class="{ hit: view.tag === t }" @click="pickTag(t)">{{ t }}</button>
          </div>
          <p v-if="x.plot" class="mal-plot" :class="{ open: opened.has(x.mal_id) }" title="点一下展开" @click="toggle(x.mal_id)">{{ x.plot }}</p>
          <p v-else class="mal-plot none">还没有中文简介</p>
          <div v-if="note(x)" class="mal-note" :class="{ w: x.state === 'wait' }">{{ note(x) }}</div>
          <div class="mal-foot">
            <span class="mal-fans"><b>{{ fans(x.members) }}</b> 人关注<template v-if="x.score"> · {{ x.score.toFixed(2) }} 分</template></span>
            <button class="mal-sub" :class="{ done: x.state === 'on' || x.state === 'have', wait: x.state === 'wait' }" :disabled="acting.has(x.mal_id) || x.state === 'have'" :title="x.state === 'on' ? '点一下取消订阅' : ''" @click="press(x)">{{ buttonText(x) }}</button>
          </div>
        </div>
      </article>
    </div>

    <AccountDialog v-if="accountOpen" :api="props.api" :plugin-id="props.pluginId" @close="accountOpen = false" @saved="accountSaved" @say="say" />
  </div>
</template>

<style>
.mal{--p:var(--v-theme-primary);--s:var(--v-theme-surface);--o:var(--v-theme-on-surface);--g:var(--v-theme-success);--a:var(--v-theme-warning);--line:rgba(var(--o),.12);--mut:rgba(var(--o),.64);
  color:rgb(var(--o));font-size:14px;line-height:1.55;padding:8px 4px 40px}
.mal *{box-sizing:border-box}
.mal button,.mal select,.mal input{font:inherit;color:inherit}.mal button{cursor:pointer}.mal button:disabled{cursor:default}
.mal :focus-visible{outline:2px solid rgb(var(--p));outline-offset:2px}
.mal-head{display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px;margin-bottom:14px}
.mal h1{font-size:22px;line-height:1.3;margin:0;font-weight:650}
.mal-season{display:flex;align-items:center;gap:2px}.mal-season strong{padding:0 8px;font-size:16px;font-weight:600;min-width:116px;text-align:center}
.mal-btn,.mal-in{height:36px;border-radius:8px;border:1px solid var(--line);background:rgb(var(--s));white-space:nowrap}
.mal-btn{padding:0 14px}.mal-btn:hover:not(:disabled){border-color:rgba(var(--o),.32)}.mal-btn:disabled{opacity:.6}.mal-icon{width:36px;padding:0}
.mal-in{padding:0 10px}.mal-q{width:200px}.mal select{appearance:auto;cursor:pointer}.mal select option{color:rgb(var(--o));background:rgb(var(--s))}
.mal-sp{flex:1}
.mal-bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px}
.mal-seg{display:flex;background:rgba(var(--o),.07);border-radius:9px;padding:3px;overflow-x:auto;max-width:100%}
.mal-seg button{border:0;background:none;height:30px;padding:0 12px;border-radius:7px;color:var(--mut);white-space:nowrap}
.mal-seg button[aria-pressed=true]{background:rgb(var(--s));color:rgb(var(--o));font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.14)}
.mal-seg i{font-style:normal;font-size:12px;opacity:.72;margin-left:4px;font-variant-numeric:tabular-nums}
.mal-tags{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:16px}
.mal-tags button{height:28px;padding:0 10px;border-radius:14px;border:1px solid var(--line);background:none;color:var(--mut);font-size:13px;flex:none}
.mal-tags button[aria-pressed=true]{border-color:rgb(var(--p));color:rgb(var(--p));background:rgba(var(--p),.1);font-weight:600}
.mal-tags .mal-more{border-color:transparent;text-decoration:underline;text-underline-offset:3px}
.mal-tip{margin:0 0 14px;padding:9px 12px;border-radius:8px;background:rgba(var(--a),.13)}
.mal-link{border:0;background:none;color:rgb(var(--p))!important;font-weight:600}
.mal-grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fill,minmax(min(100%,410px),1fr))}
.mal-card{display:grid;grid-template-columns:136px minmax(0,1fr);background:rgb(var(--s));border-radius:12px;overflow:hidden;border:1px solid var(--line);min-height:226px}
.mal-card.on{border-color:rgba(var(--g),.55)}
.mal-pic{position:relative;display:block;background:rgba(var(--o),.07)}.mal-pic img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block}
.mal-body{padding:12px 14px;display:flex;flex-direction:column;min-width:0}
.mal h2{font-size:16px;line-height:1.35;margin:0;font-weight:650;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.mal-jp{font-size:12px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.mal-meta{font-size:13px;margin-top:6px}.mal-meta b{font-weight:600}.mal-meta b,.mal-meta span{white-space:nowrap}
.mal-tg{display:flex;flex-wrap:wrap;gap:4px;margin-top:6px;max-height:48px;overflow:hidden}
.mal-tg button{border:0;border-radius:5px;padding:0 7px;height:22px;font-size:12px;background:rgba(var(--o),.07);color:rgba(var(--o),.78)}
.mal-tg button:hover,.mal-tg .hit{background:rgba(var(--p),.14);color:rgb(var(--p))}
.mal .mal-plot{font-size:13px;color:rgba(var(--o),.82);margin:8px 0 0;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;cursor:pointer;overflow-wrap:anywhere}
.mal .mal-plot.open{-webkit-line-clamp:unset}.mal .mal-plot.none{color:var(--mut);cursor:default}
.mal-note{font-size:12px;color:rgb(var(--g));margin-top:6px}.mal-note.w{color:rgb(var(--a))}
.mal-foot{margin-top:auto;padding-top:10px;display:flex;align-items:center;gap:10px}
.mal-fans{font-size:13px;color:var(--mut);font-variant-numeric:tabular-nums}.mal-fans b{font-size:15px;color:rgb(var(--o));font-weight:650}
.mal .mal-sub{margin-left:auto;height:34px;padding:0 16px;border-radius:8px;border:0;background:rgb(var(--p));color:rgb(var(--v-theme-on-primary));font-weight:600;white-space:nowrap}
.mal .mal-sub:disabled{opacity:.7}.mal .mal-sub.done{background:rgba(var(--g),.14);color:rgb(var(--g));opacity:1}.mal .mal-sub.wait{background:rgba(var(--a),.15);color:rgb(var(--a))}
.mal-empty{padding:70px 0;text-align:center;color:var(--mut)}
.mal-grid.wall{grid-template-columns:repeat(auto-fill,minmax(158px,1fr))}
.wall .mal-card{display:flex;flex-direction:column;min-height:0}.wall .mal-pic{aspect-ratio:225/320}
.wall .mal-plot,.wall .mal-jp,.wall .mal-note{display:none!important}.wall .mal-body{padding:10px;flex:1}.wall .mal-tg{max-height:22px}
.mal .wall h2{font-size:14px}.wall .mal-meta{font-size:12px;margin-top:4px;color:var(--mut)}.wall .mal-foot{flex-wrap:wrap;gap:6px;padding-top:8px}.mal .wall .mal-sub{margin:0;width:100%}
@media(max-width:860px){.mal-q{width:100%}.mal-tags{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none}.mal-seg{scrollbar-width:none}}
@media(max-width:430px){.mal-card{grid-template-columns:112px minmax(0,1fr)}.mal-grid.wall{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>

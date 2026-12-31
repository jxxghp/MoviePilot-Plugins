import { _ as __mf_4, a as __mf_19, b as __mf_20, c as __mf_11, d as __mf_12, e as __mf_2, f as __mf_25, g as __mf_1, h as __mf_6, i as __mf_10, j as __mf_15, k as __mf_3, l as __mf_23, m as __mf_8, n as __mf_16, o as __mf_18, p as __mf_17, q as __mf_7, r as __mf_21, s as __mf_13, t as __mf_0, u as __mf_5, v as __mf_9 } from './_virtual_mf___mfe_internal__MalSync__mf_owner__238640906477245__loadShare__vue__loadShare__-BNV3c4y1.js';
import { m as messageOf, u as useApi } from './api-Djr7oxbQ.js';

const _hoisted_1$1 = {
  key: 0,
  class: "mal-err",
  role: "alert"
};
const _hoisted_2$1 = { class: "mal-act" };
const _hoisted_3$1 = ["disabled"];


const _sfc_main$1 = {
  __name: 'AccountDialog',
  props: { api: { type: Object, default: () => ({}) }, pluginId: { type: String, default: 'MalSync' } },
  emits: ['close', 'saved', 'say'],
  setup(__props, { emit: __emit }) {

const props = __props;
const emit = __emit;
const http = useApi(props);
const dialog = __mf_4(null);
const username = __mf_4('');
const busy = __mf_4(true);
const error = __mf_4('');

async function run(task) {
  busy.value = true;
  error.value = '';
  try {
    await task();
  } catch (e) {
    error.value = messageOf(e);
  } finally {
    busy.value = false;
  }
}
const save = () => run(async () => {
  const data = await http.post('account', { username: username.value });
  emit('saved', data);
  emit('say', data.message);
  emit('close');
});

__mf_19(async () => {
  dialog.value.showModal();
  await run(async () => {
    username.value = (await http.get('account')).username;
  });
});

return (_ctx, _cache) => {
  return (__mf_20(), __mf_11("dialog", {
    ref_key: "dialog",
    ref: dialog,
    class: "mal-dlg",
    onClose: _cache[2] || (_cache[2] = $event => (emit('close')))
  }, [
    __mf_12("form", {
      onSubmit: __mf_2(save, ["prevent"])
    }, [
      _cache[3] || (_cache[3] = __mf_12("h3", null, "MAL 账号", -1)),
      _cache[4] || (_cache[4] = __mf_12("p", null, "填你的 MyAnimeList 用户名，不用密码。列表要设为公开。", -1)),
      __mf_25(__mf_12("input", {
        "onUpdate:modelValue": _cache[0] || (_cache[0] = $event => ((username).value = $event)),
        class: "mal-in",
        type: "text",
        autocomplete: "off",
        placeholder: "用户名或个人页地址",
        "aria-label": "MAL 用户名"
      }, null, 512), [
        [__mf_1, username.value]
      ]),
      _cache[5] || (_cache[5] = __mf_12("p", { class: "mal-hint" }, "标成「想看」或「在看」的番会自动订阅；只看新番页面的话可以不填。", -1)),
      (error.value)
        ? (__mf_20(), __mf_11("p", _hoisted_1$1, __mf_6(error.value), 1))
        : __mf_10("", true),
      __mf_12("div", _hoisted_2$1, [
        __mf_12("button", {
          class: "mal-btn",
          type: "button",
          onClick: _cache[1] || (_cache[1] = $event => (emit('close')))
        }, "关闭"),
        __mf_12("button", {
          class: "mal-btn go",
          type: "submit",
          disabled: busy.value || !username.value.trim()
        }, "保存", 8, _hoisted_3$1)
      ])
    ], 32)
  ], 544))
}
}

};

const _hoisted_1 = { class: "mal" };
const _hoisted_2 = { class: "mal-head" };
const _hoisted_3 = { class: "mal-season" };
const _hoisted_4 = ["disabled"];
const _hoisted_5 = ["disabled"];
const _hoisted_6 = ["disabled"];
const _hoisted_7 = { class: "mal-bar" };
const _hoisted_8 = {
  class: "mal-seg",
  role: "group",
  "aria-label": "类型"
};
const _hoisted_9 = ["aria-pressed", "onClick"];
const _hoisted_10 = ["aria-pressed"];
const _hoisted_11 = {
  class: "mal-seg",
  role: "group",
  "aria-label": "订阅状态"
};
const _hoisted_12 = ["aria-pressed"];
const _hoisted_13 = ["aria-pressed"];
const _hoisted_14 = ["aria-pressed"];
const _hoisted_15 = {
  class: "mal-seg",
  role: "group",
  "aria-label": "显示方式"
};
const _hoisted_16 = ["aria-pressed"];
const _hoisted_17 = ["aria-pressed"];
const _hoisted_18 = {
  key: 0,
  class: "mal-tags"
};
const _hoisted_19 = ["aria-pressed", "onClick"];
const _hoisted_20 = {
  key: 1,
  class: "mal-tip",
  role: "status"
};
const _hoisted_21 = {
  key: 2,
  class: "mal-empty"
};
const _hoisted_22 = ["href", "aria-label"];
const _hoisted_23 = ["src"];
const _hoisted_24 = { class: "mal-body" };
const _hoisted_25 = ["title"];
const _hoisted_26 = ["title"];
const _hoisted_27 = { class: "mal-meta" };
const _hoisted_28 = {
  key: 1,
  class: "mal-tg"
};
const _hoisted_29 = ["onClick"];
const _hoisted_30 = ["onClick"];
const _hoisted_31 = {
  key: 3,
  class: "mal-plot none"
};
const _hoisted_32 = { class: "mal-foot" };
const _hoisted_33 = { class: "mal-fans" };
const _hoisted_34 = ["disabled", "title", "onClick"];

const PREF = 'malsync:page';


const _sfc_main = {
  __name: 'AppPage',
  props: {
  api: { type: Object, default: () => ({}) },
  hostSdk: { type: Object, default: null },
  subscriptionManager: { type: Function, default: null },
  pluginId: { type: String, default: 'MalSync' },
  navKey: { type: String, default: 'main' },
},
  emits: ['action'],
  setup(__props) {

const props = __props;


const SEASONS = ['winter', 'spring', 'summer', 'fall'];
const SEASON_NAMES = { winter: '冬季', spring: '春季', summer: '夏季', fall: '秋季' };
const SECTIONS = ['TV 新番', 'TV 续播', '网络动画', '剧场版', 'OVA', '特别篇'];
const ADAPTED = ['漫画', '轻小说', '网络漫画', '网络小说', '小说', '游戏', '视觉小说', '四格漫画', '绘本', '书籍'];
const http = useApi(props);
const toast = __mf_15('moviepilot:toast', null);
const confirm = __mf_15('moviepilot:confirm', null);
const say = (text, kind = 'success') => (toast?.[kind] ? toast[kind](text) : (notice.value = text));

const saved = (() => {
  try {
    return JSON.parse(localStorage.getItem(PREF) || '{}')
  } catch {
    return {}
  }
})();
const view = __mf_3({ section: 'TV 新番', state: 'all', tag: '', sort: saved.sort || 'members', wall: !!saved.wall, q: '', allTags: false });
const board = __mf_4({ year: 0, season: '', items: [], busy: true, message: '' });
const account = __mf_4(null);
const accountOpen = __mf_4(false);
const loading = __mf_4(true);
const failed = __mf_4('');
const notice = __mf_4('');
const acting = __mf_3(new Set());
const opened = __mf_3(new Set());
let timer = 0;
let token = 0;
let alive = true;

__mf_23(() => [view.sort, view.wall], () => {
  try {
    localStorage.setItem(PREF, JSON.stringify({ sort: view.sort, wall: view.wall }));
  } catch { /* 隐私模式下存不了就算了 */ }
});

async function load(year, season, refresh = false) {
  const mine = ++token;
  clearTimeout(timer);
  try {
    const data = await http.get(`season?year=${year || 0}&season=${season || ''}&refresh=${refresh}`);
    if (mine !== token) return
    board.value = data;
    failed.value = '';
    if (!data.items.some(x => x.section === view.section)) view.section = SECTIONS.find(s => data.items.some(x => x.section === s)) || view.section;
  } catch (error) {
    if (mine !== token) return
    failed.value = messageOf(error);
  }
  loading.value = false;
  // 后台还在补中文名和简介时，每隔几秒取一次；没有数据时取得勤一点
  if (alive && !failed.value && board.value.busy) timer = setTimeout(() => load(board.value.year, board.value.season), board.value.items.length ? 6000 : 2000);
}

function go(step) {
  const at = board.value.year * 4 + SEASONS.indexOf(board.value.season) + step;
  const year = Math.floor(at / 4);
  const season = SEASONS[at % 4];
  Object.assign(view, { tag: '', q: '' });
  board.value = { year, season, items: [], busy: true, message: '' };
  loading.value = true;
  load(year, season);
}

async function loadAccount() {
  try {
    account.value = await http.get('account');
  } catch { /* 账号状态读不到不影响选番 */ }
}

const seasonName = __mf_8(() => (board.value.year ? `${board.value.year} 年${SEASON_NAMES[board.value.season]}` : '加载中'));
const accountText = __mf_8(() => (account.value?.username ? `MAL：${account.value.username}` : 'MAL：还没填用户名'));
const subscribed = item => ['on', 'wait', 'have'].includes(item.state);
const sections = __mf_8(() => SECTIONS.map(name => ({ name, n: board.value.items.filter(x => x.section === name).length })).filter(x => x.n));
const base = __mf_8(() => board.value.items.filter(x => view.section === '全部' || x.section === view.section));
const onCount = __mf_8(() => base.value.filter(subscribed).length);
const tags = __mf_8(() => {
  const count = new Map();
  for (const item of base.value) for (const tag of item.tags) count.set(tag, (count.get(tag) || 0) + 1);
  return [...count].sort((a, b) => b[1] - a[1]).map(([name, n]) => ({ name, n }))
});
const shownTags = __mf_8(() => {
  const list = view.allTags ? tags.value : tags.value.slice(0, 18);
  return view.tag && !list.some(t => t.name === view.tag) ? [...list, tags.value.find(t => t.name === view.tag) || { name: view.tag, n: 0 }] : list
});
const list = __mf_8(() => {
  const q = view.q.trim().toLowerCase();
  return base.value
    .filter(x => (view.state === 'all' || (view.state === 'yes') === subscribed(x)) && (!view.tag || x.tags.includes(view.tag)) &&
      (!q || `${x.name}\n${x.native}\n${x.title}`.toLowerCase().includes(q)))
    .sort((a, b) => view.sort === 'date' ? (a.date || '9999').localeCompare(b.date || '9999') || b.members - a.members
      : view.sort === 'score' ? b.score - a.score || b.members - a.members
        : b.members - a.members)
});

const fans = n => (n >= 1e4 ? `${(n / 1e4).toFixed(1)} 万` : n.toLocaleString());
function day(text) {
  if (!text) return '日期未定'
  const d = new Date(`${text}T00:00`);
  if (Number.isNaN(d.getTime())) return '日期未定'
  const year = d.getFullYear() === board.value.year ? '' : `${d.getFullYear()}年`;
  return `${year}${d.getMonth() + 1}月${d.getDate()}日 周${'日一二三四五六'[d.getDay()]}`
}
const facts = x => [x.source && x.source + (ADAPTED.includes(x.source) ? '改编' : ''), x.studios[0], x.episodes && x.section !== '剧场版' && `${x.episodes} 集`].filter(Boolean);
const buttonText = x => (acting.has(x.mal_id) ? '处理中' : { on: '已订阅', wait: '等待中', have: '已入库' }[x.state] || (x.section === '剧场版' ? '订阅' : '订阅整季'));
function note(x) {
  if (x.state === 'wait') return x.reason ? `先记下了：${x.reason}，有了自动订` : '先记下了，TMDB 收录后自动订阅'
  if (x.state !== 'on' || x.movie) return ''
  const total = x.guess ? '总集数还没公布' : `共 ${x.episodes_total} 集`;
  const progress = `整季订阅，${x.episodes_have ? `已有 ${x.episodes_have} 集，` : ''}${total}`;
  return x.start > 1 ? `${progress}（MP 里是第 ${x.season} 季第 ${x.start} 集起）` : progress
}

const patch = (id, change) => {
  const row = board.value.items.find(x => x.mal_id === id);
  if (row) Object.assign(row, change);
};
async function forget(item) {
  await http.post('forget', { mal_id: item.mal_id });
  patch(item.mal_id, { state: '', reason: '' });
}
async function press(item) {
  if (acting.has(item.mal_id) || item.state === 'have') return
  acting.add(item.mal_id);
  try {
    if (item.state === 'on') {
      const manage = props.hostSdk?.subscriptions?.manage || props.subscriptionManager;
      if (!manage) return say('请到「电视剧订阅」里取消', 'info')
      // 使用 MP 自己的取消确认，确认后才会回调
      const result = await manage({ action: 'delete', subscriptionId: item.sub_id, onChanged: () => forget(item) });
      if (result && !result.success && !result.cancelled) say(result.message || '取消失败', 'error');
    } else if (item.state === 'wait') {
      const ok = confirm ? await confirm({ type: 'info', title: '取消等待', content: `不再等待《${item.name}》？`, confirmText: '取消等待', cancelText: '继续等' }) : true;
      if (ok) await forget(item);
    } else {
      const data = await http.post('subscribe', { mal_id: item.mal_id });
      patch(item.mal_id, data.item);
      say(data.message, data.item.state === 'on' ? 'success' : 'info');
    }
  } catch (error) {
    say(messageOf(error), 'error');
  } finally {
    acting.delete(item.mal_id);
  }
}
const toggle = id => (opened.has(id) ? opened.delete(id) : opened.add(id));
const pickTag = tag => (view.tag = view.tag === tag ? '' : tag);
const accountSaved = data => (account.value = data);

__mf_19(() => {
  load(0, '');
  loadAccount();
});
__mf_16(() => {
  if (alive) return
  alive = true;
  load(board.value.year, board.value.season);
});
__mf_18(() => {
  alive = false;
  clearTimeout(timer);
});
__mf_17(() => {
  alive = false;
  token++;
  clearTimeout(timer);
});

return (_ctx, _cache) => {
  return (__mf_20(), __mf_11("div", _hoisted_1, [
    __mf_12("header", _hoisted_2, [
      _cache[15] || (_cache[15] = __mf_12("h1", null, "新番订阅", -1)),
      __mf_12("div", _hoisted_3, [
        __mf_12("button", {
          class: "mal-btn mal-icon",
          "aria-label": "上一季",
          disabled: !board.value.year,
          onClick: _cache[0] || (_cache[0] = $event => (go(-1)))
        }, "‹", 8, _hoisted_4),
        __mf_12("strong", null, __mf_6(seasonName.value), 1),
        __mf_12("button", {
          class: "mal-btn mal-icon",
          "aria-label": "下一季",
          disabled: !board.value.year,
          onClick: _cache[1] || (_cache[1] = $event => (go(1)))
        }, "›", 8, _hoisted_5)
      ]),
      _cache[16] || (_cache[16] = __mf_12("span", { class: "mal-sp" }, null, -1)),
      __mf_12("button", {
        class: "mal-btn",
        disabled: board.value.busy,
        onClick: _cache[2] || (_cache[2] = $event => (load(board.value.year, board.value.season, true)))
      }, __mf_6(board.value.busy ? '更新中' : '更新数据'), 9, _hoisted_6),
      __mf_12("button", {
        class: "mal-btn",
        onClick: _cache[3] || (_cache[3] = $event => (accountOpen.value = true))
      }, __mf_6(accountText.value), 1)
    ]),
    __mf_12("div", _hoisted_7, [
      __mf_12("div", _hoisted_8, [
        (__mf_20(true), __mf_11(__mf_7, null, __mf_21(sections.value, (s) => {
          return (__mf_20(), __mf_11("button", {
            key: s.name,
            "aria-pressed": view.section === s.name,
            onClick: $event => (Object.assign(view, { section: s.name, tag: '' }))
          }, [
            __mf_13(__mf_6(s.name), 1),
            __mf_12("i", null, __mf_6(s.n), 1)
          ], 8, _hoisted_9))
        }), 128)),
        __mf_12("button", {
          "aria-pressed": view.section === '全部',
          onClick: _cache[4] || (_cache[4] = $event => (Object.assign(view, { section: '全部', tag: '' })))
        }, [
          _cache[17] || (_cache[17] = __mf_13("全部", -1)),
          __mf_12("i", null, __mf_6(board.value.items.length), 1)
        ], 8, _hoisted_10)
      ]),
      __mf_12("div", _hoisted_11, [
        __mf_12("button", {
          "aria-pressed": view.state === 'all',
          onClick: _cache[5] || (_cache[5] = $event => (view.state = 'all'))
        }, "不限", 8, _hoisted_12),
        __mf_12("button", {
          "aria-pressed": view.state === 'no',
          onClick: _cache[6] || (_cache[6] = $event => (view.state = 'no'))
        }, [
          _cache[18] || (_cache[18] = __mf_13("没订阅", -1)),
          __mf_12("i", null, __mf_6(base.value.length - onCount.value), 1)
        ], 8, _hoisted_13),
        __mf_12("button", {
          "aria-pressed": view.state === 'yes',
          onClick: _cache[7] || (_cache[7] = $event => (view.state = 'yes'))
        }, [
          _cache[19] || (_cache[19] = __mf_13("已订阅", -1)),
          __mf_12("i", null, __mf_6(onCount.value), 1)
        ], 8, _hoisted_14)
      ]),
      _cache[21] || (_cache[21] = __mf_12("span", { class: "mal-sp" }, null, -1)),
      __mf_25(__mf_12("select", {
        "onUpdate:modelValue": _cache[8] || (_cache[8] = $event => ((view.sort) = $event)),
        class: "mal-in",
        "aria-label": "排序"
      }, [...(_cache[20] || (_cache[20] = [
        __mf_12("option", { value: "members" }, "按 MAL 关注人数", -1),
        __mf_12("option", { value: "score" }, "按 MAL 评分", -1),
        __mf_12("option", { value: "date" }, "按首播日期", -1)
      ]))], 512), [
        [__mf_0, view.sort]
      ]),
      __mf_12("div", _hoisted_15, [
        __mf_12("button", {
          "aria-pressed": !view.wall,
          onClick: _cache[9] || (_cache[9] = $event => (view.wall = false))
        }, "详细", 8, _hoisted_16),
        __mf_12("button", {
          "aria-pressed": view.wall,
          onClick: _cache[10] || (_cache[10] = $event => (view.wall = true))
        }, "海报", 8, _hoisted_17)
      ]),
      __mf_25(__mf_12("input", {
        "onUpdate:modelValue": _cache[11] || (_cache[11] = $event => ((view.q) = $event)),
        class: "mal-in mal-q",
        type: "search",
        placeholder: "搜中文名、日文名",
        "aria-label": "搜索"
      }, null, 512), [
        [__mf_1, view.q]
      ])
    ]),
    (tags.value.length)
      ? (__mf_20(), __mf_11("div", _hoisted_18, [
          (__mf_20(true), __mf_11(__mf_7, null, __mf_21(shownTags.value, (t) => {
            return (__mf_20(), __mf_11("button", {
              key: t.name,
              "aria-pressed": view.tag === t.name,
              onClick: $event => (pickTag(t.name))
            }, __mf_6(t.name), 9, _hoisted_19))
          }), 128)),
          (tags.value.length > 18)
            ? (__mf_20(), __mf_11("button", {
                key: 0,
                class: "mal-more",
                onClick: _cache[12] || (_cache[12] = $event => (view.allTags = !view.allTags))
              }, __mf_6(view.allTags ? '收起' : `全部 ${tags.value.length} 个`), 1))
            : __mf_10("", true)
        ]))
      : __mf_10("", true),
    (failed.value || board.value.message || notice.value)
      ? (__mf_20(), __mf_11("p", _hoisted_20, [
          __mf_13(__mf_6(failed.value || board.value.message || notice.value) + " ", 1),
          (failed.value)
            ? (__mf_20(), __mf_11("button", {
                key: 0,
                class: "mal-link",
                onClick: _cache[13] || (_cache[13] = $event => (load(board.value.year, board.value.season)))
              }, "重试"))
            : __mf_10("", true)
        ]))
      : __mf_10("", true),
    (!list.value.length)
      ? (__mf_20(), __mf_11("div", _hoisted_21, __mf_6(loading.value || (board.value.busy && !board.value.items.length) ? '正在读取 MAL 的新番，第一次要十几秒…' : board.value.items.length ? '没有符合条件的番' : failed.value ? '' : '这一季还没有内容'), 1))
      : (__mf_20(), __mf_11("div", {
          key: 3,
          class: __mf_5(["mal-grid", { wall: view.wall }])
        }, [
          (__mf_20(true), __mf_11(__mf_7, null, __mf_21(list.value, (x) => {
            return (__mf_20(), __mf_11("article", {
              key: x.mal_id,
              class: __mf_5(["mal-card", { on: x.state === 'on' }])
            }, [
              __mf_12("a", {
                class: "mal-pic",
                href: `https://myanimelist.net/anime/${x.mal_id}`,
                target: "_blank",
                rel: "noopener noreferrer",
                "aria-label": `在 MAL 查看 ${x.name}`
              }, [
                (x.image)
                  ? (__mf_20(), __mf_11("img", {
                      key: 0,
                      src: x.image,
                      alt: "",
                      loading: "lazy",
                      decoding: "async",
                      referrerpolicy: "no-referrer"
                    }, null, 8, _hoisted_23))
                  : __mf_10("", true)
              ], 8, _hoisted_22),
              __mf_12("div", _hoisted_24, [
                __mf_12("h2", {
                  title: x.name
                }, __mf_6(x.name), 9, _hoisted_25),
                (x.native && x.native !== x.name)
                  ? (__mf_20(), __mf_11("div", {
                      key: 0,
                      class: "mal-jp",
                      lang: "ja",
                      title: x.native
                    }, __mf_6(x.native), 9, _hoisted_26))
                  : __mf_10("", true),
                __mf_12("div", _hoisted_27, [
                  __mf_12("b", null, __mf_6(day(x.date)), 1),
                  (__mf_20(true), __mf_11(__mf_7, null, __mf_21(facts(x), (f) => {
                    return (__mf_20(), __mf_11(__mf_7, { key: f }, [
                      _cache[22] || (_cache[22] = __mf_13(" · ", -1)),
                      __mf_12("span", null, __mf_6(f), 1)
                    ], 64))
                  }), 128))
                ]),
                (x.tags.length)
                  ? (__mf_20(), __mf_11("div", _hoisted_28, [
                      (__mf_20(true), __mf_11(__mf_7, null, __mf_21(x.tags.slice(0, 9), (t) => {
                        return (__mf_20(), __mf_11("button", {
                          key: t,
                          class: __mf_5({ hit: view.tag === t }),
                          onClick: $event => (pickTag(t))
                        }, __mf_6(t), 11, _hoisted_29))
                      }), 128))
                    ]))
                  : __mf_10("", true),
                (x.plot)
                  ? (__mf_20(), __mf_11("p", {
                      key: 2,
                      class: __mf_5(["mal-plot", { open: opened.has(x.mal_id) }]),
                      title: "点一下展开",
                      onClick: $event => (toggle(x.mal_id))
                    }, __mf_6(x.plot), 11, _hoisted_30))
                  : (__mf_20(), __mf_11("p", _hoisted_31, "还没有中文简介")),
                (note(x))
                  ? (__mf_20(), __mf_11("div", {
                      key: 4,
                      class: __mf_5(["mal-note", { w: x.state === 'wait' }])
                    }, __mf_6(note(x)), 3))
                  : __mf_10("", true),
                __mf_12("div", _hoisted_32, [
                  __mf_12("span", _hoisted_33, [
                    __mf_12("b", null, __mf_6(fans(x.members)), 1),
                    _cache[23] || (_cache[23] = __mf_13(" 人关注", -1)),
                    (x.score)
                      ? (__mf_20(), __mf_11(__mf_7, { key: 0 }, [
                          __mf_13(" · " + __mf_6(x.score.toFixed(2)) + " 分", 1)
                        ], 64))
                      : __mf_10("", true)
                  ]),
                  __mf_12("button", {
                    class: __mf_5(["mal-sub", { done: x.state === 'on' || x.state === 'have', wait: x.state === 'wait' }]),
                    disabled: acting.has(x.mal_id) || x.state === 'have',
                    title: x.state === 'on' ? '点一下取消订阅' : '',
                    onClick: $event => (press(x))
                  }, __mf_6(buttonText(x)), 11, _hoisted_34)
                ])
              ])
            ], 2))
          }), 128))
        ], 2)),
    (accountOpen.value)
      ? (__mf_20(), __mf_9(_sfc_main$1, {
          key: 4,
          api: props.api,
          "plugin-id": props.pluginId,
          onClose: _cache[14] || (_cache[14] = $event => (accountOpen.value = false)),
          onSaved: accountSaved,
          onSay: say
        }, null, 8, ["api", "plugin-id"]))
      : __mf_10("", true)
  ]))
}
}

};

export { _sfc_main as default };

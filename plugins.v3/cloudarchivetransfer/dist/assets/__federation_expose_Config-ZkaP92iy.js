import { importShared } from './__federation_fn_import-JrT3xvdd.js';

const {resolveComponent:_resolveComponent,createVNode:_createVNode,createElementVNode:_createElementVNode,withCtx:_withCtx,createTextVNode:_createTextVNode,renderList:_renderList,Fragment:_Fragment,openBlock:_openBlock,createElementBlock:_createElementBlock,toDisplayString:_toDisplayString,createCommentVNode:_createCommentVNode,createBlock:_createBlock,withModifiers:_withModifiers} = await importShared('vue');


const _hoisted_1 = { class: "cat-section" };
const _hoisted_2 = { class: "cat-section" };
const _hoisted_3 = { class: "cat-section" };
const _hoisted_4 = { class: "cat-section" };
const _hoisted_5 = { class: "cat-schedules" };
const _hoisted_6 = { class: "cat-schedules__expr" };
const _hoisted_7 = { class: "cat-schedules__label" };
const _hoisted_8 = {
  key: 0,
  class: "cat-schedules__error"
};
const _hoisted_9 = {
  key: 0,
  class: "cat-schedules__empty"
};
const _hoisted_10 = { class: "cat-section" };
const _hoisted_11 = { class: "cat-section" };

const {computed,ref,watch} = await importShared('vue');



const _sfc_main = {
  __name: 'Config',
  props: {
  initialConfig: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'CloudArchiveTransfer' },
},
  emits: ['save', 'close'],
  setup(__props, { emit: __emit }) {

const props = __props;
const emit = __emit;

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
};

const form = ref({ ...DEFAULTS });
const message = ref('');

function normalize(config) {
  const merged = { ...DEFAULTS, ...(config || {}) };
  for (const key of ['enabled', 'enable_movie', 'enable_tv_completed', 'enable_tv_incomplete', 'notify']) {
    merged[key] = Boolean(merged[key]);
  }
  merged.retry_interval_minutes = Number(merged.retry_interval_minutes) || DEFAULTS.retry_interval_minutes;
  merged.block_exts = String(merged.block_exts ?? '');
  merged.schedules = String(merged.schedules ?? '');
  merged.tmdb_api_key = String(merged.tmdb_api_key ?? '');
  return merged
}

watch(
  () => props.initialConfig,
  value => { form.value = normalize(value); },
  { immediate: true, deep: true },
);

/** 逐行解析 Cron：返回 {expr, label, error} 列表，供表单实时提示；纯注释行直接忽略。 */
const scheduleRows = computed(() => {
  return form.value.schedules
    .split('\n')
    .map(line => line.trim())
    .filter(Boolean)
    .map(line => {
      let expr = line;
      let label = '';
      if (line.includes('#')) {
        const parts = line.split('#');
        expr = parts[0].trim();
        label = parts.slice(1).join('#').trim();
      }
      return { expr, label }
    })
    .filter(row => row.expr)
    .map(row => {
      const segments = row.expr.split(/\s+/).filter(Boolean);
      let error = '';
      if (segments.length !== 5) error = '需要 5 段：分 时 日 月 周';
      else if (segments.some(segment => !/^[0-9*/,:-]+$/.test(segment))) error = '只能使用数字与 * , - / 符号';
      return { ...row, error }
    })
});

const cronError = computed(() => scheduleRows.value.find(row => row.error)?.error || '');

function save() {
  message.value = '';
  const payload = normalize(form.value);
  if (!payload.source_path.trim()) {
    message.value = '请填写源目录';
    return
  }
  if (!payload.target_storage.trim()) {
    message.value = '请填写目标存储标识（如 u115）';
    return
  }
  if (!payload.target_path.trim()) {
    message.value = '请填写目标目录';
    return
  }
  if (!scheduleRows.value.length) {
    message.value = '请至少配置一条触发时间的 Cron 表达式';
    return
  }
  if (cronError.value) {
    message.value = `Cron 表达式有误：${cronError.value}`;
    return
  }
  payload.retry_interval_minutes = Math.max(1, Math.min(1440, Number(payload.retry_interval_minutes) || 10));
  payload.source_path = payload.source_path.trim();
  payload.target_storage = payload.target_storage.trim();
  payload.target_path = payload.target_path.trim();
  payload.tmdb_api_key = payload.tmdb_api_key.trim();
  emit('save', payload);
}

return (_ctx, _cache) => {
  const _component_VIcon = _resolveComponent("VIcon");
  const _component_VSpacer = _resolveComponent("VSpacer");
  const _component_VBtn = _resolveComponent("VBtn");
  const _component_VToolbar = _resolveComponent("VToolbar");
  const _component_VDivider = _resolveComponent("VDivider");
  const _component_VAlert = _resolveComponent("VAlert");
  const _component_VSwitch = _resolveComponent("VSwitch");
  const _component_VCol = _resolveComponent("VCol");
  const _component_VRow = _resolveComponent("VRow");
  const _component_VTextField = _resolveComponent("VTextField");
  const _component_VTextarea = _resolveComponent("VTextarea");
  const _component_VCardText = _resolveComponent("VCardText");
  const _component_VCardActions = _resolveComponent("VCardActions");
  const _component_VCard = _resolveComponent("VCard");
  const _component_VForm = _resolveComponent("VForm");

  return (_openBlock(), _createBlock(_component_VForm, {
    class: "cat-config",
    onSubmit: _withModifiers(save, ["prevent"])
  }, {
    default: _withCtx(() => [
      _createVNode(_component_VCard, {
        variant: "flat",
        class: "cat-config__card"
      }, {
        default: _withCtx(() => [
          _createVNode(_component_VToolbar, {
            density: "comfortable",
            color: "transparent",
            class: "cat-config__toolbar"
          }, {
            default: _withCtx(() => [
              _createVNode(_component_VIcon, {
                icon: "mdi-cloud-upload-outline",
                class: "me-2"
              }),
              _cache[14] || (_cache[14] = _createElementVNode("div", { class: "text-h6" }, "115 网盘秒传助手", -1)),
              _createVNode(_component_VSpacer),
              _createVNode(_component_VBtn, {
                icon: "mdi-close",
                variant: "text",
                "aria-label": "关闭设置",
                onClick: _cache[0] || (_cache[0] = $event => (emit('close')))
              })
            ]),
            _: 1
          }),
          _createVNode(_component_VDivider),
          _createVNode(_component_VCardText, { class: "cat-config__body" }, {
            default: _withCtx(() => [
              _createVNode(_component_VAlert, {
                type: "info",
                variant: "tonal",
                density: "comfortable",
                class: "mb-4"
              }, {
                default: _withCtx(() => [...(_cache[15] || (_cache[15] = [
                  _createTextVNode(" 上传前一律先调用 115 秒传预检：能秒传就直接上传；不能秒传的文件会中断并记入待重试队列，按下面的间隔自动复查补传。 需要绕开预检时，可在详情页对条目做「强制上传」，并随时中断。 ", -1)
                ]))]),
                _: 1
              }),
              _createElementVNode("section", _hoisted_1, [
                _cache[16] || (_cache[16] = _createElementVNode("div", { class: "cat-section__title" }, "基本", -1)),
                _createVNode(_component_VRow, null, {
                  default: _withCtx(() => [
                    _createVNode(_component_VCol, {
                      cols: "12",
                      sm: "6",
                      md: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VSwitch, {
                          modelValue: form.value.enabled,
                          "onUpdate:modelValue": _cache[1] || (_cache[1] = $event => ((form.value.enabled) = $event)),
                          color: "primary",
                          label: "启用插件",
                          "hide-details": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    }),
                    _createVNode(_component_VCol, {
                      cols: "12",
                      sm: "6",
                      md: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VSwitch, {
                          modelValue: form.value.notify,
                          "onUpdate:modelValue": _cache[2] || (_cache[2] = $event => ((form.value.notify) = $event)),
                          color: "primary",
                          label: "搬运成功后发送入库通知",
                          "hide-details": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    })
                  ]),
                  _: 1
                })
              ]),
              _createElementVNode("section", _hoisted_2, [
                _cache[17] || (_cache[17] = _createElementVNode("div", { class: "cat-section__title" }, "路径", -1)),
                _createVNode(_component_VRow, null, {
                  default: _withCtx(() => [
                    _createVNode(_component_VCol, {
                      cols: "12",
                      md: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VTextField, {
                          modelValue: form.value.source_path,
                          "onUpdate:modelValue": _cache[3] || (_cache[3] = $event => ((form.value.source_path) = $event)),
                          label: "源目录",
                          density: "comfortable",
                          placeholder: "/media/link",
                          hint: "本地媒体库根目录，内含「电影」「电视剧」两个子目录",
                          "persistent-hint": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    }),
                    _createVNode(_component_VCol, {
                      cols: "12",
                      md: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VTextField, {
                          modelValue: form.value.target_storage,
                          "onUpdate:modelValue": _cache[4] || (_cache[4] = $event => ((form.value.target_storage) = $event)),
                          label: "目标存储",
                          density: "comfortable",
                          placeholder: "u115",
                          hint: "MoviePilot 存储设置里的 115 实例标识或名称",
                          "persistent-hint": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    }),
                    _createVNode(_component_VCol, {
                      cols: "12",
                      md: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VTextField, {
                          modelValue: form.value.target_path,
                          "onUpdate:modelValue": _cache[5] || (_cache[5] = $event => ((form.value.target_path) = $event)),
                          label: "目标目录",
                          density: "comfortable",
                          placeholder: "/CMS/待整理/",
                          hint: "上传到网盘的目标路径，不存在时由存储实现创建",
                          "persistent-hint": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    })
                  ]),
                  _: 1
                })
              ]),
              _createElementVNode("section", _hoisted_3, [
                _cache[18] || (_cache[18] = _createElementVNode("div", { class: "cat-section__title" }, "搬运范围", -1)),
                _createVNode(_component_VRow, null, {
                  default: _withCtx(() => [
                    _createVNode(_component_VCol, {
                      cols: "12",
                      sm: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VSwitch, {
                          modelValue: form.value.enable_movie,
                          "onUpdate:modelValue": _cache[6] || (_cache[6] = $event => ((form.value.enable_movie) = $event)),
                          color: "primary",
                          label: "电影",
                          "hide-details": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    }),
                    _createVNode(_component_VCol, {
                      cols: "12",
                      sm: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VSwitch, {
                          modelValue: form.value.enable_tv_completed,
                          "onUpdate:modelValue": _cache[7] || (_cache[7] = $event => ((form.value.enable_tv_completed) = $event)),
                          color: "primary",
                          label: "已完结季",
                          "hide-details": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    }),
                    _createVNode(_component_VCol, {
                      cols: "12",
                      sm: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VSwitch, {
                          modelValue: form.value.enable_tv_incomplete,
                          "onUpdate:modelValue": _cache[8] || (_cache[8] = $event => ((form.value.enable_tv_incomplete) = $event)),
                          color: "primary",
                          label: "未完结季（按现有集数增量）",
                          "hide-details": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    })
                  ]),
                  _: 1
                }),
                _cache[19] || (_cache[19] = _createElementVNode("p", { class: "cat-hint" }, " 已完结季按 TMDB 季集信息判断：集数与已播出集数对齐且本地集数齐全时整季上传； 未完结季勾选后按现有集数逐集上传，后续新增集数会在下次扫描时补传。 ", -1))
              ]),
              _createElementVNode("section", _hoisted_4, [
                _cache[20] || (_cache[20] = _createElementVNode("div", { class: "cat-section__title" }, "调度", -1)),
                _createVNode(_component_VTextarea, {
                  modelValue: form.value.schedules,
                  "onUpdate:modelValue": _cache[9] || (_cache[9] = $event => ((form.value.schedules) = $event)),
                  rows: "3",
                  "auto-grow": "",
                  density: "comfortable",
                  label: "触发时间（每行一条 Cron：分 时 日 月 周，可用 # 写说明）",
                  placeholder: "0 3 * * * # 每天凌晨 3 点扫描新增"
                }, null, 8, ["modelValue"]),
                _createElementVNode("div", _hoisted_5, [
                  (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(scheduleRows.value, (row, index) => {
                    return (_openBlock(), _createElementBlock("div", {
                      key: index,
                      class: "cat-schedules__row"
                    }, [
                      _createVNode(_component_VIcon, {
                        icon: row.error ? 'mdi-alert-circle-outline' : 'mdi-check-circle-outline',
                        color: row.error ? 'error' : 'success',
                        size: "16"
                      }, null, 8, ["icon", "color"]),
                      _createElementVNode("span", _hoisted_6, _toDisplayString(row.expr), 1),
                      _createElementVNode("span", _hoisted_7, _toDisplayString(row.label || '未命名'), 1),
                      (row.error)
                        ? (_openBlock(), _createElementBlock("span", _hoisted_8, _toDisplayString(row.error), 1))
                        : _createCommentVNode("", true)
                    ]))
                  }), 128)),
                  (!scheduleRows.value.length)
                    ? (_openBlock(), _createElementBlock("div", _hoisted_9, "还没有配置触发时间"))
                    : _createCommentVNode("", true)
                ]),
                _cache[21] || (_cache[21] = _createElementVNode("ul", { class: "cat-hint cat-hint--list" }, [
                  _createElementVNode("li", null, "每行会触发一次完整流程：遍历源目录 → 比对增量基线 → 判断季是否完结 → 秒传搬运。"),
                  _createElementVNode("li", null, "多条 Cron 是并列关系，各自到点各跑一次，互不覆盖；忙时会跳过，不会重复跑同一个任务。"),
                  _createElementVNode("li", null, [
                    _createElementVNode("code", null, "#"),
                    _createTextVNode(" 之后是说明文字，可以整行只写注释，不影响解析；纯注释行会被忽略。")
                  ]),
                  _createElementVNode("li", null, "周按宿主调度器语义：0=周一、6=周日，也可写 mon/tue/sun。"),
                  _createElementVNode("li", null, "秒传失败的复查由下方「秒传复查间隔」控制（默认每 10 分钟），片源整理完成后约 2 分钟还会补扫一次，都不需要在这里另写 Cron。"),
                  _createElementVNode("li", null, [
                    _createTextVNode(" 常见写法： "),
                    _createElementVNode("code", null, "0 3 * * *"),
                    _createTextVNode(" 每天 3:00 · "),
                    _createElementVNode("code", null, "0 */6 * * *"),
                    _createTextVNode(" 每 6 小时 · "),
                    _createElementVNode("code", null, "*/30 * * * *"),
                    _createTextVNode(" 每 30 分钟 · "),
                    _createElementVNode("code", null, "0 9 * * mon-fri"),
                    _createTextVNode(" 工作日 9:00 ")
                  ])
                ], -1))
              ]),
              _createElementVNode("section", _hoisted_10, [
                _cache[22] || (_cache[22] = _createElementVNode("div", { class: "cat-section__title" }, "秒传与黑名单", -1)),
                _createVNode(_component_VRow, null, {
                  default: _withCtx(() => [
                    _createVNode(_component_VCol, {
                      cols: "12",
                      md: "4"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VTextField, {
                          modelValue: form.value.retry_interval_minutes,
                          "onUpdate:modelValue": _cache[10] || (_cache[10] = $event => ((form.value.retry_interval_minutes) = $event)),
                          modelModifiers: { number: true },
                          type: "number",
                          min: "1",
                          max: "1440",
                          label: "待重试复查间隔（分钟）",
                          density: "comfortable",
                          hint: "1~1440，默认 10 分钟检查一次待重试队列",
                          "persistent-hint": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    }),
                    _createVNode(_component_VCol, {
                      cols: "12",
                      md: "8"
                    }, {
                      default: _withCtx(() => [
                        _createVNode(_component_VTextField, {
                          modelValue: form.value.block_exts,
                          "onUpdate:modelValue": _cache[11] || (_cache[11] = $event => ((form.value.block_exts) = $event)),
                          label: "禁传后缀（逗号分隔）",
                          density: "comfortable",
                          placeholder: "jpg, jpeg, png, nfo, webp",
                          hint: "命中后缀的文件不参与扫描与手动上传；清空表示不限制格式",
                          "persistent-hint": ""
                        }, null, 8, ["modelValue"])
                      ]),
                      _: 1
                    })
                  ]),
                  _: 1
                })
              ]),
              _createElementVNode("section", _hoisted_11, [
                _cache[23] || (_cache[23] = _createElementVNode("div", { class: "cat-section__title" }, "TMDB", -1)),
                _createVNode(_component_VTextField, {
                  modelValue: form.value.tmdb_api_key,
                  "onUpdate:modelValue": _cache[12] || (_cache[12] = $event => ((form.value.tmdb_api_key) = $event)),
                  label: "TMDB API Key（留空使用 MoviePilot 全局配置）",
                  density: "comfortable",
                  autocomplete: "off",
                  class: "cat-tmdb",
                  hint: "填写后判断剧集是否完结会改用这把 Key 直连 TMDB，可解决全局 Key 受限或额度不足",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
              ]),
              (message.value)
                ? (_openBlock(), _createBlock(_component_VAlert, {
                    key: 0,
                    type: "error",
                    variant: "tonal",
                    density: "comfortable",
                    class: "mt-4"
                  }, {
                    default: _withCtx(() => [
                      _createTextVNode(_toDisplayString(message.value), 1)
                    ]),
                    _: 1
                  }))
                : _createCommentVNode("", true)
            ]),
            _: 1
          }),
          _createVNode(_component_VDivider),
          _createVNode(_component_VCardActions, { class: "cat-config__actions" }, {
            default: _withCtx(() => [
              _createVNode(_component_VSpacer),
              _createVNode(_component_VBtn, {
                variant: "text",
                onClick: _cache[13] || (_cache[13] = $event => (emit('close')))
              }, {
                default: _withCtx(() => [...(_cache[24] || (_cache[24] = [
                  _createTextVNode("取消", -1)
                ]))]),
                _: 1
              }),
              _createVNode(_component_VBtn, {
                color: "primary",
                variant: "flat",
                "prepend-icon": "mdi-content-save-outline",
                onClick: save
              }, {
                default: _withCtx(() => [...(_cache[25] || (_cache[25] = [
                  _createTextVNode("保存", -1)
                ]))]),
                _: 1
              })
            ]),
            _: 1
          })
        ]),
        _: 1
      })
    ]),
    _: 1
  }))
}
}

};

export { _sfc_main as default };

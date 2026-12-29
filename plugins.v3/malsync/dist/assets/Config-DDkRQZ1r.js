import { k as __mf_3, w as __mf_22, b as __mf_20, v as __mf_9, x as __mf_24, y as __mf_14, s as __mf_13, d as __mf_12 } from './_virtual_mf___mfe_internal__MalSync__mf_owner__238640906477245__loadShare__vue__loadShare__-BNV3c4y1.js';

const _sfc_main = {
  __name: 'Config',
  props: { initialConfig: { type: Object, default: () => ({}) }, api: { type: Object, default: () => ({}) }, pluginId: { type: String, default: 'MalSync' } },
  emits: ['save', 'close', 'switch'],
  setup(__props, { emit: __emit }) {

const props = __props;
const emit = __emit;
const config = __mf_3({ ...props.initialConfig });
const statuses = [{ title: '想看（Plan to Watch）', value: 6 }, { title: '在看（Watching）', value: 1 }];

return (_ctx, _cache) => {
  const _component_v_card_title = __mf_22("v-card-title");
  const _component_v_card_item = __mf_22("v-card-item");
  const _component_v_switch = __mf_22("v-switch");
  const _component_v_col = __mf_22("v-col");
  const _component_v_select = __mf_22("v-select");
  const _component_v_text_field = __mf_22("v-text-field");
  const _component_v_textarea = __mf_22("v-textarea");
  const _component_v_row = __mf_22("v-row");
  const _component_v_card_text = __mf_22("v-card-text");
  const _component_v_btn = __mf_22("v-btn");
  const _component_v_spacer = __mf_22("v-spacer");
  const _component_v_card_actions = __mf_22("v-card-actions");
  const _component_v_card = __mf_22("v-card");

  return (__mf_20(), __mf_9(_component_v_card, null, {
    default: __mf_24(() => [
      __mf_14(_component_v_card_item, null, {
        default: __mf_24(() => [
          __mf_14(_component_v_card_title, null, {
            default: __mf_24(() => [...(_cache[11] || (_cache[11] = [
              __mf_13("MAL 列表同步订阅", -1)
            ]))]),
            _: 1
          })
        ]),
        _: 1
      }),
      __mf_14(_component_v_card_text, null, {
        default: __mf_24(() => [
          __mf_14(_component_v_row, null, {
            default: __mf_24(() => [
              __mf_14(_component_v_col, {
                cols: "6",
                md: "3"
              }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_switch, {
                    modelValue: config.enabled,
                    "onUpdate:modelValue": _cache[0] || (_cache[0] = $event => ((config.enabled) = $event)),
                    label: "启用",
                    color: "primary"
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              }),
              __mf_14(_component_v_col, {
                cols: "6",
                md: "3"
              }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_switch, {
                    modelValue: config.dry_run,
                    "onUpdate:modelValue": _cache[1] || (_cache[1] = $event => ((config.dry_run) = $event)),
                    label: "自动同步只预览",
                    color: "primary"
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              }),
              __mf_14(_component_v_col, {
                cols: "6",
                md: "3"
              }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_switch, {
                    modelValue: config.notify,
                    "onUpdate:modelValue": _cache[2] || (_cache[2] = $event => ((config.notify) = $event)),
                    label: "订阅成功发通知",
                    color: "primary"
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              }),
              __mf_14(_component_v_col, {
                cols: "6",
                md: "3"
              }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_switch, {
                    modelValue: config.onlyonce,
                    "onUpdate:modelValue": _cache[3] || (_cache[3] = $event => ((config.onlyonce) = $event)),
                    label: "保存后立即同步",
                    color: "primary"
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              }),
              __mf_14(_component_v_col, {
                cols: "12",
                md: "6"
              }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_select, {
                    modelValue: config.statuses,
                    "onUpdate:modelValue": _cache[4] || (_cache[4] = $event => ((config.statuses) = $event)),
                    items: statuses,
                    label: "同步哪些状态",
                    multiple: "",
                    chips: ""
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              }),
              __mf_14(_component_v_col, {
                cols: "12",
                md: "3"
              }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_text_field, {
                    modelValue: config.cron,
                    "onUpdate:modelValue": _cache[5] || (_cache[5] = $event => ((config.cron) = $event)),
                    label: "多久同步一次（cron）"
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              }),
              __mf_14(_component_v_col, {
                cols: "12",
                md: "3"
              }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_text_field, {
                    modelValue: config.max_new,
                    "onUpdate:modelValue": _cache[6] || (_cache[6] = $event => ((config.max_new) = $event)),
                    modelModifiers: { number: true },
                    type: "number",
                    min: "1",
                    label: "每次最多新增几部"
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              }),
              __mf_14(_component_v_col, { cols: "12" }, {
                default: __mf_24(() => [
                  __mf_14(_component_v_textarea, {
                    modelValue: config.overrides,
                    "onUpdate:modelValue": _cache[7] || (_cache[7] = $event => ((config.overrides) = $event)),
                    rows: "3",
                    label: "手动指定（每行一个，一般不用填）",
                    placeholder: "MAL编号=TMDB编号:S季数\nMAL编号=TMDB编号:S季数:E从第几集开始\nMAL编号=movie:TMDB编号\nMAL编号=skip"
                  }, null, 8, ["modelValue"])
                ]),
                _: 1
              })
            ]),
            _: 1
          }),
          _cache[12] || (_cache[12] = __mf_12("p", { class: "text-medium-emphasis" }, "MAL 用户名在侧栏「新番订阅」页面右上角填。", -1))
        ]),
        _: 1
      }),
      __mf_14(_component_v_card_actions, null, {
        default: __mf_24(() => [
          __mf_14(_component_v_btn, {
            onClick: _cache[8] || (_cache[8] = $event => (emit('switch')))
          }, {
            default: __mf_24(() => [...(_cache[13] || (_cache[13] = [
              __mf_13("同步结果", -1)
            ]))]),
            _: 1
          }),
          __mf_14(_component_v_spacer),
          __mf_14(_component_v_btn, {
            onClick: _cache[9] || (_cache[9] = $event => (emit('close')))
          }, {
            default: __mf_24(() => [...(_cache[14] || (_cache[14] = [
              __mf_13("关闭", -1)
            ]))]),
            _: 1
          }),
          __mf_14(_component_v_btn, {
            color: "primary",
            variant: "flat",
            onClick: _cache[10] || (_cache[10] = $event => (emit('save', { ...config })))
          }, {
            default: __mf_24(() => [...(_cache[15] || (_cache[15] = [
              __mf_13("保存", -1)
            ]))]),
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

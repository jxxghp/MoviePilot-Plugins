import { _ as __mf_4, a as __mf_19, w as __mf_22, b as __mf_20, v as __mf_9, x as __mf_24, y as __mf_14, s as __mf_13, h as __mf_6, i as __mf_10, d as __mf_12, c as __mf_11, q as __mf_7, r as __mf_21 } from './_virtual_mf___mfe_internal__MalSync__mf_owner__238640906477245__loadShare__vue__loadShare__-BNV3c4y1.js';
import { m as messageOf, u as useApi } from './api-Djr7oxbQ.js';

const _hoisted_1 = { class: "text-no-wrap" };
const _hoisted_2 = ["href"];


const _sfc_main = {
  __name: 'Page',
  props: { api: { type: Object, default: () => ({}) }, pluginId: { type: String, default: 'MalSync' } },
  emits: ['action', 'switch', 'close'],
  setup(__props, { emit: __emit }) {

const props = __props;
const emit = __emit;
const http = useApi(props);
const data = __mf_4(null);
const error = __mf_4('');
__mf_19(async () => {
  try {
    data.value = await http.get('result');
  } catch (e) {
    error.value = messageOf(e);
  }
});

return (_ctx, _cache) => {
  const _component_v_card_title = __mf_22("v-card-title");
  const _component_v_card_subtitle = __mf_22("v-card-subtitle");
  const _component_v_card_item = __mf_22("v-card-item");
  const _component_v_alert = __mf_22("v-alert");
  const _component_v_table = __mf_22("v-table");
  const _component_v_card_text = __mf_22("v-card-text");
  const _component_v_spacer = __mf_22("v-spacer");
  const _component_v_btn = __mf_22("v-btn");
  const _component_v_card_actions = __mf_22("v-card-actions");
  const _component_v_card = __mf_22("v-card");

  return (__mf_20(), __mf_9(_component_v_card, null, {
    default: __mf_24(() => [
      __mf_14(_component_v_card_item, null, {
        default: __mf_24(() => [
          __mf_14(_component_v_card_title, null, {
            default: __mf_24(() => [...(_cache[2] || (_cache[2] = [
              __mf_13("MAL 同步结果", -1)
            ]))]),
            _: 1
          }),
          (data.value)
            ? (__mf_20(), __mf_9(_component_v_card_subtitle, { key: 0 }, {
                default: __mf_24(() => [
                  __mf_13(__mf_6(data.value.time ? `${data.value.time}　${data.value.message}` : '还没有运行过'), 1)
                ]),
                _: 1
              }))
            : __mf_10("", true)
        ]),
        _: 1
      }),
      __mf_14(_component_v_card_text, null, {
        default: __mf_24(() => [
          (error.value)
            ? (__mf_20(), __mf_9(_component_v_alert, {
                key: 0,
                type: "error"
              }, {
                default: __mf_24(() => [
                  __mf_13(__mf_6(error.value), 1)
                ]),
                _: 1
              }))
            : __mf_10("", true),
          (data.value?.items.length)
            ? (__mf_20(), __mf_9(_component_v_table, {
                key: 1,
                density: "comfortable",
                hover: ""
              }, {
                default: __mf_24(() => [
                  _cache[3] || (_cache[3] = __mf_12("thead", null, [
                    __mf_12("tr", null, [
                      __mf_12("th", null, "结果"),
                      __mf_12("th", null, "MAL 条目"),
                      __mf_12("th", null, "对应到"),
                      __mf_12("th", null, "说明")
                    ])
                  ], -1)),
                  __mf_12("tbody", null, [
                    (__mf_20(true), __mf_11(__mf_7, null, __mf_21(data.value.items, (x) => {
                      return (__mf_20(), __mf_11("tr", {
                        key: x.url
                      }, [
                        __mf_12("td", _hoisted_1, __mf_6(x.label), 1),
                        __mf_12("td", null, [
                          __mf_12("a", {
                            href: x.url,
                            target: "_blank",
                            rel: "noopener noreferrer"
                          }, __mf_6(x.title), 9, _hoisted_2)
                        ]),
                        __mf_12("td", null, __mf_6(x.target), 1),
                        __mf_12("td", null, __mf_6(x.reason), 1)
                      ]))
                    }), 128))
                  ])
                ]),
                _: 1
              }))
            : __mf_10("", true)
        ]),
        _: 1
      }),
      __mf_14(_component_v_card_actions, null, {
        default: __mf_24(() => [
          __mf_14(_component_v_spacer),
          __mf_14(_component_v_btn, {
            onClick: _cache[0] || (_cache[0] = $event => (emit('switch')))
          }, {
            default: __mf_24(() => [...(_cache[4] || (_cache[4] = [
              __mf_13("设置", -1)
            ]))]),
            _: 1
          }),
          __mf_14(_component_v_btn, {
            onClick: _cache[1] || (_cache[1] = $event => (emit('close')))
          }, {
            default: __mf_24(() => [...(_cache[5] || (_cache[5] = [
              __mf_13("关闭", -1)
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

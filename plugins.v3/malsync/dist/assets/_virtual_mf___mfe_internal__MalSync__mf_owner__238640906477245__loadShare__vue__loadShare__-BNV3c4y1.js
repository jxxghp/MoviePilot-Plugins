const __mfPromiseGlobalKey = "__mf_init__virtual:mf:__mfe_internal__MalSync__mf_owner__238640906477245__mf_v__runtimeInit__mf_v__.js__";
let __mfPromiseState = globalThis[__mfPromiseGlobalKey];
if (!__mfPromiseState) {
  let initResolve, initReject;
  const initPromise = new Promise((re, rj) => {
    initResolve = re;
    initReject = rj;
  });
  __mfPromiseState = globalThis[__mfPromiseGlobalKey] = {
    initPromise,
    initResolve,
    initReject,
  };
  
}
const initPromise = __mfPromiseState.initPromise;

    
const __mfCacheGlobalKey = "__mf_module_cache__";
globalThis[__mfCacheGlobalKey] ||= { share: {}, remote: {} };
globalThis[__mfCacheGlobalKey].share ||= {};
globalThis[__mfCacheGlobalKey].remote ||= {};
const __mfModuleCache = globalThis[__mfCacheGlobalKey];
const __mfTrackPendingShareLoad = (promise) => {
  const pendingShareLoads = (__mfModuleCache.pendingShareLoads ||= []);
  pendingShareLoads.push(promise);
  const cleanup = () => {
    const index = pendingShareLoads.indexOf(promise);
    if (index !== -1) pendingShareLoads.splice(index, 1);
  };
  void promise.then(cleanup, cleanup);
  return promise;
};
for (const __mfShareKey of Object.keys(__mfModuleCache.share)) {
  if (__mfShareKey.startsWith("default:")) {
    const __mfLegacyShareKey = __mfShareKey.slice("default:".length);
    if (__mfModuleCache.share[__mfLegacyShareKey] === undefined) {
      __mfModuleCache.share[__mfLegacyShareKey] = __mfModuleCache.share[__mfShareKey];
    }
  } else if (!__mfShareKey.includes(":")) {
    const __mfDefaultShareKey = "default:" + __mfShareKey;
    if (__mfModuleCache.share[__mfDefaultShareKey] === undefined) {
      __mfModuleCache.share[__mfDefaultShareKey] = __mfModuleCache.share[__mfShareKey];
    }
  }
}
          const __mfReadSharedCache = (cache, descriptor) => {
            const value = cache[descriptor.canonical];
            if (value !== undefined) return value;
            const aliases = descriptor.aliases || [];
            for (const alias of aliases) {
              if (!Object.prototype.hasOwnProperty.call(cache, alias)) continue;
              const aliasValue = cache[alias];
              if (aliasValue !== undefined) {
                cache[descriptor.canonical] = aliasValue;
                return aliasValue;
              }
            }
            return undefined;
          };
          const __mfSharedCacheListenersKey = Symbol.for("module-federation.shared-cache-listeners");
          const __mfGetSharedCacheListeners = (cache) => {
            let listeners = cache[__mfSharedCacheListenersKey];
            if (listeners === undefined) {
              listeners = Object.create(null);
              Object.defineProperty(cache, __mfSharedCacheListenersKey, {
                value: listeners,
                enumerable: false,
                configurable: false,
                writable: false
              });
            }
            return listeners;
          };
          const __mfSubscribeSharedCache = (cache, descriptor, listener) => {
            const listeners = __mfGetSharedCacheListeners(cache);
            (listeners[descriptor.canonical] ||= new Set()).add(listener);
          };
    let __mf_0;
    let __mf_1;
    let __mf_2;
    let __mf_3;
    let __mf_4;
    let __mf_5;
    let __mf_6;
    let __mf_7;
    let __mf_8;
    let __mf_9;
    let __mf_10;
    let __mf_11;
    let __mf_12;
    let __mf_13;
    let __mf_14;
    let __mf_15;
    let __mf_16;
    let __mf_17;
    let __mf_18;
    let __mf_19;
    let __mf_20;
    let __mf_21;
    let __mf_22;
    let __mf_23;
    let __mf_24;
    let __mf_25;
    const __mfApplyHostProvidedExports = (exportModule) => {
      __mf_0 = exportModule["vModelSelect"];
      __mf_1 = exportModule["vModelText"];
      __mf_2 = exportModule["withModifiers"];
      __mf_3 = exportModule["reactive"];
      __mf_4 = exportModule["ref"];
      __mf_5 = exportModule["normalizeClass"];
      __mf_6 = exportModule["toDisplayString"];
      __mf_7 = exportModule["Fragment"];
      __mf_8 = exportModule["computed"];
      __mf_9 = exportModule["createBlock"];
      __mf_10 = exportModule["createCommentVNode"];
      __mf_11 = exportModule["createElementBlock"];
      __mf_12 = exportModule["createElementVNode"];
      __mf_13 = exportModule["createTextVNode"];
      __mf_14 = exportModule["createVNode"];
      __mf_15 = exportModule["inject"];
      __mf_16 = exportModule["onActivated"];
      __mf_17 = exportModule["onBeforeUnmount"];
      __mf_18 = exportModule["onDeactivated"];
      __mf_19 = exportModule["onMounted"];
      __mf_20 = exportModule["openBlock"];
      __mf_21 = exportModule["renderList"];
      __mf_22 = exportModule["resolveComponent"];
      __mf_23 = exportModule["watch"];
      __mf_24 = exportModule["withCtx"];
      __mf_25 = exportModule["withDirectives"];
      exportModule.default ?? exportModule;
    };
    let exportModule = __mfReadSharedCache(__mfModuleCache.share, {"canonical":"default:vue@3.5.48","aliases":["vue@3.5.48"]});
    if (exportModule === undefined) {
      __mfSubscribeSharedCache(__mfModuleCache.share, {"canonical":"default:vue@3.5.48"}, (mod) => {
        exportModule = mod;
        __mfPromiseState.missingShares?.delete("vue");
        __mfApplyHostProvidedExports(mod);
      });
      __mfTrackPendingShareLoad(initPromise.then(() => {
        exportModule = __mfReadSharedCache(__mfModuleCache.share, {"canonical":"default:vue@3.5.48","aliases":["vue@3.5.48"]});
        // A share init() left to its dynamic import is normally bridged before that import runs;
        // bridge it here when this wrapper is reached another way.
        if (exportModule === undefined && typeof __mfPromiseState.loadLazyShares === "function") {
          return __mfPromiseState.loadLazyShares(["vue"]).then(() => {
            exportModule = __mfReadSharedCache(__mfModuleCache.share, {"canonical":"default:vue@3.5.48","aliases":["vue@3.5.48"]});
          });
        }
      }).then(() => {
        if (exportModule === undefined) {
          // get() can miss this rejection, since a settled load leaves pendingShareLoads. Keep the name for it.
          (__mfPromiseState.missingShares ||= new Set()).add("vue");
          throw new Error("[Module Federation] Shared module vue was imported before federation bootstrap finished.");
        }
        __mfApplyHostProvidedExports(exportModule);
      }));
    } else {
      __mfApplyHostProvidedExports(exportModule);
    }

export { __mf_4 as _, __mf_19 as a, __mf_20 as b, __mf_11 as c, __mf_12 as d, __mf_2 as e, __mf_25 as f, __mf_1 as g, __mf_6 as h, __mf_10 as i, __mf_15 as j, __mf_3 as k, __mf_23 as l, __mf_8 as m, __mf_16 as n, __mf_18 as o, __mf_17 as p, __mf_7 as q, __mf_21 as r, __mf_13 as s, __mf_0 as t, __mf_5 as u, __mf_9 as v, __mf_22 as w, __mf_24 as x, __mf_14 as y };

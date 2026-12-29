import './remoteEntry.js';
import './vite-preload-helper-BelkbqnE.js';
import './helpers-B8OXdoER.js';

// A consume-only share has no local module: its entry is the same shape for every key, so one helper builds it instead of a literal per key
    const __mfHostOnly = (name) => async () => {
      throw new Error(`[Module Federation] Shared module '${name}' must be provided by host`);
    };
    // Replaced by the lazy consume-only share plugin with the keys that only a dynamic
    // import() reaches, so init() leaves them to that import; an unreplaced string matches no key.
    const __mfLazyShares = "__MF_LAZY_CONSUME_ONLY_SHARES__";
    const __mfIsLazyShare = (name) => Array.isArray(__mfLazyShares) && __mfLazyShares.includes(name);
    const __mfConsumeOnly = (name, version, scope, materialize, shareConfig) => ({
      name,
      version,
      scope: [scope],
      loaded: false,
      materialize: !__mfIsLazyShare(name),
      lazy: __mfIsLazyShare(name),
      eager: shareConfig.eager,
      from: "MalSync",
      canLiveRebind: true,
      get: __mfHostOnly(name),
      shareConfig: { ...shareConfig, import: false },
    });
      const usedShared = {
      
          "vue": __mfConsumeOnly("vue", "3.5.48", "default", true, {singleton: false, requiredVersion: false, strictVersion: false, eager: false,  })
    };
      const usedRemotes = [];
      // Ordered here, not in hostInit: this module is generated after the build has resolved
      // every share, alias-only ones included (#1630).
      const shareBatches = [["vue"]];

export { shareBatches, usedRemotes, usedShared };

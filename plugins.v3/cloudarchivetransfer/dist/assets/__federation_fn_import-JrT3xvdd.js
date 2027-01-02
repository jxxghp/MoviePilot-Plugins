(function () {
	'use strict';

	try{if(typeof document != 'undefined'){var elementStyle = document.createElement('style');elementStyle.id = 'cloudarchivetransfer-style';elementStyle.appendChild(document.createTextNode(".cat-config .cat-config__card {\n    background: transparent;\n}\n.cat-config .cat-config__toolbar {\n    position: sticky;\n    top: 0;\n    z-index: 2;\n    background: rgb(var(--v-theme-surface));\n}\n.cat-config .cat-config__body {\n    max-height: 70vh;\n    overflow-y: auto;\n}\n.cat-config .cat-section {\n    margin-bottom: 20px;\n}\n.cat-config .cat-section .cat-section__title {\n      font-size: 0.95rem;\n      font-weight: 600;\n      margin-bottom: 8px;\n      opacity: 0.9;\n}\n.cat-config .cat-hint {\n    font-size: 0.78rem;\n    line-height: 1.5;\n    opacity: 0.7;\n    margin: 6px 0 0;\n}\n.cat-config .cat-hint--list {\n    padding-left: 18px;\n    list-style: disc;\n}\n.cat-config .cat-hint--list li {\n      margin-bottom: 3px;\n}\n.cat-config .cat-hint--list code {\n      padding: 0 4px;\n      border-radius: 3px;\n      font-size: 0.74rem;\n      background: rgba(var(--v-border-color), 0.35);\n      white-space: nowrap;\n}\n.cat-config .cat-schedules {\n    margin-top: 8px;\n    display: flex;\n    flex-direction: column;\n    gap: 4px;\n}\n.cat-config .cat-schedules .cat-schedules__row {\n      display: flex;\n      align-items: center;\n      gap: 8px;\n      font-size: 0.8rem;\n}\n.cat-config .cat-schedules .cat-schedules__expr {\n      font-family: ui-monospace, Menlo, monospace;\n      opacity: 0.9;\n}\n.cat-config .cat-schedules .cat-schedules__label {\n      opacity: 0.65;\n}\n.cat-config .cat-schedules .cat-schedules__error {\n      color: rgb(var(--v-theme-error));\n}\n.cat-config .cat-schedules .cat-schedules__empty {\n      font-size: 0.8rem;\n      opacity: 0.6;\n}\n.cat-config .cat-tmdb {\n    max-width: 560px;\n}\n.cat-config .cat-config__actions {\n    position: sticky;\n    bottom: 0;\n    background: rgb(var(--v-theme-surface));\n}\n\n.cat-page {\n  display: flex;\n  flex-direction: column;\n  min-height: 100%;\n  color: rgb(var(--v-theme-on-surface));\n}\n.cat-page .cat-page__toolbar {\n    position: sticky;\n    top: 0;\n    z-index: 5;\n    background: rgb(var(--v-theme-surface));\n}\n.cat-page .cat-page__title {\n    font-size: 1.05rem;\n    font-weight: 600;\n}\n.cat-page .cat-page__tabs {\n    background: rgb(var(--v-theme-surface));\n}\n.cat-page .cat-page__body {\n    padding: 16px;\n    display: flex;\n    flex-direction: column;\n    gap: 4px;\n}\n.cat-queue {\n  display: flex;\n  flex-direction: column;\n  gap: 10px;\n}\n.cat-queue .cat-queue__overall {\n    padding: 10px 12px;\n}\n.cat-queue .cat-queue__overall-head {\n    display: flex;\n    align-items: center;\n    gap: 10px;\n    flex-wrap: nowrap;\n}\n.cat-queue .cat-queue__overall-title {\n    font-weight: 600;\n    font-size: 0.9rem;\n}\n.cat-queue .cat-queue__overall-count {\n    font-size: 0.78rem;\n    opacity: 0.7;\n    white-space: nowrap;\n}\n.cat-queue .cat-queue__overall-percent {\n    font-size: 0.8rem;\n    color: rgb(var(--v-theme-primary));\n    white-space: nowrap;\n}\n.cat-queue .cat-queue__overall-live {\n    flex: 1 1 auto;\n    min-width: 0;\n    font-size: 0.75rem;\n    opacity: 0.7;\n    overflow: hidden;\n    text-overflow: ellipsis;\n    white-space: nowrap;\n}\n.cat-queue .cat-queue__list {\n    display: flex;\n    flex-direction: column;\n    gap: 10px;\n}\n.cat-queue .cat-queue__card {\n    display: flex;\n    align-items: stretch;\n    overflow: hidden;\n\n    /* 正在处理的那一卡片描边高亮，一眼能看出进度停在哪 */\n}\n.cat-queue .cat-queue__card.cat-queue__card--active {\n      border-color: rgb(var(--v-theme-primary));\n}\n.cat-queue .cat-queue__cover {\n    flex: 0 0 96px;\n    display: flex;\n    flex-direction: column;\n    align-items: center;\n    justify-content: center;\n    gap: 6px;\n    background: linear-gradient(160deg, rgba(var(--v-theme-primary), 0.35), rgba(var(--v-theme-primary), 0.06));\n}\n.cat-queue .cat-queue__cover .cat-queue__cover-badge {\n      display: inline-flex;\n      align-items: center;\n      color: rgb(var(--v-theme-primary));\n}\n.cat-queue .cat-queue__cover-percent {\n    font-size: 0.75rem;\n    font-weight: 600;\n}\n.cat-queue .cat-queue__panel {\n    flex: 1 1 auto;\n    min-width: 0;\n    display: flex;\n    flex-direction: column;\n}\n.cat-queue .cat-queue__head {\n    display: flex;\n    align-items: center;\n    gap: 8px;\n    padding: 8px 12px;\n    cursor: pointer;\n}\n.cat-queue .cat-queue__titles {\n    min-width: 0;\n}\n.cat-queue .cat-queue__title {\n    font-weight: 600;\n    font-size: 0.9rem;\n    overflow: hidden;\n    text-overflow: ellipsis;\n    white-space: nowrap;\n}\n.cat-queue .cat-queue__sub {\n    font-size: 0.75rem;\n    opacity: 0.65;\n    overflow: hidden;\n    text-overflow: ellipsis;\n    white-space: nowrap;\n}\n.cat-queue .cat-queue__rows {\n    display: flex;\n    flex-direction: column;\n    gap: 4px;\n    padding: 4px 12px 10px;\n    border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));\n}\n.cat-queue .cat-queue__row {\n    display: grid;\n    grid-template-columns: minmax(0, 2.4fr) 90px 68px 120px;\n    align-items: center;\n    gap: 8px;\n    font-size: 0.78rem;\n    white-space: nowrap;\n\n    /* 正在预检/上传的那一行轻微底色，配合转圈图标说明「在动」 */\n}\n.cat-queue .cat-queue__row.cat-queue__row--active {\n      background: rgba(var(--v-theme-primary), 0.08);\n      border-radius: 4px;\n}\n.cat-queue .cat-queue__row--head {\n    font-size: 0.72rem;\n    opacity: 0.55;\n    background: transparent;\n}\n.cat-queue .cat-queue__name {\n    min-width: 0;\n    display: flex;\n    flex-direction: column;\n    gap: 1px;\n}\n.cat-queue .cat-queue__name .cat-queue__filename {\n      overflow: hidden;\n      text-overflow: ellipsis;\n}\n.cat-queue .cat-queue__name .cat-queue__reason {\n      font-size: 0.7rem;\n      opacity: 0.6;\n      overflow: hidden;\n      text-overflow: ellipsis;\n}\n.cat-queue .cat-queue__size {\n    opacity: 0.75;\n}\n.cat-queue .cat-queue__state {\n    display: inline-flex;\n    align-items: center;\n}\n.cat-queue .cat-queue__state--ok {\n    color: rgb(var(--v-theme-success));\n}\n.cat-queue .cat-queue__state--held {\n    color: rgb(var(--v-theme-warning));\n}\n.cat-queue .cat-queue__state--fail {\n    color: rgb(var(--v-theme-error));\n}\n.cat-queue .cat-queue__state--precheck {\n    color: rgb(var(--v-theme-info));\n}\n.cat-queue .cat-queue__state--upload {\n    color: rgb(var(--v-theme-primary));\n}\n.cat-queue .cat-queue__bar {\n    position: relative;\n    display: block;\n    height: 6px;\n    border-radius: 3px;\n    background: rgba(var(--v-border-color), 0.45);\n    overflow: hidden;\n}\n.cat-queue .cat-queue__bar-fill {\n    position: absolute;\n    top: 0;\n    bottom: 0;\n    left: 0;\n    width: 0;\n    border-radius: 3px;\n    background: rgba(var(--v-border-color), 0.6);\n}\n.cat-queue .cat-queue__bar-fill--upload {\n    width: 45%;\n    background: rgb(var(--v-theme-primary));\n    animation: cat-queue-sweep 1.4s ease-in-out infinite;\n}\n.cat-queue .cat-queue__bar-fill--precheck {\n    width: 45%;\n    background: rgb(var(--v-theme-info));\n    animation: cat-queue-sweep 1.4s ease-in-out infinite;\n}\n.cat-queue .cat-queue__bar-fill--ok {\n    width: 100%;\n    background: rgb(var(--v-theme-success));\n}\n.cat-queue .cat-queue__bar-fill--held {\n    width: 100%;\n    background: rgb(var(--v-theme-warning));\n}\n.cat-queue .cat-queue__bar-fill--fail {\n    width: 100%;\n    background: rgb(var(--v-theme-error));\n}\n@media (max-width: 640px) {\n.cat-queue .cat-queue__card {\n      flex-direction: column;\n}\n.cat-queue .cat-queue__cover {\n      flex: 0 0 54px;\n      flex-direction: row;\n      gap: 8px;\n}\n.cat-queue .cat-queue__row {\n      grid-template-columns: minmax(0, 1.8fr) 70px 62px;\n}\n.cat-queue .cat-queue__row > :last-child {\n      display: none;\n}\n}\n.cat-task {\n  padding: 12px 14px;\n}\n.cat-task .cat-task__head {\n    display: flex;\n    align-items: center;\n    gap: 6px;\n}\n.cat-task .cat-task__label {\n    font-weight: 600;\n}\n.cat-task .cat-task__counters {\n    font-size: 0.8rem;\n    opacity: 0.75;\n}\n.cat-task .cat-task__live {\n    display: flex;\n    align-items: center;\n    gap: 6px;\n    margin-top: 8px;\n    padding: 6px 10px;\n    border-radius: 6px;\n    background: rgba(var(--v-theme-primary), 0.08);\n    font-size: 0.78rem;\n    min-width: 0;\n}\n.cat-task .cat-task__live .cat-task__live-icon {\n      color: rgb(var(--v-theme-primary));\n      flex: 0 0 auto;\n}\n.cat-task .cat-task__live .cat-task__live-text {\n      flex: 1 1 auto;\n      min-width: 0;\n      overflow: hidden;\n      text-overflow: ellipsis;\n      white-space: nowrap;\n}\n.cat-task .cat-task__live .cat-task__live-timer {\n      flex: 0 0 auto;\n      font-variant-numeric: tabular-nums;\n}\n.cat-task .cat-task__live .cat-task__live-step {\n      flex: 0 0 auto;\n      font-size: 0.72rem;\n      opacity: 0.65;\n      font-variant-numeric: tabular-nums;\n}\n.cat-task .cat-task__foot {\n    display: flex;\n    gap: 12px;\n    margin-top: 6px;\n    font-size: 0.78rem;\n    opacity: 0.7;\n    flex-wrap: wrap;\n}\n.cat-task .cat-task__foot .cat-task__note {\n      color: rgb(var(--v-theme-warning));\n}\n.cat-overview .cat-overview__cards {\n    display: grid;\n    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));\n    gap: 12px;\n    margin-bottom: 12px;\n}\n.cat-overview .cat-metric {\n    padding: 14px 16px;\n}\n.cat-overview .cat-metric .cat-metric__value {\n      font-size: 1.6rem;\n      font-weight: 600;\n      line-height: 1.2;\n}\n.cat-overview .cat-metric .cat-metric__label {\n      font-size: 0.78rem;\n      opacity: 0.65;\n      margin-top: 2px;\n}\n.cat-block {\n  padding: 12px 14px;\n}\n.cat-block .cat-block__head {\n    display: flex;\n    align-items: center;\n    gap: 8px;\n    margin-bottom: 10px;\n}\n.cat-block .cat-block__title {\n    font-weight: 600;\n    font-size: 0.92rem;\n}\n.cat-block .cat-block__hint {\n    font-size: 0.75rem;\n    opacity: 0.6;\n}\n.cat-block .cat-block__note {\n    font-size: 0.75rem;\n    line-height: 1.5;\n    opacity: 0.65;\n    margin: 0;\n}\n.cat-block .cat-block__lines {\n    display: flex;\n    flex-direction: column;\n    gap: 6px;\n}\n.cat-block .cat-line {\n    display: flex;\n    gap: 12px;\n    font-size: 0.82rem;\n}\n.cat-block .cat-line .cat-line__key {\n      width: 84px;\n      flex: none;\n      opacity: 0.6;\n}\n.cat-block .cat-line.cat-line--error {\n      color: rgb(var(--v-theme-error));\n}\n.cat-table {\n  font-size: 0.82rem;\n  overflow-x: auto;\n}\n.cat-table .cat-table__mono {\n    font-family: ui-monospace, Menlo, monospace;\n    white-space: nowrap;\n}\n.cat-table .cat-table__muted {\n    opacity: 0.6;\n}\n.cat-table .cat-table__mtime {\n    margin-left: 8px;\n    font-size: 0.75rem;\n    opacity: 0.5;\n}\n.cat-table .cat-table__error {\n    color: rgb(var(--v-theme-error));\n}\n.cat-table .cat-table__next {\n    white-space: nowrap;\n    opacity: 0.8;\n}\n.cat-table .cat-table__empty {\n    text-align: center;\n    opacity: 0.6;\n    padding: 12px 0;\n}\n\n/* 表格：长文本不换行，窄屏横向滚动而不是把列挤变形 */\n/* 作用域改用 cat- 前缀命名自带隔离，不再依赖 Vue scoped 属性，\n   避免宿主联邦加载链路未注入 data-v 时整页样式失效 */\n.cat-table table {\n  min-width: 100%;\n}\n.cat-table th,\n.cat-table td {\n  white-space: nowrap;\n}\n.cat-rapid .cat-rapid__title {\n    font-weight: 600;\n    font-size: 0.88rem;\n    margin-bottom: 4px;\n}\n.cat-rapid .cat-rapid__body {\n    font-size: 0.8rem;\n    line-height: 1.5;\n    opacity: 0.85;\n}\n.cat-confirm .cat-confirm__title {\n    font-weight: 600;\n    font-size: 0.88rem;\n    margin-bottom: 4px;\n}\n.cat-confirm .cat-confirm__body {\n    font-size: 0.8rem;\n    line-height: 1.5;\n}\n.cat-confirm .cat-confirm__actions {\n    display: flex;\n    flex-wrap: wrap;\n    gap: 8px;\n    margin-top: 8px;\n}\n.cat-pending {\n  display: flex;\n  flex-direction: column;\n  gap: 10px;\n}\n.cat-pending .cat-pending__toolbar {\n    display: flex;\n    align-items: center;\n    justify-content: space-between;\n    gap: 8px;\n    flex-wrap: nowrap;\n}\n.cat-pending .cat-pending__summary {\n    font-size: 0.82rem;\n    opacity: 0.7;\n    min-width: 0;\n    overflow: hidden;\n    text-overflow: ellipsis;\n    white-space: nowrap;\n}\n.cat-pending .cat-pending__card {\n    overflow: hidden;\n}\n.cat-pending .cat-pending__head {\n    display: flex;\n    align-items: center;\n    gap: 6px;\n    padding: 10px 12px;\n    cursor: pointer;\n}\n.cat-pending .cat-pending__head:hover {\n      background: rgba(var(--v-theme-primary), 0.04);\n}\n.cat-pending .cat-pending__chevron {\n    opacity: 0.7;\n}\n.cat-pending .cat-pending__title {\n    font-weight: 600;\n    font-size: 0.9rem;\n    min-width: 0;\n    overflow: hidden;\n    text-overflow: ellipsis;\n    white-space: nowrap;\n}\n.cat-pending .cat-pending__tmdb {\n    font-size: 0.74rem;\n    opacity: 0.55;\n    flex: 0 0 auto;\n}\n.cat-pending .cat-pending__meta,\n  .cat-pending .cat-pending__time {\n    font-size: 0.75rem;\n    opacity: 0.65;\n    white-space: nowrap;\n    flex: 0 0 auto;\n}\n\n/* 操作按钮固定靠右、不换行；由自身撑开剩余空间 */\n.cat-pending .cat-pending__actions {\n    display: flex;\n    align-items: center;\n    gap: 4px;\n    margin-left: auto;\n    flex: 0 0 auto;\n    white-space: nowrap;\n}\n.cat-pending .cat-pending__body {\n    padding: 4px 12px 10px;\n    display: flex;\n    flex-direction: column;\n    gap: 6px;\n}\n.cat-pending .cat-pending__entry {\n    border-left: 2px solid rgba(var(--v-theme-primary), 0.25);\n    padding-left: 10px;\n}\n.cat-pending .cat-pending__entry .cat-pending__entry-head {\n      display: flex;\n      align-items: center;\n      gap: 6px;\n      padding: 4px 0;\n      cursor: pointer;\n      flex-wrap: nowrap;\n      min-width: 0;\n}\n.cat-pending .cat-pending__entry .cat-pending__entry-head .cat-pending__entry-title {\n        font-size: 0.85rem;\n        font-weight: 600;\n}\n.cat-pending .cat-pending__entry .cat-pending__table {\n      margin-bottom: 8px;\n}\n.cat-pending .cat-pending__col-ep {\n    width: 64px;\n}\n.cat-pending .cat-pending__col-size {\n    width: 90px;\n}\n.cat-pending .cat-pending__col-time {\n    width: 160px;\n}\n.cat-pending .cat-pending__col-action {\n    width: 230px;\n}\n.cat-pending .cat-pending__file {\n    display: flex;\n    flex-direction: column;\n    gap: 2px;\n}\n.cat-pending .cat-pending__file .cat-pending__filename {\n      word-break: break-all;\n}\n.cat-pending .cat-pending__file .cat-pending__reason {\n      font-size: 0.72rem;\n      opacity: 0.55;\n}\n.cat-manual {\n  display: flex;\n  flex-direction: column;\n  gap: 12px;\n}\n.cat-manual .cat-manual__bar {\n    display: flex;\n    align-items: center;\n    gap: 4px;\n}\n.cat-manual .cat-manual__crumbs {\n    display: flex;\n    align-items: center;\n    flex-wrap: wrap;\n    gap: 2px;\n}\n.cat-manual .cat-manual__crumbs .cat-manual__crumb {\n      text-transform: none;\n      min-width: 0;\n}\n.cat-manual .cat-manual__table .cat-manual__col-check {\n      width: 44px;\n}\n.cat-manual .cat-manual__table .cat-manual__col-action {\n      width: 300px;\n      white-space: nowrap;\n}\n.cat-manual .cat-manual__table .cat-manual__actions {\n      white-space: nowrap;\n      text-align: right\n}\n.cat-manual .cat-manual__table .cat-manual__row--blocked {\n      opacity: 0.55;\n}\n.cat-manual .cat-manual__table .cat-manual__name {\n      display: flex;\n      align-items: center;\n}\n.cat-manual .cat-manual__table .cat-manual__link {\n      background: none;\n      border: none;\n      padding: 0;\n      font: inherit;\n      color: rgb(var(--v-theme-primary));\n      cursor: pointer;\n      text-align: left;\n      word-break: break-all;\n}\n.cat-manual .cat-manual__table .cat-manual__link:hover {\n        text-decoration: underline;\n}\n.cat-manual .cat-manual__table .cat-manual__info {\n      font-size: 0.78rem;\n}\n.cat-manual .cat-manual__selection {\n    display: flex;\n    flex-wrap: wrap;\n    align-items: center;\n    gap: 4px;\n    font-size: 0.8rem;\n    margin-top: 8px;\n}\n.cat-manual .cat-manual__hint {\n    font-size: 0.75rem;\n    opacity: 0.6;\n    margin: 8px 0 0;\n}\n.cat-logs {\n  display: flex;\n  flex-direction: column;\n  gap: 12px;\n}\n.cat-logs .cat-logs__bar {\n    display: flex;\n    align-items: center;\n    gap: 8px;\n}\n.cat-logs .cat-logs__search {\n    max-width: 320px;\n}\n.cat-logs .cat-logs__pager {\n    display: flex;\n    align-items: center;\n    flex-wrap: nowrap;\n    gap: 4px;\n    padding: 6px 10px;\n    border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));\n}\n.cat-logs .cat-logs__total {\n    font-size: 0.78rem;\n    opacity: 0.7;\n    white-space: nowrap;\n}\n.cat-logs .cat-logs__detail {\n    word-break: break-all;\n}\n.cat-logs .cat-logs__count {\n    margin-left: 4px;\n    opacity: 0.6;\n}\n\n/* 窄屏（手机/竖屏平板）：整体改为纵向堆叠，表格交给横向滚动 */\n@media (max-width: 960px) {\n.cat-page .cat-page__body {\n    padding: 10px;\n}\n.cat-page .cat-page__title {\n    font-size: 0.95rem;\n}\n.cat-overview .cat-overview__cards {\n    grid-template-columns: repeat(2, minmax(0, 1fr));\n    gap: 8px;\n}\n.cat-task .cat-task__head,\n  .cat-block .cat-block__head,\n  .cat-manual .cat-manual__bar,\n  .cat-pending .cat-pending__head {\n    flex-wrap: wrap;\n    row-gap: 6px;\n}\n.cat-block .cat-block__head .cat-block__title {\n    flex: 1 1 100%;\n}\n.cat-manual .cat-manual__crumbs {\n    flex-wrap: nowrap;\n    overflow-x: auto;\n    max-width: 100%;\n}\n.cat-logs .cat-logs__search {\n    max-width: none;\n}\n}\n@media (max-width: 640px) {\n.cat-pending .cat-pending__meta,\n  .cat-pending .cat-pending__time {\n    display: none;\n}\n.cat-overview .cat-overview__cards {\n    grid-template-columns: repeat(2, minmax(0, 1fr));\n}\n.cat-overview .cat-metric {\n    padding: 10px 12px;\n}\n.cat-overview .cat-metric .cat-metric__value {\n    font-size: 1.3rem;\n}\n}\n\n/* 转圈与进度条扫动：全部以 cat- 前缀命名，避免和主程序动画重名 */\n.cat-spin {\n  animation: cat-spin 1s linear infinite;\n}\n@keyframes cat-spin {\nfrom {\n    transform: rotate(0deg);\n}\nto {\n    transform: rotate(360deg);\n}\n}\n@keyframes cat-queue-sweep {\n0% {\n    transform: translateX(-100%);\n}\n100% {\n    transform: translateX(240%);\n}\n}"));document.head.appendChild(elementStyle);}}catch(e){console.error('vite-plugin-css-injected-by-js', e);}

})();
const buildIdentifier = "[0-9A-Za-z-]+";
const build = `(?:\\+(${buildIdentifier}(?:\\.${buildIdentifier})*))`;
const numericIdentifier = "0|[1-9]\\d*";
const numericIdentifierLoose = "[0-9]+";
const nonNumericIdentifier = "\\d*[a-zA-Z-][a-zA-Z0-9-]*";
const preReleaseIdentifierLoose = `(?:${numericIdentifierLoose}|${nonNumericIdentifier})`;
const preReleaseLoose = `(?:-?(${preReleaseIdentifierLoose}(?:\\.${preReleaseIdentifierLoose})*))`;
const preReleaseIdentifier = `(?:${numericIdentifier}|${nonNumericIdentifier})`;
const preRelease = `(?:-(${preReleaseIdentifier}(?:\\.${preReleaseIdentifier})*))`;
const xRangeIdentifier = `${numericIdentifier}|x|X|\\*`;
const xRangePlain = `[v=\\s]*(${xRangeIdentifier})(?:\\.(${xRangeIdentifier})(?:\\.(${xRangeIdentifier})(?:${preRelease})?${build}?)?)?`;
const hyphenRange = `^\\s*(${xRangePlain})\\s+-\\s+(${xRangePlain})\\s*$`;
const mainVersionLoose = `(${numericIdentifierLoose})\\.(${numericIdentifierLoose})\\.(${numericIdentifierLoose})`;
const loosePlain = `[v=\\s]*${mainVersionLoose}${preReleaseLoose}?${build}?`;
const gtlt = "((?:<|>)?=?)";
const comparatorTrim = `(\\s*)${gtlt}\\s*(${loosePlain}|${xRangePlain})`;
const loneTilde = "(?:~>?)";
const tildeTrim = `(\\s*)${loneTilde}\\s+`;
const loneCaret = "(?:\\^)";
const caretTrim = `(\\s*)${loneCaret}\\s+`;
const star = "(<|>)?=?\\s*\\*";
const caret = `^${loneCaret}${xRangePlain}$`;
const mainVersion = `(${numericIdentifier})\\.(${numericIdentifier})\\.(${numericIdentifier})`;
const fullPlain = `v?${mainVersion}${preRelease}?${build}?`;
const tilde = `^${loneTilde}${xRangePlain}$`;
const xRange = `^${gtlt}\\s*${xRangePlain}$`;
const comparator = `^${gtlt}\\s*(${fullPlain})$|^$`;
const gte0 = "^\\s*>=\\s*0.0.0\\s*$";
function parseRegex(source) {
  return new RegExp(source);
}
function isXVersion(version) {
  return !version || version.toLowerCase() === "x" || version === "*";
}
function pipe(...fns) {
  return (x) => {
    return fns.reduce((v, f) => f(v), x);
  };
}
function extractComparator(comparatorString) {
  return comparatorString.match(parseRegex(comparator));
}
function combineVersion(major, minor, patch, preRelease2) {
  const mainVersion2 = `${major}.${minor}.${patch}`;
  if (preRelease2) {
    return `${mainVersion2}-${preRelease2}`;
  }
  return mainVersion2;
}
function parseHyphen(range) {
  return range.replace(
    parseRegex(hyphenRange),
    (_range, from, fromMajor, fromMinor, fromPatch, _fromPreRelease, _fromBuild, to, toMajor, toMinor, toPatch, toPreRelease) => {
      if (isXVersion(fromMajor)) {
        from = "";
      } else if (isXVersion(fromMinor)) {
        from = `>=${fromMajor}.0.0`;
      } else if (isXVersion(fromPatch)) {
        from = `>=${fromMajor}.${fromMinor}.0`;
      } else {
        from = `>=${from}`;
      }
      if (isXVersion(toMajor)) {
        to = "";
      } else if (isXVersion(toMinor)) {
        to = `<${+toMajor + 1}.0.0-0`;
      } else if (isXVersion(toPatch)) {
        to = `<${toMajor}.${+toMinor + 1}.0-0`;
      } else if (toPreRelease) {
        to = `<=${toMajor}.${toMinor}.${toPatch}-${toPreRelease}`;
      } else {
        to = `<=${to}`;
      }
      return `${from} ${to}`.trim();
    }
  );
}
function parseComparatorTrim(range) {
  return range.replace(parseRegex(comparatorTrim), "$1$2$3");
}
function parseTildeTrim(range) {
  return range.replace(parseRegex(tildeTrim), "$1~");
}
function parseCaretTrim(range) {
  return range.replace(parseRegex(caretTrim), "$1^");
}
function parseCarets(range) {
  return range.trim().split(/\s+/).map((rangeVersion) => {
    return rangeVersion.replace(
      parseRegex(caret),
      (_, major, minor, patch, preRelease2) => {
        if (isXVersion(major)) {
          return "";
        } else if (isXVersion(minor)) {
          return `>=${major}.0.0 <${+major + 1}.0.0-0`;
        } else if (isXVersion(patch)) {
          if (major === "0") {
            return `>=${major}.${minor}.0 <${major}.${+minor + 1}.0-0`;
          } else {
            return `>=${major}.${minor}.0 <${+major + 1}.0.0-0`;
          }
        } else if (preRelease2) {
          if (major === "0") {
            if (minor === "0") {
              return `>=${major}.${minor}.${patch}-${preRelease2} <${major}.${minor}.${+patch + 1}-0`;
            } else {
              return `>=${major}.${minor}.${patch}-${preRelease2} <${major}.${+minor + 1}.0-0`;
            }
          } else {
            return `>=${major}.${minor}.${patch}-${preRelease2} <${+major + 1}.0.0-0`;
          }
        } else {
          if (major === "0") {
            if (minor === "0") {
              return `>=${major}.${minor}.${patch} <${major}.${minor}.${+patch + 1}-0`;
            } else {
              return `>=${major}.${minor}.${patch} <${major}.${+minor + 1}.0-0`;
            }
          }
          return `>=${major}.${minor}.${patch} <${+major + 1}.0.0-0`;
        }
      }
    );
  }).join(" ");
}
function parseTildes(range) {
  return range.trim().split(/\s+/).map((rangeVersion) => {
    return rangeVersion.replace(
      parseRegex(tilde),
      (_, major, minor, patch, preRelease2) => {
        if (isXVersion(major)) {
          return "";
        } else if (isXVersion(minor)) {
          return `>=${major}.0.0 <${+major + 1}.0.0-0`;
        } else if (isXVersion(patch)) {
          return `>=${major}.${minor}.0 <${major}.${+minor + 1}.0-0`;
        } else if (preRelease2) {
          return `>=${major}.${minor}.${patch}-${preRelease2} <${major}.${+minor + 1}.0-0`;
        }
        return `>=${major}.${minor}.${patch} <${major}.${+minor + 1}.0-0`;
      }
    );
  }).join(" ");
}
function parseXRanges(range) {
  return range.split(/\s+/).map((rangeVersion) => {
    return rangeVersion.trim().replace(
      parseRegex(xRange),
      (ret, gtlt2, major, minor, patch, preRelease2) => {
        const isXMajor = isXVersion(major);
        const isXMinor = isXMajor || isXVersion(minor);
        const isXPatch = isXMinor || isXVersion(patch);
        if (gtlt2 === "=" && isXPatch) {
          gtlt2 = "";
        }
        preRelease2 = "";
        if (isXMajor) {
          if (gtlt2 === ">" || gtlt2 === "<") {
            return "<0.0.0-0";
          } else {
            return "*";
          }
        } else if (gtlt2 && isXPatch) {
          if (isXMinor) {
            minor = 0;
          }
          patch = 0;
          if (gtlt2 === ">") {
            gtlt2 = ">=";
            if (isXMinor) {
              major = +major + 1;
              minor = 0;
              patch = 0;
            } else {
              minor = +minor + 1;
              patch = 0;
            }
          } else if (gtlt2 === "<=") {
            gtlt2 = "<";
            if (isXMinor) {
              major = +major + 1;
            } else {
              minor = +minor + 1;
            }
          }
          if (gtlt2 === "<") {
            preRelease2 = "-0";
          }
          return `${gtlt2 + major}.${minor}.${patch}${preRelease2}`;
        } else if (isXMinor) {
          return `>=${major}.0.0${preRelease2} <${+major + 1}.0.0-0`;
        } else if (isXPatch) {
          return `>=${major}.${minor}.0${preRelease2} <${major}.${+minor + 1}.0-0`;
        }
        return ret;
      }
    );
  }).join(" ");
}
function parseStar(range) {
  return range.trim().replace(parseRegex(star), "");
}
function parseGTE0(comparatorString) {
  return comparatorString.trim().replace(parseRegex(gte0), "");
}
function compareAtom(rangeAtom, versionAtom) {
  rangeAtom = +rangeAtom || rangeAtom;
  versionAtom = +versionAtom || versionAtom;
  if (rangeAtom > versionAtom) {
    return 1;
  }
  if (rangeAtom === versionAtom) {
    return 0;
  }
  return -1;
}
function comparePreRelease(rangeAtom, versionAtom) {
  const { preRelease: rangePreRelease } = rangeAtom;
  const { preRelease: versionPreRelease } = versionAtom;
  if (rangePreRelease === void 0 && !!versionPreRelease) {
    return 1;
  }
  if (!!rangePreRelease && versionPreRelease === void 0) {
    return -1;
  }
  if (rangePreRelease === void 0 && versionPreRelease === void 0) {
    return 0;
  }
  for (let i = 0, n = rangePreRelease.length; i <= n; i++) {
    const rangeElement = rangePreRelease[i];
    const versionElement = versionPreRelease[i];
    if (rangeElement === versionElement) {
      continue;
    }
    if (rangeElement === void 0 && versionElement === void 0) {
      return 0;
    }
    if (!rangeElement) {
      return 1;
    }
    if (!versionElement) {
      return -1;
    }
    return compareAtom(rangeElement, versionElement);
  }
  return 0;
}
function compareVersion(rangeAtom, versionAtom) {
  return compareAtom(rangeAtom.major, versionAtom.major) || compareAtom(rangeAtom.minor, versionAtom.minor) || compareAtom(rangeAtom.patch, versionAtom.patch) || comparePreRelease(rangeAtom, versionAtom);
}
function eq(rangeAtom, versionAtom) {
  return rangeAtom.version === versionAtom.version;
}
function compare(rangeAtom, versionAtom) {
  switch (rangeAtom.operator) {
    case "":
    case "=":
      return eq(rangeAtom, versionAtom);
    case ">":
      return compareVersion(rangeAtom, versionAtom) < 0;
    case ">=":
      return eq(rangeAtom, versionAtom) || compareVersion(rangeAtom, versionAtom) < 0;
    case "<":
      return compareVersion(rangeAtom, versionAtom) > 0;
    case "<=":
      return eq(rangeAtom, versionAtom) || compareVersion(rangeAtom, versionAtom) > 0;
    case void 0: {
      return true;
    }
    default:
      return false;
  }
}
function parseComparatorString(range) {
  return pipe(
    parseCarets,
    parseTildes,
    parseXRanges,
    parseStar
  )(range);
}
function parseRange(range) {
  return pipe(
    parseHyphen,
    parseComparatorTrim,
    parseTildeTrim,
    parseCaretTrim
  )(range.trim()).split(/\s+/).join(" ");
}
function satisfy(version, range) {
  if (!version) {
    return false;
  }
  const parsedRange = parseRange(range);
  const parsedComparator = parsedRange.split(" ").map((rangeVersion) => parseComparatorString(rangeVersion)).join(" ");
  const comparators = parsedComparator.split(/\s+/).map((comparator2) => parseGTE0(comparator2));
  const extractedVersion = extractComparator(version);
  if (!extractedVersion) {
    return false;
  }
  const [
    ,
    versionOperator,
    ,
    versionMajor,
    versionMinor,
    versionPatch,
    versionPreRelease
  ] = extractedVersion;
  const versionAtom = {
    version: combineVersion(
      versionMajor,
      versionMinor,
      versionPatch,
      versionPreRelease
    ),
    major: versionMajor,
    minor: versionMinor,
    patch: versionPatch,
    preRelease: versionPreRelease == null ? void 0 : versionPreRelease.split(".")
  };
  for (const comparator2 of comparators) {
    const extractedComparator = extractComparator(comparator2);
    if (!extractedComparator) {
      return false;
    }
    const [
      ,
      rangeOperator,
      ,
      rangeMajor,
      rangeMinor,
      rangePatch,
      rangePreRelease
    ] = extractedComparator;
    const rangeAtom = {
      operator: rangeOperator,
      version: combineVersion(
        rangeMajor,
        rangeMinor,
        rangePatch,
        rangePreRelease
      ),
      major: rangeMajor,
      minor: rangeMinor,
      patch: rangePatch,
      preRelease: rangePreRelease == null ? void 0 : rangePreRelease.split(".")
    };
    if (!compare(rangeAtom, versionAtom)) {
      return false;
    }
  }
  return true;
}

// eslint-disable-next-line no-undef
const moduleMap = {};
const moduleCache = Object.create(null);
async function importShared(name, shareScope = 'default') {
  return moduleCache[name]
    ? new Promise((r) => r(moduleCache[name]))
    : (await getSharedFromRuntime(name, shareScope)) || getSharedFromLocal(name)
}
async function getSharedFromRuntime(name, shareScope) {
  let module = null;
  if (globalThis?.__federation_shared__?.[shareScope]?.[name]) {
    const versionObj = globalThis.__federation_shared__[shareScope][name];
    const requiredVersion = moduleMap[name]?.requiredVersion;
    const hasRequiredVersion = !!requiredVersion;
    if (hasRequiredVersion) {
      const versionKey = Object.keys(versionObj).find((version) =>
        satisfy(version, requiredVersion)
      );
      if (versionKey) {
        const versionValue = versionObj[versionKey];
        module = await (await versionValue.get())();
      } else {
        console.log(
          `provider support ${name}(${versionKey}) is not satisfied requiredVersion(\${moduleMap[name].requiredVersion})`
        );
      }
    } else {
      const versionKey = Object.keys(versionObj)[0];
      const versionValue = versionObj[versionKey];
      module = await (await versionValue.get())();
    }
  }
  if (module) {
    return flattenModule(module, name)
  }
}
async function getSharedFromLocal(name) {
  if (moduleMap[name]?.import) {
    let module = await (await moduleMap[name].get())();
    return flattenModule(module, name)
  } else {
    console.error(
      `consumer config import=false,so cant use callback shared module`
    );
  }
}
function flattenModule(module, name) {
  // use a shared module which export default a function will getting error 'TypeError: xxx is not a function'
  if (typeof module.default === 'function') {
    Object.keys(module).forEach((key) => {
      if (key !== 'default') {
        module.default[key] = module[key];
      }
    });
    moduleCache[name] = module.default;
    return module.default
  }
  if (module.default) module = Object.assign({}, module.default, module);
  moduleCache[name] = module;
  return module
}

export { importShared, getSharedFromLocal as importSharedLocal, getSharedFromRuntime as importSharedRuntime };

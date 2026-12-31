# MAL列表同步订阅 · MalSync

<img src="../../icons/malsync.png" width="82" alt="MAL列表同步订阅图标" align="right">

MoviePilot 插件，两个功能可以分开用：

1. **自动同步**：定时读取你的 MyAnimeList（MAL）公开列表，把「想看」「在看」的动漫加到订阅。只新增，不删除。
2. **新番订阅页**：侧栏「订阅」分组里的「新番订阅」。按 MAL 关注人数排列当季新番，显示中文名、中文简介和 Bangumi 标签，点一次订阅一整季。

**首次安装默认停用，并开启「自动同步只预览」。**

## 安装

适用于 MoviePilot V3。在插件市场搜索 **MAL列表同步订阅** 并安装，不需要额外依赖。TMDB 需要能正常访问。

## 使用方法

**自动同步**

1. 在 MAL 的 [列表设置](https://myanimelist.net/editprofile.php?go=listpreferences) 里把动漫列表设为公开。
2. 打开侧栏「新番订阅」，点右上角的 MAL 账号，填用户名。不需要密码。
3. 在插件设置里打开「启用」和「保存后立即同步」，保持「自动同步只预览」，然后保存。
4. 在插件详情页核对结果，没问题后关闭「自动同步只预览」。

**新番订阅页**

不填 MAL 用户名也能用。可以切换季度，按关注人数、首播日期或片名排序，按类型、标签和订阅状态筛选。点「订阅整季」会真的添加订阅，不受「自动同步只预览」影响。

## 规则

| 项目 | 行为 |
| --- | --- |
| 季数 | 用 ID 对照表和 AniList 的前作关系找到 TMDB 条目，再用播出日期核对，日期对不上就不订。TMDB 把几季合并时，从对应的集数开始 |
| 整季 | TMDB 对新番常常只登记一两集。MAL 还没完结时，总集数按 MAL 或 AniList 公布的算；没公布先按 12 集，公布后更新。完结前会阻止 MoviePilot 提前结束这条订阅 |
| TMDB 未收录 | 先记下，每 6 小时重试，收录后自动订阅 |
| 需要确认 | 对不上的只列在插件详情页，不会订阅。可以在设置的「手动指定」里写明对应条目 |
| 重复 | 已订阅或媒体库已有的跳过。在 MoviePilot 里删掉的不会自动加回，在新番订阅页再点一次才会 |
| OVA、特别篇 | TMDB 不单独成季，不处理 |
| 中文名 | 依次用 TMDB、Bangumi、bangumi-data 的译名，都没有时显示日文原名，不机翻 |
| 标签 | Bangumi 用户标签在前，MAL 类型补在后面，同义的合并 |

## 数据来源和隐私

- MAL 用户名只用来读取你在 MAL 的公开列表，只发给 MAL。
- 查询番剧信息时，会把番剧的编号、名字和日期发给 AniList、Bangumi 和 TMDB。ID 对照表来自 GitHub 上的 Fribb/anime-lists 和 bangumi-data。
- 海报由浏览器直接从 MAL 的图片地址加载。
- 同步记录和季度缓存只保存在 MoviePilot 的插件数据里。

本插件由个人制作，与 MyAnimeList、AniList、Bangumi、TMDB 没有隶属或合作关系。季度信息来自 MAL 的公开网页，对方改版时可能暂时失效。

## 开发

页面源码在 `src/`，构建到 `dist/`：

```bash
cd plugins.v3/malsync
npm ci
npm run build
```

测试在 `tests/v3/malsync/`。结构参考本仓库的「Bangumi收藏订阅」（作者 Attente）。

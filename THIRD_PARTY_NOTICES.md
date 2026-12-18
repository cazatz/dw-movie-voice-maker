# THIRD_PARTY_NOTICES

本文件登记 frontend 引入的第三方开源组件（名称 / 版本 / 许可 / 用途）。
许可原文保留于 `sourseDim/frontend/public/licenses/`（随 dist 分发）。
**红线：不引入任何 AGPL / GPL 许可代码。**

| 组件 | 版本 | 许可 | 用途 | LICENSE 保留 |
|---|---|---|---|---|
| wavesurfer.js | 8.1.1 | BSD-3-Clause | 波形渲染 / 缩放 / 播放头 / 滚动；regions 插件（≤600 句）字幕块拖拽/改起止 | `public/licenses/wavesurfer.js.LICENSE` |
| react / react-dom | 18.3.x | MIT | UI 框架（既有） | node_modules 内置 |
| react-router-dom | 6.26.x | MIT | 路由（既有） | node_modules 内置 |

## 评估后未引入（合规/可达性）
- **JavascriptSubtitlesOctopus（MIT, libass wasm）**：目标用于预览字幕叠加（与导出同 libass 引擎）。
  本环境不可达：npm registry 无 `javascript-subtitles-octopus`/`subtitles-octopus`（404）；
  jsDelivr gh@4.1.0 仅含 src 无预编译 dist/wasm；GitHub Release 资产 404 / API 受限。
  → 暂保留自绘 Canvas 叠加（样式参数与导出 ASS 同源），列为剩余缺口。
- **libass-wasm 4.1.0**：许可含 `LGPL-2.1-or-later AND (FTL OR GPL-2.0-or-later) …`，
  带 GPL 选项 → 触红线，**不引入**。

## 性能闸说明
regions 插件为 DOM 节点实现，2000 句量级不达标；故 >600 句时字幕块改「同步自绘 lane」，
波形/缩放/播放头/滚动仍由 wavesurfer 承担（仍属复用波形引擎）。见 Timeline.tsx `REGIONS_MAX`。

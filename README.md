# dw-movie-voice-maker

视频配音工作台：ASR 字幕、TTS 配音、音色克隆与视频合成。

## 目录结构

- `sourseDim/backend/` — 后端服务（FastAPI）
- `sourseDim/frontend/` — 前端（Vite + TypeScript）
- `sourseDim/scripts/` — 辅助脚本
- `sourseDim/vc/` — 变声相关适配
- `preflight/` — 部署预验证脚本与测试数据
- `docs/` — 需求规格、技术方案、部署与验收文档（入口：`docs/00-总览与最终决策.md`）

## 第三方依赖

`third_party/moys-asr-workflow` 为上游开源克隆，不随本仓库分发。部署时自行拉取：

```bash
git clone https://github.com/Moyf/moys-asr-workflow.git third_party/moys-asr-workflow
git -C third_party/moys-asr-workflow checkout 079c7f4
```

许可与 attribution 见 `THIRD_PARTY_NOTICES.md`。

## 说明

- 模型权重、音视频产物、日志与中间测试文件（`tmp/`）均不入库，见 `.gitignore`。
- 环境变量通过 `.env` 配置，不入库；参考上游 `.env.example`。
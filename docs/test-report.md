# 测试验收报告（摘要指针）

- **完整报告**：[`docs/08-验收报告.md`](08-验收报告.md)（首轮 §0.1~§8 → 复验 §9~§11 → v6 §12 → 闭环 §13 → **终版结论 §0/§13.5**）
- **对象**：http://<服务器IP>:47613（2026-12-09 五轮独立验收）
- **总体结论（终版）**：**通过（人工抽查两项除外，列明）**。
- **终轮闭环 4 项**：H-3 worker 损坏窗口句级 failed（job=failed + USER_KEY_INVALID + 字幕行 failed，非卡 running）；GET /settings 内嵌 user_api_key；非法正则两处 role=alert；对齐缺失置灰（alignableSel）。
- **快扫**：缺省恒 tts、缺失仍 422 不回退、服务器 logs/data/user_keys 密钥口令 grep 0 命中、部署 md5 一致、服务器 env selftest 全部通过。
- **除外项（人工抽查）**：① wavesurfer Ctrl+滚轮缩放/水平滚动/播放头跟随；② regions 真指针拖拽越界/反向钳制边界（步骤见 §13.4）。
- **剩余缓修/缺口**：M-5/M-6/M-7、M13、I-09、L-3、Octopus 未落地（P1）、长播放样本缺、旧 JS 残留清理。
- **证据**：`tmp/accept_final/`（39 条 check：38 通过 + 1 待人工；rms_final.json、rec_final_*、selftest_server_last.log）、`tmp/accept_v6/`、`tmp/accept/`、`tmp/ui_verify/accept_*.png`。
- **红线遵守**：口令/Key 值未进入任何报告/日志/答复；未动其他用户数据；损坏注入文件已清除、askpass 已删除。
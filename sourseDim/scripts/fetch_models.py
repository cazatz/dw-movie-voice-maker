#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""dwMovieVoiceMaker 预验证 —— 从 hf-mirror 拉取 Seed-VC tiny 全部权重。

目标目录布局（与 seedvc_offline.py --models-dir 约定一致）：
    <models_dir>/
        DiT_uvit_tat_xlsr_ema.pth                    Plachta/Seed-VC
        config_dit_mel_seed_uvit_xlsr_tiny.yml       Plachta/Seed-VC
        hift.pt                                      Plachta/Seed-VC
        campplus_cn_common.bin                       funasr/campplus
        wav2vec2-xls-r-300m/
            config.json                              facebook/wav2vec2-xls-r-300m
            preprocessor_config.json                 facebook/wav2vec2-xls-r-300m
            pytorch_model.bin                       facebook/wav2vec2-xls-r-300m

为什么走 hf-mirror：服务器上 huggingface.co 不可达，hf-mirror.com 可达（已实测）。
为什么不用 GitHub Release / clone 源码：objects.githubusercontent.com 不可达，
且 github.com 仓库页在本网络下 git clone 会退化成要账号（实测 fatal: could not
read Username），故源码树由本地 vc3/third_party 拷贝，见 预验证报告.md §4。
"""
import argparse
import os
import sys

# 期望字节数（与服务器上已验证可跑通的副本一致；仅用于存在性/完整性自检）
EXPECTED = {
    'DiT_uvit_tat_xlsr_ema.pth': 142112203,
    'config_dit_mel_seed_uvit_xlsr_tiny.yml': 2100,
    'campplus_cn_common.bin': 28036335,
    'hift.pt': 81896716,
    'wav2vec2-xls-r-300m/config.json': None,
    'wav2vec2-xls-r-300m/preprocessor_config.json': None,
    'wav2vec2-xls-r-300m/pytorch_model.bin': 1269737156,
}

# (repo_id, 仓库内文件名, 落地相对路径)
FILES = [
    ('Plachta/Seed-VC', 'DiT_uvit_tat_xlsr_ema.pth', 'DiT_uvit_tat_xlsr_ema.pth'),
    ('Plachta/Seed-VC', 'config_dit_mel_seed_uvit_xlsr_tiny.yml',
     'config_dit_mel_seed_uvit_xlsr_tiny.yml'),
    ('Plachta/Seed-VC', 'hift.pt', 'hift.pt'),
    ('funasr/campplus', 'campplus_cn_common.bin', 'campplus_cn_common.bin'),
    ('facebook/wav2vec2-xls-r-300m', 'config.json', 'wav2vec2-xls-r-300m/config.json'),
    ('facebook/wav2vec2-xls-r-300m', 'preprocessor_config.json',
     'wav2vec2-xls-r-300m/preprocessor_config.json'),
    ('facebook/wav2vec2-xls-r-300m', 'pytorch_model.bin',
     'wav2vec2-xls-r-300m/pytorch_model.bin'),
]


def main():
    ap = argparse.ArgumentParser(description='从 hf-mirror 拉取 Seed-VC tiny 权重')
    ap.add_argument('--models-dir', required=True)
    ap.add_argument('--endpoint', default='https://hf-mirror.com')
    ap.add_argument('--verify-only', action='store_true',
                    help='只校验已有文件，不下载')
    args = ap.parse_args()

    os.environ['HF_ENDPOINT'] = args.endpoint
    from huggingface_hub import hf_hub_download

    models_dir = os.path.abspath(args.models_dir)
    os.makedirs(models_dir, exist_ok=True)

    if not args.verify_only:
        for repo, fname, rel in FILES:
            dst = os.path.join(models_dir, rel)
            if os.path.exists(dst) and os.path.getsize(dst) > 0:
                print('[weights] 已存在，跳过：%s (%d B)' % (rel, os.path.getsize(dst)))
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            print('[weights] 下载 %s :: %s' % (repo, fname), flush=True)
            # 先下到 HF 缓存，再硬链接/复制到目标布局（保持 models_dir 扁平可控）
            cached = hf_hub_download(repo_id=repo, filename=fname)
            with open(cached, 'rb') as fi, open(dst, 'wb') as fo:
                while True:
                    buf = fi.read(1 << 22)
                    if not buf:
                        break
                    fo.write(buf)
            print('[weights] -> %s (%d B)' % (rel, os.path.getsize(dst)), flush=True)

    print('=== 校验 ===')
    bad = 0
    for rel, size in EXPECTED.items():
        p = os.path.join(models_dir, rel)
        if not os.path.exists(p):
            print('  缺失  %s' % rel)
            bad += 1
            continue
        got = os.path.getsize(p)
        if size is not None and got != size:
            print('  大小不符 %s: 期望 %d 实得 %d' % (rel, size, got))
            bad += 1
        else:
            print('  OK    %-46s %12d B' % (rel, got))
    if bad:
        print('!! 有 %d 项未通过' % bad)
        sys.exit(1)
    print('=== 全部权重就绪：%s ===' % models_dir)


if __name__ == '__main__':
    main()

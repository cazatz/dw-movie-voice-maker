#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Seed-VC 短句批处理 + 客观音质校验（campplus 说话人相似度）。

两个目的：
1. 真实字幕是 2–5 秒的短句，逐句调用的固定开销（prompt 缓存命中、xlsr/vocoder 启动）
   与 10 秒整段不同，必须按短句实测。
2. 用 CAMPPlus 说话人嵌入的余弦相似度客观验证「确实变到 a23 音色」：
   sim(输出, a23参考) 应显著高于 sim(源音频, a23参考)。
"""
import json
import os
import sys
import time

import numpy as np
import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import seedvc_offline as S  # noqa: E402

ROOT = '/home/public/cazat/dwMovieVoiceMaker'
PF = ROOT + '/preflight'
OUT = PF + '/out'
SRC = PF + '/testdata/source_10s.wav'
REF = PF + '/testdata/a23_ref_670s.wav'


def make_clips(n, dur):
    """把 10s 源音频切成 n 段 dur 秒的片段（不足则循环补齐）。"""
    import soundfile as sf
    x, sr = sf.read(SRC, dtype='float32')
    if x.ndim > 1:
        x = x.mean(axis=1)
    need = int(sr * dur)
    while len(x) < need * n:
        x = np.concatenate([x, x])
    paths = []
    for i in range(n):
        p = '%s/clip_%02d.wav' % (OUT, i)
        sf.write(p, x[i * need:(i + 1) * need], sr)
        paths.append(p)
    return paths


def spk_embed(ms, wav_path, seconds=25.0):
    """用 CAMPPlus 取说话人嵌入（与 Seed-VC 内部 prompt 特征同一路径）。"""
    import librosa
    import torchaudio
    sr = ms['sr']
    x, _ = librosa.load(wav_path, sr=sr)
    x = x[:int(sr * seconds)]
    t = torch.from_numpy(x).to(ms['device'])
    x16 = torchaudio.functional.resample(t, sr, 16000)
    feat = torchaudio.compliance.kaldi.fbank(
        x16.unsqueeze(0), num_mel_bins=80, dither=0, sample_frequency=16000)
    feat = feat - feat.mean(dim=0, keepdim=True)
    with torch.no_grad():
        return ms['campplus_model'](feat.unsqueeze(0)).squeeze().cpu().numpy()


def cos(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def main():
    n_clips = int(os.environ.get('N_CLIPS', '12'))
    clip_dur = float(os.environ.get('CLIP_DUR', '3.0'))
    steps = int(os.environ.get('STEPS', '10'))
    ref_len = float(os.environ.get('REF_LEN', '3.0'))
    threads = int(os.environ.get('THREADS', '8'))

    S._bootstrap(PF + '/Seed-VC')
    ms = S.load_models(ROOT + '/models/seedvc', 'cpu', threads)
    print('[bench] 模型加载完成 threads=%d' % threads, flush=True)

    clips = make_clips(n_clips, clip_dur)
    print('[bench] 生成 %d 段 %.1fs 短句' % (len(clips), clip_dur), flush=True)

    # 预热（丢弃）
    S.convert(ms, clips[0], REF, OUT + '/clip_warm.wav', steps=steps,
              cfg_rate=0.7, max_prompt_length=ref_len)

    t0 = time.time()
    per = []
    for i, c in enumerate(clips):
        t = time.time()
        info = S.convert(ms, c, REF, '%s/clip_vc_%02d.wav' % (OUT, i),
                         steps=steps, cfg_rate=0.7, max_prompt_length=ref_len)
        w = time.time() - t
        per.append({'clip': os.path.basename(c), 'wall': round(w, 3),
                    'rtf': round(w / info['src_dur'], 4)})
        print('[bench] %2d/%d %s wall=%.2fs RTF=%.3f' % (i + 1, len(clips),
              os.path.basename(c), w, w / info['src_dur']), flush=True)
    total_wall = time.time() - t0
    total_audio = n_clips * clip_dur

    # ---- 客观音质：说话人相似度 ----
    e_ref = spk_embed(ms, REF, ref_len)
    e_src = spk_embed(ms, SRC)
    sim_src_ref = cos(e_src, e_ref)
    sims = []
    for i in range(n_clips):
        e = spk_embed(ms, '%s/clip_vc_%02d.wav' % (OUT, i))
        sims.append(cos(e, e_ref))
    # 源音频自身切段 vs a23（对照基线）
    e_clip0 = spk_embed(ms, clips[0])
    sim_clip_ref = cos(e_clip0, e_ref)

    summary = {
        'n_clips': n_clips, 'clip_dur': clip_dur, 'steps': steps,
        'ref_len': ref_len, 'threads': threads,
        'total_wall_sec': round(total_wall, 2),
        'total_audio_sec': total_audio,
        'aggregate_rtf': round(total_wall / total_audio, 4),
        'throughput_x_realtime': round(total_audio / total_wall, 4),
        'per_clip': per,
        'speaker_similarity': {
            'source_vs_a23': round(sim_src_ref, 4),
            'source_clip_vs_a23': round(sim_clip_ref, 4),
            'converted_vs_a23_mean': round(float(np.mean(sims)), 4),
            'converted_vs_a23_min': round(float(np.min(sims)), 4),
            'converted_vs_a23_max': round(float(np.max(sims)), 4),
        },
    }
    with open(OUT + '/bench_shortclips.json', 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print('[bench] 短句聚合 RTF=%.3f 吞吐=%.3fx实时'
          % (summary['aggregate_rtf'], summary['throughput_x_realtime']), flush=True)
    print('[bench] 说话人相似度: 源vs_a23=%.4f  转换后vs_a23 均值=%.4f (min=%.4f max=%.4f)'
          % (sim_src_ref, np.mean(sims), np.min(sims), np.max(sims)), flush=True)


if __name__ == '__main__':
    main()

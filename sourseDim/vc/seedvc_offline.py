#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Seed-VC 离线批处理变声入口（CPU / fp32 / 无流式冗余）。

与 vc3 `server/backends/seedvc_worker.py` 的关键区别：
  1. **离线整段推理**：一次 forward 处理整句，不做 0.18s 分块 + SOLA 交叉淡化，
     消除流式路径约 15 倍的重复计算。
  2. **CPU 强制 fp32**：上游 worker 约 144 行 `w2v.eval().half()` 无条件转 fp16，
     CPU 上会抛 `slow_conv2d_cpu not implemented for Half`；此处按 device 条件转换。
  3. **本地权重**：全部从 `--models-dir` 读，不联网（服务器 huggingface.co 不通）。
  4. **批处理常驻**：`--batch-manifest` 一次加载模型转多句，避免每句重复 ~60s 加载。

算法与上游 `inference.py::custom_infer` 一致（tiny 模型 seed-uvit-tat-xlsr-tiny，
22.05 kHz，无 F0 条件，hifigan/HiFT 声码器，xlsr-300m 语义 tokenizer 取第 12 层）。
"""
import argparse
import gc
import json
import os
import resource
import sys
import time

import torch  # noqa: E402  （convert 的 @torch.no_grad() 装饰器需要模块级 torch）

# ---------------------------------------------------------------------------
# 路径引导：Seed-VC 源码用相对路径（configs/hifigan.yml、./checkpoints），
# 因此必须先 chdir；同时把源码目录加入 sys.path。
# ---------------------------------------------------------------------------
_ARGS = None


def _bootstrap(seedvc_dir):
    seedvc_dir = os.path.abspath(seedvc_dir)
    if not os.path.isdir(seedvc_dir):
        raise RuntimeError('Seed-VC 源码目录不存在: %s' % seedvc_dir)
    os.chdir(seedvc_dir)
    if seedvc_dir not in sys.path:
        sys.path.insert(0, seedvc_dir)


# ---------------------------------------------------------------------------
# 资源计量
# ---------------------------------------------------------------------------
class Meter(object):
    """测量墙钟时间 / 进程 CPU 时间 / 峰值 RSS。"""

    def __init__(self):
        self._ru0 = None
        self._t0 = None

    def __enter__(self):
        self._ru0 = resource.getrusage(resource.RUSAGE_SELF)
        self._t0 = time.time()
        return self

    def __exit__(self, *exc):
        ru1 = resource.getrusage(resource.RUSAGE_SELF)
        self.wall = time.time() - self._t0
        self.cpu = (ru1.ru_utime - self._ru0.ru_utime) + (ru1.ru_stime - self._ru0.ru_stime)
        self.maxrss_mb = ru1.ru_maxrss / 1024.0          # Linux: KB
        return False

    def cores(self):
        return (self.cpu / self.wall) if self.wall > 0 else 0.0


def peak_rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


# ---------------------------------------------------------------------------
# 模型加载（进程内一次）
# ---------------------------------------------------------------------------
def load_models(models_dir, device_str='cpu', threads=0):
    import torch
    import yaml
    from modules.commons import build_model, load_checkpoint, recursive_munch

    if threads and threads > 0:
        torch.set_num_threads(threads)
    device = torch.device(device_str)
    use_half = (device.type == 'cuda')

    models_dir = os.path.abspath(models_dir)
    dit_ckpt = os.path.join(models_dir, 'DiT_uvit_tat_xlsr_ema.pth')
    dit_cfg = os.path.join(models_dir, 'config_dit_mel_seed_uvit_xlsr_tiny.yml')
    camp_path = os.path.join(models_dir, 'campplus_cn_common.bin')
    hift_path = os.path.join(models_dir, 'hift.pt')
    w2v_dir = os.path.join(models_dir, 'wav2vec2-xls-r-300m')
    for p in (dit_ckpt, dit_cfg, camp_path, hift_path, w2v_dir):
        if not os.path.exists(p):
            raise FileNotFoundError('缺少权重: %s' % p)

    config = yaml.safe_load(open(dit_cfg, 'r'))
    model_params = recursive_munch(config['model_params'])
    model_params.dit_type = 'DiT'
    model = build_model(model_params, stage='DiT')
    hop_length = config['preprocess_params']['spect_params']['hop_length']
    sr = config['preprocess_params']['sr']

    model, _, _, _ = load_checkpoint(
        model, None, dit_ckpt, load_only_params=True,
        ignore_modules=[], is_distributed=False)
    for key in model:
        model[key].eval()
        model[key].to(device)
    model.cfm.estimator.setup_caches(max_batch_size=1, max_seq_length=8192)

    # --- CAMPPlus 说话人嵌入 ---
    from modules.campplus.DTDNN import CAMPPlus
    campplus_model = CAMPPlus(feat_dim=80, embedding_size=192)
    campplus_model.load_state_dict(torch.load(camp_path, map_location='cpu'))
    campplus_model.eval().to(device)

    # --- 声码器（tiny 模型 = hifigan/HiFT）---
    from modules.hifigan.generator import HiFTGenerator
    from modules.hifigan.f0_predictor import ConvRNNF0Predictor
    hift_config = yaml.safe_load(open('configs/hifigan.yml', 'r'))
    hift_gen = HiFTGenerator(
        **hift_config['hift'],
        f0_predictor=ConvRNNF0Predictor(**hift_config['f0_predictor']))
    hift_gen.load_state_dict(torch.load(hift_path, map_location='cpu'))
    hift_gen.eval().to(device)

    # --- 语义 tokenizer（xlsr Wav2Vec2，取前 output_layer 层）---
    # 关键修复：上游无条件 `.half()`；CPU 上 fp16 算子未实现 → 必须在 CPU 用 float32。
    from transformers import Wav2Vec2FeatureExtractor, Wav2Vec2Model
    output_layer = config['model_params']['speech_tokenizer']['output_layer']
    feat_ex = Wav2Vec2FeatureExtractor.from_pretrained(w2v_dir)
    w2v = Wav2Vec2Model.from_pretrained(w2v_dir)
    w2v.encoder.layers = w2v.encoder.layers[:output_layer]
    w2v = w2v.to(device).eval()
    if use_half:
        w2v = w2v.half()

    def semantic_fn(waves_16k):
        inp = [waves_16k[b].cpu().numpy() for b in range(len(waves_16k))]
        ori = feat_ex(inp, return_tensors='pt', return_attention_mask=True,
                      padding=True, sampling_rate=16000).to(device)
        with torch.no_grad():
            if use_half:
                out = w2v(ori.input_values.half())
            else:
                out = w2v(ori.input_values.float())
        return out.last_hidden_state.float()

    mel_fn_args = {
        'n_fft': config['preprocess_params']['spect_params']['n_fft'],
        'win_size': config['preprocess_params']['spect_params']['win_length'],
        'hop_size': hop_length,
        'num_mels': config['preprocess_params']['spect_params']['n_mels'],
        'sampling_rate': sr,
        'fmin': config['preprocess_params']['spect_params'].get('fmin', 0),
        'fmax': (None if config['preprocess_params']['spect_params'].get('fmax', 'None') == 'None'
                 else 8000),
        'center': False,
    }
    from modules.audio import mel_spectrogram

    def to_mel(x):
        return mel_spectrogram(x, **mel_fn_args)

    return {
        'model': model, 'semantic_fn': semantic_fn, 'vocoder_fn': hift_gen,
        'campplus_model': campplus_model, 'to_mel': to_mel, 'mel_fn_args': mel_fn_args,
        'sr': sr, 'hop': hop_length, 'device': device,
    }


# ---------------------------------------------------------------------------
# 参考音频特征缓存
# ---------------------------------------------------------------------------
class PromptCache(object):
    def __init__(self):
        self.key = None
        self.prompt_condition = None
        self.mel2 = None
        self.style2 = None


_PROMPT = PromptCache()


def ensure_prompt(ms, ref_path, max_prompt_length):
    import torch
    import torchaudio
    import librosa

    key = (os.path.abspath(ref_path), float(max_prompt_length))
    if _PROMPT.key == key:
        return _PROMPT

    sr = ms['sr']
    ref, _ = librosa.load(ref_path, sr=sr)
    ref = ref[:int(sr * max_prompt_length)]
    ref_t = torch.from_numpy(ref).to(ms['device'])
    ori_16k = torchaudio.functional.resample(ref_t, sr, 16000)
    S_ori = ms['semantic_fn'](ori_16k.unsqueeze(0))
    feat2 = torchaudio.compliance.kaldi.fbank(
        ori_16k.unsqueeze(0), num_mel_bins=80, dither=0, sample_frequency=16000)
    feat2 = feat2 - feat2.mean(dim=0, keepdim=True)
    style2 = ms['campplus_model'](feat2.unsqueeze(0))
    mel2 = ms['to_mel'](ref_t.unsqueeze(0))
    target2_lengths = torch.LongTensor([mel2.size(2)]).to(mel2.device)
    prompt_condition = ms['model'].length_regulator(
        S_ori, ylens=target2_lengths, n_quantizers=3, f0=None)[0]

    _PROMPT.key = key
    _PROMPT.prompt_condition = prompt_condition
    _PROMPT.mel2 = mel2
    _PROMPT.style2 = style2
    return _PROMPT


# ---------------------------------------------------------------------------
# 单文件转换（离线整段）
# ---------------------------------------------------------------------------
@torch.no_grad()
def convert(ms, source_path, ref_path, out_path,
            steps=10, cfg_rate=0.7, max_prompt_length=3.0,
            max_context_seconds=30, overlap_frame_len=16, length_adjust=1.0):
    import torch
    import torchaudio
    import librosa
    import numpy as np

    sr = ms['sr']
    hop = ms['hop']
    device = ms['device']
    stage = {}

    src, _ = librosa.load(source_path, sr=sr)
    src_dur = len(src) / float(sr)
    source_audio = torch.from_numpy(src).unsqueeze(0).float().to(device)

    t = time.time()
    pc = ensure_prompt(ms, ref_path, max_prompt_length)
    stage['prompt_sec'] = round(time.time() - t, 3)

    with torch.no_grad():
        t = time.time()
        converted_16k = torchaudio.functional.resample(source_audio, sr, 16000)
        # 语义特征：>30s 分段（与上游一致，5s 重叠）
        if converted_16k.size(-1) <= 16000 * 30:
            S_alt = ms['semantic_fn'](converted_16k)
        else:
            overlapping_time = 5
            S_alt_list = []
            buffer = None
            traversed = 0
            while traversed < converted_16k.size(-1):
                if buffer is None:
                    chunk = converted_16k[:, traversed:traversed + 16000 * 30]
                else:
                    chunk = torch.cat(
                        [buffer, converted_16k[:, traversed:traversed + 16000 * (30 - overlapping_time)]],
                        dim=-1)
                S = ms['semantic_fn'](chunk)
                if traversed == 0:
                    S_alt_list.append(S)
                else:
                    S_alt_list.append(S[:, 50 * overlapping_time:])
                buffer = chunk[:, -16000 * overlapping_time:]
                traversed += 30 * 16000 if traversed == 0 else chunk.size(-1) - 16000 * overlapping_time
            S_alt = torch.cat(S_alt_list, dim=1)
        stage['xlsr_sec'] = round(time.time() - t, 3)

        t = time.time()
        mel = ms['to_mel'](source_audio)
        target_lengths = torch.LongTensor(
            [int(mel.size(2) * length_adjust)]).to(device)
        cond = ms['model'].length_regulator(
            S_alt, ylens=target_lengths, n_quantizers=3, f0=None)[0]
        stage['lenreg_sec'] = round(time.time() - t, 3)

        max_context_window = sr // hop * max_context_seconds
        max_source_window = max_context_window - pc.mel2.size(2)
        if max_source_window <= 0:
            raise ValueError('参考音频过长，max_context_window 不足')
        overlap_wave_len = overlap_frame_len * hop

        processed_frames = 0
        chunks = []
        dit_sec = 0.0
        voc_sec = 0.0
        n_chunks = 0
        while processed_frames < cond.size(1):
            chunk_cond = cond[:, processed_frames:processed_frames + max_source_window]
            is_last = processed_frames + max_source_window >= cond.size(1)
            cat_condition = torch.cat([pc.prompt_condition, chunk_cond], dim=1)
            # CPU 不使用 autocast fp16（多数算子未实现）
            t = time.time()
            vc_target = ms['model'].cfm.inference(
                cat_condition,
                torch.LongTensor([cat_condition.size(1)]).to(pc.mel2.device),
                pc.mel2, pc.style2, None,
                n_timesteps=steps,
                inference_cfg_rate=cfg_rate)
            vc_target = vc_target[:, :, pc.mel2.size(-1):]
            dit_sec += time.time() - t
            t = time.time()
            vc_wave = ms['vocoder_fn'](vc_target.float()).squeeze()[None, :]
            voc_sec += time.time() - t
            n_chunks += 1

            if processed_frames == 0:
                if is_last:
                    chunks.append(vc_wave[0].cpu().numpy())
                    break
                chunks.append(vc_wave[0, :-overlap_wave_len].cpu().numpy())
            else:
                if is_last:
                    chunks.append(vc_wave[0, overlap_wave_len:].cpu().numpy())
                    break
                chunks.append(vc_wave[0, overlap_wave_len:-overlap_wave_len].cpu().numpy())
            processed_frames += chunk_cond.size(1) - overlap_frame_len
        stage['dit_sec'] = round(dit_sec, 3)
        stage['vocoder_sec'] = round(voc_sec, 3)
        stage['n_chunks'] = n_chunks

    out = np.concatenate(chunks) if len(chunks) > 1 else chunks[0]
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or '.', exist_ok=True)
    # 输出 16-bit PCM WAV（与后端 read_wav / write_wav 一致）。
    # torchaudio 默认存 float32（WAV format 3），Python wave 模块无法读取 → 必须 PCM_S。
    tensor = torch.from_numpy(np.clip(out, -1.0, 1.0)).unsqueeze(0).float()
    torchaudio.save(out_path, tensor, sr, encoding="PCM_S", bits_per_sample=16)
    return {
        'source': source_path, 'output': out_path,
        'src_dur': src_dur, 'out_dur': len(out) / float(sr),
        'steps': steps, 'cfg_rate': cfg_rate,
        'ref_len': max_prompt_length,
        'stage': stage,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description='Seed-VC 离线批处理变声（CPU fp32）')
    ap.add_argument('--seedvc-dir', required=True, help='Seed-VC 源码目录')
    ap.add_argument('--models-dir', required=True, help='本地权重目录')
    ap.add_argument('--source', help='单文件：源音频')
    ap.add_argument('--reference', help='参考音频（a23）')
    ap.add_argument('--output', help='单文件：输出 wav')
    ap.add_argument('--batch-manifest', help='JSON 列表 [{"source":..,"reference":..,"output":..}]')
    ap.add_argument('--steps', type=int, default=10)
    ap.add_argument('--cfg-rate', type=float, default=0.7)
    ap.add_argument('--max-prompt-length', type=float, default=3.0,
                    help='参考音频截断长度（秒），默认 3.0')
    ap.add_argument('--threads', type=int, default=0, help='torch 线程数，0=不设置')
    ap.add_argument('--device', default='cpu')
    ap.add_argument('--report', help='把结果写成 JSON')
    args = ap.parse_args()

    # 关键：_bootstrap() 会 chdir 到 Seed-VC 源码目录，之后所有相对路径都会错位。
    # 因此必须在 bootstrap 之前把全部路径解析成绝对路径。
    args.seedvc_dir = os.path.abspath(args.seedvc_dir)
    args.models_dir = os.path.abspath(args.models_dir)
    for k in ('source', 'reference', 'output', 'batch_manifest', 'report'):
        if getattr(args, k, None):
            setattr(args, k, os.path.abspath(getattr(args, k)))

    _bootstrap(args.seedvc_dir)

    t_load = time.time()
    ms = load_models(args.models_dir, args.device, args.threads)
    load_sec = time.time() - t_load
    print('[seedvc-offline] 模型加载 %.1fs  threads=%s  device=%s'
          % (load_sec, args.threads or 'default', args.device), flush=True)

    jobs = []
    if args.batch_manifest:
        jobs = json.load(open(args.batch_manifest, 'r', encoding='utf-8'))
        for j in jobs:
            for k in ('source', 'reference', 'output'):
                if j.get(k):
                    j[k] = os.path.abspath(j[k])
    elif args.source and args.reference and args.output:
        jobs = [{'source': args.source, 'reference': args.reference, 'output': args.output}]
    else:
        ap.error('需提供 --batch-manifest 或 (--source --reference --output)')

    results = []
    for i, job in enumerate(jobs, 1):
        steps = int(job.get('steps', args.steps))
        cfg_rate = float(job.get('cfg_rate', args.cfg_rate))
        ref_len = float(job.get('ref_len', args.max_prompt_length))
        with Meter() as m:
            info = convert(ms, job['source'], job['reference'], job['output'],
                           steps=steps, cfg_rate=cfg_rate,
                           max_prompt_length=ref_len)
        info.update({
            'wall_sec': round(m.wall, 3),
            'rtf': round(m.wall / info['src_dur'], 4) if info['src_dur'] else None,
            'cpu_cores': round(m.cores(), 2),
            'peak_rss_mb': round(m.maxrss_mb, 1),
        })
        results.append(info)
        print('[seedvc-offline] %d/%d %s -> %s  src=%.2fs wall=%.2fs RTF=%.3f cores=%.2f rss=%.0fMB'
              % (i, len(jobs), os.path.basename(job['source']),
                 os.path.basename(job['output']), info['src_dur'], m.wall,
                 info['rtf'] or -1, m.cores(), m.maxrss_mb), flush=True)
        gc.collect()

    summary = {
        'load_sec': round(load_sec, 2),
        'threads': args.threads,
        'device': args.device,
        'torch_threads_actual': __import__('torch').get_num_threads(),
        'peak_rss_mb': round(peak_rss_mb(), 1),
        'results': results,
    }
    if args.report:
        with open(args.report, 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        print('[seedvc-offline] 报告写入 %s' % args.report, flush=True)
    print('[seedvc-offline] 完成 peak_rss=%.0fMB' % peak_rss_mb(), flush=True)


if __name__ == '__main__':
    main()

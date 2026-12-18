#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""RVC 离线批处理变声入口（CPU / fp32），用于 dwMovieVoiceMaker 降级方案实测。

走 RVC-WebUI 的**非流式**路径 `infer/vc/modules.py::VC.vc_single`（与 rtrvc.py 的
滚动缓存流式路径不同，无分块冗余）。

注意：RVC **不是零样本**，必须先按目标说话人训练 .pth（+ 可选 .index）。
本脚本只测「推理 RTF」——RVC net_g 结构与说话人无关，故用任意已训练模型测得的
RTF 对 a23 同样成立；a23 专属模型需另行训练（见 预验证报告.md §2）。
"""
import argparse
import json
import os
import resource
import sys
import time

import torch


def _bootstrap(rvc_dir, weight_root):
    rvc_dir = os.path.abspath(rvc_dir)
    if not os.path.isdir(rvc_dir):
        raise RuntimeError('RVC 源码目录不存在: %s' % rvc_dir)
    os.chdir(rvc_dir)                     # assets/rmvpe/rmvpe.pt、i18n/locale 用相对路径
    for p in (rvc_dir,):
        if p not in sys.path:
            sys.path.insert(0, p)
    # RVC 的 infer/vc/pipeline.py 通过环境变量定位权重与索引
    os.environ['weight_root'] = os.path.abspath(weight_root)
    os.environ['rmvpe_root'] = os.path.join(rvc_dir, 'assets', 'rmvpe')
    os.environ.setdefault('index_root', os.path.abspath(weight_root))
    os.environ.setdefault('outside_index_root', os.path.abspath(weight_root))
    os.environ.setdefault('RVC_CUDA_GRAPH', '0')
    os.environ.setdefault('HF_ENDPOINT', 'https://hf-mirror.com')


class _Cfg(object):
    """最小 config shim：避开 configs.config 的 arg_parse 单例（会吞 sys.argv）。"""

    def __init__(self, device, threads=0):
        self.device = torch.device(device)
        self.is_half = False
        self.dtype = torch.float32
        self.cuda_graph = False
        # CPU 分支取值（configs/config.py::device_config，非 is_half 分支）
        self.x_pad, self.x_query, self.x_center, self.x_max = 1, 6, 38, 41
        self.preprocess_per = 3.0
        self.n_cpu = threads or os.cpu_count()


class Meter(object):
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
        self.maxrss_mb = ru1.ru_maxrss / 1024.0
        return False

    def cores(self):
        return (self.cpu / self.wall) if self.wall > 0 else 0.0


def main():
    ap = argparse.ArgumentParser(description='RVC 离线批处理变声（CPU fp32）')
    ap.add_argument('--rvc-dir', required=True)
    ap.add_argument('--weight-root', required=True, help='含 model.pth 的目录')
    ap.add_argument('--model-name', default='model.pth', help='weight_root 下的 .pth 文件名')
    ap.add_argument('--source', help='单文件：源音频')
    ap.add_argument('--output', help='单文件：输出 wav')
    ap.add_argument('--sources', help='批处理：逗号分隔的源音频列表（与 --outputs 对应）')
    ap.add_argument('--outputs', help='批处理：逗号分隔的输出路径列表')
    ap.add_argument('--index', default='', help='可选 .index 绝对路径')
    ap.add_argument('--index-rate', type=float, default=0.5)
    ap.add_argument('--f0-method', default='rmvpe')
    ap.add_argument('--f0-up-key', type=int, default=0)
    ap.add_argument('--protect', type=float, default=0.33)
    ap.add_argument('--rms-mix-rate', type=float, default=0.0)
    ap.add_argument('--resample-sr', type=int, default=0)
    ap.add_argument('--threads', type=int, default=0)
    ap.add_argument('--device', default='cpu')
    ap.add_argument('--repeat', type=int, default=1, help='重复次数（丢弃首轮预热）')
    ap.add_argument('--report', default='')
    args = ap.parse_args()

    # 关键：_bootstrap() 会 chdir 到 RVC 源码目录，之后所有相对路径都会错位。
    args.rvc_dir = os.path.abspath(args.rvc_dir)
    args.weight_root = os.path.abspath(args.weight_root)
    for k in ('source', 'output', 'index', 'report'):
        if getattr(args, k, None):
            setattr(args, k, os.path.abspath(getattr(args, k)))
    # 批处理列表同样必须在 chdir 之前解析成绝对路径
    src_list, out_list = [], []
    if args.sources and args.outputs:
        src_list = [os.path.abspath(p) for p in args.sources.split(',') if p.strip()]
        out_list = [os.path.abspath(p) for p in args.outputs.split(',') if p.strip()]
        if len(src_list) != len(out_list):
            ap.error('--sources 与 --outputs 数量必须一致')
    elif args.source and args.output:
        src_list, out_list = [args.source], [args.output]
    else:
        ap.error('需提供 (--source --output) 或 (--sources --outputs)')

    _bootstrap(args.rvc_dir, args.weight_root)
    if args.threads and args.threads > 0:
        torch.set_num_threads(args.threads)

    import soundfile as sf
    import numpy as np
    from infer.vc.modules import VC

    cfg = _Cfg(args.device, args.threads)
    t0 = time.time()
    vc = VC(cfg)
    # get_vc(sid, *to_return_protect) 需要两个 protect 参数（index/protect 各一）
    vc.get_vc(args.model_name, args.protect, args.protect)
    load_sec = time.time() - t0
    print('[rvc-offline] 模型加载 %.1fs  threads=%s  tgt_sr=%s version=%s if_f0=%s'
          % (load_sec, args.threads or 'default', vc.tgt_sr, vc.version, vc.if_f0), flush=True)

    # 源音频时长（用于 RTF）
    import librosa
    idx = os.path.abspath(args.index) if args.index else ''

    runs = []
    total_wall = 0.0
    total_audio = 0.0
    for si, (src, outp) in enumerate(zip(src_list, out_list)):
        src_dur = librosa.get_duration(path=src)
        for i in range(args.repeat):
            out = outp if i == args.repeat - 1 else outp + '.tmp%d.wav' % i
            with Meter() as m:
                res = vc.vc_single(
                    0, src, args.f0_up_key, args.f0_method,
                    idx, args.index_rate, args.resample_sr,
                    args.rms_mix_rate, args.protect)
            payload = res[1] if isinstance(res, tuple) and len(res) > 1 else None
            # 失败时 RVC 返回 (status, (None, None))，必须显式判空
            ok = (payload is not None
                  and len(payload) == 2
                  and payload[0] is not None
                  and payload[1] is not None)
            if ok:
                sr_out, audio = payload
                audio = np.asarray(audio)
                if audio.ndim > 2:
                    audio = audio.reshape(audio.shape[0], -1)
                sf.write(out, audio, sr_out)
            runs.append({
                'source': os.path.basename(src), 'run': i, 'ok': ok,
                'src_dur': round(src_dur, 3),
                'wall_sec': round(m.wall, 3),
                'rtf': round(m.wall / src_dur, 4) if src_dur else None,
                'cpu_cores': round(m.cores(), 2),
                'peak_rss_mb': round(m.maxrss_mb, 1),
            })
            total_wall += m.wall
            total_audio += src_dur
            print('[rvc-offline] %d/%d %s run=%d ok=%s src=%.2fs wall=%.2fs RTF=%.3f cores=%.2f rss=%.0fMB'
                  % (si + 1, len(src_list), os.path.basename(src), i, ok, src_dur, m.wall,
                     runs[-1]['rtf'] or -1, m.cores(), m.maxrss_mb), flush=True)

    summary = {
        'model': os.path.join(args.weight_root, args.model_name),
        'index': idx, 'index_rate': args.index_rate,
        'f0_method': args.f0_method, 'threads': args.threads,
        'device': args.device,
        'torch_threads_actual': torch.get_num_threads(),
        'load_sec': round(load_sec, 2),
        'n_jobs': len(src_list),
        'total_audio_sec': round(total_audio, 3),
        'total_wall_sec': round(total_wall, 3),
        'aggregate_rtf': round(total_wall / total_audio, 4) if total_audio else None,
        'throughput_x_realtime': round(total_audio / total_wall, 4) if total_wall else None,
        'runs': runs,
    }
    if args.report:
        with open(args.report, 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        print('[rvc-offline] 报告写入 %s' % args.report, flush=True)


if __name__ == '__main__':
    main()

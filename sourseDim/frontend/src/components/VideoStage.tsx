import { useEffect, useRef, useState } from "react";
import { mediaSrc } from "../api";
import type { SubStyle, Subtitle } from "../types";
import { renderSubtitle } from "../lib/subtitles";

interface Props {
  wsId: string;
  width: number; height: number; durationMs: number;
  mediaVersion: string;
  subtitles: Subtitle[]; style: SubStyle;
  currentTime: number;
  track: "original" | "dub" | "tts" | "cv";
  onTime: (ms: number) => void;
  onPlayState: (playing: boolean) => void;
  seekRef: React.MutableRefObject<((ms: number) => void) | null>;
  playRef: React.MutableRefObject<(() => void) | null>;
}

interface SlotNode {
  el: HTMLAudioElement;
  gain: GainNode;
  srcNode: MediaElementAudioSourceNode | null;
  rawUrl: string;
  loading: boolean;
  gen: number;
}
interface Graph {
  ctx: AudioContext;
  master: GainNode;
  origGain: GainNode;
  analyser: AnalyserNode;
  masterDest: MediaStreamAudioDestinationNode;
  slots: Map<string, SlotNode>;
}

/** 视频预览：纯黑底 + PlayRes 原生分辨率 Canvas 字幕叠加（与烧录同源参数）。
 *  预览混音走 WebAudio 图：video→origGain、每槽 Audio→slotGain，汇到 master→destination。
 *  配音轨模式（dub/tts/cv）下原音 gain 恒 0 → 无该来源音频的句一律静音；仅 original 播原音。 */
export default function VideoStage(p: Props) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [src, setSrc] = useState<string | null>(null);
  const [err, setErr] = useState("");
  const raf = useRef(0);
  const lastEmit = useRef(0);
  const graphRef = useRef<Graph | null>(null);
  const prevT = useRef(0);
  const playingRef = useRef(false);
  const trackRef = useRef(p.track);
  trackRef.current = p.track;
  const subsRef = useRef(p.subtitles);
  subsRef.current = p.subtitles;

  useEffect(() => {
    let dead = false;
    setErr("");
    mediaSrc(`/workspaces/${p.wsId}/video`)
      .then((u) => { if (!dead) setSrc(u); })
      .catch((e) => { if (!dead) setErr(e.message); });
    return () => { dead = true; };
  }, [p.wsId, p.mediaVersion]);

  // 建立/复用 WebAudio 图（需在用户手势内 resume 解锁）
  function ensureGraph(): Graph | null {
    const v = videoRef.current;
    if (!v) return null;
    if (graphRef.current) return graphRef.current;
    const AC = window.AudioContext || (window as any).webkitAudioContext;
    if (!AC) return null;
    const ctx: AudioContext = new AC();
    const master = ctx.createGain(); master.gain.value = 1;
    const analyser = ctx.createAnalyser(); analyser.fftSize = 2048;
    const masterDest = ctx.createMediaStreamDestination();
    master.connect(analyser); master.connect(masterDest); master.connect(ctx.destination);
    const origGain = ctx.createGain(); origGain.gain.value = 1;
    const origSrc = ctx.createMediaElementSource(v);
    origSrc.connect(origGain); origGain.connect(master);
    const g: Graph = { ctx, master, origGain, analyser, masterDest, slots: new Map() };
    graphRef.current = g;
    // L-4：调试/取证钩子仅 DEV 或显式取证构建暴露
    if (import.meta.env.DEV || __E2E__) (window as any).__previewAudio = g;
    return g;
  }

  // 按 currentTime 调度各 gain 与槽 Audio（隐藏标签页由 setInterval 兜底驱动）
  function schedule(tMs: number) {
    const g = graphRef.current;
    const v = videoRef.current;
    if (!g || !v) return;
    const track = trackRef.current;
    const jump = Math.abs(tMs - prevT.current) > 250;
    prevT.current = tMs;
    // 语义：配音轨模式原音恒静音；仅 original 播原音
    g.origGain.gain.value = track === "original" ? 1 : 0;
    const want = new Map<string, { url: string; offset: number }>();
    if (track !== "original") {
      for (const s of subsRef.current) {
        if (!(s.start_ms <= tMs && tMs < s.end_ms)) continue;
        const slot = track === "dub" ? s.audio[s.audio.selected_source]
          : track === "tts" ? s.audio.tts : s.audio.cv;
        if (slot && slot.url) want.set(s.id, { url: slot.url, offset: (tMs - s.start_ms) / 1000 });
      }
    }
    for (const [sid, node] of g.slots) {
      if (!want.has(sid)) {
        node.gain.gain.cancelScheduledValues(g.ctx.currentTime);
        node.gain.gain.setValueAtTime(0, g.ctx.currentTime);
        if (!node.el.paused) node.el.pause();
      }
    }
    const now = g.ctx.currentTime;
    for (const [sid, w] of want) {
      let node = g.slots.get(sid);
      if (!node) {
        const el = new Audio(); el.preload = "auto"; el.crossOrigin = "anonymous";
        const gain = g.ctx.createGain(); gain.gain.value = 0; gain.connect(g.master);
        node = { el, gain, srcNode: null, rawUrl: w.url, loading: false, gen: 0 };
        g.slots.set(sid, node);
      }
      const urlChanged = node.rawUrl !== w.url;
      if (urlChanged) { node.rawUrl = w.url; node.gen++; }
      // H-1②：同一元素只建一次 MediaElementSource；换源复用元素+已有 source
      if (!node.srcNode && !node.loading) {
        node.loading = true;
        const nd = node; const gen = node.gen;
        mediaSrc(w.url).then((u) => {
          nd.loading = false;
          if (graphRef.current !== g || nd.gen !== gen) return;   // M-1 load 守卫
          nd.el.src = u;
          if (!nd.srcNode) { nd.srcNode = g.ctx.createMediaElementSource(nd.el); nd.srcNode.connect(nd.gain); }
          nd.el.playbackRate = v.playbackRate;
          if (playingRef.current) { try { nd.el.currentTime = w.offset; } catch { /* ignore */ } nd.el.play().catch(() => {}); }
        }).catch(() => { nd.loading = false; });
      } else if (urlChanged && node.srcNode) {
        const nd = node; const gen = node.gen;
        mediaSrc(w.url).then((u) => {
          if (graphRef.current !== g || nd.gen !== gen) return;
          nd.el.src = u;   // 复用元素与 source，不二次 createMediaElementSource
          if (playingRef.current) { try { nd.el.currentTime = w.offset; } catch { /* ignore */ } nd.el.play().catch(() => {}); }
        }).catch(() => { /* ignore */ });
      }
      // M-2：gain 用 ctx.currentTime 预排边界 automation，替代 tick 钳制误差
      const sub = subsRef.current.find((s) => s.id === sid);
      const g0 = now;
      const gOn = sub ? Math.max(now, now + (sub.start_ms - tMs) / 1000) : now;
      const gOff = sub ? Math.max(gOn + 0.01, now + (sub.end_ms - tMs) / 1000) : now + 0.01;
      node.gain.gain.cancelScheduledValues(g0);
      node.gain.gain.setValueAtTime(0, g0);
      node.gain.gain.setValueAtTime(1, gOn);
      node.gain.gain.setValueAtTime(0, gOff);
      if (node.srcNode) {
        node.el.playbackRate = v.playbackRate;
        const expected = w.offset;
        if (jump || node.el.paused || Math.abs(node.el.currentTime - expected) > 0.15) {
          try { node.el.currentTime = expected; } catch { /* ignore */ }
        }
        if (playingRef.current && node.el.paused) node.el.play().catch(() => {});
        if (!playingRef.current && !node.el.paused) node.el.pause();
      }
    }
    if (playingRef.current && g.ctx.state === "suspended") g.ctx.resume().catch(() => {});
  }

  // 播放头同步（rAF 节流）+ 隐藏标签页 setInterval 兜底调度
  useEffect(() => {
    const v = videoRef.current;
    if (!v) return;
    const tick = () => {
      const ms = v.currentTime * 1000;
      if (ms < lastEmit.current || ms - lastEmit.current >= 100) { lastEmit.current = ms; p.onTime(ms); }
      if (!v.paused) raf.current = requestAnimationFrame(tick);
    };
    const onPlay = () => {
      playingRef.current = true; p.onPlayState(true);
      ensureGraph(); schedule(v.currentTime * 1000);
      raf.current = requestAnimationFrame(tick);
    };
    const onPause = () => {
      playingRef.current = false; p.onPlayState(false); cancelAnimationFrame(raf.current);
      const g = graphRef.current;
      if (g) for (const n of g.slots.values()) if (!n.el.paused) n.el.pause();
      p.onTime(v.currentTime * 1000);
    };
    const onSeeked = () => { lastEmit.current = v.currentTime * 1000; p.onTime(lastEmit.current); schedule(lastEmit.current); };
    const onRate = () => { const g = graphRef.current; if (g) for (const n of g.slots.values()) n.el.playbackRate = v.playbackRate; };
    v.addEventListener("play", onPlay);
    v.addEventListener("pause", onPause);
    v.addEventListener("seeked", onSeeked);
    v.addEventListener("ratechange", onRate);
    const iv = setInterval(() => { if (!v.paused) schedule(v.currentTime * 1000); }, 100);
    return () => {
      cancelAnimationFrame(raf.current); clearInterval(iv);
      v.removeEventListener("play", onPlay);
      v.removeEventListener("pause", onPause);
      v.removeEventListener("seeked", onSeeked);
      v.removeEventListener("ratechange", onRate);
    };
  }, [src]);

  // track / subtitles 变化立即重调度
  useEffect(() => { schedule(p.currentTime); }, [p.currentTime, p.track, p.subtitles]);

  // 卸载 / 换视频：销毁图与槽
  useEffect(() => () => {
    const g = graphRef.current;
    if (g) {
      for (const n of g.slots.values()) { n.el.pause(); n.el.src = ""; }
      g.ctx.close().catch(() => {});
      graphRef.current = null;
      if ((import.meta.env.DEV || __E2E__) && (window as any).__previewAudio === g) delete (window as any).__previewAudio;
    }
  }, [src]);

  p.seekRef.current = (ms: number) => {
    const v = videoRef.current;
    if (v) { v.currentTime = Math.max(0, ms / 1000); lastEmit.current = ms; p.onTime(ms); schedule(ms); }
  };
  p.playRef.current = () => {
    const v = videoRef.current;
    if (!v) return;
    if (v.paused) v.play().catch(() => {}); else v.pause();
  };

  // 字幕叠加
  useEffect(() => {
    const cv = canvasRef.current;
    if (!cv) return;
    const W = p.width || 1920, H = p.height || 1080;
    if (cv.width !== W) cv.width = W;
    if (cv.height !== H) cv.height = H;
    const ctx = cv.getContext("2d")!;
    ctx.clearRect(0, 0, W, H);
    const t = p.currentTime;
    for (const s of p.subtitles) {
      if (s.start_ms <= t && t < s.end_ms && (s.text || "").trim()) {
        ctx.drawImage(renderSubtitle(s.text, p.style, W, H), 0, 0);
      }
    }
  }, [p.currentTime, p.subtitles, p.style, p.width, p.height]);

  const aspect = p.width && p.height ? `${p.width} / ${p.height}` : "16 / 9";
  return (
    <div style={{ background: "var(--video-bg)", borderRadius: 8, overflow: "hidden",
                  position: "relative", aspectRatio: aspect, width: "100%", maxHeight: "100%" }}>
      {src ? (
        <video key={src} ref={videoRef} src={src} style={{ width: "100%", height: "100%", display: "block" }}
               playsInline preload="auto" />
      ) : (
        <div style={{ position: "absolute", inset: 0, display: "flex", alignItems: "center",
                      justifyContent: "center", color: "#888" }}>
          {err ? `视频加载失败：${err}` : "视频加载中…"}
        </div>
      )}
      <canvas ref={canvasRef} aria-hidden
              style={{ position: "absolute", inset: 0, width: "100%", height: "100%", pointerEvents: "none" }} />
    </div>
  );
}

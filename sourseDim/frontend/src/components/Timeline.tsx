import { useCallback, useEffect, useRef } from "react";
import WaveSurfer from "wavesurfer.js";
import RegionsPlugin, { type Region } from "wavesurfer.js/dist/plugins/regions.js";
import type { Subtitle } from "../types";
import { mediaSrc } from "../api";
import { fmtMs } from "../lib/time";

type Regions = ReturnType<typeof RegionsPlugin.create>;

interface Props {
  wsId: string;
  peaks: Int8Array | null; peaksPerSecond: number;
  durationMs: number; subtitles: Subtitle[];
  currentTime: number; playing: boolean;
  selection: Set<string>;
  onSeek: (ms: number) => void;
  onSelect: (sid: string, ev: { shift: boolean; ctrl: boolean }) => void;
  onTimeChange: (sid: string, start: number, end: number) => void;
}

const RULER_H = 22, WAVE_H = 62, SUB_H = 34, AUD_H = 26, PAD = 4;
const LANE_H = SUB_H + AUD_H + PAD * 2;
// 性能闸：regions 为 DOM 节点，2000 量级不达标 → 块 lane 改同步自绘层（波形/缩放/播放头仍 wavesurfer）
const REGIONS_MAX = 600;
const MIN_DUR = 100;

/** 波形时间轴：wavesurfer.js(BSD-3) 负责波形/缩放/播放头/滚动；
 *  字幕块 ≤REGIONS_MAX 用 regions 插件拖拽/改起止，超量改同步自绘 lane；配音 lane 自绘同步。 */
export default function Timeline(p: Props) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const waveDivRef = useRef<HTMLDivElement>(null);
  const rulerRef = useRef<HTMLCanvasElement>(null);
  const laneRef = useRef<HTMLCanvasElement>(null);
  const wsRef = useRef<WaveSurfer | null>(null);
  const regionsRef = useRef<Regions | null>(null);
  const propsRef = useRef(p); propsRef.current = p;
  const dragRef = useRef<null | { kind: "move" | "left" | "right"; sid: string; grab: number; start: number; end: number }>(null);

  const useRegions = p.subtitles.length <= REGIONS_MAX;

  const metrics = useCallback(() => {
    const ws = wsRef.current;
    const dur = propsRef.current.durationMs || 1;
    if (!ws) return { pxPerMs: 0.05, scrollMs: 0 };
    const wrapper = ws.getWrapper();
    const pxPerMs = (wrapper.scrollWidth || 1) / dur;
    const scrollMs = (ws.getScroll() || 0) / pxPerMs;
    return { pxPerMs, scrollMs };
  }, []);

  const sorted = [...p.subtitles].sort((a, b) => a.start_ms - b.start_ms);

  // 标尺 + 配音 lane +（超量时）字幕 lane 自绘，同步 wavesurfer 时间
  const draw = useCallback(() => {
    const wrap = wrapRef.current;
    if (!wrap) return;
    const W = wrap.clientWidth;
    const { pxPerMs, scrollMs } = metrics();
    const msToX = (ms: number) => (ms - scrollMs) * pxPerMs;
    const css = getComputedStyle(document.documentElement);
    const C = (n: string) => css.getPropertyValue(n).trim();
    const pp = propsRef.current;
    const srt = [...pp.subtitles].sort((a, b) => a.start_ms - b.start_ms);
    const dpr = window.devicePixelRatio || 1;

    const rc = rulerRef.current;
    if (rc) {
      if (rc.width !== W * dpr) { rc.width = W * dpr; rc.height = RULER_H * dpr; }
      rc.style.width = W + "px"; rc.style.height = RULER_H + "px";
      const ctx = rc.getContext("2d")!;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, W, RULER_H);
      const steps = [100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000, 300000];
      const step = steps.find((s) => s * pxPerMs >= 70) || 600000;
      ctx.font = "10px Consolas, monospace";
      ctx.fillStyle = C("--text-dim"); ctx.strokeStyle = C("--border");
      for (let t = Math.floor(scrollMs / step) * step; t < scrollMs + W / pxPerMs + step; t += step) {
        const x = msToX(t);
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, RULER_H); ctx.stroke();
        ctx.fillText(fmtMs(t, step < 1000), x + 3, 14);
      }
    }

    const lc = laneRef.current;
    if (!lc) return;
    if (lc.width !== W * dpr) { lc.width = W * dpr; lc.height = LANE_H * dpr; }
    lc.style.width = W + "px"; lc.style.height = LANE_H + "px";
    const ctx = lc.getContext("2d")!;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, LANE_H);
    const dr = dragRef.current;
    const eff = (s: Subtitle) => dr && dr.sid === s.id ? { start: dr.start, end: dr.end } : { start: s.start_ms, end: s.end_ms };

    // 字幕 lane（仅超量 fallback 时自绘；否则由 regions 呈现）
    if (!useRegionsRef.current) {
      for (let i = 0; i < srt.length; i++) {
        for (let j = i + 1; j < srt.length && srt[j].start_ms < srt[i].end_ms; j++) {
          const a = eff(srt[i]), b = eff(srt[j]);
          const ovS = Math.max(a.start, b.start), ovE = Math.min(a.end, b.end);
          if (ovE > ovS) { ctx.fillStyle = "rgba(224,88,88,0.30)"; ctx.fillRect(msToX(ovS), 0, (ovE - ovS) * pxPerMs, SUB_H); }
        }
      }
      for (const s of srt) {
        const { start, end } = eff(s);
        const x = msToX(start), w = Math.max(2, (end - start) * pxPerMs);
        if (x + w < 0 || x > W) continue;
        const sel = pp.selection.has(s.id);
        ctx.fillStyle = sel ? C("--accent-tint") : "rgba(108,165,232,0.14)";
        ctx.strokeStyle = sel ? C("--accent") : C("--border");
        ctx.lineWidth = sel ? 2 : 1;
        ctx.beginPath(); ctx.roundRect(x, 2, w, SUB_H - 4, 4); ctx.fill(); ctx.stroke();
        ctx.fillStyle = C("--text"); ctx.font = "11px sans-serif";
        ctx.save(); ctx.beginPath(); ctx.rect(x + 2, 0, w - 4, SUB_H); ctx.clip();
        ctx.fillText(s.text || "(空)", x + 5, 20); ctx.restore();
        ctx.fillStyle = sel ? C("--accent") : C("--text-dim");
        ctx.fillRect(x, 6, 3, SUB_H - 12); ctx.fillRect(x + w - 3, 6, 3, SUB_H - 12);
      }
    }
    // 配音 lane
    const audTop = SUB_H + PAD;
    for (const s of srt) {
      const slot = s.audio.selected_source === "cv" ? s.audio.cv : s.audio.tts;
      if (slot.status !== "ready" || !slot.duration_ms) continue;
      const x = msToX(s.start_ms);
      const wSlot = (s.end_ms - s.start_ms) * pxPerMs;
      const wAud = slot.duration_ms * pxPerMs;
      if (x + Math.max(wSlot, wAud) < 0 || x > W) continue;
      ctx.fillStyle = s.audio.selected_source === "cv" ? "rgba(240,154,80,0.5)" : "rgba(76,175,125,0.5)";
      ctx.fillRect(x, audTop + 3, Math.max(2, Math.min(wAud, wSlot)), AUD_H - 6);
      if (wAud > wSlot) {
        ctx.fillStyle = "rgba(224,176,64,0.55)";
        ctx.fillRect(x + wSlot, audTop + 3, wAud - wSlot, AUD_H - 6);
        ctx.strokeStyle = C("--warn");
        ctx.beginPath(); ctx.moveTo(x + wSlot, audTop + 3); ctx.lineTo(x + wSlot, audTop + AUD_H - 3); ctx.stroke();
      }
    }
    // 播放头（lane 段）
    const px = msToX(pp.currentTime);
    if (px >= -1 && px <= W + 1) {
      ctx.strokeStyle = C("--accent"); ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(px, 0); ctx.lineTo(px, LANE_H); ctx.stroke();
    }
    if (dr) {
      const label = `${fmtMs(dr.start)} → ${fmtMs(dr.end)}`;
      ctx.font = "12px Consolas, monospace";
      const tw = ctx.measureText(label).width + 12;
      const lx = Math.min(W - tw, Math.max(0, msToX(dr.start)));
      ctx.fillStyle = C("--bg-overlay"); ctx.fillRect(lx, 0, tw, 18);
      ctx.strokeStyle = C("--accent"); ctx.strokeRect(lx, 0, tw, 18);
      ctx.fillStyle = C("--text"); ctx.fillText(label, lx + 6, 13);
    }
  }, [metrics]);

  const useRegionsRef = useRef(useRegions); useRegionsRef.current = useRegions;

  // 创建 wavesurfer（波形/缩放/播放头/滚动）+ regions（≤REGIONS_MAX）
  useEffect(() => {
    const el = waveDivRef.current, wrap = wrapRef.current;
    if (!el || !wrap || p.durationMs <= 0) return;
    const css = getComputedStyle(document.documentElement);
    const C = (n: string) => css.getPropertyValue(n).trim();
    const durSec = p.durationMs / 1000;
    const initPxPerSec = Math.max(1, (wrap.clientWidth || 800) / durSec);
    const peaksF = p.peaks && p.peaksPerSecond > 0
      ? [Float32Array.from({ length: Math.floor(p.peaks.length / 2) }, (_, i) => p.peaks![2 * i + 1] / 127)]
      : undefined;
    const regions = RegionsPlugin.create({ dragSelection: false } as any);
    const ws = WaveSurfer.create({
      container: el, height: WAVE_H,
      waveColor: C("--busy"), progressColor: C("--accent"), cursorColor: C("--accent"), cursorWidth: 1,
      peaks: peaksF, duration: durSec, interact: true, dragToSeek: false, normalize: false,
      barWidth: 1, barGap: 1, minPxPerSec: initPxPerSec,
      plugins: (useRegions ? [regions] : []) as any,
    });
    wsRef.current = ws; regionsRef.current = useRegions ? regions : null;
    // v8 需媒体源才渲染波形；用 mtoken 直连音频（peaks 预解码避免重复解码渲染）
    mediaSrc(`/workspaces/${p.wsId}/audio`)
      .then((u) => { if (wsRef.current === ws) return ws.load(u, peaksF, durSec); })
      .catch(() => { /* 无音频时仅 peaks 渲染 */ });
    const redraw = () => draw();
    ws.on("scroll", redraw); ws.on("zoom", redraw); ws.on("redraw", redraw);
    ws.on("interaction", (t: number) => propsRef.current.onSeek(Math.max(0, Math.min(propsRef.current.durationMs, t * 1000))));
    ws.on("ready", () => syncRegions());
    if (useRegions) {
      regions.on("region-clicked", (r: unknown, e: unknown) => {
        const reg = r as Region; const ev = e as MouseEvent;
        ev.stopPropagation();
        propsRef.current.onSelect(reg.id, { shift: ev.shiftKey, ctrl: ev.ctrlKey || ev.metaKey });
      });
      regions.on("region-updated", (r: unknown) => {
        const reg = r as Region;
        const pp = propsRef.current;
        const srt = [...pp.subtitles].sort((a, b) => a.start_ms - b.start_ms);
        const idx = srt.findIndex((s) => s.id === reg.id);
        const cur = srt[idx]; if (!cur) return;
        const prev = idx > 0 ? srt[idx - 1] : null, next = idx < srt.length - 1 ? srt[idx + 1] : null;
        let ns = Math.round(reg.start * 1000), ne = Math.round(reg.end * 1000);
        const lo = prev ? prev.end_ms : 0;
        const hi = next ? next.start_ms : pp.durationMs;
        ns = Math.max(lo, Math.min(ns, ne - MIN_DUR));
        ne = Math.min(hi, Math.max(ne, ns + MIN_DUR));
        // M-4：反向/过短区间保护 → 还原 region，不回写
        if (ne - ns < MIN_DUR || ns < 0 || ne > pp.durationMs) {
          reg.setOptions({ start: cur.start_ms / 1000, end: cur.end_ms / 1000 });
          return;
        }
        if (ns !== cur.start_ms || ne !== cur.end_ms) {
          reg.setOptions({ start: ns / 1000, end: ne / 1000 });
          pp.onTimeChange(reg.id, ns, ne);
        }
      });
    }
    draw();
    return () => { ws.destroy(); wsRef.current = null; regionsRef.current = null; };
  }, [p.durationMs, p.peaks, useRegions]);

  // 同步 regions 与字幕/选中（须在 wavesurfer ready 后 addRegion 才生效）
  const syncRegions = useCallback(() => {
    const regions = regionsRef.current;
    if (!regions) { draw(); return; }
    const pp = propsRef.current;
    const css = getComputedStyle(document.documentElement);
    const C = (n: string) => css.getPropertyValue(n).trim();
    const have = new Map(regions.getRegions().map((r) => [r.id, r]));
    const want = new Set(pp.subtitles.map((s) => s.id));
    for (const [id, r] of have) if (!want.has(id)) r.remove();
    for (const s of pp.subtitles) {
      const sel = pp.selection.has(s.id);
      const color = sel ? C("--accent-tint") : "rgba(108,165,232,0.14)";
      const ex = have.get(s.id);
      if (ex) ex.setOptions({ start: s.start_ms / 1000, end: s.end_ms / 1000, color });
      else regions.addRegion({ id: s.id, start: s.start_ms / 1000, end: s.end_ms / 1000, color, drag: true, resize: true, content: s.text || "(空)" });
    }
    draw();
  }, [draw]);

  useEffect(() => { syncRegions(); }, [p.subtitles, p.selection, useRegions, syncRegions]);

  // 播放头 + 跟随滚动
  useEffect(() => {
    const ws = wsRef.current; if (!ws) return;
    ws.setTime(p.currentTime / 1000);
    if (p.playing) {
      const { pxPerMs, scrollMs } = metrics();
      const W = wrapRef.current?.clientWidth || 800;
      const visMs = W / pxPerMs;
      if (p.currentTime < scrollMs || p.currentTime > scrollMs + visMs * 0.95) {
        ws.setScrollTime(Math.max(0, (p.currentTime - visMs * 0.1) / 1000));
      }
    }
    draw();
  }, [p.currentTime, p.playing, metrics, draw]);

  useEffect(() => {
    const ro = new ResizeObserver(() => draw());
    if (wrapRef.current) ro.observe(wrapRef.current);
    return () => ro.disconnect();
  }, [draw]);

  // 滚轮：水平滚动；Ctrl+滚轮缩放（锚定光标）
  useEffect(() => {
    const el = wrapRef.current; if (!el) return;
    const onWheel = (e: WheelEvent) => {
      const ws = wsRef.current; if (!ws) return;
      e.preventDefault();
      const { pxPerMs, scrollMs } = metrics();
      const rect = el.getBoundingClientRect();
      const x = e.clientX - rect.left;
      if (e.ctrlKey || e.metaKey) {
        const factor = e.deltaY < 0 ? 1.25 : 0.8;
        const anchorMs = scrollMs + x / pxPerMs;
        const ppm = Math.max(0.002, Math.min(2, pxPerMs * factor));
        ws.zoom(ppm * 1000);
        ws.setScrollTime(Math.max(0, (anchorMs - x / ppm) / 1000));
      } else {
        const delta = (e.deltaY + e.deltaX) / pxPerMs;
        ws.setScrollTime(Math.max(0, (scrollMs + delta) / 1000));
      }
      draw();
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [metrics, draw]);

  // fallback lane 拖拽（钳制不越过相邻，语义同旧版）
  function laneHit(ms: number, y: number) {
    if (y > SUB_H) return null;
    const { pxPerMs } = metrics();
    const tol = 6 / pxPerMs;
    for (const s of [...sorted].reverse()) {
      if (ms >= s.start_ms - tol && ms <= s.end_ms + tol) {
        if (Math.abs(ms - s.start_ms) <= tol) return { s, part: "left" as const };
        if (Math.abs(ms - s.end_ms) <= tol) return { s, part: "right" as const };
        if (ms >= s.start_ms && ms <= s.end_ms) return { s, part: "body" as const };
      }
    }
    return null;
  }
  function onLaneDown(e: React.MouseEvent) {
    if (useRegions) return;
    const rect = laneRef.current!.getBoundingClientRect();
    const { pxPerMs, scrollMs } = metrics();
    const ms = scrollMs + (e.clientX - rect.left) / pxPerMs;
    const h = laneHit(ms, e.clientY - rect.top);
    if (h) {
      p.onSelect(h.s.id, { shift: e.shiftKey, ctrl: e.ctrlKey || e.metaKey });
      dragRef.current = h.part === "body"
        ? { kind: "move", sid: h.s.id, grab: ms - h.s.start_ms, start: h.s.start_ms, end: h.s.end_ms }
        : { kind: h.part, sid: h.s.id, grab: 0, start: h.s.start_ms, end: h.s.end_ms };
    } else p.onSeek(Math.max(0, Math.min(p.durationMs, ms)));
  }
  function onLaneMove(e: React.MouseEvent) {
    if (useRegions) return;
    const dr = dragRef.current; if (!dr) return;
    const rect = laneRef.current!.getBoundingClientRect();
    const { pxPerMs, scrollMs } = metrics();
    const ms = scrollMs + (e.clientX - rect.left) / pxPerMs;
    const idx = sorted.findIndex((s) => s.id === dr.sid);
    const prev = idx > 0 ? sorted[idx - 1] : null, next = idx < sorted.length - 1 ? sorted[idx + 1] : null;
    const cur = sorted[idx]; if (!cur) return;
    if (dr.kind === "left") {
      const lo = prev ? Math.min(prev.end_ms, cur.end_ms - MIN_DUR) : 0;
      dragRef.current = { ...dr, start: Math.round(Math.max(lo, Math.min(ms, dr.end - MIN_DUR))) };
    } else if (dr.kind === "right") {
      const hi = next ? Math.max(next.start_ms, cur.start_ms + MIN_DUR) : p.durationMs;
      dragRef.current = { ...dr, end: Math.round(Math.min(hi, Math.max(ms, dr.start + MIN_DUR))) };
    } else {
      const dur = cur.end_ms - cur.start_ms;
      const lo = prev ? Math.min(prev.end_ms, p.durationMs - dur) : 0;
      const hi = next ? Math.max(next.start_ms - dur, lo) : p.durationMs - dur;
      const ns = Math.round(Math.max(lo, Math.min(hi, ms - dr.grab)));
      dragRef.current = { ...dr, start: ns, end: ns + dur };
    }
    draw();
  }
  function onLaneUp() {
    const dr = dragRef.current;
    if (dr) {
      const cur = sorted.find((s) => s.id === dr.sid);
      if (cur && (dr.start !== cur.start_ms || dr.end !== cur.end_ms)) p.onTimeChange(dr.sid, dr.start, dr.end);
      dragRef.current = null; draw();
    }
  }

  return (
    <div ref={wrapRef} style={{ position: "relative", background: "var(--bg-wave)", borderTop: "1px solid var(--border)" }}>
      <canvas ref={rulerRef} style={{ display: "block", pointerEvents: "none" }} aria-hidden />
      <div ref={waveDivRef} style={{ width: "100%" }} aria-label="波形（wavesurfer）" />
      <canvas ref={laneRef} style={{ display: "block", cursor: useRegions ? "default" : "crosshair" }}
        onMouseDown={onLaneDown} onMouseMove={onLaneMove} onMouseUp={onLaneUp}
        onMouseLeave={onLaneUp} aria-label="字幕/配音轨" />
      <div className="dim small-text mono" style={{ position: "absolute", right: 8, top: 4, pointerEvents: "none" }}>
        Ctrl+滚轮缩放 · {useRegions ? "regions 拖拽" : "自绘 lane（>600 句性能闸）"}
      </div>
    </div>
  );
}

// Canvas 2D 复刻 libass 绘制顺序（docs/02 §8.2）：
// 在 PlayRes 原生分辨率离屏画布光栅化 → CSS 缩放到舞台。
// 绘制顺序：背景框(BorderStyle=3) → 阴影层 → 描边层(整行一次 strokeText) → 填充层。
import type { SubStyle } from "../types";

const cache = new Map<string, HTMLCanvasElement>();
const CACHE_MAX = 160;
let fontRatioCache = new Map<string, number>();

if (typeof document !== "undefined" && (document as any).fonts?.addEventListener) {
  (document as any).fonts.addEventListener("loadingdone", () => {
    cache.clear(); fontRatioCache = new Map();
  });
}

function hexRgb(hex: string): [number, number, number] {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex || "#FFFFFF");
  const n = m ? parseInt(m[1], 16) : 0xffffff;
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
function rgba(hex: string, opacity: number): string {
  const [r, g, b] = hexRgb(hex);
  return `rgba(${r},${g},${b},${Math.max(0, Math.min(100, opacity)) / 100})`;
}

/** ASS Fontsize = ascent+descent 高度；Canvas font-size 按 em。测 "Mg" 求换算系数。 */
function fontRatio(family: string, bold: boolean, italic: boolean): number {
  const key = `${family}|${bold}|${italic}`;
  const hit = fontRatioCache.get(key);
  if (hit) return hit;
  const c = document.createElement("canvas").getContext("2d")!;
  c.font = `${italic ? "italic " : ""}${bold ? "700 " : ""}100px "${family}", sans-serif`;
  const m = c.measureText("Mg");
  const h = (m.actualBoundingBoxAscent || 80) + (m.actualBoundingBoxDescent || 20);
  const ratio = 100 / Math.max(1, h);
  fontRatioCache.set(key, ratio);
  return ratio;
}

/** 与后端 ASS 生成同一算法：按字符数插 \N（这里返回行数组）。 */
export function wrapLines(text: string, maxChars: number): string[] {
  const out: string[] = [];
  for (const raw of (text || "").split("\n")) {
    if (maxChars > 0) {
      for (let i = 0; i < raw.length; i += maxChars) out.push(raw.slice(i, i + maxChars));
      if (raw.length === 0) out.push("");
    } else out.push(raw);
  }
  return out;
}

/** 渲染一条字幕到离屏画布（尺寸 = PlayRes），带缓存。 */
export function renderSubtitle(text: string, st: SubStyle, W: number, H: number): HTMLCanvasElement {
  const key = `${W}x${H}|${text}|${JSON.stringify(st)}`;
  const hit = cache.get(key);
  if (hit) return hit;
  if (cache.size >= CACHE_MAX) cache.clear();

  const cv = document.createElement("canvas");
  cv.width = Math.max(2, W); cv.height = Math.max(2, H);
  const ctx = cv.getContext("2d")!;
  const px = st.font_size * fontRatio(st.font_family, st.bold, st.italic);
  const font = `${st.italic ? "italic " : ""}${st.bold ? "700 " : ""}${px}px "${st.font_family}", "Microsoft YaHei", sans-serif`;
  ctx.font = font;
  (ctx as any).letterSpacing = `${st.spacing || 0}px`;
  ctx.lineJoin = "round";
  ctx.miterLimit = 2;

  const lines = wrapLines(text, st.max_line_chars);
  const lineH = px * 1.16;
  const widths = lines.map((l) => ctx.measureText(l).width);
  const blockW = Math.max(1, ...widths);
  const blockH = lineH * lines.length;

  // Alignment：小键盘九宫格（2 = 底部居中）
  const a = st.alignment || 2;
  const col = ((a - 1) % 3);           // 0 左 1 中 2 右
  const row = Math.floor((a - 1) / 3); // 0 下 1 中 2 上
  let anchorX: number;
  if (col === 0) anchorX = st.margin_l;
  else if (col === 2) anchorX = W - st.margin_r;
  else anchorX = W / 2 + (st.margin_l - st.margin_r) / 2;
  let blockTop: number;
  if (row === 0) blockTop = H - st.margin_v - blockH;
  else if (row === 2) blockTop = st.margin_v;
  else blockTop = (H - blockH) / 2;

  ctx.save();
  // ScaleX/ScaleY 围绕锚点缩放
  const sx = (st.scale_x || 100) / 100, sy = (st.scale_y || 100) / 100;
  ctx.translate(anchorX, blockTop);
  ctx.scale(sx, sy);
  ctx.translate(-anchorX, -blockTop);

  const lineX = (i: number): number => {
    if (col === 0) return anchorX;
    if (col === 2) return anchorX - widths[i];
    return anchorX - widths[i] / 2;
  };
  const baselineY = (i: number): number => blockTop + lineH * i + px * 0.88;

  // 1) BorderStyle=3：背景框
  if (st.border_style === 3) {
    ctx.fillStyle = rgba(st.back_color, st.back_opacity);
    const pad = px * 0.18;
    ctx.fillRect(anchorX - (col === 1 ? blockW / 2 : col === 2 ? blockW : 0) - pad,
      blockTop - pad * 0.4, blockW + pad * 2, blockH + pad * 0.8);
  }

  const drawLines = (mode: "stroke" | "fill", dx: number, dy: number) => {
    lines.forEach((l, i) => {
      if (!l) return;
      if (mode === "stroke") ctx.strokeText(l, lineX(i) + dx, baselineY(i) + dy);
      else ctx.fillText(l, lineX(i) + dx, baselineY(i) + dy);
    });
  };

  // 2) 阴影层（BorderStyle=1 时按 shadow_width 偏移）
  if (st.border_style !== 3 && st.shadow_width > 0) {
    const off = st.shadow_width;
    ctx.globalAlpha = st.shadow_opacity / 100;
    ctx.strokeStyle = st.shadow_color;
    ctx.lineWidth = st.outline_width * 2;
    drawLines("stroke", off, off);
    ctx.fillStyle = st.shadow_color;
    drawLines("fill", off, off);
    ctx.globalAlpha = 1;
  }

  // 3) 描边层：整行一次 strokeText，lineJoin=round，避免 run 接缝
  if (st.outline_width > 0) {
    ctx.globalAlpha = st.outline_opacity / 100;
    ctx.strokeStyle = st.outline_color;
    ctx.lineWidth = st.outline_width * 2; // libass 向外 Outline px；Canvas 居中描边 ×2
    drawLines("stroke", 0, 0);
    ctx.globalAlpha = 1;
  }

  // 4) 填充层
  ctx.globalAlpha = st.primary_opacity / 100;
  ctx.fillStyle = st.primary_color;
  drawLines("fill", 0, 0);
  ctx.globalAlpha = 1;

  // 下划线 / 删除线
  if (st.underline || st.strikeout) {
    ctx.strokeStyle = rgba(st.primary_color, st.primary_opacity);
    ctx.lineWidth = Math.max(1, px * 0.05);
    lines.forEach((l, i) => {
      if (!l) return;
      const y = st.underline ? baselineY(i) + px * 0.12 : baselineY(i) - px * 0.3;
      ctx.beginPath(); ctx.moveTo(lineX(i), y); ctx.lineTo(lineX(i) + widths[i], y); ctx.stroke();
    });
  }
  ctx.restore();
  cache.set(key, cv);
  return cv;
}

/** 浏览器是否装有该字体（粗测：与回退字体的宽度对比）。 */
export function browserHasFont(family: string): boolean {
  const c = document.createElement("canvas").getContext("2d")!;
  const probe = "mmmmmmmmmmlli中文测试";
  c.font = `72px monospace`;
  const base = c.measureText(probe).width;
  c.font = `72px "${family}", monospace`;
  return c.measureText(probe).width !== base;
}

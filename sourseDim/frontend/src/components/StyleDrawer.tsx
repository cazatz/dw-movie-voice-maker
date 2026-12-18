import { useEffect, useState } from "react";
import { get } from "../api";
import type { SubStyle } from "../types";
import { browserHasFont } from "../lib/subtitles";

interface Props {
  style: SubStyle;
  onChange: (s: SubStyle) => void;   // 即时预览
  onSave: (s: SubStyle) => void;     // 提交（防抖由 Editor 处理）
  onClose: () => void;
}

const PRESETS: { name: string; patch: Partial<SubStyle> }[] = [
  { name: "白字黑边", patch: { primary_color: "#FFFFFF", outline_color: "#000000", outline_width: 2, border_style: 1, shadow_width: 1 } },
  { name: "黄字黑边", patch: { primary_color: "#FFE14D", outline_color: "#000000", outline_width: 2, border_style: 1, shadow_width: 1 } },
  { name: "白字半透明底框", patch: { primary_color: "#FFFFFF", border_style: 3, back_color: "#000000", back_opacity: 50, outline_width: 0, shadow_width: 0 } },
];

export default function StyleDrawer({ style, onChange, onSave, onClose }: Props) {
  const [fonts, setFonts] = useState<{ family: string; cjk: boolean }[]>([]);
  const [fontErr, setFontErr] = useState("");

  useEffect(() => {
    get("/fonts").then((r) => setFonts(r.items || [])).catch((e) => setFontErr(e.message));
  }, []);

  function set<K extends keyof SubStyle>(k: K, v: SubStyle[K]) {
    const next = { ...style, [k]: v };
    onChange(next); onSave(next);
  }
  const num = (k: keyof SubStyle, min: number, max: number, step = 1) => (
    <input type="number" style={{ width: 80 }} value={style[k] as number} min={min} max={max} step={step}
           aria-label={k} onChange={(e) => set(k, Number(e.target.value) as any)} />
  );
  const color = (k: keyof SubStyle) => (
    <input type="color" value={style[k] as string} aria-label={k}
           onChange={(e) => set(k, e.target.value.toUpperCase() as any)} />
  );
  const opacity = (k: keyof SubStyle) => (
    <input type="range" min={0} max={100} value={style[k] as number} style={{ width: 90 }}
           aria-label={k} onChange={(e) => set(k, Number(e.target.value) as any)} />
  );
  const fontMissing = style.font_family && !browserHasFont(style.font_family);

  return (
    <div className="drawer" role="dialog" aria-label="字幕样式">
      <div className="row" style={{ marginBottom: 8 }}>
        <h2>字幕样式</h2><div className="spacer" />
        <button className="ghost small" onClick={onClose} aria-label="关闭样式面板">✕</button>
      </div>
      <div className="row" style={{ flexWrap: "wrap", gap: 4, marginBottom: 8 }}>
        {PRESETS.map((pr) => (
          <button key={pr.name} className="small"
                  onClick={() => { const n = { ...style, ...pr.patch }; onChange(n); onSave(n); }}>
            {pr.name}
          </button>
        ))}
      </div>

      <div className="field"><span>字体</span>
        <select value={style.font_family} style={{ maxWidth: 190 }} aria-label="字体"
                onChange={(e) => set("font_family", e.target.value)}>
          {!fonts.some((f) => f.family === style.font_family) &&
            <option value={style.font_family}>{style.font_family}（当前）</option>}
          {fonts.map((f) => <option key={f.family} value={f.family}>{f.family}{f.cjk ? " ·中文" : ""}</option>)}
        </select>
      </div>
      {fonts.length === 0 && <div className="dim small-text">⚠ 服务器字体列表为空（{fontErr || "fc-list 无结果"}），导出可能回退字体</div>}
      {fontMissing && <div className="small-text" style={{ color: "var(--warn)" }}>⚠ 浏览器缺少此字体，预览可能与导出不一致</div>}

      <div className="field"><span>字号 (1–500)</span>{num("font_size", 1, 500)}</div>
      <div className="field"><span>粗体/斜体</span>
        <label><input type="checkbox" checked={style.bold} onChange={(e) => set("bold", e.target.checked)} />B</label>
        <label><input type="checkbox" checked={style.italic} onChange={(e) => set("italic", e.target.checked)} />I</label>
        <label><input type="checkbox" checked={style.underline} onChange={(e) => set("underline", e.target.checked)} />U</label>
        <label><input type="checkbox" checked={style.strikeout} onChange={(e) => set("strikeout", e.target.checked)} />S</label>
      </div>

      <h2 style={{ margin: "12px 0 4px", fontSize: 13 }}>填充</h2>
      <div className="field"><span>颜色 / 不透明度</span>{color("primary_color")}{opacity("primary_opacity")}</div>

      <h2 style={{ margin: "12px 0 4px", fontSize: 13 }}>描边</h2>
      <div className="field"><span>颜色 / 不透明度</span>{color("outline_color")}{opacity("outline_opacity")}</div>
      <div className="field"><span>宽度 (0–10)</span>{num("outline_width", 0, 10, 0.5)}</div>

      <h2 style={{ margin: "12px 0 4px", fontSize: 13 }}>阴影</h2>
      <div className="field"><span>颜色 / 不透明度</span>{color("shadow_color")}{opacity("shadow_opacity")}</div>
      <div className="field"><span>宽度 (0–10)</span>{num("shadow_width", 0, 10, 0.5)}</div>

      <h2 style={{ margin: "12px 0 4px", fontSize: 13 }}>背景框</h2>
      <div className="field"><span>BorderStyle</span>
        <select value={style.border_style} aria-label="边框样式" onChange={(e) => set("border_style", Number(e.target.value))}>
          <option value={1}>1 描边+阴影</option><option value={3}>3 背景框</option>
        </select>
      </div>
      <div className="field"><span>底色 / 不透明度</span>{color("back_color")}{opacity("back_opacity")}</div>

      <h2 style={{ margin: "12px 0 4px", fontSize: 13 }}>位置</h2>
      <div className="field"><span>对齐（九宫格）</span>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 30px)", gap: 2 }}>
          {[7, 8, 9, 4, 5, 6, 1, 2, 3].map((a) => (
            <button key={a} className={`small ${style.alignment === a ? "primary" : ""}`}
                    style={{ minHeight: 26, padding: 0 }} aria-label={`对齐 ${a}`}
                    onClick={() => set("alignment", a)}>{a}</button>
          ))}
        </div>
      </div>
      <div className="field"><span>左边距</span>{num("margin_l", 0, 4000)}</div>
      <div className="field"><span>右边距</span>{num("margin_r", 0, 4000)}</div>
      <div className="field"><span>垂直边距</span>{num("margin_v", 0, 4000)}</div>

      <h2 style={{ margin: "12px 0 4px", fontSize: 13 }}>高级</h2>
      <div className="field"><span>字间距 (0–20)</span>{num("spacing", 0, 20, 0.5)}</div>
      <div className="field"><span>横向缩放 %</span>{num("scale_x", 50, 200)}</div>
      <div className="field"><span>纵向缩放 %</span>{num("scale_y", 50, 200)}</div>
      <div className="field"><span>最大行字数 (0=不换行)</span>{num("max_line_chars", 0, 100)}</div>
      <p className="dim small-text">预览与导出使用同一套 ASS 参数（PlayRes = 视频分辨率）。</p>
    </div>
  );
}

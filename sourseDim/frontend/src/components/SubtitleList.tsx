import { useEffect, useMemo, useRef, useState } from "react";
import type { Subtitle, AudioSlot } from "../types";
import { fmtMs, parseTime } from "../lib/time";

interface Props {
  subtitles: Subtitle[]; selection: Set<string>; currentSid: string | null;
  cvAvailable: boolean; busySids: Set<string>;
  onSelect: (sid: string, ev: { shift: boolean; ctrl: boolean }) => void;
  onSeek: (ms: number) => void;
  onPatch: (sid: string, changes: Partial<Pick<Subtitle, "text" | "start_ms" | "end_ms">>) => void;
  onGenTts: (sid: string) => void;
  onGenCv: (sid: string) => void;
  onSelectSource: (sid: string, source: "tts" | "cv") => void;
  onPlayAudio: (url: string) => void;
  onRestore: (sid: string, source: "tts" | "cv", hid: string) => void;
  onDelete: (sid: string) => void;
  onAlign: (sid: string) => void;
  search: {
    q: string; regex: boolean; matches: string[]; idx: number; err: string;
    onQ: (v: string) => void; onRegex: (v: boolean) => void;
    onJump: (d: number) => void; onSelectMatches: () => void;
  };
}

const STATUS_LABEL: Record<string, [string, string]> = {
  none: ["未配音", ""], pending: ["排队中", "busy"], running: ["生成中", "busy"],
  ready: ["已配音", "ok"], stale: ["需重新生成", "warn"], failed: ["失败", "err"],
};

// H5 虚拟滚动：固定行高 + 上下缓冲，DOM 节点数恒定为「可视行数 + 2×OVERSCAN」
const ROW_H = 104;
const HIST_H = 168;
const OVERSCAN = 8;

function VoiceTag({ slot }: { slot: AudioSlot }) {
  if (slot.status !== "ready" && slot.status !== "stale") return null;
  const name = slot.voice_name || slot.voice_id || "";
  const nonA23 = slot.voice_kind === "preset" || (slot as any).produces_a23 === false;
  return (
    <span className="dim small-text" title={name}>
      {slot.voice_entry_deleted ? "音色已删除（历史音频保留）" : name}
      {nonA23 && !slot.voice_entry_deleted && <span className="badge warn" style={{ marginLeft: 4 }}>非 a23</span>}
    </span>
  );
}

function TimeCell({ value, onCommit }: { value: number; onCommit: (ms: number) => void }) {
  const [edit, setEdit] = useState<string | null>(null);
  return (
    <input
      className="mono small-text" style={{ width: 86, padding: "2px 4px", minHeight: 24 }}
      value={edit ?? fmtMs(value)} aria-label="时间"
      onFocus={() => setEdit(fmtMs(value))}
      onChange={(e) => setEdit(e.target.value)}
      onBlur={() => {
        if (edit != null) { const ms = parseTime(edit); if (ms != null && ms !== value) onCommit(ms); }
        setEdit(null);
      }}
      onKeyDown={(e) => { if (e.key === "Enter") (e.target as HTMLInputElement).blur(); if (e.key === "Escape") { setEdit(null); (e.target as HTMLInputElement).blur(); } }}
    />
  );
}

function TextCell({ s, onPatch }: { s: Subtitle; onPatch: Props["onPatch"] }) {
  const [edit, setEdit] = useState<string | null>(null);
  const timer = useRef<any>(null);
  const committed = useRef(s.text);
  useEffect(() => { committed.current = s.text; }, [s.text]);
  // N10：虚拟滚动把编辑中的行滚出视口会卸载组件——卸载时提交未落盘文本，不丢字
  const editRef = useRef<string | null>(null);
  editRef.current = edit;
  const patchRef = useRef(onPatch);
  patchRef.current = onPatch;
  const sidRef = useRef(s.id);
  sidRef.current = s.id;
  useEffect(() => () => {
    clearTimeout(timer.current);
    const v = editRef.current;
    if (v != null && v !== committed.current) {
      committed.current = v;
      patchRef.current(sidRef.current, { text: v });
    }
  }, []);

  function schedule(text: string) {
    clearTimeout(timer.current);
    timer.current = setTimeout(() => {
      if (text !== committed.current) { committed.current = text; onPatch(s.id, { text }); }
    }, 1500); // FR-5.8：编辑停止 1.5s 自动提交
  }
  if (edit == null)
    return (
      <div onDoubleClick={() => setEdit(s.text)} title="双击编辑"
           style={{ cursor: "text", whiteSpace: "pre-wrap", wordBreak: "break-word",
                    display: "-webkit-box",
                    WebkitLineClamp: 2, WebkitBoxOrient: "vertical", overflow: "hidden" }}>
        {s.text || <span className="dim">(空文本)</span>}
      </div>
    );
  return (
    <textarea autoFocus value={edit} rows={2} style={{ width: "100%", fontSize: 13 }}
      aria-label="字幕文本"
      onChange={(e) => { setEdit(e.target.value); schedule(e.target.value); }}
      onKeyDown={(e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault(); clearTimeout(timer.current);
          if (edit !== committed.current) { committed.current = edit; onPatch(s.id, { text: edit }); }
          setEdit(null);
        }
        if (e.key === "Escape") { clearTimeout(timer.current); setEdit(null); }
      }}
      onBlur={() => {
        clearTimeout(timer.current);
        if (edit !== committed.current) { committed.current = edit; onPatch(s.id, { text: edit }); }
        setEdit(null);
      }} />
  );
}

export default function SubtitleList(p: Props) {
  const [histOpen, setHistOpen] = useState<string | null>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewH, setViewH] = useState(800);

  // H5：虚拟滚动——只渲染可视窗口内的行，DOM 节点数与字幕总数无关
  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    let raf = 0;
    let timer: any = null;
    const flush = () => { raf = 0; timer = null; setScrollTop(el.scrollTop); };
    const onScroll = () => {
      if (raf || timer) return;
      raf = requestAnimationFrame(flush);
      // 标签页不可见/被遮挡时 rAF 会被暂停，补一个定时器兜底，避免窗口滞留在旧行
      timer = setTimeout(() => { if (raf) cancelAnimationFrame(raf); flush(); }, 120);
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    const ro = new ResizeObserver(() => setViewH(el.clientHeight || 800));
    ro.observe(el);
    setViewH(el.clientHeight || 800);
    return () => {
      el.removeEventListener("scroll", onScroll); ro.disconnect();
      if (raf) cancelAnimationFrame(raf);
      clearTimeout(timer);
    };
  }, []);

  // 当前播放句滚动进视口（按固定行高计算偏移，不依赖已渲染的 DOM）
  useEffect(() => {
    if (!p.currentSid) return;
    const el = wrapRef.current;
    const idx = p.subtitles.findIndex((s) => s.id === p.currentSid);
    if (!el || idx < 0) return;
    const top = idx * ROW_H + (histOpen && p.subtitles.findIndex((x) => x.id === histOpen) < idx ? HIST_H : 0);
    if (top < el.scrollTop || top + ROW_H > el.scrollTop + el.clientHeight) {
      el.scrollTop = Math.max(0, top - el.clientHeight / 3);
    }
  }, [p.currentSid, p.subtitles]);

  // H5：重叠检测一次性排序 + 线性扫描（去 O(n²)）
  const overlapSet = useMemo(() => {
    const sorted = [...p.subtitles].sort((a, b) => a.start_ms - b.start_ms);
    const set = new Set<string>();
    for (let i = 0; i < sorted.length; i++) {
      for (let j = i + 1; j < sorted.length && sorted[j].start_ms < sorted[i].end_ms; j++) {
        set.add(sorted[i].id); set.add(sorted[j].id);
      }
    }
    return set;
  }, [p.subtitles]);

  const n = p.subtitles.length;
  // 修订1：搜索高亮 / 当前匹配滚动进视口
  const matchSet = useMemo(() => new Set(p.search.matches), [p.search.matches]);
  const activeSid = p.search.matches[p.search.idx] || null;
  useEffect(() => {
    if (!activeSid) return;
    const el = wrapRef.current;
    const idx = p.subtitles.findIndex((s) => s.id === activeSid);
    if (!el || idx < 0) return;
    const top = idx * ROW_H;
    if (top < el.scrollTop || top + ROW_H > el.scrollTop + el.clientHeight) {
      el.scrollTop = Math.max(0, top - el.clientHeight / 3);
    }
  }, [activeSid, p.subtitles]);
  // N10：展开的历史行（HIST_H）会推移其下方所有行的偏移——窗口计算与占位都要计入
  const histIdx = histOpen ? p.subtitles.findIndex((s) => s.id === histOpen) : -1;
  const histAbove = histIdx >= 0 && (histIdx + 1) * ROW_H + HIST_H <= scrollTop;
  const effTop = scrollTop - (histAbove ? HIST_H : 0);
  const start = Math.max(0, Math.floor(effTop / ROW_H) - OVERSCAN);
  const end = Math.min(n, Math.ceil((effTop + viewH) / ROW_H) + OVERSCAN);
  const visible = p.subtitles.slice(start, end);
  const topPad = start * ROW_H + (histIdx >= 0 && histIdx < start ? HIST_H : 0);
  const bottomPad = (n - end) * ROW_H + (histIdx >= end ? HIST_H : 0);

  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column" }}>
      <div className="row" style={{ gap: 4, padding: "4px 6px", flexWrap: "wrap",
                                    borderBottom: "1px solid var(--border)" }}>
        <input value={p.search.q} placeholder="搜索字幕…" aria-label="搜索字幕"
               style={{ width: 150, minHeight: 24, padding: "2px 6px" }}
               onChange={(e) => p.search.onQ(e.target.value)} />
        <label className="small-text" style={{ display: "flex", alignItems: "center", gap: 3 }}>
          <input type="checkbox" checked={p.search.regex}
                 onChange={(e) => p.search.onRegex(e.target.checked)} />正则
        </label>
        <span className="dim small-text">{p.search.q ? `${p.search.matches.length} 匹配` : ""}</span>
        <button className="small ghost" disabled={!p.search.matches.length} aria-label="上一个匹配"
                onClick={() => p.search.onJump(-1)}>↑</button>
        <button className="small ghost" disabled={!p.search.matches.length} aria-label="下一个匹配"
                onClick={() => p.search.onJump(1)}>↓</button>
        <button className="small" disabled={!p.search.matches.length}
                onClick={p.search.onSelectMatches}>全选匹配</button>
        {p.search.err && (
          <div className="small-text" role="alert" style={{ color: "var(--err)", width: "100%" }}>
            {p.search.err}
          </div>
        )}
      </div>
      <div ref={wrapRef} style={{ overflow: "auto", flex: 1, minHeight: 0 }}>
      <table className="list" aria-rowcount={n + 1}
             style={{ tableLayout: "fixed", width: "100%" }}>
        <thead>
          <tr>
            <th style={{ width: 28 }}></th>
            <th style={{ width: 190 }}>时间</th>
            <th>文本</th>
            <th style={{ width: 250 }}>配音</th>
            <th style={{ width: 120 }}>操作</th>
          </tr>
        </thead>
        <tbody>
          {start > 0 && <tr style={{ height: topPad }} aria-hidden="true"><td colSpan={5} /></tr>}
          {visible.map((s, vi) => {
            const sel = p.selection.has(s.id);
            const tts = s.audio.tts, cv = s.audio.cv;
            const used = s.audio.selected_source;
            const [label, cls] = STATUS_LABEL[tts.status] || ["?", ""];
            const busy = p.busySids.has(s.id);
            const overlap = overlapSet.has(s.id);
            return [
              <tr key={s.id} aria-rowindex={start + vi + 2}
                  style={{ height: ROW_H,
                           background: activeSid === s.id ? "var(--bg-raised)"
                             : matchSet.has(s.id) ? "rgba(255,190,60,.10)" : undefined }}
                  className={`${sel ? "selected" : ""} ${p.currentSid === s.id ? "current" : ""} ${overlap ? "overlap" : ""}`}
                  onClick={(e) => { p.onSelect(s.id, { shift: e.shiftKey, ctrl: e.ctrlKey || e.metaKey }); p.onSeek(s.start_ms); }}>
                <td onClick={(e) => e.stopPropagation()}>
                  <input type="checkbox" checked={sel} aria-label="选择字幕"
                         onChange={(e) => p.onSelect(s.id, { shift: (e.nativeEvent as MouseEvent).shiftKey, ctrl: true })} />
                </td>
                <td onClick={(e) => e.stopPropagation()}>
                  <div className="row" style={{ gap: 4 }}>
                    <TimeCell value={s.start_ms} onCommit={(ms) => p.onPatch(s.id, { start_ms: ms })} />
                    <span className="dim">→</span>
                    <TimeCell value={s.end_ms} onCommit={(ms) => p.onPatch(s.id, { end_ms: ms })} />
                  </div>
                  <div className="dim small-text">
                    {s.origin !== "asr" ? s.origin : ""}
                    {overlap && <span style={{ color: "var(--err)" }}> 重叠</span>}
                  </div>
                </td>
                <td onClick={(e) => e.stopPropagation()}>
                  <TextCell s={s} onPatch={p.onPatch} />
                </td>
                <td onClick={(e) => e.stopPropagation()}>
                  <div className="row" style={{ flexWrap: "wrap", gap: 4 }}>
                    <span className={`badge ${cls}`} title={tts.error || ""}>{busy ? "生成中…" : label}</span>
                    {(tts.status === "ready" || tts.status === "stale") && tts.url &&
                      <button className="small ghost" aria-label="试听 TTS"
                              title={tts.status === "stale" ? "试听旧配音（stale，不参与导出）" : undefined}
                              onClick={() => p.onPlayAudio(tts.url!)}>▶</button>}
                    <VoiceTag slot={tts} />
                  </div>
                  <div className="row small-text" style={{ gap: 4, marginTop: 2, flexWrap: "wrap" }}>
                    {cv.status === "ready" ? (
                      <>
                        <span className="dim">导出用:</span>
                        <button className={`small ${used === "tts" ? "primary" : ""}`}
                                onClick={() => p.onSelectSource(s.id, "tts")}>TTS</button>
                        <button className={`small ${used === "cv" ? "primary" : ""}`}
                                onClick={() => p.onSelectSource(s.id, "cv")}>CV</button>
                        {cv.url && <button className="small ghost" aria-label="试听 CV" onClick={() => p.onPlayAudio(cv.url!)}>▶CV</button>}
                        {used === "tts" && <span className="dim">CV 已生成（未选用）</span>}
                        <VoiceTag slot={cv} />
                      </>
                    ) : cv.status === "failed" ? (
                      <span className="badge err" title={cv.error || ""}>CV 失败</span>
                    ) : cv.status === "pending" || cv.status === "running" ? (
                      <span className="badge busy">CV 生成中</span>
                    ) : null}
                    {(tts.history.length > 0 || cv.history.length > 0) && (
                      <button className="small ghost" onClick={() => setHistOpen(histOpen === s.id ? null : s.id)}>
                        历史({tts.history.length + cv.history.length})
                      </button>
                    )}
                  </div>
                </td>
                <td onClick={(e) => e.stopPropagation()}>
                  <div className="row" style={{ gap: 2, flexWrap: "wrap" }}>
                    <button className="small" title="生成 TTS 配音（默认）" disabled={busy}
                            onClick={() => p.onGenTts(s.id)}>🔊</button>
                    <button className="small" title={s.cv_eligible ? (p.cvAvailable ? "用 CV 生成（原视频音频变声，需显式选用）" : "本地变声不可用") : `CV 不可用：${s.cv_ineligible_reason}`}
                            disabled={!s.cv_eligible || !p.cvAvailable || busy}
                            onClick={() => p.onGenCv(s.id)}>🎭</button>
                    <button className="small" title={s.audio[used].status === "ready" && s.audio[used].duration_ms
                            ? "对齐音频时长（end = start + 选用槽音频时长，可撤销）"
                            : `不可对齐：选用槽（${used}）音频未就绪或时长未知`}
                            disabled={!(s.audio[used].status === "ready" && s.audio[used].duration_ms)}
                            onClick={() => p.onAlign(s.id)}>⏱</button>
                    <button className="small danger" title="删除" onClick={() => p.onDelete(s.id)}>✕</button>
                  </div>
                </td>
              </tr>,
              histOpen === s.id ? (
                <tr key={s.id + ":hist"} style={{ height: HIST_H }}>
                  <td></td>
                  <td colSpan={4} style={{ background: "var(--bg-raised)" }}>
                    <div className="small-text" style={{ maxHeight: HIST_H - 12, overflow: "auto" }}>
                      {(["tts", "cv"] as const).map((src) =>
                        s.audio[src].history.map((h) => (
                          <div key={h.id} className="row" style={{ margin: "3px 0" }}>
                            <span className="badge">{src.toUpperCase()}</span>
                            <span>{h.voice_name}</span>
                            {h.is_a23 === false && <span className="badge warn">非 a23</span>}
                            <span className="dim mono">{h.duration_ms ? fmtMs(h.duration_ms) : "?"}</span>
                            <span className="dim">替换于 {h.superseded_at.replace("T", " ").replace("Z", "")}</span>
                            <button className="small ghost" onClick={() => p.onPlayAudio(h.url)}>▶ 试听</button>
                            <button className="small" onClick={() => p.onRestore(s.id, src, h.id)}>恢复为当前</button>
                          </div>
                        ))
                      )}
                      <div className="dim">历史音频不参与导出；恢复是显式操作，不会自动发生。</div>
                    </div>
                  </td>
                </tr>
              ) : null,
            ];
          })}
          {end < n && <tr style={{ height: bottomPad }} aria-hidden="true"><td colSpan={5} /></tr>}
        </tbody>
      </table>
      {p.subtitles.length === 0 && (
        <div className="dim" style={{ padding: 24, textAlign: "center" }}>
          暂无字幕。上传视频后点「识别字幕」，或点「＋新增」手动添加。
        </div>
      )}
      </div>
    </div>
  );
}

import { useEffect, useRef, useState } from "react";
import { post, get, mediaSrc } from "../api";
import type { ExportItem, ExportWarning, Job } from "../types";
import { fmtBytes } from "../lib/time";
import { toast } from "../toast";

const WARN_LABEL: Record<string, string> = {
  MIXED_VOICE: "多音色混用", VOICE_ENTRY_DELETED: "音色条目已删除（音频保留）",
  MIXED_AUDIO_SOURCE: "TTS/CV 混用",
  NO_AUDIO: "无配音（保留原音轨）", EMPTY_SUBTITLE: "空文本字幕",
  FONT_MISSING: "服务器缺少字体", AUDIO_OVERFLOW: "配音超出字幕时段",
  SUBTITLE_OVERLAP: "字幕时间重叠", AUDIO_OVERLAP: "配音相互重叠",
};

export default function ExportDialog({ wsId, onClose }: { wsId: string; onClose: () => void }) {
  const [warnings, setWarnings] = useState<ExportWarning[] | null>(null);
  const [blocking, setBlocking] = useState<string[] | null>(null);
  const [overlap, setOverlap] = useState<ExportWarning[] | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [exports, setExports] = useState<ExportItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [policy, setPolicy] = useState("keep");
  const timer = useRef<any>(null);

  async function loadExports() {
    try { setExports((await get(`/workspaces/${wsId}/exports`)).items); } catch { /* ignore */ }
  }
  useEffect(() => { loadExports(); return () => clearTimeout(timer.current); }, []);

  async function start() {
    setBusy(true); setBlocking(null); setOverlap(null);
    try {
      // 修订3：取消 ack 门禁；acknowledge_warnings 仅作兼容保留
      const r = await post(`/workspaces/${wsId}/export`,
        { overflow_policy: policy, acknowledge_warnings: true });
      setWarnings(r.warnings || []);
      poll(r.job_id);
    } catch (e: any) {
      if (e.code === "AUDIO_SOURCE_MISSING") {
        setBlocking(e.details?.subtitle_ids || []);
        toast("导出被阻断：有句子选用的音频未就绪（不会回退冒充）", "err");
      } else if (e.code === "AUDIO_OVERLAP") {
        setOverlap(e.details?.warnings || []);
        toast("导出被阻断：配音音频在时间轴上重叠", "err");
      } else toast(e.message, "err");
    } finally { setBusy(false); }
  }

  function poll(jid: string) {
    timer.current = setTimeout(async () => {
      try {
        const j: Job = await get(`/jobs/${jid}`);
        setJob(j);
        if (j.status === "queued" || j.status === "running") poll(jid);
        else if (j.status === "succeeded") { toast("导出完成", "ok"); loadExports(); }
        else toast(`导出失败：${j.error?.message || ""}`, "err");
      } catch { /* ignore */ }
    }, 1200);
  }

  async function download(e: ExportItem) {
    try {
      // H6：原生下载（Content-Disposition attachment），不整文件入内存
      const url = await mediaSrc(e.download_url);
      const a = document.createElement("a");
      a.href = url; a.download = e.filename; a.rel = "noopener"; a.click();
    } catch (err: any) { toast(err.message, "err"); }
  }

  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="modal" style={{ width: 560 }} onClick={(e) => e.stopPropagation()}>
        <div className="row" style={{ marginBottom: 10 }}>
          <h2>导出视频</h2><div className="spacer" />
          <button className="ghost small" onClick={onClose} aria-label="关闭">✕</button>
        </div>

        <div className="field"><span>溢出策略</span>
          <select value={policy} onChange={(e) => setPolicy(e.target.value)} aria-label="溢出策略">
            <option value="keep">keep 保留完整配音</option>
            <option value="truncate">truncate 截断到字幕时段</option>
          </select>
        </div>

        {blocking && (
          <div className="banner err" style={{ borderRadius: 6, margin: "8px 0" }}>
            导出阻断：{blocking.length} 句的 selected_source 指向未就绪音频。请先生成或改回 TTS。
          </div>
        )}
        {overlap && overlap.length > 0 && (
          <div className="banner err" style={{ borderRadius: 6, margin: "8px 0" }}>
            导出阻断：配音音频重叠 {overlap.length} 处。请调整字幕时间或音频时长后重试。
          </div>
        )}

        {warnings && warnings.length > 0 && (
          <div style={{ margin: "8px 0" }}>
            <div className="small-text dim" style={{ marginBottom: 4 }}>
              信息提示 {warnings.length} 项（不阻断导出）：
            </div>
            {warnings.map((w, i) => (
              <div key={i} className="small-text row" style={{ margin: "2px 0" }}>
                <span className="badge">{WARN_LABEL[w.code] || w.code}</span>
                <span className="dim">{w.message || JSON.stringify(w).slice(0, 120)}</span>
              </div>
            ))}
          </div>
        )}

        {job && (job.status === "queued" || job.status === "running") && (
          <div style={{ margin: "10px 0" }}>
            <div className="small-text dim">{job.phase || "排队中"} · {Math.round(job.progress * 100)}%</div>
            <div className="progress"><div style={{ width: `${job.progress * 100}%` }} /></div>
          </div>
        )}
        {job?.status === "succeeded" && <div className="badge ok" style={{ margin: "8px 0" }}>导出完成</div>}
        {job?.status === "failed" && <div className="badge err" style={{ margin: "8px 0" }}>失败：{job.error?.message}</div>}

        <div className="row" style={{ margin: "10px 0" }}>
          {!job || job.status === "failed" ? (
            <button className="primary" disabled={busy}
                    onClick={() => start()}>开始导出</button>
          ) : null}
        </div>

        <h2 style={{ fontSize: 13, margin: "12px 0 6px" }}>历史导出</h2>
        {exports.length === 0 && <div className="dim small-text">暂无</div>}
        {exports.map((e) => (
          <div key={e.id} className="row small-text" style={{ margin: "4px 0" }}>
            <span className="grow">{e.filename}</span>
            <span className="dim">{fmtBytes(e.size_bytes)}</span>
            <button className="small" onClick={() => download(e)}>下载 MP4</button>
          </div>
        ))}
      </div>
    </div>
  );
}

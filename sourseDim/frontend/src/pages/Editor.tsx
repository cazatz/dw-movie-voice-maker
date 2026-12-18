import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { get, post, put, patch, del, mediaSrc, uploadVideo, cachedUser } from "../api";
import type { Job, Peaks, Settings, SubStyle, Subtitle, Voice, WsState } from "../types";
import { fmtMs } from "../lib/time";
import { toast, toggleTheme } from "../toast";
import VideoStage from "../components/VideoStage";
import Timeline from "../components/Timeline";
import SubtitleList from "../components/SubtitleList";
import StyleDrawer from "../components/StyleDrawer";
import ExportDialog from "../components/ExportDialog";
import ReplaceDialog from "../components/ReplaceDialog";

const CLIENT_ID = "web_" + Math.random().toString(36).slice(2, 10);

interface Conflict { currentRev: number; state: any; retry: () => void }
interface TrackedJob { id: string; kind: string; sids: string[]; job?: Job }

// ---- H4：撤销/重做（03 D-15）----
const MAX_UNDO = 50;
type BatchOp = Record<string, any>;
interface UndoEntry { label: string; undoOps: BatchOp[]; redoOps: BatchOp[]; ts: number; key?: string }

/** 字幕快照 → 批量 restore op（存在则更新，不存在则按原 id 插回）。 */
function snap(s: Subtitle): BatchOp {
  const t = s.audio.tts, c = s.audio.cv;
  return {
    op: "restore", id: s.id, start_ms: s.start_ms, end_ms: s.end_ms, text: s.text,
    origin: s.origin, asr_text: s.asr_text, asr_start_ms: s.asr_start_ms,
    asr_end_ms: s.asr_end_ms, words: s.words ?? null,
    audio_status: t.status, audio_error: t.error, audio_dur_ms: t.duration_ms,
    audio_voice_id: t.voice_id ?? null, audio_voice_kind: t.voice_kind ?? null,
    audio_voice_entry_id: t.voice_entry_id, audio_voice_name: t.voice_name,
    audio_is_a23: t.produces_a23 ?? null, audio_gen_at: t.generated_at,
    cv_status: c.status, cv_error: c.error, cv_dur_ms: c.duration_ms,
    cv_gen_at: c.generated_at, cv_voice_entry_id: c.voice_entry_id,
    cv_voice_name: c.voice_name, selected_source: s.audio.selected_source,
  };
}

export default function Editor() {
  const { wsId = "" } = useParams();
  const [st, setSt] = useState<WsState | null>(null);
  const [subs, setSubs] = useState<Subtitle[]>([]);
  const [style, setStyle] = useState<SubStyle | null>(null);
  const [rev, setRev] = useState(0);
  const revRef = useRef(0);
  const [selection, setSelection] = useState<Set<string>>(new Set());
  const lastClicked = useRef<string | null>(null);
  const [currentTime, setCurrentTime] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [peaks, setPeaks] = useState<Int8Array | null>(null);
  const [pps, setPps] = useState(100);
  const [voices, setVoices] = useState<Voice[]>([]);
  const [voiceId, setVoiceId] = useState<string | null>(null);
  const [settings, setSettings] = useState<Settings | null>(null);
  const [occupants, setOccupants] = useState<{ username: string }[]>([]);
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [jobs, setJobs] = useState<TrackedJob[]>([]);
  const [showStyle, setShowStyle] = useState(false);
  const [showExport, setShowExport] = useState(false);
  const [showReplace, setShowReplace] = useState(false);
  // 修订1：搜索状态（纯文本/正则、计数、跳转、全选匹配）
  const [searchQ, setSearchQ] = useState("");
  const [searchRegex, setSearchRegex] = useState(false);
  const [searchIdx, setSearchIdx] = useState(0);
  // 修订2：预览音轨
  const [track, setTrack] = useState<"original" | "dub" | "tts" | "cv">("original");
  const trackTouched = useRef(false);
  const [uploadPct, setUploadPct] = useState<number | null>(null);
  const [loadErr, setLoadErr] = useState("");
  const seekRef = useRef<((ms: number) => void) | null>(null);
  const playRef = useRef<(() => void) | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const styleTimer = useRef<any>(null);
  const subsRef = useRef(subs); subsRef.current = subs;
  const undoRef = useRef<UndoEntry[]>([]);
  const redoRef = useRef<UndoEntry[]>([]);
  const [undoCount, setUndoCount] = useState(0);
  const [redoCount, setRedoCount] = useState(0);
  const syncCounts = () => {
    setUndoCount(undoRef.current.length); setRedoCount(redoRef.current.length);
  };

  // 切换工作区 → 清空撤销/重做栈（快照属于上一个工作区）
  useEffect(() => {
    undoRef.current = []; redoRef.current = []; syncCounts();
  }, [wsId]);

  const setRevBoth = (r: number) => { revRef.current = r; setRev(r); };

  const applyState = useCallback((s: WsState) => {
    setSt(s); setSubs(s.subtitles); setStyle(s.style); setRevBoth(s.rev);
    setOccupants(s.workspace.occupants || []);
  }, []);

  const reload = useCallback(async () => {
    try {
      const s = await get<WsState>(`/workspaces/${wsId}/state`);
      applyState(s);
      if (s.media?.duration_ms) {
        get<Peaks>(`/workspaces/${wsId}/peaks`).then((pk) => {
          const bin = atob(pk.data);
          const arr = new Int8Array(bin.length);
          for (let i = 0; i < bin.length; i++) arr[i] = (bin.charCodeAt(i) << 24) >> 24;
          // L-3：内容未变复用旧引用，避免 wavesurfer 因 peaks 引用变化重建丢缩放
          setPeaks((prev) => {
            if (prev && prev.length === arr.length) {
              let same = true;
              for (let i = 0; i < arr.length; i++) if (prev[i] !== arr[i]) { same = false; break; }
              if (same) return prev;
            }
            return arr;
          });
          setPps(pk.peaks_per_second);
        }).catch(() => {});
      }
    } catch (e: any) { setLoadErr(e.message); }
  }, [wsId, applyState]);

  useEffect(() => { reload(); }, [reload]);
  useEffect(() => {
    get("/voices").then((r) => {
      setVoices(r.items);
      setVoiceId((v) => v ?? r.default_voice_entry_id);
    }).catch(() => {});
    get("/settings").then(setSettings).catch(() => {});
    // 恢复管理员标记（登录响应不含 is_admin）
    get("/auth/me").then((r) => {
      localStorage.setItem("dwmv_user", JSON.stringify({ ...cachedUser(), ...r.user }));
    }).catch(() => {});
  }, [wsId]);

  // 心跳 20s：占用标记 + 外部修改检测
  useEffect(() => {
    const beat = async () => {
      try {
        const r = await post(`/workspaces/${wsId}/heartbeat`, { client_id: CLIENT_ID });
        setOccupants(r.occupants || []);
        if (r.rev !== revRef.current && !conflict) {
          const s = await get<WsState>(`/workspaces/${wsId}/state`);
          applyState(s);
        }
      } catch { /* ignore */ }
    };
    beat();
    const t = setInterval(beat, 20000);
    return () => { clearInterval(t); post(`/workspaces/${wsId}/leave`, { client_id: CLIENT_ID }).catch(() => {}); };
  }, [wsId, conflict, applyState]);

  // ---- 写操作统一入口：base_rev + 409 冲突处理（FR-5.8） ----
  const mutate = useCallback(async (
    fn: (baseRev: number) => Promise<any>,
    apply: (r: any) => void,
    forceRev?: number,
  ): Promise<boolean> => {
    try {
      const r = await fn(forceRev ?? revRef.current);
      if (r?.rev != null) setRevBoth(r.rev);
      apply(r);
      setConflict(null);
      return true;
    } catch (e: any) {
      if (e.status === 409 && e.details?.current_rev != null) {
        const cur = e.details.current_rev;
        setConflict({
          currentRev: cur, state: e.details.state,
          retry: () => mutate(fn, apply, cur),
        });
      } else toast(e.message || "操作失败", "err");
      return false;
    }
  }, []);

  // ---- H4：撤销/重做栈 ----
  const pushUndo = (label: string, undoOps: BatchOp[], redoOps: BatchOp[], key?: string) => {
    const stack = undoRef.current;
    const last = stack[stack.length - 1];
    if (key && last && last.key === key && Date.now() - last.ts < 2000) {
      // 同一目标的连续编辑（拖拽/连续输入）合并为一条，避免刷爆栈
      last.redoOps = redoOps; last.ts = Date.now();
    } else {
      stack.push({ label, undoOps, redoOps, ts: Date.now(), key });
      if (stack.length > MAX_UNDO) stack.shift();
    }
    redoRef.current = [];
    syncCounts();
  };

  const runOps = (ops: BatchOp[]) =>
    mutate((base) => post(`/workspaces/${wsId}/subtitles/batch`, { ops, base_rev: base }),
      (r) => setSubs(r.items));

  const doUndo = async () => {
    const e = undoRef.current[undoRef.current.length - 1];
    if (!e) { toast("没有可撤销的操作", "info"); return; }
    if (!(await runOps(e.undoOps))) {
      // N11：冲突后载入最新 rev，重试仍走 doUndo（成功后才移栈），保证栈一致
      setConflict(null); await refreshSubs().catch(() => {});
      toast("撤销未生效：工作区已被他人修改，已载入最新", "err",
            { label: "重试", run: () => doUndo() });
      return;
    }
    undoRef.current.pop(); redoRef.current.push(e); syncCounts();
    toast(`已撤销：${e.label}`, "ok");
  };

  const doRedo = async () => {
    const e = redoRef.current[redoRef.current.length - 1];
    if (!e) { toast("没有可重做的操作", "info"); return; }
    if (!(await runOps(e.redoOps))) {
      setConflict(null); await refreshSubs().catch(() => {});
      toast("重做未生效：工作区已被他人修改，已载入最新", "err",
            { label: "重试", run: () => doRedo() });
      return;
    }
    redoRef.current.pop(); undoRef.current.push(e); syncCounts();
    toast(`已重做：${e.label}`, "ok");
  };

  const replaceItem = (item: Subtitle) =>
    setSubs((xs) => xs.map((s) => (s.id === item.id ? item : s)));

  const refreshSubs = useCallback(async () => {
    const r = await get(`/workspaces/${wsId}/subtitles`);
    setSubs(r.items); setRevBoth(r.rev);
  }, [wsId]);

  // ---- 任务轮询 ----
  const trackJob = useCallback((id: string, kind: string, sids: string[]) => {
    setJobs((js) => [...js, { id, kind, sids }]);
    const poll = async () => {
      try {
        const j: Job = await get(`/jobs/${id}`);
        setJobs((js) => js.map((x) => (x.id === id ? { ...x, job: j } : x)));
        if (j.status === "queued" || j.status === "running") { setTimeout(poll, 1500); return; }
        setJobs((js) => js.filter((x) => x.id !== id));
        if (j.status === "succeeded") {
          if (kind === "media") { reload(); toast("视频处理完成", "ok"); }
          else if (kind === "asr") { refreshSubs(); toast(`识别完成：${j.result?.subtitle_count ?? "?"} 条`, "ok"); }
          else { refreshSubs(); toast(`${kind === "cv" ? "CV" : "配音"}完成 ${j.result?.succeeded ?? ""} 条`, "ok"); }
        } else if (j.status === "failed") {
          toast(`任务失败：${j.error?.message || ""}`, "err");
          refreshSubs().catch(() => {});
        }
      } catch { setJobs((js) => js.filter((x) => x.id !== id)); }
    };
    setTimeout(poll, 800);
  }, [reload, refreshSubs]);

  const busySids = useMemo(() => {
    const s = new Set<string>();
    for (const j of jobs) if (j.kind === "tts" || j.kind === "cv") j.sids.forEach((x) => s.add(x));
    return s;
  }, [jobs]);

  // ---- 选择 ----
  const onSelect = useCallback((sid: string, ev: { shift: boolean; ctrl: boolean }) => {
    setSelection((prev) => {
      const next = new Set(prev);
      const list = subsRef.current;
      if (ev.shift && lastClicked.current) {
        const a = list.findIndex((s) => s.id === lastClicked.current);
        const b = list.findIndex((s) => s.id === sid);
        if (a >= 0 && b >= 0) {
          for (let i = Math.min(a, b); i <= Math.max(a, b); i++) next.add(list[i].id);
          return next;
        }
      }
      if (ev.ctrl) { next.has(sid) ? next.delete(sid) : next.add(sid); }
      else { next.clear(); next.add(sid); }
      return next;
    });
    lastClicked.current = sid;
  }, []);

  // ---- 字幕操作（全部登记撤销/重做）----
  const patchSub = (sid: string, changes: any) => {
    const before = subsRef.current.find((s) => s.id === sid);
    return mutate((base) => patch(`/workspaces/${wsId}/subtitles/${sid}`, { ...changes, base_rev: base }),
      (r) => {
        replaceItem(r.item);
        if (before) pushUndo("编辑字幕", [snap(before)], [snap(r.item)], `patch:${sid}`);
      });
  };

  const addSub = () => {
    const dur = st?.media?.duration_ms || 0;
    const start = Math.min(Math.round(currentTime), Math.max(0, dur - 500));
    mutate((base) => post(`/workspaces/${wsId}/subtitles`,
      { start_ms: start, end_ms: Math.min(start + 2000, dur || start + 2000), text: "", base_rev: base }),
      (r) => {
        setSubs((xs) => [...xs, r.item].sort((a, b) => a.start_ms - b.start_ms));
        pushUndo("新增字幕", [{ op: "delete", id: r.item.id }], [snap(r.item)]);
      });
  };

  const deleteSubs = (ids: string[]) => {
    if (!ids.length) return;
    const befores = subsRef.current.filter((s) => ids.includes(s.id));
    mutate((base) => post(`/workspaces/${wsId}/subtitles/batch`,
      { ops: ids.map((id) => ({ op: "delete", id })), base_rev: base }),
      (r) => {
        setSubs(r.items); setSelection(new Set());
        pushUndo(`删除 ${ids.length} 条字幕`, befores.map(snap),
          ids.map((id) => ({ op: "delete", id })));
        toast(`已删除 ${ids.length} 条字幕`, "ok", { label: "撤销", run: () => { doUndo(); } });
      });
  };

  const splitSub = () => {
    const sid = [...selection][0];
    const s = subs.find((x) => x.id === sid);
    if (!s) { toast("先选中要拆分的一条字幕", "err"); return; }
    const at = currentTime > s.start_ms && currentTime < s.end_ms
      ? Math.round(currentTime) : Math.round((s.start_ms + s.end_ms) / 2);
    mutate((base) => post(`/workspaces/${wsId}/subtitles/${sid}/split`, { at_ms: at, base_rev: base }),
      (r) => {
        setSubs((xs) => [...xs.filter((x) => x.id !== sid), ...r.items].sort((a, b) => a.start_ms - b.start_ms));
        setSelection(new Set(r.items.map((i: Subtitle) => i.id)));
        pushUndo("拆分字幕",
          [{ op: "delete", id: r.items[0].id }, { op: "delete", id: r.items[1].id }, snap(s)],
          [{ op: "delete", id: s.id }, snap(r.items[0]), snap(r.items[1])]);
      });
  };

  const mergeSubs = () => {
    const ids = [...selection];
    if (ids.length < 2) { toast("选中至少 2 条相邻字幕再合并", "err"); return; }
    const befores = subsRef.current.filter((s) => ids.includes(s.id));
    mutate((base) => post(`/workspaces/${wsId}/subtitles/merge`, { ids, base_rev: base }),
      (r) => {
        setSubs((xs) => [...xs.filter((x) => !r.removed_ids.includes(x.id)), r.item].sort((a, b) => a.start_ms - b.start_ms));
        setSelection(new Set([r.item.id]));
        pushUndo("合并字幕",
          [{ op: "delete", id: r.item.id }, ...befores.map(snap)],
          [...r.removed_ids.map((id: string) => ({ op: "delete", id })), snap(r.item)]);
      });
  };

  const doReplace = async (body: any) => {
    const before = subsRef.current;
    await mutate((base) => post(`/workspaces/${wsId}/subtitles/replace`, { ...body, base_rev: base }),
      (r) => {
        setSubs(r.items);
        const after = new Map<string, Subtitle>(r.items.map((s: Subtitle) => [s.id, s]));
        const changed = before.filter((b) => after.has(b.id) && after.get(b.id)!.text !== b.text);
        if (changed.length) {
          pushUndo("批量替换", changed.map(snap), changed.map((b) => snap(after.get(b.id)!)));
        }
        toast(`替换 ${r.matched_count} 处，涉及 ${r.changed_subtitle_count} 条`, "ok");
      });
  };

  // ---- 配音 ----
  const generate = async (mode: "tts" | "cv", ids: string[] | "all") => {
    try {
      const body: any = { mode, subtitle_ids: ids };
      if (voiceId) body.voice_entry_id = voiceId;
      const r = await post(`/workspaces/${wsId}/audio/generate`, body);
      setVoiceId(r.voice_entry_id);
      trackJob(r.job_id, mode, r.accepted);
      const rej = r.rejected?.length ? `，拒绝 ${r.rejected.length} 条` : "";
      const skp = r.skipped?.length ? `，跳过 ${r.skipped.length} 条` : "";
      toast(`${mode === "cv" ? "CV" : "TTS"} 已受理 ${r.accepted.length} 条${rej}${skp}（音色：${r.voice_name}）`, "ok");
      if (mode === "cv") toast("提示：生成 CV 不会自动选用，需在行内显式切换「导出用 CV」", "info");
      refreshSubs().catch(() => {});
    } catch (e: any) { toast(e.message, "err"); }
  };

  const selectSource = (sid: string, source: "tts" | "cv") =>
    mutate((base) => put(`/workspaces/${wsId}/subtitles/${sid}/audio/select`, { source, base_rev: base }),
      (r) => replaceItem(r.item));

  const restore = (sid: string, _source: "tts" | "cv", hid: string) =>
    mutate((base) => post(`/workspaces/${wsId}/subtitles/${sid}/audio/history/${hid}/restore`, { base_rev: base }),
      (r) => { replaceItem(r.item); toast("已恢复历史音频为当前", "ok"); });

  const playAudio = async (url: string) => {
    try {
      audioRef.current?.pause();
      const u = await mediaSrc(url);
      const a = new Audio(u);
      audioRef.current = a;
      a.play();
    } catch (e: any) { toast(e.message, "err"); }
  };

  // ---- 样式（即时预览 + 800ms 防抖保存） ----
  const saveStyle = (s: SubStyle) => {
    clearTimeout(styleTimer.current);
    styleTimer.current = setTimeout(() => {
      mutate((base) => put(`/workspaces/${wsId}/style`, { style: s, base_rev: base }),
        (r) => setStyle(r.style));
    }, 800);
  };

  // ---- 上传 / ASR ----
  const fileRef = useRef<HTMLInputElement>(null);
  async function onUpload(f: File) {
    const replacing = !!st?.media?.duration_ms;
    // B5：替换视频会清空字幕/配音，需用户确认
    if (replacing && !confirm("替换视频将清空当前所有字幕与配音（历史音频一并清除），继续？")) return;
    setUploadPct(0);
    try {
      const r = await uploadVideo(wsId, f, replacing, setUploadPct);
      trackJob(r.job_id, "media", []);
    } catch (e: any) { toast(e.message, "err"); }
    finally { setUploadPct(null); }
  }
  async function startAsr(force = false) {
    try {
      const r = await post(`/workspaces/${wsId}/asr`, force ? { force: true } : {});
      trackJob(r.job_id, "asr", []);
    } catch (e: any) {
      if (e.status === 409 && e.details?.existing_subtitle_count &&
          confirm(`已有 ${e.details.existing_subtitle_count} 条字幕，重新识别将整体替换。继续？`))
        startAsr(true);
      else toast(e.message, "err");
    }
  }

  // ---- 快捷键 ----
  const actionsRef = useRef({ doUndo, doRedo, deleteSubs, selection });
  actionsRef.current = { doUndo, doRedo, deleteSubs, selection };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      const mod = e.ctrlKey || e.metaKey;
      const k = e.key.toLowerCase();
      if (mod && k === "z") {
        e.preventDefault();
        if (e.shiftKey) actionsRef.current.doRedo(); else actionsRef.current.doUndo();
        return;
      }
      if (mod && k === "y") { e.preventDefault(); actionsRef.current.doRedo(); return; }
      if (e.code === "Space") { e.preventDefault(); playRef.current?.(); }
      else if (e.key === "Delete" && actionsRef.current.selection.size) {
        actionsRef.current.deleteSubs([...actionsRef.current.selection]);
      }
      else if (mod && k === "a") {
        e.preventDefault(); setSelection(new Set(subsRef.current.map((s) => s.id)));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const currentSid = useMemo(() => {
    const s = subs.find((x) => x.start_ms <= currentTime && currentTime < x.end_ms);
    return s?.id || null;
  }, [subs, currentTime]);

  // 修订1：搜索匹配（与后端 M9 同防护：长度≤200、拒嵌套量词）
  const searchMatches = useMemo(() => {
    if (!searchQ || searchQ.length > 200) return [] as string[];
    if (searchRegex && /\([^()]*[+*{][^()]*\)\s*[+*{]/.test(searchQ)) return [] as string[];
    let re: RegExp;
    try {
      re = new RegExp(searchRegex ? searchQ : searchQ.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"),
                      searchRegex ? "g" : "gi");
    } catch { return [] as string[]; }
    return subs.filter((s) => { re.lastIndex = 0; return re.test(s.text || ""); }).map((s) => s.id);
  }, [searchQ, searchRegex, subs]);
  useEffect(() => { setSearchIdx(0); }, [searchQ, searchRegex]);
  // 闭环3：搜索栏非法正则/超长提示（role=alert），与 ReplaceDialog 同口径
  const searchErr = useMemo(() => {
    if (!searchQ) return "";
    if (searchQ.length > 200) return "find 超过长度上限 200";
    if (searchRegex && /\([^()]*[+*{][^()]*\)\s*[+*{]/.test(searchQ))
      return "正则含嵌套量词，可能导致灾难性回溯，请简化表达式";
    if (searchRegex) {
      try { new RegExp(searchQ); } catch (e: any) { return "正则非法：" + e.message; }
    }
    return "";
  }, [searchQ, searchRegex]);

  // 修订2：任一配音 ready 后默认自动切「配音·按句选用」（用户手动选过则不抢）
  const anyReady = useMemo(() => subs.some((s) =>
    s.audio.tts.status === "ready" || s.audio.cv.status === "ready"), [subs]);
  useEffect(() => {
    if (anyReady && !trackTouched.current && track === "original") {
      setTrack("dub");
      toast("已有配音就绪，预览自动切换为「配音·按句选用」", "info");
    }
  }, [anyReady, track]);

  // 修订5：对齐音频时长（end = start + selected_source 音频时长），走 batch 可撤销
  const alignDurations = (sids: string[]) => {
    const ops: BatchOp[] = [], undo: BatchOp[] = [], redo: BatchOp[] = [];
    for (const sid of sids) {
      const s = subs.find((x) => x.id === sid);
      if (!s) continue;
      const slot = s.audio[s.audio.selected_source];
      if (!slot || slot.status !== "ready" || !slot.duration_ms) continue;
      const newEnd = s.start_ms + slot.duration_ms;
      if (newEnd === s.end_ms) continue;
      undo.push(snap(s));
      redo.push({ ...snap(s), end_ms: newEnd });
      ops.push({ op: "update", id: sid, end_ms: newEnd });
    }
    if (!ops.length) { toast("没有可对齐的句子（需选用槽音频 ready 且时长已知）", "info"); return; }
    pushUndo(`对齐 ${ops.length} 句音频时长`, undo, redo);
    runOps(ops);
  };
  // 闭环4：批量对齐置灰条件——选中句至少一句选用槽 ready 且时长已知
  const alignableSel = useMemo(() => [...selection].some((id) => {
    const s = subs.find((x) => x.id === id);
    if (!s) return false;
    const sl = s.audio[s.audio.selected_source];
    return sl.status === "ready" && !!sl.duration_ms;
  }), [selection, subs]);

  const activeJob = jobs[0]?.job;
  const cvAvailable = !!settings?.cv.available;
  const dur = st?.media?.duration_ms || 0;
  const selectedVoice = voices.find((v) => v.id === voiceId);

  if (loadErr) return <div style={{ padding: 24 }}>加载失败：{loadErr} <Link to="/workspaces">返回</Link></div>;
  if (!st || !style) return <div style={{ padding: 24 }} className="dim">加载中…</div>;

  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column" }}>
      <div className="topbar">
        <Link to="/workspaces"><button className="ghost small">← 返回</button></Link>
        <strong>{st.workspace.name}</strong>
        <span className="badge">rev {rev}</span>
        {occupants.length > 0 && (
          <span className="badge busy">● {occupants.map((o) => o.username).join("、")} 使用中</span>
        )}
        <div className="spacer" />
        {activeJob && <span className="badge busy">{activeJob.phase || activeJob.status} {activeJob.done}/{activeJob.total}</span>}
        <span className="dim small-text">{conflict ? "有冲突" : "已同步"}</span>
        <button className="ghost small" onClick={toggleTheme} aria-label="切换主题">◐</button>
        <span className="dim small-text">{cachedUser()?.username}</span>
      </div>

      {conflict && (
        <div className="banner err" role="alert">
          其他人已修改了这个工作区（当前 rev {conflict.currentRev}，你的 rev {rev}）。本地修改未丢失。
          <button className="small primary" autoFocus onClick={async () => {
            if (conflict.state) {
              setSubs(conflict.state.subtitles); setStyle(conflict.state.style);
              setRevBoth(conflict.state.rev);
            } else await reload();
            setConflict(null); toast("已载入最新状态", "ok");
          }}>载入最新</button>
          <button className="small" onClick={() => conflict.retry()}>保留我的修改并覆盖</button>
        </div>
      )}

      <div className="toolbar">
        <button className="small" onClick={addSub}>＋ 新增</button>
        <button className="small" onClick={splitSub} disabled={selection.size !== 1}>拆分</button>
        <button className="small" onClick={mergeSubs} disabled={selection.size < 2}>合并</button>
        <button className="small" onClick={() => setShowReplace(true)}>批量替换</button>
        <span className="dim">|</span>
        <button className="small" onClick={doUndo} disabled={!undoCount}
                title="撤销（Ctrl+Z）">↶ 撤销{undoCount ? `（${undoCount}）` : ""}</button>
        <button className="small" onClick={doRedo} disabled={!redoCount}
                title="重做（Ctrl+Y / Ctrl+Shift+Z）">↷ 重做{redoCount ? `（${redoCount}）` : ""}</button>
        <span className="dim">|</span>
        <button className="small primary" disabled={!subs.length}
                onClick={() => generate("tts", selection.size ? [...selection] : "all")}>
          🔊 生成配音{selection.size ? `（选中 ${selection.size}）` : "（全部）"}
        </button>
        <button className="small" disabled={!selection.size || !cvAvailable}
                title={cvAvailable ? "为选中项生成 CV（独立显式操作；仅未改动句可用）" : `CV 不可用：${settings?.cv.unavailable_reason || ""}`}
                onClick={() => generate("cv", [...selection])}>
          🎭 为选中项生成 CV
        </button>
        <select value={voiceId || ""} onChange={(e) => setVoiceId(e.target.value || null)}
                aria-label="音色选择" style={{ maxWidth: 230 }} title="音色只读列表；增删改仅管理员">
          {voices.map((v) => (
            <option key={v.id} value={v.id}>
              {v.name}{v.is_default ? "（默认）" : ""}{!v.is_a23 ? " ·非a23" : ""}
              {v.capabilities.tts ? "" : " ·仅CV"}{v.capabilities.cv ? " ·可CV" : ""}
            </option>
          ))}
        </select>
        {selectedVoice && !selectedVoice.is_a23 && <span className="badge warn">非 a23（预置男声）</span>}
        <button className="small" disabled={!selection.size || !alignableSel}
                title={!selection.size ? "先选中字幕"
                  : alignableSel ? "end = start + 选用槽音频时长（可撤销）"
                  : "不可对齐：选中句的选用槽音频均未就绪或时长未知"}
                onClick={() => alignDurations([...selection])}>⏱ 对齐音频时长</button>
        <select value={track} aria-label="预览音轨"
                title="预览音轨；配音轨模式下无该来源音频的句一律静音，仅原音轨模式播原音"
                onChange={(e) => { trackTouched.current = true; setTrack(e.target.value as any); }}>
          <option value="original">原音轨</option>
          <option value="dub">配音·按句选用</option>
          <option value="tts">仅TTS</option>
          <option value="cv">仅CV</option>
        </select>
        {(track === "tts" || track === "cv" || track === "dub") && <span className="dim small-text">缺失句静音（仅影响预览）</span>}
        <div className="spacer" />
        {dur > 0 && <button className="small" onClick={() => startAsr()}>识别字幕</button>}
        <button className="small" onClick={() => setShowStyle(true)}>样式</button>
        <button className="small primary" onClick={() => setShowExport(true)} disabled={!dur}>导出</button>
      </div>

      <div style={{ flex: 1, minHeight: 0, display: "flex" }}>
        <div style={{ width: "46%", minWidth: 320, padding: 8, display: "flex", flexDirection: "column", gap: 6, borderRight: "1px solid var(--border)" }}>
          {dur > 0 ? (
            <>
              <div style={{ flex: 1, minHeight: 0, display: "flex", alignItems: "center" }}>
                <VideoStage wsId={wsId} width={st.media.width || 1920} height={st.media.height || 1080}
                  durationMs={dur} mediaVersion={`${st.media.filename || ""}-${st.media.duration_ms || 0}`}
                  subtitles={subs} style={style} currentTime={currentTime} track={track}
                  onTime={setCurrentTime} onPlayState={setPlaying} seekRef={seekRef} playRef={playRef} />
              </div>
              <div className="row">
                <button className="small" onClick={() => playRef.current?.()} aria-label="播放/暂停">
                  {playing ? "⏸" : "▶"}
                </button>
                <span className="mono small-text">{fmtMs(currentTime)} / {fmtMs(dur)}</span>
                <div className="spacer" />
                <span className="dim small-text">空格 播放 · Delete 删除选中（可撤销） · Ctrl+A 全选 · Ctrl+Z/Y 撤销重做</span>
              </div>
            </>
          ) : (
            <div className="panel" style={{ flex: 1, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 12 }}>
              <p className="dim">上传视频开始（≤2GB，≤3 小时）</p>
              <input ref={fileRef} type="file" accept="video/*,.mkv,.flv,.ts" style={{ display: "none" }}
                     onChange={(e) => e.target.files?.[0] && onUpload(e.target.files[0])} />
              <button className="primary" onClick={() => fileRef.current?.click()}>选择视频文件</button>
              {uploadPct != null && (
                <div style={{ width: "70%" }}>
                  <div className="progress"><div style={{ width: `${uploadPct * 100}%` }} /></div>
                  <div className="dim small-text" style={{ textAlign: "center" }}>{Math.round(uploadPct * 100)}%</div>
                </div>
              )}
            </div>
          )}
        </div>
        <div style={{ flex: 1, minWidth: 0 }}>
          <SubtitleList subtitles={subs} selection={selection} currentSid={currentSid}
            cvAvailable={cvAvailable} busySids={busySids}
            onSelect={onSelect} onSeek={(ms) => seekRef.current?.(ms)}
            onPatch={patchSub}
            onGenTts={(sid) => generate("tts", [sid])}
            onGenCv={(sid) => generate("cv", [sid])}
            onSelectSource={selectSource} onPlayAudio={playAudio}
            onRestore={restore} onDelete={(sid) => deleteSubs([sid])}
            onAlign={(sid) => alignDurations([sid])}
            search={{ q: searchQ, regex: searchRegex, matches: searchMatches, idx: searchIdx, err: searchErr,
              onQ: setSearchQ, onRegex: setSearchRegex,
              onJump: (d) => setSearchIdx((i) => searchMatches.length
                ? (i + d + searchMatches.length) % searchMatches.length : 0),
              onSelectMatches: () => setSelection(new Set(searchMatches)) }} />
        </div>
      </div>

      <Timeline wsId={wsId} peaks={peaks} peaksPerSecond={pps} durationMs={dur} subtitles={subs}
        currentTime={currentTime} playing={playing} selection={selection}
        onSeek={(ms) => seekRef.current?.(ms)} onSelect={onSelect}
        onTimeChange={(sid, start, end) => patchSub(sid, { start_ms: start, end_ms: end })} />

      {showStyle && <StyleDrawer style={style} onChange={setStyle} onSave={saveStyle} onClose={() => setShowStyle(false)} />}
      {showExport && <ExportDialog wsId={wsId} onClose={() => setShowExport(false)} />}
      {showReplace && <ReplaceDialog subtitles={subs} selection={selection} matchIds={searchMatches} onReplace={doReplace} onClose={() => setShowReplace(false)} />}
    </div>
  );
}

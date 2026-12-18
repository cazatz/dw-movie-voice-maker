import { useMemo, useState } from "react";
import type { Subtitle } from "../types";
import { toast } from "../toast";

interface Props {
  subtitles: Subtitle[]; selection: Set<string>; matchIds: string[];
  onReplace: (body: any) => Promise<void>;
  onClose: () => void;
}

export default function ReplaceDialog({ subtitles, selection, matchIds, onReplace, onClose }: Props) {
  const [find, setFind] = useState("");
  const [repl, setRepl] = useState("");
  const [regex, setRegex] = useState(false);
  const [cs, setCs] = useState(true);
  const [scope, setScope] = useState<"all" | "selection" | "search">("all");
  const [busy, setBusy] = useState(false);

  const scopeIds = scope === "selection" ? [...selection] : matchIds;
  const preview = useMemo(() => {
    if (!find) return { count: 0, err: "" };
    // M9：与后端一致的防护——长度上限 200 + 拒绝嵌套量词（灾难性回溯），预览阶段就拦下
    if (find.length > 200) return { count: 0, err: "find 超过长度上限 200" };
    if (regex && /\([^()]*[+*{][^()]*\)\s*[+*{]/.test(find))
      return { count: 0, err: "正则含嵌套量词，可能导致灾难性回溯，请简化表达式" };
    try {
      const re = new RegExp(regex ? find : find.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), cs ? "g" : "gi");
      const rows = scope === "all" ? subtitles : subtitles.filter((s) => scopeIds.includes(s.id));
      let n = 0;
      for (const s of rows) n += (s.text.match(re) || []).length;
      return { count: n, err: "" };
    } catch (e: any) { return { count: 0, err: "正则非法：" + e.message }; }
  }, [find, regex, cs, scope, subtitles, scopeIds]);

  async function run() {
    if (!find || preview.err || busy) return;
    setBusy(true);
    try {
      await onReplace({
        find, replace: repl, regex, case_sensitive: cs,
        scope: scope === "all" ? "all" : "selection",
        ids: scope === "all" ? [] : scopeIds,
      });
      onClose();
    } catch (e: any) { toast(e.message, "err"); }
    finally { setBusy(false); }
  }

  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h2 style={{ marginBottom: 10 }}>批量替换</h2>
        <div className="field"><span>查找</span>
          <input autoFocus className="grow" value={find} onChange={(e) => setFind(e.target.value)} /></div>
        <div className="field"><span>替换为</span>
          <input className="grow" value={repl} onChange={(e) => setRepl(e.target.value)} /></div>
        <div className="row" style={{ margin: "8px 0" }}>
          <label><input type="checkbox" checked={regex} onChange={(e) => setRegex(e.target.checked)} />正则</label>
          <label><input type="checkbox" checked={cs} onChange={(e) => setCs(e.target.checked)} />区分大小写</label>
          <select value={scope} onChange={(e) => setScope(e.target.value as any)} aria-label="作用范围">
            <option value="all">全部字幕</option>
            <option value="selection">当前选中（{selection.size}）</option>
            <option value="search">搜索匹配（{matchIds.length}）</option>
          </select>
        </div>
        {preview.err
          ? <div className="small-text" role="alert" style={{ color: "var(--err)" }}>{preview.err}</div>
          : <div className="small-text dim">将替换 {preview.count} 处</div>}
        <div className="row" style={{ marginTop: 12, justifyContent: "flex-end" }}>
          <button onClick={onClose}>取消</button>
          <button className="primary" disabled={busy || !find || !!preview.err || preview.count === 0}
                  onClick={run}>替换</button>
        </div>
      </div>
    </div>
  );
}

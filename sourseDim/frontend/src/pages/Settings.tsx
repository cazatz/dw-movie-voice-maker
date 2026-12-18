import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { get, put, del } from "../api";
import { toast } from "../toast";
import type { Settings as T } from "../types";

export default function Settings() {
  const [s, setS] = useState<T | null>(null);
  const [err, setErr] = useState("");
  const [keyInfo, setKeyInfo] = useState<any>(null);
  const [keyInput, setKeyInput] = useState("");
  const [keyBusy, setKeyBusy] = useState(false);
  useEffect(() => { get("/settings").then(setS).catch((e) => setErr(e.message)); }, []);
  const loadKey = () => get("/settings/apikey").then(setKeyInfo).catch(() => {});
  useEffect(() => { loadKey(); }, []);

  async function saveKey() {
    if (!keyInput.trim() || keyBusy) return;
    setKeyBusy(true);
    try {
      const r = await put("/settings/apikey", { api_key: keyInput.trim() });
      setKeyInfo(r); setKeyInput(""); toast("已保存自有 Key（优先于系统 Key）", "ok");
    } catch (e: any) { toast(e.message, "err"); }
    finally { setKeyBusy(false); }
  }
  async function clearKey() {
    if (keyBusy) return;
    setKeyBusy(true);
    try {
      const r = await del("/settings/apikey");
      setKeyInfo(r); toast("已清除自有 Key，回落系统 Key", "ok");
    } catch (e: any) { toast(e.message, "err"); }
    finally { setKeyBusy(false); }
  }

  return (
    <div style={{ maxWidth: 640, margin: "0 auto", padding: 16 }}>
      <div className="row" style={{ marginBottom: 16 }}>
        <h1>系统设置（只读）</h1><div className="spacer" />
        <Link to="/workspaces"><button className="ghost small">← 返回</button></Link>
      </div>
      {err && <div className="banner err">{err}</div>}
      {s && (
        <>
          <div className="panel" style={{ padding: 16, marginBottom: 12 }}>
            <h2 style={{ marginBottom: 8 }}>配音</h2>
            <div className="field"><span>默认生成方式</span><span className="badge accent">纯 TTS（固定，不可配置）</span></div>
            <div className="field"><span>默认音色条目</span><span>{s.dubbing.default_voice_name || "未播种"}</span></div>
            <div className="field"><span>音色类型</span>
              <span className={`badge ${s.dubbing.produces_a23 ? "ok" : "warn"}`}>
                {s.dubbing.tts_voice_kind === "preset" ? "预置（非 a23）" : "复刻（a23）"}
              </span></div>
            {s.dubbing.not_a23_warning && (
              <div className="banner warn" style={{ borderRadius: 6 }}>{s.dubbing.not_a23_warning}</div>
            )}
            <p className="dim small-text">CV 永远非默认：仅字幕未改动的句子可显式选择「用 CV 生成」，生成后还需显式选用。</p>
          </div>
          <div className="panel" style={{ padding: 16 }}>
            <h2 style={{ marginBottom: 8 }}>本地变声（CV 可选项）</h2>
            <div className="field"><span>部署开关</span><span>{s.cv.enabled ? "已启用" : "未启用"}</span></div>
            <div className="field"><span>当前可用</span>
              <span className={`badge ${s.cv.available ? "ok" : "err"}`}>{s.cv.available ? "可用" : "不可用"}</span></div>
            {!s.cv.available && <div className="dim small-text">原因：{s.cv.unavailable_reason}</div>}
            <div className="field"><span>并发</span><span>{s.cv.concurrency}</span></div>
          </div>
          <div className="panel" style={{ padding: 16, marginTop: 12 }}>
            <h2 style={{ marginBottom: 8 }}>自有 API Key（可选）</h2>
            <div className="field"><span>当前生效</span>
              <span className="badge">{keyInfo?.set ? `自有 Key ${keyInfo.masked || ""}` : `系统 Key（${keyInfo?.source || "…"}）`}</span></div>
            <div className="row" style={{ gap: 6, margin: "8px 0" }}>
              <input type="password" className="grow" value={keyInput} placeholder="输入你的百炼 API Key"
                     aria-label="自有 API Key" autoComplete="off"
                     onChange={(e) => setKeyInput(e.target.value)} />
              <button className="primary" disabled={keyBusy || !keyInput.trim()} onClick={saveKey}>保存</button>
              <button className="danger" disabled={keyBusy || !keyInfo?.set} onClick={clearKey}>清除</button>
            </div>
            <p className="dim small-text">优先级：自有 Key &gt; 管理页覆盖 &gt; 环境变量 &gt; secrets.env。Key 仅存本机（600 权限），掩码回显、审计不留明文；无效 Key 会被上游拒绝并明确提示，不静默回落。</p>
          </div>
        </>
      )}
    </div>
  );
}

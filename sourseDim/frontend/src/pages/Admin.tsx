import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { get, put, post, del, form, blobUrl, cachedUser } from "../api";
import { toast } from "../toast";

// P1：管理后台（配置 + 音色条目管理）。非管理员 → 403 ADMIN_REQUIRED 提示。
export default function Admin() {
  const [tab, setTab] = useState<"config" | "voices">("config");
  const [cfg, setCfg] = useState<any>(null);
  const [denied, setDenied] = useState(false);
  const [voices, setVoices] = useState<any[]>([]);
  const [creating, setCreating] = useState(false);
  const [testResults, setTestResults] = useState<any[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [admins, setAdmins] = useState<string[]>([]);
  const [targets, setTargets] = useState<string[]>(["asr_short", "asr_long", "tts"]);
  const navigate = useNavigate();

  // L12：非管理员 403 页 3 秒后自动跳回工作区
  useEffect(() => {
    if (!denied) return;
    const t = setTimeout(() => navigate("/workspaces"), 3000);
    return () => clearTimeout(t);
  }, [denied, navigate]);

  const load = useCallback(async () => {
    try {
      setCfg(await get("/admin/config"));
      setVoices((await get("/admin/voices")).items);
      // L12：管理员名单只读展示（来自 app.toml，界面不可增删）
      get("/admin/admins").then((r) => setAdmins(r.admins || [])).catch(() => {});
    } catch (e: any) {
      if (e.code === "ADMIN_REQUIRED" || e.status === 403) setDenied(true);
      else toast(e.message, "err");
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  /** CV 熔断复位：仅熔断打开时可用，且必须二次确认。 */
  async function resetCircuit() {
    if (!confirm("确认复位 CV 熔断？复位后按句 CV 重新可用；若本地变声仍失败会再次熔断。")) return;
    setBusy(true);
    try {
      const r = await post("/admin/cv/circuit/reset",
        { confirm_username: cachedUser()?.username });
      toast(r.was_open ? "已复位 CV 熔断" : "熔断本就未打开", "ok");
      await load();
    } catch (e: any) { toast(e.message, "err"); }
    finally { setBusy(false); }
  }

  async function saveTts(voice: string) {
    try {
      const r = await put("/admin/config", { base_rev: cfg.rev, tts: { voice } });
      setCfg(r); toast("已保存（内置音色条目同步更新）", "ok");
    } catch (e: any) { toast(e.message, "err"); }
  }

  async function runTest() {
    if (!targets.length) { toast("至少选择一个测试目标", "err"); return; }
    setBusy(true);
    try {
      const r = await post("/admin/test", { mode: "saved", targets });
      setTestResults(r.results);
    } catch (e: any) { toast(e.message, "err"); }
    finally { setBusy(false); }
  }

  async function createVoice(fd: FormData) {
    setBusy(true);
    try { await form("POST", "/admin/voices", fd); setCreating(false); load(); toast("音色已登记", "ok"); }
    catch (e: any) { toast(e.message, "err"); }
    finally { setBusy(false); }
  }

  async function patchVoice(id: string, data: Record<string, string>) {
    const fd = new FormData();
    Object.entries(data).forEach(([k, v]) => fd.append(k, v));
    try { await form("PATCH", `/admin/voices/${id}`, fd); load(); }
    catch (e: any) { toast(e.message, "err"); }
  }

  async function removeVoice(v: any) {
    const body: any = { confirm_username: cachedUser()?.username };
    if (v.is_default) {
      const other = voices.find((x) => x.id !== v.id && !x.deleted_at && x.enabled);
      if (!other) { toast("默认音色需先有另一个可用条目才能删除", "err"); return; }
      body.reassign_default_to = other.id;
    }
    if (!confirm(`删除音色「${v.name}」？已生成音频与快照保留。`)) return;
    try { await del(`/admin/voices/${v.id}`, body); load(); toast("已删除", "ok"); }
    catch (e: any) { toast(e.message, "err"); }
  }

  async function preview(v: any) {
    try {
      const r = await post(`/admin/voices/${v.id}/preview`, {});
      const u = await blobUrl(r.url);
      const a = new Audio(u); a.onended = () => URL.revokeObjectURL(u); a.play();
      toast(r.cached ? "试听（缓存，不计费）" : "试听（已合成）", "ok");
    } catch (e: any) { toast(e.message, "err"); }
  }

  if (denied) return (
    <div style={{ maxWidth: 640, margin: "40px auto", padding: 16 }}>
      <div className="panel" style={{ padding: 24 }}>
        <h2>403 · 不是管理员</h2>
        <p className="dim">管理员名单来自部署配置 app.toml [security].admin_usernames，界面不可增删。</p>
        <p className="dim small-text">3 秒后自动返回工作区…</p>
        <Link to="/workspaces"><button>返回工作区</button></Link>
      </div>
    </div>
  );

  return (
    <div style={{ maxWidth: 1000, margin: "0 auto", padding: 16 }}>
      <div className="row" style={{ marginBottom: 12 }}>
        <h1>管理后台</h1><div className="spacer" />
        <Link to="/workspaces"><button className="ghost small">← 返回</button></Link>
      </div>
      <div className="row" style={{ marginBottom: 12 }}>
        <button className={tab === "config" ? "primary" : ""} onClick={() => setTab("config")}>配置</button>
        <button className={tab === "voices" ? "primary" : ""} onClick={() => setTab("voices")}>音色条目</button>
      </div>

      {tab === "config" && cfg && (
        <div className="panel" style={{ padding: 16 }}>
          <div className="field"><span>API Key</span>
            <span className="badge">{cfg.aliyun.api_key_set ? `已配置（来源 ${cfg.aliyun.api_key_source}）` : "未配置"}</span></div>
          <div className="field"><span>掩码</span><span className="mono">{cfg.aliyun.api_key_masked || "（不回显）"}</span></div>
          <div className="field"><span>基址</span><span className="mono">{cfg.aliyun.base_url}</span></div>
          <div className="field"><span>ASR 短/长</span><span className="mono small-text">{cfg.asr.model_short} / {cfg.asr.model_long}</span></div>
          <div className="field"><span>TTS 模型</span><span className="mono">{cfg.tts.model}</span></div>
          <div className="field"><span>内置音色</span>
            <input defaultValue={cfg.tts.voice} style={{ width: 200 }} aria-label="内置音色"
                   onBlur={(e) => e.target.value !== cfg.tts.voice && saveTts(e.target.value)} />
            <span className={`badge ${cfg.tts.produces_a23 ? "ok" : "warn"}`}>{cfg.tts.voice_kind}</span></div>
          <div className="field"><span>CV</span>
            <span className={`badge ${cfg.cv.available ? "ok" : "err"}`}>{cfg.cv.available ? "可用" : cfg.cv.unavailable_reason}</span>
            {cfg.cv.circuit_open && (
              <button className="small danger" disabled={busy} onClick={resetCircuit}
                      title="本地变声连续失败已熔断；复位后重新可用">复位熔断</button>
            )}</div>
          <div className="field"><span>默认音色条目</span><span>{cfg.dubbing?.default_voice_name}</span></div>
          <div className="field"><span>管理员（只读）</span>
            <span>{admins.length ? admins.join("、") : "—"}</span>
            <span className="dim small-text">来自 app.toml [security].admin_usernames，界面不可增删</span></div>
          <div className="row" style={{ marginTop: 10 }}>
            <button className="primary" disabled={busy} onClick={runTest}>连通性测试</button>
            {(["asr_short", "asr_long", "tts", "voice_enrollment", "voice_query"] as const).map((t) => (
              <label key={t} className="small-text" style={{ display: "flex", alignItems: "center", gap: 4 }}>
                <input type="checkbox" checked={targets.includes(t)}
                       onChange={(e) => setTargets((xs) =>
                         e.target.checked ? [...xs, t] : xs.filter((x) => x !== t))} />
                {t}
              </label>
            ))}
            <span className="dim small-text">rev {cfg.rev} · 默认生成方式恒为纯 TTS，不可配置</span>
          </div>
          {testResults && (
            <div style={{ marginTop: 10 }}>
              {testResults.map((r, i) => (
                <div key={i} className="row small-text" style={{ margin: "3px 0" }}>
                  <span className={`badge ${r.ok ? "ok" : "err"}`}>{r.target}</span>
                  <span className="dim">{r.hint || r.upstream_message || ""} {r.elapsed_ms != null ? `${r.elapsed_ms}ms` : ""}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {tab === "voices" && (
        <div className="panel" style={{ padding: 16 }}>
          <div className="row" style={{ marginBottom: 10 }}>
            <h2>音色条目（增删改仅管理员）</h2><div className="spacer" />
            <button className="primary small" onClick={() => setCreating(true)}>＋ 新增音色</button>
          </div>
          <table className="list">
            <thead><tr><th>名称</th><th>来源</th><th>能力</th><th>默认</th><th>启用</th><th>引用</th><th>操作</th></tr></thead>
            <tbody>
              {voices.map((v) => (
                <tr key={v.id} style={v.deleted_at ? { opacity: 0.5 } : {}}>
                  <td>{v.name}{v.is_a23 && <span className="badge accent" style={{ marginLeft: 4 }}>a23</span>}
                    {v.deleted_at && <span className="badge err" style={{ marginLeft: 4 }}>已删除</span>}</td>
                  <td className="small-text dim">{v.source_type}</td>
                  <td className="small-text">
                    <span className={`badge ${v.capabilities.tts ? "ok" : ""}`}>TTS</span>{" "}
                    <span className={`badge ${v.capabilities.cv ? "ok" : ""}`}>CV</span></td>
                  <td>{v.is_default ? "★" : ""}</td>
                  <td>{v.enabled ? "是" : "否"}</td>
                  <td>{v.used_by_subtitles}</td>
                  <td>
                    {!v.deleted_at && (
                      <div className="row" style={{ gap: 2, flexWrap: "wrap" }}>
                        <button className="small" disabled={!v.capabilities.tts} onClick={() => preview(v)}>试听</button>
                        <button className="small" onClick={() => patchVoice(v.id, { enabled: v.enabled ? "false" : "true" })}>
                          {v.enabled ? "停用" : "启用"}</button>
                        {!v.is_default && (
                          <button className="small" onClick={() => {
                            const name = prompt("设为默认需输入你的用户名确认：");
                            if (name) patchVoice(v.id, { is_default: "true", confirm_username: name });
                          }}>设默认</button>
                        )}
                        <button className="small danger" onClick={() => removeVoice(v)}>删除</button>
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {creating && <CreateVoice busy={busy} onClose={() => setCreating(false)} onCreate={createVoice} />}
    </div>
  );
}

function CreateVoice({ busy, onClose, onCreate }:
  { busy: boolean; onClose: () => void; onCreate: (fd: FormData) => void }) {
  const [name, setName] = useState("");
  const [stype, setStype] = useState("cloud_voice_id");
  const [vid, setVid] = useState("");
  const [kind, setKind] = useState("preset");
  const [file, setFile] = useState<File | null>(null);
  const [note, setNote] = useState("");

  function submit() {
    const fd = new FormData();
    fd.append("name", name); fd.append("source_type", stype);
    if (stype === "cloud_voice_id") { fd.append("voice_id", vid); fd.append("voice_kind", kind); }
    if (stype === "local_reference") { fd.append("is_a23", "true"); }
    if (file) fd.append("file", file);
    if (note) fd.append("note", note);
    onCreate(fd);
  }

  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h2 style={{ marginBottom: 10 }}>新增音色条目</h2>
        <div className="field"><span>名称（1–40）</span>
          <input autoFocus className="grow" value={name} maxLength={40} onChange={(e) => setName(e.target.value)} /></div>
        <div className="field"><span>来源类型</span>
          <select value={stype} onChange={(e) => setStype(e.target.value)}>
            <option value="cloud_voice_id">云端音色 ID（百炼已注册/预置）</option>
            <option value="local_reference">本地参考音频（供 CV）</option>
          </select></div>
        {stype === "cloud_voice_id" && (<>
          <div className="field"><span>voice_id</span>
            <input className="grow" value={vid} onChange={(e) => setVid(e.target.value)} placeholder="如 xunanchuan_v3.1" /></div>
          <div className="field"><span>音色类型</span>
            <select value={kind} onChange={(e) => setKind(e.target.value)}>
              <option value="preset">preset 预置（非 a23）</option>
              <option value="cloned">cloned 复刻（a23，需已开通）</option>
            </select></div>
        </>)}
        <div className="field"><span>参考音频（可选，5–60s ≥16kHz ≤10MB）</span>
          <input type="file" accept=".wav,.mp3,.m4a" onChange={(e) => setFile(e.target.files?.[0] || null)} /></div>
        <div className="field"><span>备注</span>
          <input className="grow" value={note} maxLength={200} onChange={(e) => setNote(e.target.value)} /></div>
        <p className="dim small-text">只登记到本机，不调用 create_voice、不消耗音色配额、不上传第三方。</p>
        <div className="row" style={{ justifyContent: "flex-end", marginTop: 10 }}>
          <button onClick={onClose}>取消</button>
          <button className="primary" disabled={busy || !name.trim() ||
            (stype === "cloud_voice_id" ? !vid.trim() : !file)} onClick={submit}>登记</button>
        </div>
      </div>
    </div>
  );
}

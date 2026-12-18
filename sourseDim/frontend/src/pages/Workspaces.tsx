import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { get, post, del, cachedUser, clearAuth } from "../api";
import type { Workspace } from "../types";
import { fmtMs } from "../lib/time";
import { toast, toggleTheme } from "../toast";

export default function Workspaces() {
  const nav = useNavigate();
  const [user, setUser] = useState<any>(cachedUser());
  const [tab, setTab] = useState<"mine" | "public">("mine");
  const [items, setItems] = useState<Workspace[]>([]);
  const [q, setQ] = useState("");
  const [sort, setSort] = useState("updated_desc");
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  const [vis, setVis] = useState<"personal" | "public">("personal");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await get(`/workspaces?scope=${tab}&sort=${sort}&q=${encodeURIComponent(q)}`);
      setItems(r.items);
    } catch (e: any) { /* 401 已跳转 */ }
  }, [tab, sort, q]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { const t = setInterval(load, 15000); return () => clearInterval(t); }, [load]);
  // 刷新 is_admin（登录响应不含该字段）→ 管理后台入口对管理员即时可见
  useEffect(() => {
    get("/auth/me").then((r) => {
      const merged = { ...cachedUser(), ...r.user };
      localStorage.setItem("dwmv_user", JSON.stringify(merged));
      setUser(merged);
    }).catch(() => {});
  }, []);

  async function create() {
    if (!name.trim() || busy) return;
    setBusy(true);
    try {
      const ws = await post("/workspaces", { name: name.trim(), visibility: vis });
      setCreating(false); setName("");
      nav(`/editor/${ws.id}`);
    } catch (e: any) { toast(e.message, "err"); }
    finally { setBusy(false); }
  }

  async function remove(ws: Workspace) {
    if (!confirm(`删除工作区「${ws.name}」？（进入回收目录，任务将被取消）`)) return;
    try { await del(`/workspaces/${ws.id}`); toast("已删除", "ok"); load(); }
    catch (e: any) {
      if (e.status === 409 && confirm("该工作区仍有进行中的任务，强制删除？")) {
        try { await del(`/workspaces/${ws.id}?force=true`); load(); } catch (e2: any) { toast(e2.message, "err"); }
      } else toast(e.message, "err");
    }
  }

  return (
    <div style={{ maxWidth: 1000, margin: "0 auto", padding: 16 }}>
      <div className="row" style={{ marginBottom: 16 }}>
        <h1>工作区</h1>
        <div className="spacer" />
        <span className="dim">{user?.username}</span>
        <Link to="/settings"><button className="ghost small">设置</button></Link>
        {user?.is_admin && <Link to="/admin"><button className="ghost small">管理后台</button></Link>}
        <button className="ghost small" onClick={toggleTheme} aria-label="切换主题">◐</button>
        <button className="ghost small" onClick={() => { clearAuth(); nav("/login"); }}>退出登录</button>
      </div>

      <div className="row" style={{ marginBottom: 12 }}>
        <button className={tab === "mine" ? "primary" : ""} onClick={() => setTab("mine")}>我的空间</button>
        <button className={tab === "public" ? "primary" : ""} onClick={() => setTab("public")}>公共空间</button>
        <div className="spacer" />
        <input placeholder="搜索名称…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="搜索工作区" />
        <select value={sort} onChange={(e) => setSort(e.target.value)} aria-label="排序">
          <option value="updated_desc">最近更新</option>
          <option value="created_desc">最近创建</option>
          <option value="name_asc">名称</option>
        </select>
        <button className="primary" onClick={() => setCreating(true)}>＋ 新建工作区</button>
      </div>

      {items.length === 0 && (
        <div className="panel" style={{ padding: 32, textAlign: "center" }}>
          <p className="dim">还没有工作区。新建一个，上传视频开始配音。</p>
          <button className="primary" onClick={() => setCreating(true)}>＋ 新建工作区</button>
        </div>
      )}

      <div style={{ display: "grid", gap: 10 }}>
        {items.map((ws) => (
          <div key={ws.id} className="panel row" style={{ padding: "12px 14px" }}>
            <div className="grow">
              <div className="row">
                <Link to={`/editor/${ws.id}`} style={{ fontWeight: 600, fontSize: 15, textDecoration: "none" }}>
                  {ws.name}
                </Link>
                <span className={`badge ${ws.visibility === "public" ? "accent" : ""}`}>
                  {ws.visibility === "public" ? "公共" : "个人"}
                </span>
                {ws.occupants.length > 0 && (
                  <span className="badge busy" title={ws.occupants.map((o) => o.username).join("、")}>
                    ● 使用中 · {ws.occupants.map((o) => o.username).join("、")}
                  </span>
                )}
              </div>
              <div className="dim small-text" style={{ marginTop: 4 }}>
                {ws.owner.username || "?"} · {ws.media.filename || "未上传视频"}
                {ws.media.duration_ms ? ` · ${fmtMs(ws.media.duration_ms, false)}` : ""}
                {" · "}字幕 {ws.subtitle_count} · 配音 {ws.audio_ready_count}/{ws.subtitle_count}
                {" · "}更新于 {ws.updated_at?.replace("T", " ").replace("Z", "")}
              </div>
            </div>
            {ws.can_delete && <button className="danger small" onClick={() => remove(ws)}>删除</button>}
          </div>
        ))}
      </div>

      {creating && (
        <div className="modal-mask" onClick={() => setCreating(false)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <h2 style={{ marginBottom: 12 }}>新建工作区</h2>
            <div className="field"><span>名称</span>
              <input autoFocus className="grow" value={name} maxLength={80}
                onChange={(e) => setName(e.target.value)} onKeyDown={(e) => e.key === "Enter" && create()} />
            </div>
            <div className="field"><span>可见性</span>
              <label><input type="radio" checked={vis === "personal"} onChange={() => setVis("personal")} />个人</label>
              <label><input type="radio" checked={vis === "public"} onChange={() => setVis("public")} />公共</label>
            </div>
            <div className="row" style={{ marginTop: 14, justifyContent: "flex-end" }}>
              <button onClick={() => setCreating(false)}>取消</button>
              <button className="primary" onClick={create} disabled={busy || !name.trim()}>创建</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

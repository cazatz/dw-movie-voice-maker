import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { post, setAuth, cachedUser } from "../api";

export default function Login() {
  const nav = useNavigate();
  const [name, setName] = useState(cachedUser()?.username || "");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  // B-05：与服务端 normalize_username 同口径（2–32 字符，中文/字母/数字/下划线/连字符）即时校验
  const trimmed = name.trim();
  const nameErr = trimmed && !/^[一-鿿A-Za-z0-9_-]{2,32}$/.test(trimmed)
    ? "用户名需 2–32 字符，仅中文/字母/数字/下划线/连字符" : "";

  async function enter() {
    if (!trimmed || nameErr || busy) return;
    setBusy(true); setErr("");
    try {
      const r = await post("/auth/login", { username: trimmed });
      setAuth(r.token, r.user);
      nav("/workspaces", { replace: true });
    } catch (e: any) {
      setErr(e.message || "登录失败");
    } finally { setBusy(false); }
  }

  return (
    <div style={{ height: "100%", display: "flex", alignItems: "center", justifyContent: "center" }}>
      <div className="panel" style={{ padding: 28, width: 380 }}>
        <h1 style={{ marginBottom: 16 }}>字幕配音工作台</h1>
        <input
          autoFocus value={name} placeholder="用户名"
          style={{ width: "100%", marginBottom: 12 }}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && enter()}
          aria-label="用户名"
        />
        <button className="primary" style={{ width: "100%" }} onClick={enter} disabled={busy || !trimmed || !!nameErr}>
          {busy ? "进入中…" : "进入"}
        </button>
        {nameErr && <div style={{ color: "var(--err)", marginTop: 10, fontSize: 13 }}>{nameErr}</div>}
        {err && <div style={{ color: "var(--err)", marginTop: 10, fontSize: 13 }}>{err}</div>}
        <p className="dim small-text" style={{ marginTop: 16 }}>
          无密码模式：输入用户名即可进入。用户名是你的空间标识，请勿与他人混用。
        </p>
      </div>
    </div>
  );
}

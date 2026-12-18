import { useEffect, useState } from "react";

type Toast = {
  id: number; kind: "info" | "ok" | "err"; text: string;
  action?: { label: string; run: () => void };
};
let push: ((t: Omit<Toast, "id">) => void) | null = null;
let seq = 1;

/** 可带一个动作按钮（如「撤销」）。 */
export function toast(text: string, kind: Toast["kind"] = "info",
                      action?: Toast["action"]) {
  push?.({ id: 0, kind, text, action } as any);
}

export function ToastHost() {
  const [items, setItems] = useState<Toast[]>([]);
  useEffect(() => {
    push = (t) => {
      const id = seq++;
      setItems((xs) => [...xs.slice(-4), { ...t, id }]);
      setTimeout(() => setItems((xs) => xs.filter((x) => x.id !== id)), 5000);
    };
    return () => { push = null; };
  }, []);
  return (
    <div className="toast-wrap" role="status" aria-live="polite">
      {items.map((t) => (
        <div key={t.id} className={`toast ${t.kind}`}>
          {t.text}
          {t.action && (
            <button className="small ghost" style={{ marginLeft: 8 }}
                    onClick={() => t.action!.run()}>{t.action.label}</button>
          )}
        </div>
      ))}
    </div>
  );
}

export function toggleTheme() {
  const el = document.documentElement;
  const next = el.getAttribute("data-theme") === "dark" ? "light" : "dark";
  el.setAttribute("data-theme", next);
  localStorage.setItem("dwmv_theme", next);
}
export function initTheme() {
  document.documentElement.setAttribute("data-theme", localStorage.getItem("dwmv_theme") || "dark");
}
initTheme();

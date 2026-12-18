// API 客户端：Bearer 令牌、统一错误体、409 冲突透传。不打印任何密钥。
const API = "/api/v1";

export class ApiError extends Error {
  status: number; code: string; details: any;
  constructor(status: number, code: string, message: string, details: any) {
    super(message);
    this.status = status; this.code = code; this.details = details || {};
  }
}

export function getToken(): string | null { return localStorage.getItem("dwmv_token"); }
export function setAuth(token: string, user: any) {
  localStorage.setItem("dwmv_token", token);
  localStorage.setItem("dwmv_user", JSON.stringify(user));
}
export function clearAuth() {
  localStorage.removeItem("dwmv_token");
  localStorage.removeItem("dwmv_user");
}
export function cachedUser(): any | null {
  try { return JSON.parse(localStorage.getItem("dwmv_user") || "null"); } catch { return null; }
}

async function parseErr(r: Response): Promise<ApiError> {
  let body: any = {};
  try { body = await r.json(); } catch { /* ignore */ }
  const e = body.error || {};
  return new ApiError(r.status, e.code || "HTTP_ERROR", e.message || `HTTP ${r.status}`, e.details);
}

export async function req<T = any>(method: string, path: string, body?: any): Promise<T> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const r = await fetch(API + path, {
    method, headers, body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (r.status === 401) { clearAuth(); location.hash = "#/login"; }
  if (!r.ok) throw await parseErr(r);
  if (r.status === 204) return undefined as T;
  return r.json() as Promise<T>;
}

export async function form<T = any>(method: string, path: string, data: FormData): Promise<T> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const r = await fetch(API + path, { method, headers, body: data });
  if (!r.ok) throw await parseErr(r);
  return r.json() as Promise<T>;
}

/** 带鉴权取二进制（音频/视频/导出文件）→ objectURL。调用方负责 revoke。 */
export async function blobUrl(path: string): Promise<string> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const r = await fetch(path.startsWith("/api") ? path : API + path, { headers });
  if (!r.ok) throw await parseErr(r);
  return URL.createObjectURL(await r.blob());
}

/** H6：媒体直连 URL（短时 mtoken query）→ 浏览器原生 Range 流式，避免整文件入内存。 */
let _mtoken: string | null = null;
let _mtokenExp = 0;
export async function mediaSrc(path: string): Promise<string> {
  const now = Date.now() / 1000;
  if (!_mtoken || now > _mtokenExp - 30) {
    const r = await post<{ token: string; expires_in: number }>("/auth/media-token", {});
    _mtoken = r.token; _mtokenExp = now + r.expires_in;
  }
  const full = path.startsWith("/api") ? path : API + path;
  return full + (full.includes("?") ? "&" : "?") + "mtoken=" + encodeURIComponent(_mtoken);
}

/** 上传视频（XHR 以获得上传进度）。 */
export function uploadVideo(wsId: string, file: File, replace: boolean,
                            onProgress: (pct: number) => void): Promise<{ job_id: string }> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API}/workspaces/${wsId}/video?replace=${replace}`);
    const token = getToken();
    if (token) xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onload = () => {
      try {
        const body = JSON.parse(xhr.responseText || "{}");
        if (xhr.status >= 200 && xhr.status < 300) resolve(body);
        else {
          const e = body.error || {};
          reject(new ApiError(xhr.status, e.code || "HTTP_ERROR", e.message || "上传失败", e.details));
        }
      } catch { reject(new ApiError(xhr.status, "HTTP_ERROR", "上传失败", {})); }
    };
    xhr.onerror = () => reject(new ApiError(0, "NETWORK", "网络错误", {}));
    const fd = new FormData();
    fd.append("file", file);
    xhr.send(fd);
  });
}

export const get = <T = any>(p: string) => req<T>("GET", p);
export const post = <T = any>(p: string, b?: any) => req<T>("POST", p, b ?? {});
export const put = <T = any>(p: string, b?: any) => req<T>("PUT", p, b ?? {});
export const patch = <T = any>(p: string, b?: any) => req<T>("PATCH", p, b ?? {});
export const del = <T = any>(p: string, b?: any) => req<T>("DELETE", p, b);

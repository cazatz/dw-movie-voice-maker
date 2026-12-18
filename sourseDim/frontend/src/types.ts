// 与 docs/02 §10 契约对应的前端类型（只列用到的字段）。
export interface User { id: string; username: string; created_at: string; is_admin?: boolean }

export interface Occupant { username: string; since: string }

export interface Workspace {
  id: string; name: string;
  owner: { id: string | null; username: string | null };
  visibility: "personal" | "public";
  rev: number; status: string;
  media: { filename?: string; duration_ms?: number; width?: number; height?: number; has_audio?: boolean };
  subtitle_count: number; audio_ready_count: number;
  occupants: Occupant[]; can_delete: boolean;
  created_at: string; updated_at: string;
}

export interface HistoryItem {
  id: string; voice_entry_id: string | null; voice_name: string;
  voice_kind: string | null; is_a23: boolean | null;
  duration_ms: number | null; generated_at: string; superseded_at: string; url: string;
}

export interface AudioSlot {
  source: "tts" | "cv";
  status: "none" | "pending" | "running" | "ready" | "stale" | "failed";
  url: string | null; duration_ms: number | null;
  voice_id?: string | null; voice_kind?: string | null; produces_a23?: boolean | null;
  voice_entry_id: string | null; voice_name: string | null;
  voice_entry_deleted: boolean; history: HistoryItem[];
  error: string | null; generated_at: string | null;
}

export interface Subtitle {
  id: string; start_ms: number; end_ms: number; text: string;
  words: { text: string; start_ms: number; end_ms: number }[] | null;
  origin: "asr" | "manual" | "split" | "merge";
  asr_text: string | null; asr_start_ms: number | null; asr_end_ms: number | null;
  cv_eligible: boolean; cv_ineligible_reason: string | null;
  audio: { tts: AudioSlot; cv: AudioSlot; selected_source: "tts" | "cv" };
}

export interface SubStyle {
  font_family: string; font_size: number;
  bold: boolean; italic: boolean; underline: boolean; strikeout: boolean;
  primary_color: string; primary_opacity: number;
  outline_color: string; outline_opacity: number; outline_width: number;
  shadow_color: string; shadow_opacity: number; shadow_width: number;
  border_style: number; back_color: string; back_opacity: number;
  alignment: number; margin_l: number; margin_r: number; margin_v: number;
  spacing: number; scale_x: number; scale_y: number; max_line_chars: number;
}

export interface Voice {
  id: string; name: string; source_type: "cloud_voice_id" | "local_reference";
  is_default: boolean; is_a23: boolean; sort_order: number; note: string | null;
  capabilities: { tts: boolean; cv: boolean };
  unavailable_reason: string | null;
}

export interface Job {
  id: string; workspace_id: string | null; type: string;
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  progress: number; done: number; total: number;
  phase: string | null; message: string | null;
  result: any; error: { code: string; message: string } | null;
  created_at: string;
}

export interface ExportItem {
  id: string; job_id: string; filename: string; size_bytes: number; duration_ms: number;
  params: any; warnings: ExportWarning[]; download_url: string; created_at: string;
}

export interface ExportWarning { code: string; message?: string; [k: string]: any }

export interface Peaks {
  encoding: string; peaks_per_second: number; peak_count: number;
  duration_ms: number; data: string;
}

export interface WsState {
  rev: number; workspace: Workspace;
  media: { duration_ms?: number; width?: number; height?: number; has_audio?: boolean;
           filename?: string; video_url: string; audio_url: string; peaks_url: string };
  subtitles: Subtitle[]; style: SubStyle;
  active_jobs: Job[]; exports: ExportItem[];
}

export interface Settings {
  dubbing: {
    default_mode: string; default_voice_entry_id: string | null; default_voice_name: string | null;
    tts_voice: string; tts_voice_kind: string; produces_a23: boolean;
    target_voice: string; not_a23_warning: string | null;
  };
  cv: { enabled: boolean; available: boolean; unavailable_reason: string | null;
        reference: string | null; concurrency: number };
}

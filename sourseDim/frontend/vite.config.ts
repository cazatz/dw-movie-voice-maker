import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 构建产物由后端 StaticFiles 托管（sourseDim/frontend/dist），故用相对 base。
export default defineConfig({
  plugins: [react()],
  base: "./",
  // L-4：取证钩子仅 DEV 或显式 DWMV_E2E=1 的取证构建暴露；正常生产构建为 false
  define: { __E2E__: JSON.stringify(process.env.DWMV_E2E === "1") },
  server: {
    port: 5173,
    proxy: { "/api": { target: process.env.DWMV_DEV_API || "http://127.0.0.1:47999", changeOrigin: true } },
  },
  build: { outDir: "dist", chunkSizeWarningLimit: 900 },
});

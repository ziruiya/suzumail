import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 售卖站前端：构建产物由 sales 后端同服务提供（契约 §A）。
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "dist",
    assetsDir: "assets",
  },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8094",
      "/mock-cashier": "http://127.0.0.1:8094",
    },
  },
});

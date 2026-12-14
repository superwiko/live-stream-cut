import path from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const WEB_PORT = Number(process.env.LIVE_CUT_WEB_PORT ?? 5175);
const API_PORT = Number(process.env.LIVE_CUT_API_PORT ?? 8790);

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    host: "127.0.0.1",
    port: WEB_PORT,
    strictPort: true,
    proxy: {
      "/api": {
        target: `http://127.0.0.1:${API_PORT}`,
        changeOrigin: true,
      },
      "/ws": {
        target: `ws://127.0.0.1:${API_PORT}`,
        ws: true,
      },
    },
  },
});

import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// `npm run dev` serves the UI with hot reload and forwards /api to a backend:
//   default                              the Docker stack behind nginx (make up)
//   API_TARGET=http://localhost:8000     a backend you run yourself (make dev-api);
//                                        it has no /api prefix, so it is stripped
const target = process.env.API_TARGET ?? "http://localhost:8088";
const direct = !target.endsWith(":8088");

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": {
        target,
        changeOrigin: true,
        ...(direct ? { rewrite: (p: string) => p.replace(/^\/api/, "") } : {}),
      },
    },
  },
});

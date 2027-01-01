import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// `npm run dev` proxies the API to the running stack (make up), so the UI can
// be developed with hot reload against real data.
export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": "http://localhost:8088" } },
});

import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The SPA is served from `/app` by FastAPI in production, so `base` must match
// or every hashed asset URL 404s. In dev, Vite serves at the root and proxies
// the API to the running backend, which also keeps everything same-origin —
// that is why no CORS middleware exists on the server.
export default defineConfig({
  base: "/app/",
  plugins: [react()],
  build: { outDir: "dist", emptyOutDir: true },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8791",
      "/avatars": "http://127.0.0.1:8791",
      "/media": "http://127.0.0.1:8791",
    },
  },
});

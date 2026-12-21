import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

const backend = "http://127.0.0.1:8787";
const proxy = { "/api": backend, "/oauth": backend, "/auth": backend, "/news/media/": backend };

export default defineConfig({
  plugins: [react()],
  build: {
    target: "es2022",
    sourcemap: false,
    cssCodeSplit: true,
    rollupOptions: {
      input: ["index.html", "tradehelper.html", "marketplace.html", "operations.html",
        "guides.html", "animations.html", "capture-map.html"],
    },
  },
  server: { host: "127.0.0.1", port: 5178, proxy },
  preview: { host: "127.0.0.1", proxy },
  test: { environment: "jsdom", maxWorkers: 1, setupFiles: "./src/test-setup.ts" },
});

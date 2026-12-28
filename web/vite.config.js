import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [
    react(),
    {
      name: "production-metadata",
      transformIndexHtml(html) {
        const domain = process.env.VERCEL_PROJECT_PRODUCTION_URL;
        if (!domain) return html.replace(/^ *<[^>]*"__SITE_URL__"[^>]*>\n?/gm, "");
        return html.replaceAll("__SITE_URL__", new URL(`https://${domain}`).origin + "/");
      },
    },
  ],
  build: {
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
      output: {
        // Cache geometry and Three.js independently of UI changes.
        manualChunks: {
          "india-paths": ["./src/assets/indiaPaths.js"],
          three: ["three"],
        },
      },
    },
  },
});

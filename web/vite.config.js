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
  },
});

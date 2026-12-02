import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "MEMO_VAULT_");
  return {
    plugins: [react()],
    server: {
      proxy: { "/api": env.MEMO_VAULT_UI_API_URL || "http://127.0.0.1:8765" },
    },
  };
});

import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.toml" },
      miniflare: {
        bindings: {
          GITHUB_TOKEN: "test-token",
          OWNER_ID: "1001",
          WEBHOOK_PATH_SECRET: "path-secret",
          WEBHOOK_SECRET: "header-secret",
        },
      },
    }),
  ],
});

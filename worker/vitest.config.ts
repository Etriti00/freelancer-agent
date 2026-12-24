import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

// A new key for each run, so that none is kept in the repository.
const pair = (await crypto.subtle.generateKey(
  {
    name: "RSASSA-PKCS1-v1_5",
    hash: "SHA-256",
    modulusLength: 2048,
    publicExponent: new Uint8Array([1, 0, 1]),
  },
  true,
  ["sign", "verify"],
)) as CryptoKeyPair;

async function exported(format: "pkcs8" | "spki", key: CryptoKey): Promise<string> {
  const bytes = new Uint8Array((await crypto.subtle.exportKey(format, key)) as ArrayBuffer);
  return btoa(String.fromCharCode(...bytes));
}

const pem = (await exported("pkcs8", pair.privateKey)).replace(/.{64}/g, "$&\n");

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.toml" },
      miniflare: {
        bindings: {
          GITHUB_APP_CLIENT_ID: "Iv1.test",
          GITHUB_APP_INSTALLATION_ID: "77",
          GITHUB_APP_PRIVATE_KEY: `-----BEGIN PRIVATE KEY-----\n${pem}\n-----END PRIVATE KEY-----\n`,
          TEST_PUBLIC_KEY: await exported("spki", pair.publicKey),
          OWNER_ID: "1001",
          WEBHOOK_PATH_SECRET: "path-secret",
          WEBHOOK_SECRET: "header-secret",
        },
      },
    }),
  ],
});

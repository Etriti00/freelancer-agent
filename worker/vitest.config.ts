import { createPrivateKey } from "node:crypto";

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

async function exported(format: "pkcs8" | "spki", key: CryptoKey, skip = 0): Promise<string> {
  const whole = (await crypto.subtle.exportKey(format, key)) as ArrayBuffer;
  const bytes = new Uint8Array(whole, skip);
  return btoa(String.fromCharCode(...bytes));
}

// GitHub hands out PKCS #1, which is what PKCS #8 holds after 26 bytes for this size.
const pem = (await exported("pkcs8", pair.privateKey, 26)).replace(/.{64}/g, "$&\n");

const privateKey = `-----BEGIN RSA PRIVATE KEY-----\n${pem}\n-----END RSA PRIVATE KEY-----\n`;

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.toml" },
      miniflare: {
        bindings: {
          GITHUB_APP_CLIENT_ID: "Iv1.test",
          GITHUB_APP_INSTALLATION_ID: "77",
          GITHUB_APP_PRIVATE_KEY: privateKey,
          TEST_WRAPPED_KEY: await exported("pkcs8", pair.privateKey),
          TEST_OTHER_FORMAT: createPrivateKey(privateKey).export({ type: "pkcs8", format: "pem" }),
          TEST_PUBLIC_KEY: await exported("spki", pair.publicKey),
          OWNER_ID: "1001",
          WEBHOOK_PATH_SECRET: "path-secret",
          WEBHOOK_SECRET: "header-secret",
        },
      },
    }),
  ],
});

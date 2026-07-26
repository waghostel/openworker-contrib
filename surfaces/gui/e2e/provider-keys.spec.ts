// Settings ▸ Models key flows on the shared provider gallery (§39 components, UX-021 page):
// bad key fails in place, a passing Test auto-saves and slides home to the gallery where the
// card wears its ✓. Providers are seeded in three states (OpenAI configured+used, Anthropic
// configured-unused, Z AI unconfigured w/ a prefilled endpoint behind the disclosure). The
// mock's /verify fails on a key containing "bad"; POST /v1/providers flips `configured`.
import { expect } from "@playwright/test";
import { test } from "./fixtures";

async function openModels(page) {
  await page.goto("/");
  await page.getByTestId("account-row").click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Models", exact: true }).click();
  await expect(page.getByTestId("set-provider-openai")).toBeVisible();
}

test("Test with a bad key fails in place; a good key saves and returns to the gallery", async ({
  page,
}) => {
  await openModels(page);
  await page.getByTestId("set-provider-zai").click();

  await page.getByTestId("set-field-api_key").fill("sk-bad-key");
  await page.getByTestId("set-test").click();
  await expect(page.getByText("Invalid API key.")).toBeVisible();

  // A good key: Test verifies AND saves (§39) — the in-field pill confirms, then the form
  // slides home and the card wears its ✓.
  await page.getByTestId("set-field-api_key").fill("sk-glm-realkey");
  await page.getByTestId("set-test").click();
  await expect(page.getByTestId("set-saved-pill")).toContainText("Tested & saved");
  await expect(page.getByTestId("set-provider-zai")).toContainText("✓ Connected", {
    timeout: 5_000,
  });

  // State-restore regression (owner catch 2026-07-19): revisiting the just-saved provider
  // must show the masked placeholder + saved pill — never the typed key restored as a draft
  // (the auto-return used to stash the saved key and replay it on the next open).
  await page.getByTestId("set-provider-zai").click();
  await expect(page.getByTestId("set-field-api_key")).toHaveValue("");
  await expect(page.getByTestId("set-field-api_key")).toHaveAttribute("placeholder", "••••••••");
  await expect(page.getByTestId("set-saved-pill")).toContainText("Tested & saved");
});

test("a configured provider's form opens with the saved state, no plaintext key", async ({
  page,
}) => {
  await openModels(page);
  await page.getByTestId("set-provider-openai").click();
  // Stored credentials show as the in-field saved pill + masked placeholder — never the key.
  await expect(page.getByTestId("set-saved-pill")).toContainText("Tested & saved");
  await expect(page.getByTestId("set-field-api_key")).toHaveValue("");
  await expect(page.getByTestId("set-field-api_key")).toHaveAttribute("placeholder", "••••••••");
});

test("non-secret fields blur-save on a configured provider (ollama endpoint)", async ({
  page,
}) => {
  // Owner-hit 2026-07-23 (as the thinking-budget field, since folded into a default):
  // the Test button was the form's only save path — typing into a non-secret field and
  // leaving Settings silently discarded it. Blur now saves.
  await openModels(page);
  await page.getByTestId("set-provider-ollama").click();
  const endpoint = page.getByTestId("set-field-base_url");
  await endpoint.fill("http://127.0.0.1:9999");
  await endpoint.blur();
  await expect(page.getByTestId("set-field-saved-base_url")).toBeVisible();

  // Leave and come back: the value survived (served from the provider's stored values).
  await page.getByTestId("set-back").click();
  await page.getByTestId("set-provider-ollama").click();
  await expect(page.getByTestId("set-field-base_url")).toHaveValue("http://127.0.0.1:9999");
});

test("OpenCode Go and Zen share key configuration", async ({ page }) => {
  await openModels(page);
  // Go should be visible and unconfigured
  await expect(page.getByTestId("set-provider-opencode_go")).toBeVisible();
  await expect(page.getByTestId("set-provider-opencode_go")).not.toContainText("✓");
  // Zen should be visible and unconfigured
  await expect(page.getByTestId("set-provider-opencode")).toBeVisible();
  await expect(page.getByTestId("set-provider-opencode")).not.toContainText("✓");
  // Configure Go with a key
  await page.getByTestId("set-provider-opencode_go").click();
  await page.getByTestId("set-field-api_key").fill("oc-test-key");
  await page.getByTestId("set-test").click();
  await expect(page.getByTestId("set-saved-pill")).toContainText("Tested & saved", { timeout: 5_000 });
  // Go shows as connected
  await expect(page.getByTestId("set-provider-opencode_go")).toContainText("✓ Connected", { timeout: 5_000 });
  // Zen also shows as connected (shared canonical key)
  await expect(page.getByTestId("set-provider-opencode")).toContainText("✓ Connected", { timeout: 5_000 });
  // Remove Zen's key -> both unconfigured (Zen is canonical store)
  await page.getByTestId("set-provider-opencode").click();
  page.on("dialog", (d) => d.accept());
  await page.getByTestId("set-remove-key").click();
  await expect(page.getByTestId("set-provider-opencode_go")).not.toContainText("✓");
  await expect(page.getByTestId("set-provider-opencode")).not.toContainText("✓");
});

test("removing Go key keeps Zen configured when both were set", async ({ page }) => {
  await openModels(page);
  // Configure Go
  await page.getByTestId("set-provider-opencode_go").click();
  await page.getByTestId("set-field-api_key").fill("oc-go-key");
  await page.getByTestId("set-test").click();
  await expect(page.getByTestId("set-saved-pill")).toContainText("Tested & saved", { timeout: 5_000 });
  await expect(page.getByTestId("set-provider-opencode_go")).toContainText("✓ Connected", { timeout: 5_000 });
  await expect(page.getByTestId("set-provider-opencode")).toContainText("✓ Connected", { timeout: 5_000 });
  // Remove Go only — Zen should stay configured (canonical key lives at provider:opencode)
  await page.getByTestId("set-provider-opencode_go").click();
  page.on("dialog", (d) => d.accept());
  await page.getByTestId("set-remove-key").click();
  await expect(page.getByTestId("set-provider-opencode_go")).not.toContainText("✓");
  // Zen remains configured
  await expect(page.getByTestId("set-provider-opencode")).toContainText("✓ Connected");
});

test("OpenCode Go and Zen secret masking", async ({ page }) => {
  await openModels(page);
  // Configure Go
  await page.getByTestId("set-provider-opencode_go").click();
  await page.getByTestId("set-field-api_key").fill("oc-test-key");
  await page.getByTestId("set-test").click();
  await expect(page.getByTestId("set-saved-pill")).toContainText("Tested & saved", { timeout: 5_000 });
  // Re-open Go form: key field should be masked (saved state, never plaintext)
  await page.getByTestId("set-provider-opencode_go").click();
  await expect(page.getByTestId("set-field-api_key")).toHaveValue("");
  await expect(page.getByTestId("set-field-api_key")).toHaveAttribute("placeholder", "••••••••");
  await expect(page.getByTestId("set-saved-pill")).toContainText("Tested & saved");
  // Same for Zen: masked key
  await page.getByTestId("set-back").click();
  await page.getByTestId("set-provider-opencode").click();
  await expect(page.getByTestId("set-field-api_key")).toHaveValue("");
  await expect(page.getByTestId("set-field-api_key")).toHaveAttribute("placeholder", "••••••••");
});

test("OpenCode Go model suggestions appear in the picker", async ({ page }) => {
  await openModels(page);
  // Go suggests Grok, Kimi, GLM, DeepSeek, Qwen, MiniMax models — click to open the
  // provider form where the "Included models" preview is rendered.
  await page.getByTestId("set-provider-opencode_go").click();
  const preview = page.getByTestId("model-preview");
  for (const model of ["grok-4.5", "kimi-k3", "deepseek-v4-flash"]) {
    await expect(preview).toContainText(model);
  }
});

test("OpenCode Zen model suggestions appear in the picker", async ({ page }) => {
  await openModels(page);
  await page.getByTestId("set-provider-opencode").click();
  const preview = page.getByTestId("model-preview");
  for (const model of ["grok-4.5", "deepseek-v4-pro", "qwen3.7-max"]) {
    await expect(preview).toContainText(model);
  }
});

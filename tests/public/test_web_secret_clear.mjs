import assert from "node:assert/strict";
import test from "node:test";

const store = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = { getItem: (key) => store.get(key) ?? null, setItem: (key, value) => store.set(key, String(value)) };
globalThis.window = { addEventListener() {}, dispatchEvent() {}, location: { hash: "" }, matchMedia: () => ({ matches: false, addEventListener() {} }) };
globalThis.document = { addEventListener() {}, documentElement: { dataset: {}, style: { setProperty() {} } }, querySelector: () => null, querySelectorAll: () => [] };
const { renderEditableGroup, confirmedSecretClearRequest } = await import("../../web/js/settings.js");

const group = { title: "settings.edit_ai", fields: [
  { env: "COVER_API_KEY", secret: true, configuredPath: ["covers", "cover_api_key_configured"] },
  { env: "OPENAI_API_KEY", secret: true, configuredPath: ["covers", "openai_api_key_configured"] },
] };

test("only configured keys have a dedicated non-submit clear button", () => {
  const html = renderEditableGroup(group, { covers: { cover_api_key_configured: true, openai_api_key_configured: false } }, []);
  assert.match(html, /type="button" data-clear-secret="COVER_API_KEY"/);
  assert.doesNotMatch(html, /data-clear-secret="OPENAI_API_KEY"/);
});

test("clear requires confirmation and sends exactly one explicit empty key", async () => {
  let confirmations = 0;
  const refuse = await confirmedSecretClearRequest("COVER_API_KEY", async (message) => {
    confirmations += 1;
    assert.match(message, /COVER_API_KEY/);
    return false;
  });
  assert.equal(refuse, null);
  const accept = await confirmedSecretClearRequest("GOOGLE_API_KEY", async () => true);
  assert.deepEqual(accept, { env: { GOOGLE_API_KEY: "" }, clear_secret: "GOOGLE_API_KEY" });
  assert.equal(await confirmedSecretClearRequest("NOT_A_KEY", async () => { throw Error("must not confirm"); }), null);
  assert.equal(confirmations, 1);
});

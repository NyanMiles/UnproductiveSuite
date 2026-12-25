const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

test("a timed-out allocation requires a successful refresh before retrying", async () => {
  const state = {
    status: "IN_FULFILLMENT", ordered: 2, allocated: 0, remaining: 2, progress: 0,
    historical_incomplete: false, reconciliation_required: false,
    items: [{ product_id: 7, ordered: 2, allocated: 0, available: 2, remaining: 2, progress: 0 }],
  };
  class Element {
    constructor() {
      this.hidden = false;
      this.disabled = false;
      this.value = "";
      this.textContent = "";
      this.dataset = {};
      this.handlers = {};
    }
    addEventListener(name, callback) { this.handlers[name] = callback; }
    setAttribute() {}
  }
  const ids = {};
  for (const id of [
    "fulfillment", "fulfillment-initial-state", "fulfillment-error", "fulfillment-loading",
    "allocate-all", "refresh-fulfillment", "mark-delivered", "fulfillment-delivery-date",
    "fulfillment-csrf", "history-refresh-notice", "fulfillment-status", "fulfillment-progress-text",
    "fulfillment-progress", "total-ordered", "total-allocated", "total-remaining", "fulfillment-readonly",
    "historical-warning", "reconciliation-warning",
  ]) ids[id] = new Element();
  ids.fulfillment.dataset = {
    transitions: "{}", bulkUrl: "/allocate-all", stateUrl: "/state", deliverUrl: "/deliver",
  };
  ids["fulfillment-initial-state"].textContent = JSON.stringify(state);
  ids["fulfillment-csrf"].value = "test-token";
  const fields = {};
  for (const name of ["ordered", "available", "remaining", "allocated", "progress", "complete", "production"]) {
    fields[name] = new Element();
  }
  const plus = new Element();
  plus.dataset.action = "allocate";
  const minus = new Element();
  minus.dataset.action = "release";
  const card = new Element();
  card.dataset = { productId: "7", allocationUrl: "/allocation" };
  card.querySelector = selector => {
    const match = selector.match(/^\[data-field="(.+)"\]$/);
    if (match) return fields[match[1]];
    return selector === '[data-action="allocate"]' ? plus : minus;
  };
  card.querySelectorAll = () => [minus, plus];
  ids.fulfillment.querySelectorAll = () => [card];
  let timeout;
  let requests = 0;
  const context = {
    document: { getElementById: id => ids[id] || null },
    FormData, AbortController,
    setTimeout: callback => { timeout = callback; return 1; },
    clearTimeout: () => {},
    fetch: (url, options) => {
      requests++;
      if (url === "/allocation") {
        return new Promise((resolve, reject) => {
          options.signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
        });
      }
      return Promise.resolve({
        redirected: false, ok: true, headers: { get: () => "application/json" }, json: async () => state,
      });
    },
  };
  const source = readFileSync(path.join(__dirname, "..", "static", "fulfillment.js"), "utf8");
  vm.runInNewContext(source, context);
  assert.equal(plus.disabled, false);
  plus.handlers.click();
  assert.equal(plus.disabled, true);
  timeout();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ids["fulfillment-loading"].hidden, true);
  assert.match(ids["fulfillment-error"].textContent, /timed out.*may have completed.*Refresh quantities/i);
  assert.equal(plus.disabled, true);
  assert.equal(ids["refresh-fulfillment"].disabled, false);
  ids["refresh-fulfillment"].handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ids["fulfillment-error"].hidden, true);
  assert.equal(plus.disabled, false);
  assert.equal(requests, 2);
});

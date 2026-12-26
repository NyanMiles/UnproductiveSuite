const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

for (const failure of ["timeout", "server error"]) test(`an allocation ${failure} requires a successful refresh before retrying`, async () => {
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
        if (failure === "server error") {
          return Promise.resolve({
            redirected: false, ok: false, status: 500, headers: { get: () => "application/json" },
            json: async () => ({ error: "Inventory update failed." }),
          });
        }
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
  assert.equal(ids["fulfillment-progress"].textContent, "0%");
  assert.equal(fields.progress.textContent, "0%");
  plus.handlers.click();
  assert.equal(plus.disabled, true);
  if (failure === "timeout") timeout();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ids["fulfillment-loading"].hidden, true);
  assert.match(ids["fulfillment-error"].textContent, failure === "timeout" ?
    /timed out.*may have completed.*Refresh quantities/i : /Inventory update failed.*may have completed.*Refresh quantities/i);
  assert.equal(plus.disabled, true);
  assert.equal(ids["refresh-fulfillment"].disabled, false);
  ids["refresh-fulfillment"].handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ids["fulfillment-error"].hidden, true);
  assert.equal(plus.disabled, false);
  assert.equal(requests, 2);
});

test("pending orders can release existing stock but cannot allocate, and delivery confirms once", async () => {
  const state = {
    status: "PENDING_REVIEW", ordered: 3, allocated: 1, remaining: 2, progress: 33.3,
    historical_incomplete: false, reconciliation_required: false,
    items: [
      { product_id: 7, ordered: 2, allocated: 1, available: 2, remaining: 1, progress: 50 },
      { product_id: 8, ordered: 1, allocated: 0, available: 1, remaining: 1, progress: 0 },
    ],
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
    addEventListener(name, callback) { (this.handlers[name] ||= []).push(callback); }
    setAttribute() {}
    replaceChildren(...options) { this.value = options[0]?.value || ""; }
  }
  const ids = {};
  for (const id of [
    "fulfillment", "fulfillment-initial-state", "fulfillment-error", "fulfillment-loading",
    "allocate-all", "refresh-fulfillment", "mark-delivered", "fulfillment-delivery-date",
    "fulfillment-csrf", "history-refresh-notice", "fulfillment-status", "fulfillment-progress-text",
    "fulfillment-progress", "total-ordered", "total-allocated", "total-remaining", "fulfillment-readonly",
    "historical-warning", "reconciliation-warning", "order-status-form", "manual-delivery-fields", "retroactive-controls",
  ]) ids[id] = new Element();
  ids.fulfillment.dataset = {
    transitions: JSON.stringify({ PENDING_REVIEW: ["IN_FULFILLMENT"], READY_FOR_DELIVERY: ["DELIVERED"] }),
    bulkUrl: "/allocate-all", stateUrl: "/state", deliverUrl: "/deliver",
  };
  ids["fulfillment-initial-state"].textContent = JSON.stringify(state);
  ids["fulfillment-csrf"].value = "test-token";
  const select = new Element();
  const expected = new Element();
  const submit = new Element();
  const retroactiveExpected = new Element();
  ids["retroactive-controls"].querySelector = () => retroactiveExpected;
  ids["retroactive-controls"].querySelectorAll = () => [retroactiveExpected];
  ids["order-status-form"].querySelector = selector =>
    selector === 'select[name="status"]' ? select : expected;
  ids["order-status-form"].querySelectorAll = () => [select, expected, submit];
  const cards = state.items.map(item => {
    const card = new Element();
    card.dataset = { productId: String(item.product_id), allocationUrl: "/allocation" };
    const fields = Object.fromEntries(
      ["ordered", "available", "remaining", "allocated", "progress", "complete", "production"]
        .map(name => [name, new Element()]),
    );
    card.plus = new Element();
    card.plus.dataset.action = "allocate";
    card.minus = new Element();
    card.minus.dataset.action = "release";
    card.querySelector = selector => {
      const match = selector.match(/^\[data-field="(.+)"\]$/);
      if (match) return fields[match[1]];
      return selector === '[data-action="allocate"]' ? card.plus : card.minus;
    };
    card.querySelectorAll = () => [card.minus, card.plus];
    return card;
  });
  ids.fulfillment.querySelectorAll = () => cards;
  let confirmations = 0;
  const context = {
    document: { getElementById: id => ids[id] || null },
    window: { confirm: () => { confirmations++; return true; } },
    Option: class { constructor(label, value) { this.value = value; } },
    FormData, AbortController, setTimeout, clearTimeout,
    fetch: async () => ({
      redirected: false, ok: true, headers: { get: () => "application/json" },
      json: async () => ({ ...state, status: "READY_FOR_DELIVERY" }),
    }),
  };
  const source = readFileSync(path.join(__dirname, "..", "static", "fulfillment.js"), "utf8");
  vm.runInNewContext(source, context);
  assert.equal(cards[0].plus.disabled, true);
  assert.equal(cards[0].minus.disabled, false);
  assert.equal(cards[1].minus.disabled, true);
  assert.equal(ids["allocate-all"].disabled, true);
  assert.match(ids["fulfillment-readonly"].textContent, /approve this order/i);
  assert.equal(retroactiveExpected.value, "PENDING_REVIEW");
  ids["refresh-fulfillment"].handlers.click[0]();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(retroactiveExpected.value, "READY_FOR_DELIVERY");
  assert.equal(ids["order-status-form"].handlers.submit.length, 1);
  ids["order-status-form"].handlers.submit[0]({ preventDefault() {} });
  assert.equal(confirmations, 1);
});

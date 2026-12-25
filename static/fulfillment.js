(() => {
  const root = document.getElementById("fulfillment");
  const initial = document.getElementById("fulfillment-initial-state");
  if (!root || !initial) return;

  let state = JSON.parse(initial.textContent);
  let busy = false;
  const active = ["PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY"];
  const cards = new Map(Array.from(root.querySelectorAll("[data-product-id]"), card => [Number(card.dataset.productId), card]));
  const error = document.getElementById("fulfillment-error");
  const loading = document.getElementById("fulfillment-loading");
  const bulk = document.getElementById("allocate-all");
  const refresh = document.getElementById("refresh-fulfillment");
  const deliver = document.getElementById("mark-delivered");
  const date = document.getElementById("fulfillment-delivery-date");
  const fields = document.getElementById("fulfillment-details-fields");
  const csrf = document.getElementById("fulfillment-csrf").value;
  const label = value => value.toLowerCase().replaceAll("_", " ").replace(/\b\w/g, char => char.toUpperCase());

  function render() {
    const editable = active.includes(state.status);
    const canAllocate = editable && !state.reconciliation_required;
    document.getElementById("fulfillment-status").textContent = label(state.status);
    document.getElementById("fulfillment-progress-text").textContent = `${state.progress}%`;
    document.getElementById("fulfillment-progress").value = state.progress;
    for (const name of ["ordered", "allocated", "remaining"]) {
      document.getElementById(`total-${name}`).textContent = state[name];
    }
    document.getElementById("historical-warning").hidden = !state.historical_incomplete;
    document.getElementById("reconciliation-warning").hidden = !state.reconciliation_required;
    for (const item of state.items) {
      const card = cards.get(item.product_id);
      if (!card) continue;
      const field = name => card.querySelector(`[data-field="${name}"]`);
      for (const name of ["ordered", "available", "remaining"]) field(name).textContent = item[name];
      field("allocated").textContent = `${item.allocated} / ${item.ordered}`;
      field("progress").value = item.progress;
      field("complete").hidden = item.allocated !== item.ordered;
      field("production").hidden = !editable || item.remaining <= item.available;
      card.querySelector('[data-action="release"]').disabled = busy || !canAllocate || item.allocated === 0;
      card.querySelector('[data-action="allocate"]').disabled = busy || !canAllocate || item.remaining === 0 || item.available <= 0;
    }
    bulk.disabled = busy || !canAllocate || !state.items.some(item => item.remaining > 0 && item.available > 0);
    deliver.disabled = busy || state.reconciliation_required || state.status !== "READY_FOR_DELIVERY" || state.ordered === 0 || state.remaining !== 0;
    refresh.disabled = busy;
    fields.disabled = busy || !editable;
    date.disabled = busy || !editable;
    loading.hidden = !busy;
    root.setAttribute("aria-busy", String(busy));
  }

  async function requestState(url, body) {
    busy = true;
    error.hidden = true;
    render();
    try {
      const response = await fetch(url, body ? {method: "POST", body} : {});
      if (response.redirected) throw new Error("Your session may have expired. Sign in again and refresh this page.");
      const contentType = response.headers.get("content-type") || "";
      if (!contentType.includes("application/json")) throw new Error(`Request failed (${response.status}). Refresh and try again.`);
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
      state = result;
    } catch (problem) {
      error.textContent = problem instanceof Error ? problem.message : "The request failed. Refresh and try again.";
      error.hidden = false;
    } finally {
      busy = false;
      render();
    }
  }

  function form() {
    const body = new FormData();
    body.set("csrf_token", csrf);
    return body;
  }

  for (const [productId, card] of cards) {
    for (const button of card.querySelectorAll("[data-action]")) {
      button.addEventListener("click", () => {
        if (busy) return;
        const item = state.items.find(entry => entry.product_id === productId);
        const body = form();
        body.set("delta", button.dataset.action === "allocate" ? "1" : "-1");
        body.set("expected_quantity", String(item.allocated));
        requestState(card.dataset.allocationUrl, body);
      });
    }
  }
  bulk.addEventListener("click", () => { if (!busy) requestState(root.dataset.bulkUrl, form()); });
  refresh.addEventListener("click", () => { if (!busy) requestState(root.dataset.stateUrl); });
  deliver.addEventListener("click", () => {
    if (busy || !date.reportValidity()) return;
    if (!date.value) {
      error.textContent = "Enter the actual delivery date.";
      error.hidden = false;
      return;
    }
    if (!window.confirm("Mark this order as delivered and deduct the allocated stock?")) return;
    const body = form();
    body.set("actual_delivery_date", date.value);
    requestState(root.dataset.deliverUrl, body);
  });
  render();
})();

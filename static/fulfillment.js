(() => {
  const root = document.getElementById("fulfillment");
  const initial = document.getElementById("fulfillment-initial-state");
  if (!root || !initial) return;

  let state = JSON.parse(initial.textContent);
  let busy = false;
  let needsRefresh = false;
  const active = ["PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY"];
  const cards = new Map(Array.from(root.querySelectorAll("[data-product-id]"), card => [Number(card.dataset.productId), card]));
  const error = document.getElementById("fulfillment-error");
  const loading = document.getElementById("fulfillment-loading");
  const bulk = document.getElementById("allocate-all");
  const refresh = document.getElementById("refresh-fulfillment");
  const deliver = document.getElementById("mark-delivered");
  const date = document.getElementById("fulfillment-delivery-date");
  const csrf = document.getElementById("fulfillment-csrf").value;
  const transitions = JSON.parse(root.dataset.transitions);
  const statusForm = document.getElementById("order-status-form");
  const cancelControls = document.getElementById("cancel-order-controls");
  const retroactiveControls = document.getElementById("retroactive-controls");
  const statusSelect = statusForm && statusForm.querySelector('select[name="status"]');
  const historyNotice = document.getElementById("history-refresh-notice");
  const label = value => value.toLowerCase().replaceAll("_", " ").replace(/\b\w/g, char => char.toUpperCase());

  function updateManualDeliveryFields() {
    if (statusForm) document.getElementById("manual-delivery-fields").hidden = statusSelect.value !== "DELIVERED";
  }

  function render() {
    const editable = active.includes(state.status);
    const canRelease = editable && !state.reconciliation_required && !needsRefresh;
    const canAllocate = canRelease && state.status !== "PENDING_REVIEW";
    document.getElementById("fulfillment-status").textContent = label(state.status);
    document.getElementById("fulfillment-progress-text").textContent = `${state.progress}%`;
    const progress = document.getElementById("fulfillment-progress");
    progress.value = state.progress;
    progress.textContent = `${state.progress}%`;
    for (const name of ["ordered", "allocated", "remaining"]) {
      document.getElementById(`total-${name}`).textContent = state[name];
    }
    const readonly = document.getElementById("fulfillment-readonly");
    readonly.hidden = editable && state.status !== "PENDING_REVIEW";
    if (state.status === "PENDING_REVIEW") {
      readonly.textContent = "Approve this order before allocating stock. Existing allocations can be released.";
    } else if (state.status === "DELIVERED") {
      readonly.textContent = state.delivered_without_stock
        ? "Delivered without deducting inventory; existing allocations were released."
        : "Delivered orders are read-only; their allocated stock has already been deducted.";
    } else if (state.status === "CANCELLED") {
      readonly.textContent = "Cancelled orders are read-only; their allocations have been released.";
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
      field("progress").textContent = `${item.progress}%`;
      field("complete").hidden = item.allocated !== item.ordered && !state.delivered_without_stock;
      field("complete").textContent = state.delivered_without_stock ? "Fulfilled without stock" : "Fully allocated ✓";
      field("production").hidden = !canAllocate || item.remaining <= item.available;
      card.querySelector('[data-action="release"]').disabled = busy || !canRelease || item.allocated === 0;
      card.querySelector('[data-action="allocate"]').disabled = busy || !canAllocate || item.remaining === 0 || item.available <= 0;
    }
    bulk.disabled = busy || !canAllocate || !state.items.some(item => item.remaining > 0 && item.available > 0);
    deliver.disabled = busy || needsRefresh || state.reconciliation_required || state.status !== "READY_FOR_DELIVERY" || state.ordered === 0 || state.remaining !== 0;
    refresh.disabled = busy;
    date.disabled = busy || !editable;
    if (statusForm) {
      const options = (transitions[state.status] || []).filter(value => value !== "CANCELLED");
      const previous = statusSelect.value;
      statusSelect.replaceChildren(...options.map(value => new Option(label(value), value)));
      if (options.includes(previous)) statusSelect.value = previous;
      statusForm.hidden = options.length === 0;
      statusForm.querySelector('[name="expected_status"]').value = state.status;
      for (const control of statusForm.querySelectorAll("input, select, button")) control.disabled = busy || needsRefresh;
      updateManualDeliveryFields();
    }
    if (cancelControls) {
      cancelControls.hidden = !(transitions[state.status] || []).includes("CANCELLED");
      cancelControls.querySelector('[name="expected_status"]').value = state.status;
      for (const control of cancelControls.querySelectorAll("input, textarea, button")) control.disabled = busy || needsRefresh;
    }
    if (retroactiveControls) {
      retroactiveControls.hidden = !editable;
      retroactiveControls.querySelector('[name="expected_status"]').value = state.status;
      for (const control of retroactiveControls.querySelectorAll("input, button")) control.disabled = busy || needsRefresh;
    }
    if ("actual_delivery_date" in state) {
      document.getElementById("order-actual-delivery").textContent = state.actual_delivery_date || "Not recorded";
    }
    loading.hidden = !busy;
    root.setAttribute("aria-busy", String(busy));
  }

  async function requestState(url, body) {
    busy = true;
    error.hidden = true;
    render();
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const options = {signal: controller.signal};
      if (body) {
        options.method = "POST";
        options.body = body;
      }
      const response = await fetch(url, options);
      if (response.redirected) throw new Error("Your session may have expired. Sign in again and refresh this page.");
      const contentType = response.headers.get("content-type") || "";
      if (!contentType.includes("application/json")) throw new Error(`Request failed (${response.status}). Refresh and try again.`);
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
      if (result.status !== state.status) historyNotice.hidden = false;
      state = result;
      needsRefresh = false;
    } catch (problem) {
      if (body) needsRefresh = true;
      const message = problem && problem.name === "AbortError" ? "The request timed out." :
        problem instanceof Error ? problem.message : "The request failed.";
      error.textContent = body ? `${message} The request may have completed. Refresh quantities before retrying.` : message;
      error.hidden = false;
    } finally {
      clearTimeout(timeout);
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
  if (statusForm) {
    statusSelect.addEventListener("change", updateManualDeliveryFields);
    statusForm.addEventListener("submit", event => {
      if (statusSelect.value === "DELIVERED" &&
          !window.confirm("Mark this order as delivered and deduct the allocated stock?")) event.preventDefault();
    });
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

(() => {
  const page = document.querySelector('.inventory-page');
  const maxQuantity = Number(page.dataset.maxQuantity);
  const dialog = document.querySelector('#stock-dialog');
  const form = document.querySelector('#stock-form');
  const quantity = form.elements.quantity;
  const submit = form.querySelector('[data-stock-submit]');
  const error = form.querySelector('[data-stock-error]');
  const allocationLink = form.querySelector('[data-allocation-link]');
  let product;
  let adjusting = false;

  function updateStock() {
    const raw = quantity.value;
    const value = Number(raw);
    const validNumber = /^\d+$/.test(raw) && Number.isSafeInteger(value);
    const onHand = Number(product.onHand);
    const allocated = Number(product.allocated);
    let message = '';
    if (!validNumber || value > maxQuantity || (!adjusting && value < 1)) {
      message = `Enter a whole number between ${adjusting ? 0 : 1} and ${maxQuantity}.`;
    } else if (adjusting && value < allocated) {
      message = `Physical stock cannot be below ${allocated} allocated units.`;
    } else if (!adjusting && onHand + value > maxQuantity) {
      message = 'The resulting stock exceeds the supported quantity.';
    } else if (adjusting && value === onHand) {
      message = 'Enter a quantity different from the current stock.';
    }
    quantity.setCustomValidity(message);
    error.textContent = message;
    allocationLink.hidden = !(adjusting && validNumber && value < allocated);
    const resulting = adjusting ? value : onHand + value;
    form.querySelector('[data-preview]').textContent = message ? 'Enter a valid quantity to see the result.' :
      `On Hand ${onHand} → ${resulting} · Allocated ${allocated} · Available ${resulting - allocated}` +
      (adjusting ? ` · Adjustment ${value - onHand > 0 ? '+' : ''}${value - onHand}` : '');
    submit.textContent = adjusting ? 'Save Adjustment' : `Add ${validNumber && value > 0 ? value : 0} ${value === 1 ? 'unit' : 'units'}`;
    submit.disabled = Boolean(message);
  }

  function openStock(row, isAdjustment) {
    product = row.dataset;
    adjusting = isAdjustment;
    form.reset();
    form.action = product.adjustUrl;
    form.elements.action.value = adjusting ? 'ADJUST' : 'ADD';
    form.querySelector('#stock-dialog-title').textContent = adjusting ? 'Adjust Stock' : 'Add Stock';
    form.querySelector('[data-product-name]').textContent = product.name;
    const image = form.querySelector('.inventory-dialog-product img');
    const placeholder = form.querySelector('.inventory-dialog-product .admin-thumbnail-placeholder');
    image.hidden = !product.image;
    placeholder.hidden = Boolean(product.image);
    if (product.image) image.src = product.image;
    else image.removeAttribute('src');
    form.querySelector('[data-current-hand]').textContent = product.onHand;
    form.querySelector('[data-current-allocated]').textContent = product.allocated;
    form.querySelector('[data-current-available]').textContent = product.available;
    form.querySelector('[data-quantity-label]').textContent = adjusting ? 'Actual physical quantity' : 'Quantity to add';
    form.querySelector('[data-adjust-note]').hidden = !adjusting;
    form.querySelector('.inventory-quick').hidden = adjusting;
    allocationLink.href = product.allocationsUrl;
    quantity.min = adjusting ? '0' : '1';
    quantity.max = String(maxQuantity);
    quantity.value = adjusting ? product.onHand : '1';
    updateStock();
    dialog.showModal();
  }

  page.addEventListener('click', event => {
    const trigger = event.target.closest('[data-open-add], [data-open-adjust]');
    if (!trigger) return;
    const menu = trigger.closest('details');
    if (menu) menu.open = false;
    openStock(trigger.closest('[data-product]'), trigger.hasAttribute('data-open-adjust'));
  });
  quantity.addEventListener('input', updateStock);
  form.querySelectorAll('[data-step]').forEach(button => button.addEventListener('click', () => {
    const current = Number(quantity.value);
    quantity.value = String(Math.max(Number(quantity.min), Math.min(maxQuantity, (Number.isFinite(current) ? current : 0) + Number(button.dataset.step))));
    updateStock();
  }));
  form.querySelectorAll('[data-quick]').forEach(button => button.addEventListener('click', () => {
    quantity.value = button.dataset.quick;
    updateStock();
  }));

  const bulkDialog = document.querySelector('#bulk-dialog');
  const bulkForm = document.querySelector('#bulk-form');
  const rows = bulkForm.querySelector('[data-bulk-rows]');
  const rowTemplate = document.querySelector('#bulk-row-template');
  function updateTotal() {
    let total = 0;
    const additions = new Map();
    rows.querySelectorAll('.inventory-bulk-row').forEach(row => {
      const select = row.querySelector('select');
      const input = row.querySelector('input');
      if (/^\d+$/.test(input.value)) {
        const value = Number(input.value);
        total += value;
        if (select.value) additions.set(select.value, (additions.get(select.value) || 0) + value);
      }
    });
    rows.querySelectorAll('.inventory-bulk-row').forEach(row => {
      const select = row.querySelector('select');
      const input = row.querySelector('input');
      const onHand = Number(select.selectedOptions[0].dataset.onHand || 0);
      let message = '';
      if (input.value && !/^\d+$/.test(input.value)) {
        message = 'Enter a whole-number quantity.';
      } else if (select.value && onHand + additions.get(select.value) > maxQuantity) {
        message = 'The resulting stock exceeds the supported quantity.';
      }
      input.setCustomValidity(message);
    });
    bulkForm.querySelector('[data-bulk-total]').textContent = total.toLocaleString();
  }
  function addRow() {
    rows.append(rowTemplate.content.cloneNode(true));
  }
  page.querySelector('[data-open-bulk]').addEventListener('click', () => {
    bulkForm.reset();
    rows.replaceChildren();
    addRow();
    updateTotal();
    bulkDialog.showModal();
  });
  bulkForm.querySelector('[data-add-row]').addEventListener('click', addRow);
  rows.addEventListener('input', updateTotal);
  rows.addEventListener('change', updateTotal);
  rows.addEventListener('click', event => {
    const button = event.target.closest('[data-remove-row]');
    if (!button) return;
    button.closest('.inventory-bulk-row').remove();
    if (!rows.children.length) addRow();
    updateTotal();
  });
  document.querySelectorAll('.inventory-dialog [data-close]').forEach(button => {
    button.addEventListener('click', () => button.closest('dialog').close());
  });
})();

function updateOrderPreview() {
  let total = 0n;
  let valid = true;
  document.querySelectorAll(".manual-item").forEach((row) => {
    const quantity = row.querySelector(".order-quantity").value;
    const price = row.querySelector(".order-price").value;
    const output = row.querySelector(".line-total");
    const match = /^(\d+)(?:\.(\d{0,2}))?$/.exec(price);
    if (!/^\d+$/.test(quantity) || !match) {
      output.textContent = "—";
      valid = false;
      return;
    }
    const cents = BigInt(match[1]) * 100n + BigInt((match[2] || "").padEnd(2, "0"));
    const subtotal = BigInt(quantity) * cents;
    output.textContent = `${subtotal / 100n}.${(subtotal % 100n).toString().padStart(2, "0")}`;
    total += subtotal;
  });
  document.querySelector("#order-total").textContent = valid
    ? `${total / 100n}.${(total % 100n).toString().padStart(2, "0")}`
    : "—";
}

document.querySelectorAll(".manual-item input").forEach((input) => input.addEventListener("input", updateOrderPreview));
updateOrderPreview();

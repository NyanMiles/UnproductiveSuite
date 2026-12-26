document.querySelectorAll(".open-product-dialog").forEach((button) => {
  const dialog = document.getElementById(button.dataset.dialog);
  if (!dialog) return;
  if (typeof dialog.showModal !== "function") {
    dialog.classList.add("dialog-fallback");
    dialog.setAttribute("open", "");
    dialog.querySelector(".dialog-close").hidden = true;
    return;
  }
  button.hidden = false;
  button.addEventListener("click", () => dialog.showModal());
  dialog.querySelector(".dialog-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog) return;
    const box = dialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right ||
        event.clientY < box.top || event.clientY > box.bottom) dialog.close();
  });

  document.querySelectorAll("form[data-prevent-double-submit]").forEach((form) => {
    form.addEventListener("submit", () => {
      form.querySelector('button[type="submit"]').disabled = true;
    });
  });
  const input = dialog.querySelector('input[name="quantity"]');
  dialog.querySelectorAll("[data-step]").forEach((step) => {
    step.addEventListener("click", () => {
      if (!input.validity.valid) input.value = input.min;
      if (step.dataset.step === "1") input.stepUp();
      else input.stepDown();
    });
  });
});

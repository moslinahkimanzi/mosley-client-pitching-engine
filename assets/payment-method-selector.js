(() => {
  "use strict";

  // The main workspace bundle previously forced the M-Pesa selector on every change.
  // Clone the select after that bundle has attached its listener, removing only that
  // element's old listener. Checkout still uses the selected value in the main bundle.
  const original = document.getElementById("billingMethod");
  if (!original) return;

  const selector = original.cloneNode(true);
  original.replaceWith(selector);

  const phoneField = document.getElementById("billingPhone")?.closest(".field");
  const planCards = document.getElementById("billingPlanCards");
  const creditCards = document.getElementById("billingCreditCards");
  let billing = null;
  let loading = false;
  let hasChosenInitialMethod = false;

  const money = (value) => Number(value || 0).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });

  function methodState(value) {
    const parts = String(value || "").split(":");
    const gateway = parts.length === 2 ? parts[0] : "cyzora";
    const method = parts.length === 2 ? parts[1] : parts[0];
    const providerAvailable = !!billing?.gateways?.[gateway]?.available;
    const methodAvailable = !!billing?.payment_methods?.[method]?.available;
    return { gateway, method, available: !!billing?.billing_enabled && providerAvailable && methodAvailable };
  }

  function chooseInitialMethod() {
    const candidates = [
      "cyzora:mpesa",
      "paystack:card",
      "paystack:mpesa"
    ];
    const selected = candidates.find(value => methodState(value).available);
    if (selected) selector.value = selected;
    hasChosenInitialMethod = true;
  }

  function updatePrices(container, products, method, rate) {
    if (!container) return;
    const cards = container.querySelectorAll("article.card");
    const entries = Object.entries(products || {});
    entries.forEach(([, product], index) => {
      const metric = cards[index]?.querySelector(".metric");
      if (!metric) return;
      const usdValue = Number(product.amount_usd_cents || 0) / 100;
      const usd = "USD " + money(usdValue);
      let display;
      if (method === "card") {
        display = usd + (container === planCards ? " / 30 days" : "");
      } else if (rate > 0) {
        const kes = Math.round(usdValue * rate).toLocaleString();
        display = "KES " + kes + " (" + usd + ")" + (container === planCards ? " / 30 days" : "");
      } else {
        display = usd + " · M-Pesa unavailable until the dated exchange rate is configured";
      }
      if (metric.textContent !== display) metric.textContent = display;
    });
  }

  function renderSelection() {
    if (!billing) return;
    const selected = methodState(selector.value || "cyzora:mpesa");
    const rate = Number(billing.mpesa_quote?.usd_kes_rate || 0);
    if (phoneField) phoneField.classList.toggle("hide", selected.method === "card");

    selector.querySelectorAll("option").forEach(option => {
      const status = methodState(option.value);
      option.disabled = !status.available;
    });

    document.querySelectorAll("[data-billing-type]").forEach(button => {
      button.disabled = !selected.available;
    });

    updatePrices(planCards, billing.plans, selected.method, rate);
    updatePrices(creditCards, billing.credit_packs, selected.method, rate);

    const note = document.getElementById("billingPriceNote");
    if (note) {
      if (selected.method === "card") {
        note.textContent = "Paystack card checkout is charged in USD. Credits are added only after a verified Paystack payment.";
      } else if (rate > 0) {
        note.textContent = "M-Pesa reference rate: 1 USD = " + rate + " KES (dated " +
          String(billing.mpesa_quote?.rate_date || "date not provided") + ").";
      } else {
        note.textContent = "M-Pesa checkout is unavailable until a current, dated USD/KES rate is configured.";
      }
    }
  }

  selector.addEventListener("change", renderSelection);

  async function loadBillingConfiguration() {
    if (loading) return;
    loading = true;
    try {
      const response = await fetch("/api/billing/status", {
        method: "GET",
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      });
      if (!response.ok) return;
      billing = await response.json();
      if (!hasChosenInitialMethod) chooseInitialMethod();
      renderSelection();
    } catch (_) {
      // Leave the existing billing view in place; the server remains authoritative.
    } finally {
      loading = false;
    }
  }

  // The public landing screen may load before authentication. Retry after the main
  // application populates the billing cards on a successful login.
  const observer = new MutationObserver(() => {
    if (!billing && !loading) loadBillingConfiguration();
    else renderSelection();
  });
  if (planCards) observer.observe(planCards, { childList: true, subtree: true });
  if (creditCards) observer.observe(creditCards, { childList: true, subtree: true });

  loadBillingConfiguration();
})();

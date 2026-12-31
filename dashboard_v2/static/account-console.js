document.addEventListener("change", event => {
  if (event.target.closest("#context")) event.target.form.requestSubmit();
});
document.addEventListener("submit", event => {
  if (event.target.method !== "post") return;
  let indicator = event.target.querySelector(".saver");
  if (!indicator) {
    indicator = document.createElement("span");
    indicator.className = "saver";
    indicator.setAttribute("role", "status");
    event.target.append(indicator);
  }
  indicator.textContent = "Saving…";
});
for (const canvas of document.querySelectorAll("canvas.curve")) {
  const values = JSON.parse(canvas.dataset.points).map(pair => Number(pair[1]));
  if (!values.length) continue;
  canvas.width = Math.max(250, canvas.clientWidth);
  canvas.height = 180;
  const ctx = canvas.getContext("2d");
  const low = values.reduce((a,b)=>Math.min(a,b)), high = values.reduce((a,b)=>Math.max(a,b));
  ctx.strokeStyle = "#0b5a8a";
  ctx.lineWidth = 2;
  ctx.beginPath();
  values.forEach((value, index) => {
    const x = 8 + index * (canvas.width - 16) / Math.max(1, values.length - 1);
    const y = 172 - (value - low) * 164 / (high - low || 1);
    if (index === 0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
  });
  ctx.stroke();
  if (canvas.dataset.fills) {
    const prices = JSON.parse(canvas.dataset.points);
    const times = new Map(prices.map(([time], i) => [Date.parse(time), i]));
    for (const fill of JSON.parse(canvas.dataset.fills)) {
      if (fill.symbol !== canvas.dataset.symbol) continue;
      const i = times.get(Date.parse(fill.at_time));
      if (i === undefined) continue;
      const x = 8 + i * (canvas.width - 16) / Math.max(1, values.length - 1);
      const y = 172 - (values[i] - low) * 164 / (high - low || 1);
      ctx.fillStyle = "#15212b";
      ctx.fillRect(x - 3,y - 3,6,6);
      ctx.fillText(fill.operation, Math.min(x+5,canvas.width-40),Math.max(12,y-5));
    }
  }
}

const liveForm = document.querySelector("#live-confirmation");
if (liveForm) {
  const button = liveForm.querySelector("button.risk");
  const status = liveForm.querySelector("[data-live-status]");
  const options = Array.from(liveForm.querySelectorAll("input[name=selected]"));
  const indicators = Array.from(liveForm.querySelectorAll("[data-live-check]"));
  let ready = false;
  let submitting = false;

  function updateButton() {
    button.disabled = submitting || !ready || !options.some(box => box.checked && !box.disabled);
  }

  async function refreshChecks() {
    try {
      const response = await fetch(liveForm.dataset.checks, {
        cache: "no-store", redirect: "error", signal: AbortSignal.timeout(5000)
      });
      if (!response.ok) throw new Error();
      const state = await response.json();
      const unchanged = String(state.revision) === liveForm.elements.revision.value &&
        options.length === Object.keys(state.instances).length &&
        options.every(box => String(state.instances[box.value]) === box.dataset.revision);
      ready = unchanged && state.member_can_confirm === true &&
        indicators.every(item => state.checks[item.dataset.liveCheck] === true);
      for (const item of indicators) {
        item.textContent = state.checks[item.dataset.liveCheck] === true ? "✓ Verified" : "○ Pending";
      }
      status.textContent = unchanged ? "Broker reconciliation · " + state.matched :
        "Account or strategy settings changed. Reload to review them.";
    } catch {
      ready = false;
      status.textContent = "Unable to refresh live checks. Retrying…";
    } finally {
      updateButton();
      if (!submitting) window.setTimeout(refreshChecks, 5000);
    }
  }

  liveForm.addEventListener("change", updateButton);
  liveForm.addEventListener("submit", event => {
    if (button.disabled) {
      event.preventDefault();
      return;
    }
    submitting = true;
    updateButton();
  });
  updateButton();
  refreshChecks();
}

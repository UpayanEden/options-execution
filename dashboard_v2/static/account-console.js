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

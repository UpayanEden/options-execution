for (const select of document.querySelectorAll("[data-submit]")) {
    select.addEventListener("change", () => select.form.requestSubmit());
}
const search = document.querySelector("#stock-search");
search?.addEventListener("input", () => {
    const query = search.value.trim().toUpperCase();
    for (const stock of document.querySelectorAll("[data-stock]")) stock.hidden = !stock.dataset.stock.includes(query);
});
const strategy = document.querySelector("#assign-strategy");
const position = document.querySelector("#assign-position");
function selectStrategy() {
    for (const opt of position.options) opt.hidden = Boolean(opt.value) && opt.dataset.strategy !== strategy.value;
    if (position.selectedOptions[0].hidden) position.value = "";
}
if (strategy) {
    selectStrategy();
    strategy.addEventListener("change", selectStrategy);
}

const chart = document.querySelector("#price-chart");
if (chart) {
    const instrument = document.querySelector("#chart-instrument");
    const data = JSON.parse(document.querySelector("#chart-data").textContent);
    function draw() {
        const series = data.filter(f => f.instrument === instrument.value);
        const width = chart.clientWidth;
        const height = chart.clientHeight;
        const ratio = window.devicePixelRatio || 1;
        chart.width = Math.round(width * ratio);
        chart.height = Math.round(height * ratio);
        const ctx = chart.getContext("2d");
        ctx.scale(ratio, ratio);
        const prices = series.map(f => Number(f.price));
        const times = series.map(f => Date.parse(f.ts));
        const low = Math.min(...prices), high = Math.max(...prices);
        const left = 65, right = width-12, top = 16, bottom = height-26;
        const x = v => times.at(-1) === times[0] ? (left+right)/2 : left+(right-left)*(v-times[0])/(times.at(-1)-times[0]);
        const y = v => high===low ? (top+bottom)/2 : bottom-(bottom-top)*(v-low)/(high-low);
        ctx.font = "12px system-ui";
        ctx.fillStyle = "#52675c";
        for (const price of new Set([low,(low+high)/2,high])) {
            ctx.strokeStyle = "#e0e7df";
            ctx.beginPath(); ctx.moveTo(left,y(price)); ctx.lineTo(right,y(price)); ctx.stroke();
            ctx.fillText(price.toFixed(2),4,y(price)+4);
        }
        ctx.strokeStyle = "#9eb5a6";
        ctx.beginPath();
        series.forEach((f,i) => i ? ctx.lineTo(x(times[i]),y(prices[i])) : ctx.moveTo(x(times[i]),y(prices[i])));
        ctx.stroke();
        series.forEach((f,i) => {
            ctx.fillStyle = f.qty>0 ? "#147460" : "#b4612f";
            ctx.beginPath(); ctx.arc(x(times[i]),y(prices[i]),4,0,2*Math.PI); ctx.fill();
        });
        ctx.fillStyle = "#52675c";
        ctx.fillText(series[0].ts.slice(5,16).replace("T"," "),left,bottom+21);
        if (series.length>1 && width>320) {
            ctx.textAlign="right";
            ctx.fillText(series.at(-1).ts.slice(5,16).replace("T"," "),right,bottom+21);
        }
    }
    instrument.addEventListener("change",draw);
    draw();
    new ResizeObserver(draw).observe(chart);
}

const stockStrategy = document.querySelector("#selection-strategy");
if (stockStrategy) {
    const live = document.querySelector("#selection-live");
    const note = document.querySelector("#selection-note");
    function showSelectionFields() {
        const liveCondor = Boolean(live) && stockStrategy.value === "condor";
        if (live) {
            live.hidden = !liveCondor;
            live.disabled = !liveCondor;
            live.querySelector("[name=operator_key]").required = liveCondor;
        }
        note.hidden = liveCondor;
    }
    stockStrategy.addEventListener("change", showSelectionFields);
    showSelectionFields();
}

document.addEventListener("change", async event => {
    const toggle = event.target.closest(".workspace-switch .stock-switch");
    if (!toggle) return;

    const form = toggle.form;
    const status = form.querySelector("[role=status]");
    const data = new FormData(form);
    toggle.disabled = true;
    status.textContent = "Saving…";
    try {
        const response = await fetch(form.action, {
            method: "POST", headers: {Accept: "application/json"}, body: data
        });
        if (!response.ok && response.status !== 409) throw new Error();
        const result = await response.json();
        toggle.checked = toggle.defaultChecked = result.enabled;
        form.elements.version.value = result.version;
        const count = document.querySelector("[data-enabled-count]");
        if (count) count.textContent = result.count;
        status.textContent = response.ok ? "Saved" : result.message;
    } catch {
        toggle.checked = toggle.defaultChecked;
        status.textContent = "Couldn’t confirm the save. Reload to check.";
    } finally {
        toggle.disabled = false;
    }
});

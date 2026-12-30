(() => {
    const canvas = document.getElementById("paper-chart");
    if (!canvas) return;
    const trade = JSON.parse(document.getElementById("paper-chart-data").textContent);
    const mode = document.getElementById("paper-chart-mode");
    const slider = document.getElementById("paper-point");
    const money = value => new Intl.NumberFormat("en-IN", {
        style: "currency", currency: "INR", maximumFractionDigits: 2
    }).format(value);
    const history = trade.points.map(([label, value]) => ({
        label: label.replace("T", " ").slice(0, 19),
        x: Date.parse(label.replace(/(\.\d{3})\d+/, "$1")), y: value
    }));
    const width = trade.upper - trade.body;
    const low = Math.max(0, trade.lower - width * .5);
    const high = trade.upper + width * .5;
    const spots = Array.from({length: 121}, (_, i) => low + i * (high-low) / 120);
    spots.push(trade.lower, trade.upper, trade.body, trade.body-trade.credit, trade.body+trade.credit);
    const payoff = [...new Set(spots)].sort((a,b) => a-b).map(x => ({
        x, y: (trade.credit-Math.min(width, Math.abs(x-trade.body)))*trade.qty, label: money(x)
    }));
    let series, area;
    function draw() {
        const w = canvas.clientWidth, h = canvas.clientHeight;
        if (!w || !h) return;
        const ratio = window.devicePixelRatio || 1;
        canvas.width = Math.round(w*ratio); canvas.height = Math.round(h*ratio);
        const ctx = canvas.getContext("2d");
        ctx.scale(ratio,ratio);
        const minX = series[0].x, maxX = series[series.length-1].x;
        let minY = Math.min(0,...series.map(p=>p.y)), maxY = Math.max(0,...series.map(p=>p.y));
        if (minY===maxY) {minY -= 1; maxY += 1;}
        ctx.font = "12px system-ui";
        const fmtAxis = n => new Intl.NumberFormat("en-IN", {maximumFractionDigits:0,notation:"compact"}).format(n);
        const left = Math.max(50,ctx.measureText("₹"+fmtAxis(minY)).width+16);
        const right = w-12, top=14, bottom=h-34;
        const px = x => minX===maxX ? (left+right)/2 : left+(x-minX)/(maxX-minX)*(right-left);
        const py = y => bottom-(y-minY)/(maxY-minY)*(bottom-top);
        area={left,right,minX,maxX};
        ctx.fillStyle="#4a5f76"; ctx.textAlign="right";
        for(const v of new Set([minY,(minY+maxY)/2,0,maxY])) {
            const y=py(v);
            ctx.strokeStyle=v===0?"#768ba3":"#dce4ef";
            ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();
            ctx.fillText("₹"+fmtAxis(v),left-6,y+4);
        }
        ctx.strokeStyle="#1f608c";ctx.lineWidth=2.5;ctx.beginPath();
        series.forEach((p,i)=>i?ctx.lineTo(px(p.x),py(p.y)):ctx.moveTo(px(p.x),py(p.y)));
        ctx.stroke();
        const point=series[Number(slider.value)];
        ctx.fillStyle="#185c82";ctx.beginPath();ctx.arc(px(point.x),py(point.y),5,0,Math.PI*2);ctx.fill();
        const sameDay = series[0].label.slice(0,10) === series[series.length-1].label.slice(0,10);
        const xLabel=p=>mode.value==="payoff"?money(p.x):sameDay && p.label.length>10?p.label.slice(11,19):p.label.slice(0,10);
        ctx.fillStyle="#4a5f76";ctx.textAlign="left";ctx.fillText(xLabel(series[0]),left,h-10);
        if(minX!==maxX){ctx.textAlign="right";ctx.fillText(xLabel(series[series.length-1]),right,h-10);}
        document.getElementById("paper-value").textContent=point.label+" · "+money(point.y);
    }
    function changeMode() {
        const expiry=mode.value==="payoff"; series=expiry?payoff:history;
        slider.max=series.length-1;
        slider.value=expiry?series.findIndex(p=>p.x===trade.body):series.length-1;
        slider.disabled=series.length===1;
        document.getElementById("paper-chart-title").textContent=expiry?"Gross payoff at expiry":"P&L over time";
        document.getElementById("paper-chart-note").textContent=expiry
            ?"Horizontal axis: underlying settlement price. Payoff excludes fees and slippage."
            :trade.historical?"Historical daily liquidation marks include the backtest’s estimated fees and slippage."
            :series.length===1?"Opening fill recorded. Save a buyback debit to add the next P&L point."
            :"Each point uses a recorded paper debit. P&L excludes fees and slippage.";
        draw();
    }
    canvas.addEventListener("pointermove",event=>{
        if(!area || series.length<2)return;
        const target=area.minX+(event.clientX-canvas.getBoundingClientRect().left-area.left)/(area.right-area.left)*(area.maxX-area.minX);
        let nearest=0;
        for(let i=1;i<series.length;i++) if(Math.abs(series[i].x-target)<Math.abs(series[nearest].x-target))nearest=i;
        slider.value=nearest;draw();
    });
    mode.addEventListener("change",changeMode); slider.addEventListener("input",draw);
    changeMode(); new ResizeObserver(draw).observe(canvas);
})();

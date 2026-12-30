"use strict";
const el = id => document.getElementById(id);
let sheet, page=0, searchTimer;
function node(tag, text) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    return n;
}
function row(parent, cells) {
    const tr = node("tr");
    for (const value of cells) {
        const td = node("td");
        if (value instanceof Node) td.append(value);
        else td.textContent = value ?? "—";
        tr.append(td);
    }
    parent.append(tr);
}
function input(value, label, type = "text") {
    const n = node("input");
    n.type = type; n.value = value ?? ""; n.setAttribute("aria-label", label);
    n.className = "form-control form-control-sm";
    n.style.minWidth = type === "date" ? "9rem" : "5rem";
    return n;
}
function button(text, run) {
    const b = node("button", text);
    b.className = "btn btn-sm btn-outline-primary text-nowrap";
    b.onclick = async () => {
        b.disabled = true;
        try { await run(); } catch(e) { el("message").textContent = e.message; }
        finally { b.disabled = false; }
    };
    return b;
}
async function save(action, payload) {
    const resp = await fetch(window.executionRoot + "/api/order-sheet/"+action, {method:"POST",
        headers:{"Content-Type":"application/json","X-Order-Sheet-Key":el("key").value},body:JSON.stringify(payload)});
    if (resp.status === 403) throw Error("Enter the operator key to save changes.");
    const result = await resp.json();
    if (!resp.ok) throw Error(result.error || "Save failed");
    await refresh();
    el("message").textContent = result.message;
}
function showLegs() {
    const body = el("legs"); body.replaceChildren();
    const ctx = sheet.contexts[el("position").value];
    if (!ctx) return;
    const symbol = ctx.symbol;
    if (window.executionViewOnly) {
        for (const [role, contract] of Object.entries(ctx.legs)) {
            const held = sheet.quantities?.[contract] ?? 0;
            row(body, [role, contract, sheet.quantities ? held : "—",
                sheet.quantities ? Math.max(0, ctx.quantity - Math.abs(held)) : "—"]);
        }
        return;
    }
    if (ctx.state === "HOLD_OPERATOR") {
        const controls = node("div");
        for (const [decision,label] of [["exit","Exit"],["roll_put","Roll put"],["roll_call","Roll call"],["resume","Resume"]]) {
            controls.append(button(label, async () => {
                if (confirm(label+" "+symbol+" "+ctx.expiry+"?"))
                    await save("held-position",{symbol,context:ctx.key,decision});
            }));
        }
        row(body,["Operator decision",symbol,"","","","","",controls]);
    }
    for (const [role, name] of Object.entries(ctx.legs)) {
        const contract = input(name,"Revised "+role); contract.style.minWidth="13rem";
        const oid = input("","Zerodha order ID");
        const held = sheet.quantities?.[name] ?? 0;
        const qty = input(sheet.quantities ? Math.max(0,ctx.quantity-Math.abs(held)) : "", "Outstanding units","number");
        const price = input("","Limit price","number"); price.step="any";
        const controls = node("div"); controls.className="d-flex gap-1";
        // Keep the same ID on retry after a lost response.
        const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), b=>b.toString(16).padStart(2,"0")).join("");
        function payload() { return {id,symbol,context:ctx.key,role,contract:contract.value,broker_id:oid.value,quantity:qty.value,price:price.value}; }
        controls.append(button("Verify fill",()=>save("manual",payload())),
            button("Place limit", async ()=>{
                const side=role.startsWith("long")?"BUY":"SELL";
                if(confirm(side+" "+qty.value+" units of "+contract.value+" at limit ₹"+price.value+"?"))
                    await save("submit",payload());
            }));
        row(body,[role.replace("_"," "),name,sheet.quantities ? held : "—",contract,oid,qty,price,controls]);
    }
}
function showOrders() {
    const body=el("orderRows"); body.replaceChildren();
    const term=el("search").value.trim().toUpperCase();
    for(const o of sheet.orders.filter(o=>[o.tradingsymbol,o.order_id,o.status].join(" ").toUpperCase().includes(term))){
        const note=window.executionViewOnly ? o.note : input(o.note,"Order note");
        row(body,[o.order_timestamp,o.tradingsymbol,o.source,o.transaction_type,o.quantity,o.filled_quantity,o.average_price,
            o.status_message ? o.status+" · "+o.status_message : o.status,o.order_id,note,window.executionViewOnly ? "" : button("Save note",()=>save("note",{broker_id:o.order_id,note:note.value}))]);
    }
}
function stockSwitch(stock, locked) {
    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.className = "stock-switch";
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-label", [stock.symbol || "New stock", "Iron Condor", stock.expiry_date].filter(Boolean).join(" · "));
    toggle.checked = stock.enabled ?? true;
    toggle.disabled = locked;
    return toggle;
}
function showStocks() {
    const body=el("stockRows"); body.replaceChildren();
    if (window.executionViewOnly) {
        for (const s of sheet.stocks) row(body,[s.symbol,stockSwitch(s, true),
            s.put_dist_pct,s.call_dist_pct,s.premium_pct,s.lots,s.expiry_type,s.expiry_date,""]);
        return;
    }
    for (const s of sheet.stocks) stockRow(body, s);
    el("addStock").disabled = false;
}
function stockRow(body, stock, creating = false) {
    const symbol = creating ? input(stock.symbol || "", "New stock symbol") : stock.symbol;
    if (creating) symbol.placeholder = "NSE symbol";
    const enabled = stockSwitch(stock, false);
    const fields = {};
    for (const [key, def] of Object.entries({put_dist_pct:5,call_dist_pct:5,premium_pct:0.4,lots:0,expiry_type:"monthly",expiry_date:""}))
        fields[key] = input(stock[key] ?? def, key, key === "expiry_date" ? "date" : "text");
    const controls = node("div");
    controls.className = "d-flex gap-1";
    controls.append(button(creating ? "Save stock" : "Save", () => save(creating ? "add-stock" : "config", {
        symbol: creating ? symbol.value.trim().toUpperCase() : stock.symbol,
        revision: sheet.revision,
        original_expiry: stock.expiry_date || null,
        ...(creating && stock.symbol ? {copy_expiry:stock.copy_expiry} : {}),
        fields: {enabled:enabled.checked, ...Object.fromEntries(Object.entries(fields).map(([k,v])=>[k,v.value]))}
    })));
    if (!creating) controls.append(button("Add expiry", () => {
        if (el("addStock").disabled) return;
        el("addStock").disabled = true;
        stockRow(body, {...stock, enabled:false, expiry_date:"", copy_expiry:stock.expiry_date || null}, true);
    }));
    if (creating && stock.symbol) { symbol.readOnly = true; fields.expiry_date.required = true; }
    if (creating) controls.append(button("Cancel", () => {
        symbol.closest("tr").remove();
        el("addStock").disabled = false;
    }));
    row(body, [symbol, enabled, ...Object.values(fields), controls]);
    if (creating) {
        body.prepend(symbol.closest("tr"));
        (symbol.readOnly ? fields.expiry_date : symbol).focus();
    }
}
if (el("addStock")) el("addStock").onclick = () => {
    el("addStock").disabled = true;
    stockRow(el("stockRows"), {enabled:false}, true);
};
async function refresh() {
    const selected=el("position").value;
    const resp=await fetch(window.executionRoot + "/api/order-sheet?"+new URLSearchParams({q:el("search").value,page}),{cache:"no-store"});
    if (!resp.ok) throw Error("Could not load order sheet");
    sheet=await resp.json();
    const select=el("position"); select.replaceChildren();
    const entries=Object.entries(sheet.contexts).sort((a,b)=>Number(a[1].state==="OPEN")-Number(b[1].state==="OPEN") || a[0].localeCompare(b[0]));
    for(const [symbol,c] of entries) {
        const opt=node("option",c.symbol+" · "+c.expiry+" · "+c.state); opt.value=symbol; select.append(opt);
    }
    if(sheet.contexts[selected]) select.value=selected;
    el("range").textContent=sheet.total_orders ? (page*75+1)+"–"+Math.min((page+1)*75,sheet.total_orders)+" of "+sheet.total_orders : "0 orders";
    el("prev").disabled=page===0; el("next").disabled=(page+1)*75>=sheet.total_orders;
    showLegs(); showOrders(); showStocks(); el("history").replaceChildren();
    for(const r of sheet.requests) row(el("history"),[r.created,r.symbol,r.contract,r.action,r.quantity||"—",r.price||"—",r.broker_id,r.status,r.message]);
    el("message").textContent=sheet.warning || (sheet.running?"Runner active":"Runner stopped");
}
el("position").onchange=showLegs;
el("prev").onclick=()=>{page--;el("refresh").click();};
el("next").onclick=()=>{page++;el("refresh").click();};
el("search").oninput=()=>{page=0;clearTimeout(searchTimer);searchTimer=setTimeout(()=>el("refresh").click(),350);};
el("refresh").onclick=()=>refresh().catch(e=>el("message").textContent=e.message);
refresh().catch(e=>el("message").textContent=e.message);

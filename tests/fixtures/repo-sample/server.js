// Dependency-free dev server with the same routes as the Next.js app (/orders, /api/orders, /api/health), so the
// LogicPacks tests run without downloading Next.js. Talks to Stripe (or the local mock) over plain HTTP(S).
const http = require("http");
const https = require("https");
const port = Number(process.env.PORT || (process.argv.indexOf("--port") > 0 ? process.argv[process.argv.indexOf("--port") + 1] : 3000));
const base = new URL(process.env.STRIPE_API_BASE || "https://api.stripe.com");

function stripe(method, path, form) {
  return new Promise((resolve, reject) => {
    const body = form ? new URLSearchParams(form).toString() : "";
    const lib = base.protocol === "https:" ? https : http;
    const req = lib.request({ hostname: base.hostname, port: base.port || (base.protocol === "https:" ? 443 : 80),
      path: base.pathname.replace(/\/$/, "") + path, method,
      headers: { Authorization: "Bearer " + (process.env.STRIPE_SECRET_KEY || ""), "Content-Type": "application/x-www-form-urlencoded",
                 "Content-Length": Buffer.byteLength(body) } }, (res) => {
      let d = ""; res.on("data", (c) => (d += c)); res.on("end", () => { try { resolve({ status: res.statusCode, json: JSON.parse(d) }); } catch (e) { reject(e); } });
    });
    req.on("error", reject); req.end(body);
  });
}

async function orders() {
  const r = await stripe("GET", "/v1/payment_intents?limit=50");
  return (r.json.data || []).map((pi) => ({ id: pi.id, amount: pi.amount, currency: pi.currency, item: pi.description || "",
    fulfillment: (pi.metadata || {}).fulfillment || "pending" }));
}

http.createServer(async (req, res) => {
  try {
    if (req.url === "/api/health") { res.writeHead(200, { "Content-Type": "application/json" }); return res.end('{"ok":true}'); }
    if (req.url === "/api/orders" && req.method === "GET") { res.writeHead(200, { "Content-Type": "application/json" }); return res.end(JSON.stringify(await orders())); }
    if (req.url === "/api/orders" && req.method === "POST") {
      let d = ""; for await (const c of req) d += c; const { id, status } = JSON.parse(d);
      const r = await stripe("POST", "/v1/payment_intents/" + id, { "metadata[fulfillment]": status });
      res.writeHead(r.status, { "Content-Type": "application/json" }); return res.end(JSON.stringify(r.json));
    }
    if (req.url === "/orders" || req.url === "/") {
      const rows = (await orders()).map((o) => `<tr><td>${o.id}</td><td>${o.item}</td><td>${(o.amount / 100).toFixed(2)} ${o.currency}</td><td>${o.fulfillment}</td></tr>`).join("");
      res.writeHead(200, { "Content-Type": "text/html" }); return res.end(`<h1>Orders</h1><table>${rows}</table>`);
    }
    res.writeHead(404); res.end("not found");
  } catch (e) { res.writeHead(502); res.end("upstream error: " + e.message); }
}).listen(port, "127.0.0.1", () => console.log("shop-demo on http://127.0.0.1:" + port));

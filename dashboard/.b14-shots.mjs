import { chromium } from "@playwright/test";
const S = "/tmp/claude-1000/s/400573468160/scratchpad/b14";
const runs = { plugin: ["221a3db7-85e6-4fcc-9521-e8869f82af77", "claude-code"], sensor: ["de6e42bd-4aba-40fa-a176-d36e617fc8d3", "live-cfb49984"] };
const b = await chromium.launch();
try {
for (const theme of ["neon-dark", "clean-light"]) {
  const c = await b.newContext({ baseURL: "http://localhost:4700", viewport: { width: 1500, height: 950 } });
  await c.addInitScript((t) => localStorage.setItem("flightdeck-theme", t), theme);
  const p = await c.newPage();
  p.setDefaultTimeout(20000);
  for (const [name, [sid, flavor]] of Object.entries(runs)) {
    const from = new Date(Date.now() - 86400e3).toISOString();
    await p.goto(`/events?from=${from}&to=${new Date().toISOString()}&flavor=${flavor}&run=${sid}`);
    await p.getByTestId("mcp-servers-panel-toggle").click();
    const row = p.locator('[data-testid^="mcp-server-address-"]').first();
    await row.waitFor();
    const decision = p.locator('[data-testid^="mcp-server-decision-"]:not([data-testid$="-skeleton"])').first();
    await decision.waitFor();
    console.log(theme, name, "|", await row.innerText(), "|", await decision.innerText());
    await p.screenshot({ path: `${S}/${name}-${theme}.png` });
  }
  await p.goto("/policies?policy=mcp");
  await p.getByTestId("mcp-policy-entries-add-global").click();
  await p.getByTestId("mcp-policy-entry-url").fill('npx mcp-remote https://h.example/mcp --header "Authorization: Bearer planted-x"');
  await p.getByTestId("mcp-policy-entry-name").fill("remote");
  await p.getByTestId("mcp-policy-entry-resolve-address").waitFor();
  await p.screenshot({ path: `${S}/dialog-${theme}.png` });
  await c.close();
}
} finally { await b.close(); }

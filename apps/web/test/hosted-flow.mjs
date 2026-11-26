// Invoked only by the opt-in signed-issuer, real-stack Go lifecycle test.
import assert from "node:assert/strict";
import { join } from "node:path";
import { createServer } from "vite";
import { chromium, expect } from "@playwright/test";

const port=Number(process.env.R2A_WEB_PORT);
const base=`http://127.0.0.1:${port}`;
const vite=await createServer({root:new URL("../",import.meta.url).pathname,configFile:new URL("../vite.config.ts",import.meta.url).pathname,server:{host:"127.0.0.1",port,strictPort:true}});
let browser;
try {
  await vite.listen();
  browser=await chromium.launch({headless:true});
  const first=await browser.newContext({acceptDownloads:true});
  const page=await first.newPage();
  await page.goto(base);
  await page.getByRole("link",{name:"Sign in"}).click();
  await page.getByText("Signed in as developer-a").waitFor();
  await page.locator("#project-name").fill("Browser navigation check");
  await page.getByRole("button",{name:"Create project"}).click();
  const createdOption=page.getByRole("option",{name:"Browser navigation check · owner"});
  await createdOption.waitFor({state:"attached"});
  await expect(page.locator("#hosted-project")).toHaveValue(await createdOption.getAttribute("value"));
  await page.locator("#hosted-project").selectOption(process.env.R2A_PROJECT_A);
  await page.locator("section.history button").filter({hasText:process.env.R2A_EVALUATION_A.slice(0,8)}).click();
  await page.getByTestId("evaluator-quality").waitFor();
  assert.equal(await page.getByTestId("benchmark-status").textContent(),"completed");
  for(const [name,file] of [["Download verifiable scorecard","evaluation.json"],["Download trial","trial.json"]]) {
    const pending=page.waitForEvent("download");
    await page.getByRole("button",{name}).click();
    const download=await pending;
    await download.saveAs(join(process.env.R2A_BROWSER_ARTIFACT_DIR,file));
  }
  await page.getByRole("button",{name:"Log out"}).click();
  await page.getByRole("link",{name:"Sign in"}).waitFor();
  assert.equal((await page.request.get(`${base}/api/v2/evaluations/${process.env.R2A_EVALUATION_A}`,{headers:{"X-AgentProof-Project":process.env.R2A_PROJECT_A}})).status(),401);
  await first.close();

  const second=await browser.newContext();
  const other=await second.newPage();
  assert.equal((await other.request.get(`${process.env.R2A_ISSUER}/identity/b`)).status(),204);
  await other.goto(base);
  await other.getByRole("link",{name:"Sign in"}).click();
  await other.getByText("Signed in as developer-b").waitFor();
  await other.locator("#hosted-project").selectOption(process.env.R2A_PROJECT_B);
  await other.locator("section.history button").filter({hasText:process.env.R2A_EVALUATION_B.slice(0,8)}).click();
  await other.getByTestId("benchmark-status").waitFor();
  for(const path of [`/api/v2/evaluations/${process.env.R2A_EVALUATION_A}`,`/api/v2/evaluations/${process.env.R2A_EVALUATION_A}/export`,`/api/v2/trials/${process.env.R2A_TRIAL_A}/export`]) {
    const reply=await other.request.get(base+path,{headers:{"X-AgentProof-Project":process.env.R2A_PROJECT_B}});
    assert.equal(reply.status(),404,path);
  }
  await second.close();
  process.stdout.write("hosted browser login, result, download, logout, and cross-project checks passed\n");
} finally {
  await browser?.close();
  await vite.close();
}

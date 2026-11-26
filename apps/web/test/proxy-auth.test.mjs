import assert from "node:assert/strict";
import http from "node:http";
import { once } from "node:events";
import { test } from "node:test";
import { createServer } from "vite";

test("Vite API proxy adds the local bearer token without exposing it to the browser", async () => {
  const token = "ephemeral-proxy-test-token-0123456789abcdef";
  let receivedAuthorization;
  const upstream = http.createServer((request, response) => {
    receivedAuthorization = request.headers.authorization;
    response.writeHead(204).end();
  });
  upstream.listen(0, "127.0.0.1");
  await once(upstream, "listening");

  const priorToken = process.env.AGENTPROOF_API_TOKEN;
  const priorTarget = process.env.API_PROXY_TARGET;
  process.env.AGENTPROOF_API_TOKEN = token;
  process.env.API_PROXY_TARGET = `http://127.0.0.1:${upstream.address().port}`;
  let vite;
  try {
    vite = await createServer({
      configFile: new URL("../vite.config.ts", import.meta.url).pathname,
      server: { host: "127.0.0.1", port: 0 },
    });
    await vite.listen();
    const address = vite.httpServer.address();
    const response = await fetch(`http://127.0.0.1:${address.port}/api/v2/datasets`);
    assert.equal(response.status, 204);
    assert.equal(receivedAuthorization, `Bearer ${token}`);
    assert.equal(response.headers.get("authorization"), null);

    const forged = await fetch(`http://127.0.0.1:${address.port}/api/v2/datasets`, {
      headers: { Authorization: "Bearer browser-supplied-token" },
    });
    assert.equal(forged.status, 204);
    assert.equal(receivedAuthorization, `Bearer ${token}`);
    assert.equal(forged.headers.get("authorization"), null);
  } finally {
    await vite?.close();
    await new Promise((resolve) => upstream.close(resolve));
    if (priorToken === undefined) delete process.env.AGENTPROOF_API_TOKEN;
    else process.env.AGENTPROOF_API_TOKEN = priorToken;
    if (priorTarget === undefined) delete process.env.API_PROXY_TARGET;
    else process.env.API_PROXY_TARGET = priorTarget;
  }
});

test("hosted proxy forwards browser cookies without adding the local control token", async () => {
  const seen=[];
  const upstream=http.createServer((request,response)=>{
    seen.push({path:request.url,authorization:request.headers.authorization,cookie:request.headers.cookie});
    response.writeHead(204).end();
  });
  upstream.listen(0,"127.0.0.1"); await once(upstream,"listening");
  const prior={mode:process.env.AGENTPROOF_AUTH_MODE,token:process.env.AGENTPROOF_API_TOKEN,target:process.env.API_PROXY_TARGET};
  process.env.AGENTPROOF_AUTH_MODE="oidc";
  process.env.AGENTPROOF_API_TOKEN="local-control-token-must-not-be-forwarded";
  process.env.API_PROXY_TARGET=`http://127.0.0.1:${upstream.address().port}`;
  let vite;
  try {
    vite=await createServer({configFile:new URL("../vite.config.ts",import.meta.url).pathname,server:{host:"127.0.0.1",port:0}});
    await vite.listen(); const base=`http://127.0.0.1:${vite.httpServer.address().port}`;
    for(const path of ["/auth/session","/api/v2/projects"]){
      const result=await fetch(base+path,{headers:{Cookie:"agentproof_session=synthetic"}});
      assert.equal(result.status,204);
    }
    assert.deepEqual(seen.map(item=>item.path),["/auth/session","/api/v2/projects"]);
    assert.ok(seen.every(item=>item.authorization===undefined && item.cookie==="agentproof_session=synthetic"));
  } finally {
    await vite?.close(); await new Promise(resolve=>upstream.close(resolve));
    for(const [key,value] of Object.entries(prior)) {
      const env={mode:"AGENTPROOF_AUTH_MODE",token:"AGENTPROOF_API_TOKEN",target:"API_PROXY_TARGET"}[key];
      if(value===undefined) delete process.env[env]; else process.env[env]=value;
    }
  }
});

// Start a disposable chain and write configuration for a separately started Vault.
import {spawn, execFileSync} from "node:child_process";
import {mkdirSync, writeFileSync} from "node:fs";
import {fileURLToPath} from "node:url";
import {setTimeout} from "node:timers/promises";

const cwd=fileURLToPath(new URL(".",import.meta.url));
const port=process.env.MEMO_LOCAL_CHAIN_PORT || "18545";
const rpc="http://127.0.0.1:"+port;
const child=spawn(process.execPath,["node_modules/hardhat/internal/cli/cli.js","node","--hostname","127.0.0.1","--port",port],
 {cwd,stdio:["ignore","ignore","inherit"]});
let stopping=false;
function stop(){stopping=true; child.kill("SIGTERM");}
process.on("SIGINT",stop);
process.on("SIGTERM",stop);
child.on("exit",code=>{process.exitCode=stopping?0:(code||1);});
try{
 let ready=false;
 for(let attempt=0;attempt<100;attempt++){
  if(child.exitCode!==null)throw Error("Local chain exited");
  try{
   const response=await fetch(rpc,{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({jsonrpc:"2.0",id:1,method:"eth_chainId",params:[]})});
   ready=(await response.json()).result==="0x7a69";
  }catch{}
  if(ready)break;
  await setTimeout(100);
 }
 if(!ready)throw Error("Local chain did not start");
 const fixture=JSON.parse(execFileSync(process.execPath,["test/local-fixture.mjs",rpc],{cwd,encoding:"utf8"}));
 const values={
  MEMO_VAULT_PAYMENT_MODE:"contract",
  MEMO_VAULT_CONTRACT_RPC_URL:rpc,
  MEMO_VAULT_CONTRACT_CHAIN_ID:"31337",
  MEMO_VAULT_CONTRACT_CONFIRMATIONS:"1",
  MEMO_VAULT_PAYMENT_CONTRACT:fixture.pack,
  MEMO_VAULT_REGISTRATION_CONTRACT:fixture.registration,
  MEMO_VAULT_ORDER_SIGNER_KEY:fixture.signerKey,
  MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT:"1",
  MEMO_VAULT_PAID_MCP_OPERATIONS:"build_context,read_memory_pack",
  MEMO_VAULT_PRICING_MODE:"per_call",
  MEMO_VAULT_MCP_PRICE_PER_CALL:"0.0001",
  MEMO_VAULT_BILLING_CURRENCY:"USDT",
  MEMO_VAULT_PAYMENT_SANDBOX:"0",
  MEMO_VAULT_ENABLE_B402:"0",
 };
 mkdirSync(cwd+"artifacts",{recursive:true});
 writeFileSync(cwd+"artifacts/local.env",Object.entries(values).map(([k,v])=>`export ${k}='${v}'`).join("\n")+"\n",{mode:0o600});
 console.log("本地链已启动。另一个终端加载 contracts/artifacts/local.env 后启动 Vault。");
 console.log("测试钱包 "+fixture.payer+"；配置随本地链重建而更新。");
 console.log("此链只监听本机。Ctrl+C 结束后链上状态清空。");
}catch(error){console.error(error.message); stop();process.exitCode=1;}

import fs from "node:fs";
import solc from "solc";
import {JsonRpcProvider, ContractFactory, HDNodeWallet} from "ethers";
const provider = new JsonRpcProvider(process.argv[2]);
const payer = await provider.getSigner(0);
const treasury = await provider.getSigner(2);
const signer = await provider.getSigner(3);
const paths = ["src/MemoVaultPayment.sol","src/MemoVaultRegistration.sol","test/Fixtures.sol"];
const input = {language:"Solidity", sources:Object.fromEntries(paths.map(p=>[p,{content:fs.readFileSync(p,"utf8")}])),
 settings:{evmVersion:"paris",optimizer:{enabled:true,runs:200},outputSelection:{"*":{"*":["abi","evm.bytecode.object"]}}}};
const out=JSON.parse(solc.compile(JSON.stringify(input),{import:p=>({contents:fs.readFileSync(p.startsWith("@")?"node_modules/"+p:p,"utf8")})}));
if(out.errors?.some(e=>e.severity==="error"))throw Error(JSON.stringify(out.errors));
async function deploy(path,name,args=[]){
 const a=out.contracts[path][name];
 return (await new ContractFactory(a.abi,a.evm.bytecode.object,payer).deploy(...args)).waitForDeployment();
}
const token=await deploy(paths[2],"TestToken"), identity=await deploy(paths[2],"TestIdentity");
await (await token.mint(payer.address,10n**20n)).wait();
await (await identity.setHolder(payer.address,true)).wait();
const args=[token.target,identity.target,treasury.address,signer.address,10n**14n];
const pack=await deploy(paths[0],"MemoVaultPayment",args), registration=await deploy(paths[1],"MemoVaultRegistration",args);
console.log(JSON.stringify({payer:payer.address,treasury:treasury.address,signer:signer.address,
 signerKey:HDNodeWallet.fromPhrase("test test test test test test test test test test test junk",undefined,"m/44'/60'/0'/0/3").privateKey, token:token.target,identity:identity.target,pack:pack.target,registration:registration.target}));
provider.destroy();

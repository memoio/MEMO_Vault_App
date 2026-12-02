import {JsonRpcProvider,Contract} from "ethers";
let input="";
for await (const chunk of process.stdin) input+=chunk;
const {rpc,quote,decline,balanceOf}=JSON.parse(input);
const provider=new JsonRpcProvider(rpc);
const payer=await provider.getSigner(0);
const token=new Contract(quote.token,["function approve(address,uint256) returns(bool)"],payer);
if(balanceOf){
 const balance=new Contract(quote.token,["function balanceOf(address) view returns(uint256)"],provider);
 console.log(JSON.stringify({balance:(await balance.balanceOf(balanceOf)).toString()}));
}
else if(decline === true){console.log(JSON.stringify({declined:true}));}
else{
 await(await token.approve(quote.contract,quote.amount)).wait();
 if (decline === "payment") console.log(JSON.stringify({declined:true}));
 else {
  const receipt=await(await payer.sendTransaction(quote.transaction)).wait();
  console.log(JSON.stringify({txHash:receipt.hash}));
 }
}
provider.destroy();

import { JsonRpcProvider, Wallet, Interface, Contract, randomBytes, hexlify, getAddress, verifyMessage } from "ethers";
import { verifyReceipt } from "./verify-receipt.mjs";
let input = "";
for await (const chunk of process.stdin) input += chunk;
let provider;
try {
  const args = JSON.parse(input);
  let result;
  if (args.action === "verifyMessage") {
    const address = verifyMessage(String(args.message ?? ""), String(args.signature ?? ""));
    result = { address };
  } else {
    provider = new JsonRpcProvider(args.rpc);
    if (BigInt(await provider.send("eth_chainId", [])) !== BigInt(args.chainId)) throw Error("Wrong chain");
    if (args.action === "quote") {
    const name = args.kind === "pack" ? "MemoVaultPayment" : "MemoVaultRegistration";
    const abi = new Interface([
      "function fee() view returns(uint256)", "function token() view returns(address)",
      "function orderSigner() view returns(address)",
      `function ${args.kind === "pack" ? "pay" : "register"}((bytes32 orderId,address payer,uint256 amount,uint256 deadline),bytes)`,
    ]);
    async function read(fn) {
      const raw = await provider.call({to: args.contract, data: abi.encodeFunctionData(fn)});
      return abi.decodeFunctionResult(fn, raw)[0];
    }
    const wallet = new Wallet(args.key);
    if (getAddress(await read("orderSigner")) !== wallet.address) throw Error("Order signer mismatch");
    const amount = (await read("fee")).toString();
    const token = await read("token");
    const order = {orderId: args.previous?.orderId ?? hexlify(randomBytes(32)), payer: getAddress(args.payer), amount,
      deadline: Math.floor(Date.now()/1000) + 300};
    const types = {Order: [{name:"orderId",type:"bytes32"},{name:"payer",type:"address"},
      {name:"amount",type:"uint256"},{name:"deadline",type:"uint256"}]};
    const signature = await wallet.signTypedData({name, version:"1", chainId:args.chainId,
      verifyingContract:args.contract}, types, order);
    const method = args.kind === "pack" ? "pay" : "register";
    result = {kind:args.kind, mode:"memo_contract", chainId:args.chainId, contract:args.contract,
      token, amount, payer:order.payer, orderId:order.orderId, order, signature,
      confirmations:args.confirmations,
      transaction:{to:args.contract, data:abi.encodeFunctionData(method,[order,signature]), value:"0"},
      approval:{spender:args.contract, amount, token},
      instructions:"Confirm the exact token approval and contract payment in your wallet. Stop if declined."};
  } else if (args.action === "inspect") {
    const contract = new Contract(args.contract, [
      "function token() view returns(address)", "function fee() view returns(uint256)"
    ], provider);
    result = {token: await contract.token(), amount: (await contract.fee()).toString()};
  } else if (args.action === "verify") {
    result = await verifyReceipt(provider, args.txHash, args.expected);
  } else throw Error("Unknown action");
  }
  process.stdout.write(JSON.stringify(result));
} catch (error) {
  process.stderr.write(error.message + "\n");
  process.exitCode = 1;
}

finally { provider?.destroy(); }

import { Interface, getAddress, isHexString } from "ethers";

const events = new Map([
  ["pack", "PaymentCompleted"],
  ["registration", "RegistrationPaid"],
]);

// expected comes from the saved server-side invoice and trusted chain configuration.
// Return a stable event key for the caller to persist atomically with fulfillment.
export async function verifyReceipt(provider, txHash, expected) {
  const name = events.get(expected.kind);
  if (!name || !isHexString(txHash, 32) || !isHexString(expected.orderId, 32)
      || !Number.isSafeInteger(expected.confirmations) || expected.confirmations < 1) {
    throw new Error("Invalid verification parameters");
  }
  const chainId = BigInt(await provider.send("eth_chainId", []));
  if (chainId !== BigInt(expected.chainId)) throw new Error("Wrong chain");
  const receipt = await provider.getTransactionReceipt(txHash);
  if (!receipt || receipt.status !== 1 || receipt.hash.toLowerCase() !== txHash.toLowerCase()) {
    throw new Error("Successful receipt unavailable");
  }
  const head = BigInt(await provider.send("eth_blockNumber", []));
  if (head - BigInt(receipt.blockNumber) + 1n < BigInt(expected.confirmations)) {
    throw new Error("Awaiting confirmations");
  }
  const block = await provider.getBlock(receipt.blockNumber);
  if (!block || block.hash !== receipt.blockHash) throw new Error("Receipt block changed");

  const abi = new Interface([
    `event ${name}(bytes32 indexed orderId,address indexed payer,address token,uint256 amount)`,
  ]);
  const emitter = getAddress(expected.contract);
  const topic = abi.getEvent(name).topicHash;
  const matches = receipt.logs.filter(log => {
    if (getAddress(log.address) !== emitter || log.topics[0] !== topic || log.removed) return false;
    const args = abi.decodeEventLog(name, log.data, log.topics);
    return args.orderId === expected.orderId.toLowerCase()
      && args.payer === getAddress(expected.payer) && args.token === getAddress(expected.token)
      && args.amount === BigInt(expected.amount);
  });
  if (matches.length !== 1) throw new Error("Matching payment event unavailable");
  return {chainId: chainId.toString(), transactionHash: receipt.hash, logIndex: matches[0].index,
    blockHash: block.hash, orderId: expected.orderId.toLowerCase()};
}

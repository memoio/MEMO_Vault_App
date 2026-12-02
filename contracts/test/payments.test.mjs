import assert from "node:assert/strict";
import fs from "node:fs";
import { before, test } from "node:test";
import hre from "hardhat";
import solc from "solc";
import { BrowserProvider, ContractFactory, Wallet, hexlify, randomBytes } from "ethers";
import { verifyReceipt } from "../verify-receipt.mjs";

const price = 10n ** 14n;
const provider = new BrowserProvider(hre.network.provider, undefined, {cacheTimeout: -1});
provider.pollingInterval = 10;
const signer = Wallet.createRandom();
const sources = ["src/MemoVaultPayment.sol", "src/MemoVaultRegistration.sol", "test/Fixtures.sol"];
const types = {Order: [
  {name: "orderId", type: "bytes32"}, {name: "payer", type: "address"},
  {name: "amount", type: "uint256"}, {name: "deadline", type: "uint256"},
]};
let artifacts, payer, other, treasury, token, identity, pack, registration;
async function deploy(file, name, ...args) {
  const artifact = artifacts[file][name];
  const factory = new ContractFactory(artifact.abi, artifact.evm.bytecode.object, payer);
  return (await factory.deploy(...args)).waitForDeployment();
}
async function mine(pending) { return (await pending).wait(); }
before(async () => {
  const read = path => fs.readFileSync(new URL("../" + path, import.meta.url), "utf8");
  const input = {language: "Solidity",
    sources: Object.fromEntries(sources.map(path => [path, {content: read(path)}])),
    settings: {optimizer: {enabled: true, runs: 200}, evmVersion: "paris",
      outputSelection: {"*": {"*": ["abi", "evm.bytecode"]}}}};
  const compiled = JSON.parse(solc.compile(JSON.stringify(input), {import: path => ({
    contents: read(path.startsWith("@") ? "node_modules/" + path : path),
  })}));
  assert.deepEqual(compiled.errors?.filter(err => err.severity === "error") ?? [], []);
  artifacts = compiled.contracts;
  [payer, other, treasury] = await Promise.all([0,1,2].map(i => provider.getSigner(i)));
  token = await deploy(sources[2], "TestToken");
  identity = await deploy(sources[2], "TestIdentity");
  const params = [token.target, identity.target, treasury.address, signer.address, price];
  pack = await deploy(sources[0], "MemoVaultPayment", ...params);
  registration = await deploy(sources[1], "MemoVaultRegistration", ...params);
});
async function invoice(contract, overrides = {}, domainChanges = {}, issuer = signer) {
  const order = {orderId: hexlify(randomBytes(32)), payer: payer.address, amount: price,
    deadline: (await provider.getBlock("latest")).timestamp + 300, ...overrides};
  const domain = {name: contract === pack ? "MemoVaultPayment" : "MemoVaultRegistration",
    version: "1", chainId: 31337, verifyingContract: contract.target, ...domainChanges};
  return [order, await issuer.signTypedData(domain, types, order)];
}
for (const kind of ["pack", "registration"]) {
  test(kind + " validates orders, collects exact fee, and verifies the local receipt", async () => {
    const isPack = kind === "pack";
    const contract = isPack ? pack : registration;
    const method = isPack ? "pay" : "register";
    async function reject(args, caller = payer) {
      const before = await token.balanceOf(treasury.address);
      await assert.rejects(() => mine(contract.connect(caller)[method](...args, {gasLimit: 500000})));
      assert.equal(await token.balanceOf(treasury.address), before);
      assert.equal(await contract.paid(args[0].orderId), false);
      if (!isPack) assert.equal(await registration.registered(payer.address), false);
    }
    await mine(identity.setHolder(payer.address, false));
    const args = await invoice(contract);
    await reject(args);
    await mine(identity.setHolder(payer.address, true));
    await reject(args, other);
    await reject(await invoice(contract, {deadline: 1}));
    await reject(await invoice(contract, {amount: price + 1n}));
    await reject(await invoice(contract, {}, {chainId: 56}));
    await reject(await invoice(contract, {}, {verifyingContract: isPack ? registration.target : pack.target}));
    await reject(await invoice(contract, {}, {}, Wallet.createRandom()));
    await reject([{...args[0], orderId: hexlify(randomBytes(32))}, args[1]]);
    await reject(args); // no allowance
    await mine(token.approve(contract.target, price));
    await reject(args); // insufficient funds
    await mine(token.mint(payer.address, price));
    const before = await token.balanceOf(treasury.address);
    const receipt = await mine(contract[method](...args));
    assert.equal(await token.balanceOf(treasury.address), before + price);
    assert.equal(await token.balanceOf(payer.address), 0n);
    assert.equal(await contract.paid(args[0].orderId), true);
    const expected = {kind, chainId: 31337, contract: contract.target, payer: payer.address,
      orderId: args[0].orderId, token: token.target, amount: price, confirmations: 1};
    const proof = await verifyReceipt(provider, receipt.hash, expected);
    assert.equal(proof.orderId, args[0].orderId);
    assert.equal(proof.transactionHash, receipt.hash);
    for (const changed of [{kind: isPack ? "registration" : "pack"}, {contract: token.target},
      {chainId: 56}, {payer: other.address}, {amount: 1}, {token: identity.target},
      {orderId: hexlify(randomBytes(32))}, {confirmations: 2}]) {
      await assert.rejects(() => verifyReceipt(provider, receipt.hash, {...expected, ...changed}));
    }
    await mine(token.mint(payer.address, price));
    // A plain USDT transfer to the recipient has no MEMO order event.
    await mine(token.mint(other.address, price));
    const transfer = await mine(token.connect(other).transfer(treasury.address, price));
    await assert.rejects(() => verifyReceipt(provider, transfer.hash, expected));
    await mine(token.approve(contract.target, price));
    const beforeSecond = await token.balanceOf(treasury.address);
    assert.equal((await verifyReceipt(provider, receipt.hash, {...expected, confirmations: 2})).logIndex,
      proof.logIndex);
    const payerBeforeReplay = await token.balanceOf(payer.address);
    await assert.rejects(() => mine(contract[method](...args, {gasLimit: 500000})));
    assert.equal(await token.balanceOf(treasury.address), beforeSecond);
    assert.equal(await token.balanceOf(payer.address), payerBeforeReplay);
    const second = await invoice(contract);
    if (isPack) {
      await mine(contract.pay(...second));
      assert.equal(await token.balanceOf(treasury.address), beforeSecond + price);
    } else {
      await assert.rejects(() => mine(registration.register(...second, {gasLimit: 500000})));
      assert.equal(await registration.registered(payer.address), true);
      assert.equal(await registration.paid(second[0].orderId), false);
      assert.equal(await token.balanceOf(treasury.address), beforeSecond);
    }
  });
}

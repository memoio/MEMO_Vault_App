const { subtask } = require("hardhat/config");
const {
  TASK_COMPILE_SOLIDITY_GET_SOLC_BUILD,
} = require("hardhat/builtin-tasks/task-names");

// Compile with the exact solc package pinned by package-lock.json.
subtask(TASK_COMPILE_SOLIDITY_GET_SOLC_BUILD).setAction(
  async ({ solcVersion }, _environment, runSuper) => {
    if (solcVersion !== "0.8.28") {
      return runSuper();
    }
    const solc = require("solc");
    const longVersion = solc.version();
    if (!longVersion.startsWith("0.8.28+commit.7893614a.")) {
      throw new Error("Unexpected solc build. Install dependencies using npm ci.");
    }
    return {
      compilerPath: require.resolve("solc/soljson.js"),
      isSolcJs: true,
      version: solcVersion,
      longVersion,
    };
  }
);

module.exports = {
  solidity: {
    version: "0.8.28",
    settings: {
      optimizer: { enabled: true, runs: 200 },
      evmVersion: "paris",
      viaIR: false,
    },
  },
  paths: {
    sources: "./src",
    tests: "./test",
    cache: "./cache",
    artifacts: "./artifacts",
  },
  networks: {
    hardhat: { chainId: 31337 },
  },
};

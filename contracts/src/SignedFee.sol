// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

interface IAgentID {
    function balanceOf(address holder) external view returns (uint256);
}

/// @dev Designed for the configured, exact-transfer BSC USDT token.
abstract contract SignedFee is EIP712 {
    using SafeERC20 for IERC20;
    struct Order {
        bytes32 orderId;
        address payer;
        uint256 amount;
        uint256 deadline;
    }

    bytes32 private constant ORDER_TYPEHASH =
        keccak256("Order(bytes32 orderId,address payer,uint256 amount,uint256 deadline)");
    IERC20 public immutable token;
    IAgentID public immutable agentID;
    address public immutable treasury;
    address public immutable orderSigner;
    uint256 public immutable fee;
    mapping(bytes32 => bool) public paid;

    error InvalidConfiguration();
    error InvalidOrder();
    error Expired();
    error AlreadyPaid();
    error InvalidSignature();
    error MissingAgentID();

    constructor(string memory domain, address asset, address identity, address recipient,
                address signer, uint256 price) EIP712(domain, "1") {
        if (asset.code.length == 0 || identity.code.length == 0 || recipient == address(0)
            || signer == address(0) || price == 0) revert InvalidConfiguration();
        token = IERC20(asset);
        agentID = IAgentID(identity);
        treasury = recipient;
        orderSigner = signer;
        fee = price;
    }

    function _collect(Order calldata order, bytes calldata signature) internal {
        if (order.orderId == bytes32(0) || order.payer != msg.sender || order.amount != fee
            || msg.sender == treasury) revert InvalidOrder();
        if (block.timestamp > order.deadline) revert Expired();
        if (paid[order.orderId]) revert AlreadyPaid();
        bytes32 digest = _hashTypedDataV4(keccak256(abi.encode(
            ORDER_TYPEHASH, order.orderId, order.payer, order.amount, order.deadline
        )));
        if (ECDSA.recover(digest, signature) != orderSigner) revert InvalidSignature();
        if (agentID.balanceOf(msg.sender) == 0) revert MissingAgentID();
        paid[order.orderId] = true;
        token.safeTransferFrom(msg.sender, treasury, fee);
    }
}

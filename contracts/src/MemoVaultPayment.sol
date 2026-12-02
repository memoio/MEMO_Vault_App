// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {SignedFee} from "./SignedFee.sol";

contract MemoVaultPayment is SignedFee {
    event PaymentCompleted(bytes32 indexed orderId, address indexed payer, address token, uint256 amount);

    constructor(address asset, address identity, address recipient, address signer, uint256 price)
        SignedFee("MemoVaultPayment", asset, identity, recipient, signer, price) {}

    function pay(Order calldata order, bytes calldata signature) external {
        _collect(order, signature);
        emit PaymentCompleted(order.orderId, msg.sender, address(token), fee);
    }
}

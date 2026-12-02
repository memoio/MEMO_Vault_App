// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {SignedFee} from "./SignedFee.sol";

contract MemoVaultRegistration is SignedFee {
    mapping(address => bool) public registered;
    error AlreadyRegistered();
    event RegistrationPaid(bytes32 indexed orderId, address indexed payer, address token, uint256 amount);

    constructor(address asset, address identity, address recipient, address signer, uint256 price)
        SignedFee("MemoVaultRegistration", asset, identity, recipient, signer, price) {}

    function register(Order calldata order, bytes calldata signature) external {
        if (registered[msg.sender]) revert AlreadyRegistered();
        registered[msg.sender] = true;
        _collect(order, signature);
        emit RegistrationPaid(order.orderId, msg.sender, address(token), fee);
    }
}

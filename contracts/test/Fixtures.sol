// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract TestToken is ERC20 {
    constructor() ERC20("Local USDT", "USDT") {}
    function mint(address to, uint256 value) external { _mint(to, value); }
}

contract TestIdentity {
    mapping(address => uint256) public balanceOf;
    function setHolder(address who, bool holds) external { balanceOf[who] = holds ? 1 : 0; }
}

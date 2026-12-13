// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

interface IFlashLoanRecipient {
    function receiveFlashLoan(
        IERC20[] memory tokens,
        uint256[] memory amounts,
        uint256[] memory feeAmounts,
        bytes memory userData
    ) external;
}

interface IBalancerVault {
    function flashLoan(
        IFlashLoanRecipient recipient,
        IERC20[] memory tokens,
        uint256[] memory amounts,
        bytes memory userData
    ) external;
}

interface IUniswapV2Router {
    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 amountOutMin,
        address[] calldata path,
        address to,
        uint256 deadline
    ) external returns (uint256[] memory amounts);
}

/// @title FlashArb
/// @notice Owner-only, atomic two-leg arbitrage funded by a Balancer V2 flash
/// loan: borrow `loanToken`, buy `midToken` on one V2-style router, sell it on
/// another, repay, and revert the whole transaction unless the balance delta
/// covers the fee plus `minProfit`. Holds no funds between transactions.
contract FlashArb is IFlashLoanRecipient {
    using SafeERC20 for IERC20;

    struct Params {
        address loanToken;
        address midToken;
        uint256 amount;
        address buyRouter; // loanToken -> midToken
        uint256 buyMinOut;
        address sellRouter; // midToken -> loanToken
        uint256 sellMinOut;
        uint256 minProfit; // in loanToken units, after the flash-loan fee
        uint256 deadline;
    }

    error NotOwner();
    error NotVault();
    error UnexpectedLoan();
    error Busy();
    error NotProfitable(uint256 afterBal, uint256 required);

    event Arbitrage(address indexed loanToken, uint256 amount, uint256 fee, uint256 profit);

    IBalancerVault public immutable vault;
    address public immutable owner;

    /// keccak256 of the userData this contract handed the Vault; zero when idle.
    /// A callback whose userData doesn't hash to this was not started by us.
    bytes32 private _pending;

    constructor(address vault_) {
        vault = IBalancerVault(vault_);
        owner = msg.sender;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    /// @return profit loanToken swept to the owner
    function execute(Params calldata p) external onlyOwner returns (uint256 profit) {
        if (_pending != bytes32(0)) revert Busy();

        bytes memory data = abi.encode(p);
        _pending = keccak256(data);

        IERC20[] memory tokens = new IERC20[](1);
        tokens[0] = IERC20(p.loanToken);
        uint256[] memory amounts = new uint256[](1);
        amounts[0] = p.amount;

        uint256 pre = IERC20(p.loanToken).balanceOf(address(this));
        vault.flashLoan(this, tokens, amounts, data);
        _pending = bytes32(0);

        profit = IERC20(p.loanToken).balanceOf(address(this)) - pre;
        if (profit > 0) IERC20(p.loanToken).safeTransfer(owner, profit);
    }

    function receiveFlashLoan(
        IERC20[] memory tokens,
        uint256[] memory amounts,
        uint256[] memory feeAmounts,
        bytes memory userData
    ) external override {
        if (msg.sender != address(vault)) revert NotVault();
        bytes32 expected = _pending;
        if (expected == bytes32(0) || keccak256(userData) != expected) revert UnexpectedLoan();
        _pending = bytes32(0); // single use

        Params memory p = abi.decode(userData, (Params));
        if (tokens.length != 1 || address(tokens[0]) != p.loanToken || amounts[0] != p.amount) {
            revert UnexpectedLoan();
        }
        uint256 fee = feeAmounts[0]; // read at runtime; Balancer governance can change it

        IERC20 loan = IERC20(p.loanToken);
        uint256 before = loan.balanceOf(address(this)); // includes the loan

        uint256 midOut = _swap(p.buyRouter, p.loanToken, p.midToken, p.amount, p.buyMinOut, p.deadline);
        _swap(p.sellRouter, p.midToken, p.loanToken, midOut, p.sellMinOut, p.deadline);

        uint256 profit = _checkProfit(before, loan.balanceOf(address(this)), fee, p.minProfit);

        loan.safeTransfer(address(vault), p.amount + fee);
        emit Arbitrage(p.loanToken, p.amount, fee, profit);
    }

    /// @notice Recover tokens sent here by mistake. The contract should be empty
    /// between transactions, so anything here is stray.
    function rescue(address token, address to, uint256 amount) external onlyOwner {
        IERC20(token).safeTransfer(to, amount);
    }

    /// @notice Profit policy: decides whether the arb is worth landing.
    /// @param before    loanToken balance at the start of the callback (includes the loan)
    /// @param afterBal  loanToken balance after both swaps
    /// @param fee       flash-loan fee owed on top of the principal
    /// @param minProfit floor the caller demands, in loanToken units
    /// @return profit   loanToken left over once principal and fee are repaid
    /// Must revert with NotProfitable(afterBal, required) when the floor isn't met,
    /// including on a loss, where plain subtraction would Panic instead.
    /// Virtual only so tests can supply a stand-in; never deploy a subclass.
    function _checkProfit(uint256 before, uint256 afterBal, uint256 fee, uint256 minProfit)
        internal
        pure
        virtual
        returns (uint256 profit)
    {
        // Compare before subtracting: a loss must revert as NotProfitable, not
        // as an underflow Panic. The sum only overflows on a floor no trade
        // could meet, and then the checked add reverts anyway.
        uint256 required = before + fee + minProfit;
        if (afterBal < required) revert NotProfitable(afterBal, required);
        profit = afterBal - before - fee;
    }

    function _swap(address router, address tokenIn, address tokenOut, uint256 amountIn, uint256 minOut, uint256 deadline)
        private
        returns (uint256 out)
    {
        IERC20 inToken = IERC20(tokenIn);
        IERC20 outToken = IERC20(tokenOut);
        address[] memory path = new address[](2);
        path[0] = tokenIn;
        path[1] = tokenOut;

        uint256 outBefore = outToken.balanceOf(address(this));
        inToken.forceApprove(router, amountIn); // exact amount; USDT-safe
        IUniswapV2Router(router).swapExactTokensForTokens(amountIn, minOut, path, address(this), deadline);
        inToken.forceApprove(router, 0); // no dangling allowance
        out = outToken.balanceOf(address(this)) - outBefore;
    }
}

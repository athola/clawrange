// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {FlashArb, IBalancerVault, IFlashLoanRecipient, IUniswapV2Router} from "../src/FlashArb.sol";

interface IUniswapV2Factory {
    function getPair(address a, address b) external view returns (address);
}

interface IRouterFactory {
    function factory() external view returns (address);
}

/// Mainnet-fork tests. Skipped when MAINNET_RPC_URL is unset, as in CI, which
/// relies on FlashArbMock.t.sol instead. The two economics tests (NoSpread and
/// ProfitableArb) need the profit policy and fail until _checkProfit is written;
/// `make arb-test` leaves them out.
///
/// Addresses below are checked in setUp (code present, pairs derived from
/// each router's factory) rather than trusted blindly.
contract FlashArbForkTest is Test {
    uint256 internal constant FORK_BLOCK = 19_000_000;

    address internal constant VAULT = 0xBA12222222228d8Ba445958a75a0704d566BF2C8; // Balancer V2
    address internal constant UNI_ROUTER = 0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D; // Uniswap V2
    address internal constant SUSHI_ROUTER = 0xd9e1cE17f2641f24aE83637ab66a2cca9C378B9F; // SushiSwap
    address internal constant WETH = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
    address internal constant USDC = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;

    FlashArb internal arb;
    address internal owner = makeAddr("owner");
    address internal stranger = makeAddr("stranger");

    function setUp() public {
        string memory rpc = vm.envOr("MAINNET_RPC_URL", string(""));
        if (bytes(rpc).length == 0) {
            vm.skip(true);
            return;
        }
        vm.createSelectFork(rpc, FORK_BLOCK);

        address[5] memory mustHaveCode = [VAULT, UNI_ROUTER, SUSHI_ROUTER, WETH, USDC];
        for (uint256 i; i < mustHaveCode.length; ++i) {
            assertGt(mustHaveCode[i].code.length, 0, "expected contract code at pinned address");
        }
        assertTrue(_pair(UNI_ROUTER) != address(0), "no Uniswap WETH/USDC pair");
        assertTrue(_pair(SUSHI_ROUTER) != address(0), "no Sushi WETH/USDC pair");

        vm.prank(owner);
        arb = new FlashArb(VAULT);
    }

    // ---- access control ----------------------------------------------------

    function test_RevertWhen_ExecuteNotOwner() public {
        FlashArb.Params memory p = _params(SUSHI_ROUTER, UNI_ROUTER, 10_000e6, 0);
        vm.prank(stranger);
        vm.expectRevert(FlashArb.NotOwner.selector);
        arb.execute(p);
    }

    function test_RevertWhen_CallbackNotFromVault() public {
        IERC20[] memory tokens = new IERC20[](1);
        uint256[] memory amounts = new uint256[](1);
        uint256[] memory fees = new uint256[](1);
        vm.prank(stranger);
        vm.expectRevert(FlashArb.NotVault.selector);
        arb.receiveFlashLoan(tokens, amounts, fees, "");
    }

    /// Anyone can ask the Vault to flash-loan *to* our contract. The callback
    /// then really does come from the Vault, so it must be rejected by the
    /// pending-params check, not the sender check.
    function test_RevertWhen_LoanNotInitiatedByContract() public {
        IERC20[] memory tokens = new IERC20[](1);
        tokens[0] = IERC20(USDC);
        uint256[] memory amounts = new uint256[](1);
        amounts[0] = 1_000e6;
        bytes memory forged = abi.encode(_params(SUSHI_ROUTER, UNI_ROUTER, 1_000e6, 0));

        vm.prank(stranger);
        vm.expectRevert(FlashArb.UnexpectedLoan.selector);
        IBalancerVault(VAULT).flashLoan(IFlashLoanRecipient(address(arb)), tokens, amounts, forged);
    }

    // ---- economics ---------------------------------------------------------

    function test_RevertWhen_NoSpread() public {
        // Untouched pools: two 0.3% fees make a round trip a loss.
        FlashArb.Params memory p = _params(SUSHI_ROUTER, UNI_ROUTER, 10_000e6, 0);
        vm.prank(owner);
        vm.expectPartialRevert(FlashArb.NotProfitable.selector);
        arb.execute(p);
    }

    function test_ProfitableArb_SweepsProfitToOwner() public {
        _skewSushiWethCheap(300 ether);

        uint256 minProfit = 100e6; // 100 USDC
        FlashArb.Params memory p = _params(SUSHI_ROUTER, UNI_ROUTER, 50_000e6, minProfit);

        uint256 ownerBefore = IERC20(USDC).balanceOf(owner);
        vm.prank(owner);
        uint256 profit = arb.execute(p);

        assertGe(profit, minProfit, "profit below floor");
        assertEq(IERC20(USDC).balanceOf(owner) - ownerBefore, profit, "profit not swept to owner");
        assertEq(IERC20(USDC).balanceOf(address(arb)), 0, "USDC left in contract");
        assertEq(IERC20(WETH).balanceOf(address(arb)), 0, "WETH left in contract");
        assertEq(IERC20(USDC).allowance(address(arb), SUSHI_ROUTER), 0, "dangling approval");
    }

    function test_RevertWhen_LegMinOutNotMet() public {
        _skewSushiWethCheap(300 ether);
        FlashArb.Params memory p = _params(SUSHI_ROUTER, UNI_ROUTER, 50_000e6, 0);
        p.buyMinOut = type(uint256).max;
        vm.prank(owner);
        vm.expectRevert(bytes("UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT"));
        arb.execute(p);
    }

    /// The skew makes the trade profitable, so only the deadline can stop it.
    function test_RevertWhen_DeadlinePassed() public {
        _skewSushiWethCheap(300 ether);
        FlashArb.Params memory p = _params(SUSHI_ROUTER, UNI_ROUTER, 10_000e6, 0);
        p.deadline = block.timestamp - 1;
        vm.prank(owner);
        vm.expectRevert(bytes("UniswapV2Router: EXPIRED"));
        arb.execute(p);
    }

    // ---- owner rescue ------------------------------------------------------

    function test_RescueOnlyOwner() public {
        deal(USDC, address(arb), 5e6);
        vm.prank(stranger);
        vm.expectRevert(FlashArb.NotOwner.selector);
        arb.rescue(USDC, stranger, 5e6);

        vm.prank(owner);
        arb.rescue(USDC, owner, 5e6);
        assertEq(IERC20(USDC).balanceOf(owner), 5e6);
    }

    // ---- helpers -----------------------------------------------------------

    function _params(address buyRouter, address sellRouter, uint256 amount, uint256 minProfit)
        internal
        view
        returns (FlashArb.Params memory)
    {
        return FlashArb.Params({
            loanToken: USDC,
            midToken: WETH,
            amount: amount,
            buyRouter: buyRouter,
            buyMinOut: 0,
            sellRouter: sellRouter,
            sellMinOut: 0,
            minProfit: minProfit,
            deadline: block.timestamp + 60
        });
    }

    function _pair(address router) internal view returns (address) {
        return IUniswapV2Factory(IRouterFactory(router).factory()).getPair(WETH, USDC);
    }

    /// Dump WETH into Sushi's WETH/USDC pool so WETH trades cheap there.
    function _skewSushiWethCheap(uint256 wethIn) internal {
        address whale = makeAddr("whale");
        deal(WETH, whale, wethIn);
        address[] memory path = new address[](2);
        path[0] = WETH;
        path[1] = USDC;
        vm.startPrank(whale);
        IERC20(WETH).approve(SUSHI_ROUTER, wethIn);
        IUniswapV2Router(SUSHI_ROUTER).swapExactTokensForTokens(wethIn, 0, path, whale, block.timestamp);
        vm.stopPrank();
    }
}

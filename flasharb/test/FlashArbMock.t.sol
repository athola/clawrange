// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {FlashArb, IFlashLoanRecipient} from "../src/FlashArb.sol";

contract MockToken is ERC20 {
    constructor(string memory name_) ERC20(name_, name_) {}

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }
}

/// Swaps at a fixed rate, with the Uniswap V2 router's own checks and errors.
contract MockRouter {
    uint256 internal immutable rateBps;

    constructor(uint256 rateBps_) {
        rateBps = rateBps_;
    }

    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 amountOutMin,
        address[] calldata path,
        address to,
        uint256 deadline
    ) external returns (uint256[] memory amounts) {
        require(deadline >= block.timestamp, "UniswapV2Router: EXPIRED");
        uint256 out = amountIn * rateBps / 10_000;
        require(out >= amountOutMin, "UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT");
        IERC20(path[0]).transferFrom(msg.sender, address(this), amountIn);
        IERC20(path[1]).transfer(to, out);
        amounts = new uint256[](2);
        (amounts[0], amounts[1]) = (amountIn, out);
    }
}

/// Lends like the Balancer V2 Vault; can misbehave the ways the callback must refuse.
contract MockVault {
    enum Mode {
        Normal,
        DoubleCallback,
        WrongAmount
    }

    uint256 public fee;
    Mode public mode;

    function set(uint256 fee_, Mode mode_) external {
        (fee, mode) = (fee_, mode_);
    }

    function flashLoan(
        IFlashLoanRecipient recipient,
        IERC20[] memory tokens,
        uint256[] memory amounts,
        bytes memory userData
    ) external {
        uint256[] memory fees = new uint256[](1);
        fees[0] = fee;
        uint256 pre = tokens[0].balanceOf(address(this));
        tokens[0].transfer(address(recipient), amounts[0]);
        if (mode == Mode.WrongAmount) amounts[0] += 1;
        recipient.receiveFlashLoan(tokens, amounts, fees, userData);
        if (mode == Mode.DoubleCallback) {
            recipient.receiveFlashLoan(tokens, amounts, fees, userData);
        }
        require(tokens[0].balanceOf(address(this)) >= pre + fee, "BAL#515");
    }
}

/// Offline tests of the deployed contract, profit policy included: no RPC, no fork.
contract FlashArbMockTest is Test {
    uint256 internal constant AMOUNT = 10_000;
    uint256 internal constant FEE = 7;

    MockToken internal loan = new MockToken("LOAN");
    MockToken internal mid = new MockToken("MID");
    MockVault internal vault = new MockVault();
    MockRouter internal buy = new MockRouter(11_000); // +10%
    MockRouter internal sell = new MockRouter(10_000);
    FlashArb internal arb;
    address internal owner = makeAddr("owner");

    function setUp() public {
        vm.prank(owner);
        arb = new FlashArb(address(vault));
        loan.mint(address(vault), 1_000_000);
        loan.mint(address(sell), 1_000_000);
        mid.mint(address(buy), 1_000_000);
        vault.set(FEE, MockVault.Mode.Normal);
    }

    function test_ExecuteRepaysLoanAndSweepsProfit() public {
        vm.prank(owner);
        uint256 profit = arb.execute(_params());

        assertEq(profit, 1_000 - FEE);
        assertEq(loan.balanceOf(owner), profit, "profit not swept");
        assertEq(loan.balanceOf(address(vault)), 1_000_000 + FEE, "loan or fee not repaid");
        assertEq(loan.balanceOf(address(arb)), 0, "loan token left behind");
        assertEq(mid.balanceOf(address(arb)), 0, "mid token left behind");
        assertEq(loan.allowance(address(arb), address(buy)), 0, "dangling buy approval");
        assertEq(mid.allowance(address(arb), address(sell)), 0, "dangling sell approval");
    }

    /// The minimum itself passes and one more fails, on each leg separately, so
    /// swapping or dropping either minimum breaks a test.
    function test_LegsAtExactlyTheirMinimumPass() public {
        FlashArb.Params memory p = _params();
        (p.buyMinOut, p.sellMinOut) = (11_000, 11_000);
        vm.prank(owner);
        arb.execute(p);
    }

    /// The swaps leave 1_000 over the loan and owe FEE, so the profit is
    /// 1_000 - FEE. A floor of exactly that passes; one more reverts with the
    /// balance and the requirement, so execute() must pass the caller's floor
    /// and the real fee to the policy.
    function test_ProfitAtExactlyTheFloorPasses() public {
        FlashArb.Params memory p = _params();
        p.minProfit = 1_000 - FEE;
        vm.prank(owner);
        assertEq(arb.execute(p), 1_000 - FEE);
    }

    function test_RevertWhen_ProfitBelowTheFloor() public {
        FlashArb.Params memory p = _params();
        p.minProfit = 1_000 - FEE + 1;
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(FlashArb.NotProfitable.selector, 11_000, AMOUNT + 1_001));
        arb.execute(p);
        assertEq(loan.balanceOf(owner), 0, "nothing swept on a revert");
    }

    /// A trade that loses money reverts as NotProfitable, never as a Panic.
    function test_RevertWhen_TradeLoses() public {
        MockRouter flat = new MockRouter(10_000);
        mid.mint(address(flat), 1_000_000);
        FlashArb.Params memory p = _params();
        p.buyRouter = address(flat);
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(FlashArb.NotProfitable.selector, AMOUNT, AMOUNT + FEE));
        arb.execute(p);
    }

    function test_RevertWhen_BuyMinOutNotMet() public {
        FlashArb.Params memory p = _params();
        p.buyMinOut = 11_001;
        _expectExecuteReverts(p, "UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT");
    }

    function test_RevertWhen_SellMinOutNotMet() public {
        FlashArb.Params memory p = _params();
        p.sellMinOut = 11_001;
        _expectExecuteReverts(p, "UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT");
    }

    function test_RevertWhen_DeadlinePassed() public {
        FlashArb.Params memory p = _params();
        p.deadline = block.timestamp - 1;
        _expectExecuteReverts(p, "UniswapV2Router: EXPIRED");
    }

    /// One execute() allows one callback, even from the real Vault with the
    /// real userData.
    function test_RevertWhen_VaultCallsBackTwice() public {
        vault.set(FEE, MockVault.Mode.DoubleCallback);
        vm.prank(owner);
        vm.expectRevert(FlashArb.UnexpectedLoan.selector);
        arb.execute(_params());
    }

    function test_RevertWhen_VaultLendsAnotherAmount() public {
        vault.set(FEE, MockVault.Mode.WrongAmount);
        vm.prank(owner);
        vm.expectRevert(FlashArb.UnexpectedLoan.selector);
        arb.execute(_params());
    }

    function test_RevertWhen_LoanNotInitiatedByContract() public {
        IERC20[] memory tokens = new IERC20[](1);
        tokens[0] = loan;
        uint256[] memory amounts = new uint256[](1);
        amounts[0] = AMOUNT;
        bytes memory forged = abi.encode(_params());
        vm.expectRevert(FlashArb.UnexpectedLoan.selector);
        vault.flashLoan(arb, tokens, amounts, forged);
    }

    function test_RevertWhen_NotOwner() public {
        FlashArb.Params memory p = _params();
        vm.expectRevert(FlashArb.NotOwner.selector);
        arb.execute(p);
        vm.expectRevert(FlashArb.NotOwner.selector);
        arb.rescue(address(loan), address(this), 1);
    }

    function test_RevertWhen_CallbackNotFromVault() public {
        vm.expectRevert(FlashArb.NotVault.selector);
        arb.receiveFlashLoan(new IERC20[](1), new uint256[](1), new uint256[](1), "");
    }

    /// Stray tokens are the owner's to rescue, never counted as profit.
    function test_StrayBalanceIsNotProfit() public {
        loan.mint(address(arb), 500);
        vm.prank(owner);
        assertEq(arb.execute(_params()), 1_000 - FEE);
        assertEq(loan.balanceOf(address(arb)), 500);
        vm.prank(owner);
        arb.rescue(address(loan), owner, 500);
        assertEq(loan.balanceOf(address(arb)), 0);
    }

    function _expectExecuteReverts(FlashArb.Params memory p, string memory reason) internal {
        vm.prank(owner);
        vm.expectRevert(bytes(reason));
        arb.execute(p);
    }

    function _params() internal view returns (FlashArb.Params memory) {
        return FlashArb.Params({
            loanToken: address(loan),
            midToken: address(mid),
            amount: AMOUNT,
            buyRouter: address(buy),
            buyMinOut: 0,
            sellRouter: address(sell),
            sellMinOut: 0,
            minProfit: 0,
            deadline: block.timestamp
        });
    }
}

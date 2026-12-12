// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {FlashArb} from "../src/FlashArb.sol";

/// Exposes the internal profit policy so it can be unit-tested without a fork.
contract ProfitHarness is FlashArb {
    constructor() FlashArb(address(0xBEEF)) {}

    function checkProfit(uint256 before, uint256 afterBal, uint256 fee, uint256 minProfit)
        external
        pure
        returns (uint256)
    {
        return _checkProfit(before, afterBal, fee, minProfit);
    }
}

contract FlashArbProfitTest is Test {
    ProfitHarness internal h;

    function setUp() public {
        h = new ProfitHarness();
    }

    function test_ReturnsProfitAboveMinimum() public view {
        // started with 1_000 (incl. loan), ended with 1_050, owes 10 fee
        assertEq(h.checkProfit(1_000, 1_050, 10, 20), 40);
    }

    function test_ProfitEqualToMinimumPasses() public view {
        assertEq(h.checkProfit(1_000, 1_030, 10, 20), 20);
    }

    function test_BreakEvenWithZeroMinimumPasses() public view {
        assertEq(h.checkProfit(1_000, 1_010, 10, 0), 0);
    }

    function test_RevertWhen_ProfitBelowMinimum() public {
        vm.expectRevert(abi.encodeWithSelector(FlashArb.NotProfitable.selector, 1_029, 1_030));
        h.checkProfit(1_000, 1_029, 10, 20);
    }

    /// A loss must surface as NotProfitable, never as an arithmetic Panic.
    function test_RevertWhen_LossDoesNotUnderflow() public {
        vm.expectRevert(abi.encodeWithSelector(FlashArb.NotProfitable.selector, 900, 1_010));
        h.checkProfit(1_000, 900, 10, 0);
    }
}

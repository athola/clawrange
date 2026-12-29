# FlashArb deployment review

An internal pre-deployment review of `src/FlashArb.sol`, done on
2026-12-13 at commit `2ab34a1` plus this file. It is not a third-party
audit.

## Verdict

No defect found that loses the owner's funds or lets anyone else use the
contract. The contract holds nothing between transactions, and every trade
either clears the profit floor or reverts in full. What remains are
operational risks, listed under **Before you deploy**.

## What was checked

| Check | Result |
|---|---|
| Unit tests (`make arb-test`): the deployed contract against a mock vault and routers, profit policy included | 19 passed, fork suite skipped |
| Mainnet-fork tests against block 26,622,697 (real Balancer V2 Vault, Uniswap V2, SushiSwap), run once with `FORK_BLOCK` set to that block | 8 passed, `ProfitableArb` and `NoSpread` included |
| Mainnet-fork tests at the pinned block 19,000,000 | not run: needs an archive RPC with a key |
| Mutations of `_checkProfit` (`<` to `<=`, no `minProfit`, no fee, no check) | each failed a test |
| Earlier mutations: single-use callback, sell and buy min-out, deadline | each failed a test |
| Mutations of the `_checkProfit` call in `receiveFlashLoan` (floor passed as 0, fee passed as 0) | each failed a test |
| Static analysis (Slither) | not run |
| Manual review | below |

## Manual review

| Area | Finding |
|---|---|
| Access | `execute` and `rescue` are owner-only; `owner` is immutable and set at deployment. |
| Callback | `receiveFlashLoan` accepts only the Vault, and only the userData hash this contract set for the current loan. The hash is cleared before the swaps, so a token or router that re-enters cannot start a second callback. A loan of another token or amount reverts. |
| Profit | Measured from balances, so stray tokens are not counted as profit (`test_StrayBalanceIsNotProfit`). A loss reverts as `NotProfitable`, never as an underflow. The Vault's fee is read at run time. |
| Approvals | Exactly `amountIn`, reset to zero after each swap (`forceApprove`, safe for USDT). No allowance survives a transaction. |
| Swap output | Taken from the balance change, not the router's return value, so a fee-on-transfer token is measured correctly. |
| Repayment | Principal plus fee, paid after the profit check. A loan token that takes a transfer fee makes repayment short, and the Vault reverts the whole transaction. |
| Funds at rest | None by design. Leftover `midToken` dust and anything sent by mistake can be recovered with `rescue`. |
| Upgrades | None: no proxy, no admin key beyond the owner, no pause. |

## Before you deploy

1. **Gas is not part of the profit floor.** `minProfit` is in loan-token
   units after the flash-loan fee only. Set it above the gas cost of the
   trade, or a "profitable" trade loses money.
2. **Send through a private relay.** A pending arbitrage in the public
   mempool is copied or front-run. The floors make the copied trade revert
   rather than lose principal, but you still pay its gas. Submit through
   Flashbots Protect or another private RPC.
3. **Routers are trusted per call.** The owner passes the routers; a wrong
   or malicious address receives an approval for `amountIn` during that
   transaction. Double-check them, or add a router allowlist before
   automating calls.
4. **Owner key.** The owner cannot be changed. Deploy from a key you
   intend to keep, ideally a hardware wallet or a multisig.
5. **Start small.** Run one trade with a small `amount` and a high
   `minProfit` (so it reverts) to confirm the addresses and gas, then one
   real trade.
6. **Balancer V2.** Flash loans from the V2 Vault worked on the current
   mainnet fork; check that the Vault's flash-loan fee is still zero and
   the Vault is not paused on the day you deploy.

## Not covered

A third-party audit, formal verification, Slither, the fork tests at the
pinned archive block, and economic analysis of which pairs and routers are
worth trading.

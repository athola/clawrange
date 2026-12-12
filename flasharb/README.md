# FlashArb

Owner-only, atomic two-leg arbitrage funded by a Balancer V2 flash loan.

**Work in progress. Do not deploy.** The profit policy, `_checkProfit` in
`src/FlashArb.sol`, is not written yet and always reverts.
`test/FlashArbProfit.t.sol` specifies it.

## Setup

1. Install Foundry: <https://getfoundry.sh>. CI runs the version pinned in
   `.github/workflows/ci.yml`.
2. Fetch the libraries: `git submodule update --init`.
3. Optional, for the mainnet-fork tests: copy `.env.example` to `.env` and set
   `MAINNET_RPC_URL` to an archive-capable RPC. Never put a private key there.

## Tests

| Command | Runs | Expected |
|---|---|---|
| `make arb-test` | everything that does not need the profit policy | green |
| `make arb-test-wip` | all tests, the profit policy's included | red until `_checkProfit` is written |

The fork tests skip when `MAINNET_RPC_URL` is unset. When `_checkProfit` is
done, drop the exclusions from `arb-test` and delete `arb-test-wip`.

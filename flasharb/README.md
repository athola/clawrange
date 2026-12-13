# FlashArb

Owner-only, atomic two-leg arbitrage funded by a Balancer V2 flash loan.

**Read [AUDIT.md](AUDIT.md) before deploying.** The contract is complete,
its unit tests pass, and its fork tests passed against current mainnet
state, but it has had an internal review only, and the deployment steps
there (gas in the profit floor, a private relay, a small first trade) are
on you. The profit policy, `_checkProfit` in
`src/FlashArb.sol`, lands a trade only when the balance after both swaps
covers the starting balance, the loan fee and `minProfit`; otherwise it
reverts with `NotProfitable`. `test/FlashArbProfit.t.sol` specifies it.

## Setup

1. Install Foundry: <https://getfoundry.sh>. CI runs the version pinned in
   `.github/workflows/ci.yml`.
2. Fetch the libraries: `git submodule update --init`.
3. Optional, for the mainnet-fork tests: copy `.env.example` to `.env` and set
   `MAINNET_RPC_URL` to an archive-capable RPC. Never put a private key there.

## Tests

`make arb-test` runs every test; CI runs the same set. The fork tests skip
when `MAINNET_RPC_URL` is unset, so run them with an RPC set before any
deployment.

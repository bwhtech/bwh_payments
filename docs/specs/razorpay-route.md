# Razorpay Route: split payments

## Goal

A team that finished its KYC gets its share of each payment directly. The platform keeps its commission.
PayU Split Settlements already does this. This spec adds Razorpay Route behind the same contract, so a
caller such as Buzz does not need gateway-specific code.

```text
shopper pays 1000 ──► Razorpay order with one transfer of 900, on hold
                        ├─ 100 stays with the platform (commission, less Razorpay's fees)
                        └─ 900 held for the team ──► released after `hold_days`
```

## What stays the same

The request, split, refund and linked account DocTypes, `api.py` callers, the hourly jobs, the split lock and
the refund allocation. Route is a second implementation of `split_currencies`, `get_split_transfers`,
`release_split`, `submit_linked_account` and `get_linked_account_state`.

## Contract changes

| Change | Reason |
|---|---|
| `create_session` and `create_embedded_session` get `splits`, only for a request with splits | Razorpay takes transfers when the order is made. PayU takes them later, in its form, and ignores the argument. |
| `SplitTransfer.transfer_id` (optional) | Razorpay assigns the transfer id (`trf_`) that a release needs. |
| `SplitRefund.taken_minor` (computed on each send, not stored) | Makes a transfer reversal safe to repeat. See Refunds. |
| `minimum_split_amount` on the gateway, `supports_splits(gateway, currency, amount=None)` | Razorpay refuses a transfer under 1 INR, which would fail the whole checkout. |

## Settings

`Razorpay Gateway Settings` gets `enable_splits`. Splits are off by default, so an existing site sends the same
payloads as before.

## Checkout

- The transfer goes in `options.order.transfers` on a Payment Link and in `transfers` on an Order.
- Each transfer has `on_hold: true` and no `on_hold_until`. Our own job releases it, so a pending refund can
  hold it back.
- Transfers are made with the order, not after the payment. Razorpay has no idempotency key for
  transfers, so a retried call after the payment could pay a team twice.

## Confirm and release

`get_split_transfers` reads the transfers of the payment's order and matches each to a split by its
recipient. A payment has at most one split for each linked account.

| Razorpay | Split |
|---|---|
| `processed`, `partially_reversed` or `reversed`, on hold | `Held` |
| the same, `on_hold: false` | `Settled` |
| `created`, `pending`, `failed` | not reported |

A `failed` transfer is not reported as `Failed`, because Razorpay retries it for up to 3 days. The existing
24 hour check fails the split and alerts the System Managers, and the hourly sync recovers it if a retry works.

`release_split` sends `PATCH /transfers/:id {"on_hold": false}`. A repeated release does no harm.

## Refunds

Razorpay refunds from the platform's balance, and most of the payment is with the team. So:

1. Take the team's share back with `POST /transfers/:id/reversals`.
2. Refund the shopper, with the Gateway Refund's name as the idempotency key.

`reverse_all` is not used: it cannot do a partial refund with more than one team, and it does not take a
separate amount for each team.

Reversals have no idempotency key. So step 1 does not send "reverse X". It reads `amount_reversed` and reverses
only what is missing from `taken_minor`, the total that all live refunds take from that split. All of
this runs under the split lock, so a resend after a lost answer reverses nothing twice.

| Failure | Result |
|---|---|
| The first send is refused before any share came back | The refund is `Failed`. No money moved. |
| No answer to a call | The refund stays `Pending` and the hourly sync sends it again. |
| The share came back, then the refund is refused (for example, low balance) | The refund stays `Pending`, so the release waits. The sync sends it once more. |
| A refund that is sent again is refused, for any reason | It stays `Pending`, is not sent again, and waits for a person. The System Managers get an email. PayU works the same way: the code cannot know what the first send did. |
| Less than 1 INR to reverse | Razorpay refuses such a reversal. The platform carries it until a later refund adds to it. |
| A refund fails after Razorpay accepted it | The team is short. On release, the System Managers get an email with the amount. |

A reversal made on Razorpay's dashboard counts in `amount_reversed` too. Later refunds then take that much
less from the team, so it never gives a share twice. If it is still more than our refunds need at the
release, the email above asks a person to check it.

A refund after the release is refused, as on PayU.

## Onboarding

| Step | Call | Repeated submit |
|---|---|---|
| 1 | `POST /v2/accounts` (`type: route`) | `PATCH`, without `email` and `business_type`, which Razorpay does not let us change |
| 2 | `POST /v2/accounts/:id/stakeholders` | `PATCH` |
| 3 | `POST /v2/accounts/:id/products` (`route`) | skipped |
| 4 | `PATCH /v2/accounts/:id/products/:id` (bank account) | sent again |

- Razorpay needs a business category and subcategory for every linked account. They describe the payee's own
  business, so the payee gives them (`business_category`, `business_subcategory`) and there is no default. A
  submit without them is refused before any call. The valid pairs are in
  [Razorpay's list](https://razorpay.com/docs/payments/route/integration-guide#business-category). PayU ignores
  both and keeps its own category setting.
- `reference_id` is not sent. Razorpay refuses it unless `route_code_support` is on for the merchant.
- Each id is committed when it arrives, so a stopped onboarding continues where it stopped.
- A PAN with `P` as its 4th character is a person's and goes on the stakeholder. Any other is the business's
  and goes in `legal_info`.
- PAN and bank details are never logged. Only the bank's name and the last four digits of the account number
  are stored, so the payee can see which account is paid. Razorpay's reason for a refusal is shown to the payee,
  with every value that we sent blanked out.
- Status: `activated` is `Active`, `needs_clarification` is `Needs Clarification`, `suspended` is `Suspended`,
  and the rest is `Pending`.
- An activated account stays `Pending` (`cooling_period`) until 24 hours after Razorpay made it, because Razorpay
  takes no transfers to it before that.

## Buzz

- A bank account belongs to one gateway, so a team needs one for each split gateway. The payout API takes an
  optional `gateway`, and `get_payout_gateways` lists the choices.
- A payment whose team share is under the gateway's minimum is collected in full.

## Not included

- Route webhooks (`transfer.*`, `product.route.*`). The hourly jobs and the payout refresh cover them.
- A dashboard screen for payout onboarding. PayU has none either.
- Following an `Active` account that Razorpay suspends later. PayU has the same gap.

## To check on a live Route account

Tests run against an in-memory Razorpay. The docs are unclear on these points:

1. `options.order` is an object in the curl sample and an array in the Node sample. We send an object.
2. A payment made on a Payment Link has an `order_id`. We need it to find the transfers.
3. When the 24 hour cooling period starts. We count from the answer to `POST /v2/accounts`.

Known gap: Razorpay refuses a second account with the same email. If the answer to `POST /v2/accounts` is lost,
the team cannot submit again. An operator then finishes the account on Razorpay's dashboard and enters its
Account ID on the `Gateway Linked Account`.

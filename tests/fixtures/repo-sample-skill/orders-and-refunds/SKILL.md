---
name: orders-and-refunds
description: Where the orders screen, order fetching and refunds live in shop-demo, how to exercise them with demo data, and what not to touch (payments are no-touch).
---
# Orders and refunds (shop-demo)

## Where the code is
- Orders screen: `src/app/orders/page.tsx` (`OrdersPage`) renders the table.
- Fetching orders: `src/lib/orders.ts` `fetchOrders()` lists Stripe PaymentIntents; `setFulfillment()` changes an order's status.
- Refunds: `src/payments/stripe.ts` `refundPayment()`. `src/payments/**` is NO-TOUCH: call `refundPayment` from new code,
  never edit it. A refund button belongs in the orders screen plus a route under `src/app/api/` that calls `refundPayment`.

## Exercise it with demo data
1. `logicpacks up` (no keys: Stripe is a local stateful mock seeded from `.logicpacks/demo/stripe.json`).
2. Open `/orders`: orders `pi_demo_1001` and `pi_demo_1002`.
3. Change a status: `curl -X POST localhost:$PORT/api/orders -d '{"id":"pi_demo_1001","status":"shipped"}'`, refresh: it stays.

## Before you finish
- Run `logicpacks repo check`; fix every FAIL. Do not add dependencies without asking.

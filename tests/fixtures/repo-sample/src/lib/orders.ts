import { stripeClient } from "../payments/stripe";

export type Order = { id: string; amount: number; currency: string; customer: string; item: string; fulfillment: string };

export async function fetchOrders(): Promise<Order[]> {
  const list = await stripeClient().paymentIntents.list({ limit: 50 });
  return list.data.map((pi) => ({
    id: pi.id, amount: pi.amount, currency: pi.currency, customer: String(pi.customer ?? ""),
    item: pi.description ?? "", fulfillment: pi.metadata?.fulfillment ?? "pending",
  }));
}

export async function setFulfillment(id: string, status: string) {
  return stripeClient().paymentIntents.update(id, { metadata: { fulfillment: status } });
}

import Stripe from "stripe";

// The one Stripe client of the app. Base URL is overridable for local mocks (STRIPE_API_BASE).
export function stripeClient(): Stripe {
  const base = process.env.STRIPE_API_BASE ? new URL(process.env.STRIPE_API_BASE) : null;
  return new Stripe(process.env.STRIPE_SECRET_KEY as string, base ? {
    host: base.hostname, port: Number(base.port), protocol: base.protocol.replace(":", "") as "http" | "https",
  } : {});
}

export async function refundPayment(paymentIntentId: string, amount?: number) {
  return stripeClient().refunds.create({ payment_intent: paymentIntentId, amount });
}

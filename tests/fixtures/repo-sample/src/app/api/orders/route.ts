import { fetchOrders, setFulfillment } from "../../../lib/orders";

export async function GET() {
  return Response.json(await fetchOrders());
}

export async function POST(req: Request) {
  const { id, status } = await req.json();
  return Response.json(await setFulfillment(id, status));
}

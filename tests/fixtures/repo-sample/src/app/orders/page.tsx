import { fetchOrders } from "../../lib/orders";

export default async function OrdersPage() {
  const orders = await fetchOrders();
  return (
    <main>
      <h1>Orders</h1>
      <table>
        <tbody>
          {orders.map((o) => (
            <tr key={o.id}>
              <td>{o.id}</td><td>{o.item}</td><td>{(o.amount / 100).toFixed(2)} {o.currency}</td><td>{o.fulfillment}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </main>
  );
}

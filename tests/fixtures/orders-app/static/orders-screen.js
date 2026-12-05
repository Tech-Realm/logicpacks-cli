// Orders screen: lists orders and lets support staff change an order's status without a page reload.

async function fetchOrders() {
  const r = await fetch('/api/orders');
  if (!r.ok) throw new Error('could not load orders');
  return (await r.json()).orders;
}

async function updateOrderStatus(id, status) {
  const r = await fetch('/api/orders/' + id + '/status', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status }),
  });
  if (!r.ok) throw new Error((await r.json()).error);
  return r.json();
}

function OrdersScreen(root) {
  fetchOrders().then((orders) => {
    for (const o of orders) {
      const cell = root.querySelector('tr[data-id="' + o.id + '"] .status');
      if (cell) cell.textContent = o.status;
    }
  });
}

const ordersRoot = document.querySelector('[data-screen="orders"]');
if (ordersRoot) OrdersScreen(ordersRoot);

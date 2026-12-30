-- Add the payments up first, so each order is joined to one row at most.
WITH paid AS (
  SELECT order_id, SUM(amount) AS amount
  FROM payments
  GROUP BY order_id
)
SELECT date_trunc('month', o.ordered_on) AS month, SUM(o.total) AS revenue, SUM(p.amount) AS paid
FROM orders o
LEFT JOIN paid p ON p.order_id = o.order_id
GROUP BY 1
ORDER BY 1

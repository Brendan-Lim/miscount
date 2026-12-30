WITH paid AS (
  SELECT o.order_id, o.ordered_on, o.total
  FROM orders o
  JOIN payments p ON p.order_id = o.order_id
)
SELECT date_trunc('month', ordered_on) AS month, SUM(total) AS revenue
FROM paid
GROUP BY 1
ORDER BY 1

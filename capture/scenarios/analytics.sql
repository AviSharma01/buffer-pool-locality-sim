-- Decision-support queries over customers, parts, orders and their lines:
-- a revenue summary over almost every line, the top unshipped orders of a
-- market segment, late orders by priority over a quarter, discount revenue
-- over a year, and the promotional share of a month's revenue. Every query
-- reads most of a large table, through full scans or long joins. Orders are
-- dated 1992 to 1998; lines ship 1 to 121 days after their order. Rows come
-- from arithmetic, so every capture builds a byte-identical database.
--
-- The five queries are drawn at random with random dates and segments, and
-- the columns hold made-up values.
--
-- The trace is about 3 MB, so it isn't committed; verify/findings.py
-- captures it into traces/local/:
--
-- python capture/capture.py capture/scenarios/analytics.sql --no-rows \
--   --max-pages 20000 --max-io 200000 -o traces/local/analytics.trace.json.gz

-- setup
PRAGMA page_size = 4096;

CREATE TABLE customer(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    segment TEXT NOT NULL,
    balance REAL NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE part(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    price REAL NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE orders(
    id INTEGER PRIMARY KEY,
    customer INTEGER NOT NULL,
    ordered TEXT NOT NULL,
    priority TEXT NOT NULL,
    total REAL NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE order_line(
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    part INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    price REAL NOT NULL,
    discount REAL NOT NULL,
    returned TEXT NOT NULL,
    shipped TEXT NOT NULL,
    committed TEXT NOT NULL,
    received TEXT NOT NULL,
    notes TEXT NOT NULL
);

WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 6000)
INSERT INTO customer
SELECT i, printf('Customer#%09d', i),
       CASE i % 5 WHEN 0 THEN 'AUTOMOBILE' WHEN 1 THEN 'BUILDING' WHEN 2 THEN 'FURNITURE'
                  WHEN 3 THEN 'HOUSEHOLD' ELSE 'MACHINERY' END,
       (i % 10000) - 999.99, printf('%.60c', 'c')
FROM n;

WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 8000)
INSERT INTO part
SELECT i, printf('part %06d', i),
       CASE i % 3 WHEN 0 THEN 'PROMO BRUSHED' WHEN 1 THEN 'STANDARD POLISHED'
                  ELSE 'ECONOMY PLATED' END,
       900 + (i % 200), printf('%.20c', 'p')
FROM n;

-- order dates spread over 1992-01-01 to 1998-08-02, not in id order
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 60000)
INSERT INTO orders
SELECT i, (i * 7919) % 6000 + 1, date('1992-01-01', '+' || ((i * 7919) % 2405) || ' days'),
       CASE i % 5 WHEN 0 THEN '1-URGENT' WHEN 1 THEN '2-HIGH' WHEN 2 THEN '3-MEDIUM'
                  WHEN 3 THEN '4-NOT SPECIFIED' ELSE '5-LOW' END,
       (i % 50000) * 3.0, printf('%.40c', 'o')
FROM n;

-- four lines per order: shipped 1-121 days after the order, committed for
-- 30-90 days after it, received 1-30 days after shipping
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 240000)
INSERT INTO order_line
SELECT i, k, (i * 104729) % 8000 + 1, 1 + i % 50, (i % 9000) * 1.1, (i % 11) / 100.0,
       CASE i % 3 WHEN 0 THEN 'R' WHEN 1 THEN 'A' ELSE 'N' END,
       date(d, '+' || (1 + (i * 31) % 121) || ' days'),
       date(d, '+' || (30 + (i * 17) % 61) || ' days'),
       date(d, '+' || (1 + (i * 31) % 121 + 1 + (i * 13) % 30) || ' days'),
       printf('%.30c', 'l')
FROM (SELECT i, (i - 1) / 4 + 1 AS k,
             date('1992-01-01', '+' || (((i - 1) / 4 + 1) * 7919 % 2405) || ' days') AS d
      FROM n);

CREATE INDEX orders_customer ON orders(customer);
CREATE INDEX order_line_order ON order_line(order_id);

-- workload: 150 queries, seed 7
-- param delta = uniform(60..120)
-- param day = uniform(0..30)
-- param quarter = uniform(0..57)
-- param month = uniform(0..59)
-- param year = uniform(1993..1997)
-- param discount = choice(0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09)
-- param quantity = uniform(24..25)
-- param segment = choice('AUTOMOBILE', 'BUILDING', 'FURNITURE', 'HOUSEHOLD', 'MACHINERY')
-- 20% Revenue summary by return flag
SELECT returned, sum(quantity), sum(price), sum(price * (1 - discount)), avg(discount), count(*)
FROM order_line WHERE shipped <= date('1998-12-01', '-' || {delta} || ' days')
GROUP BY returned ORDER BY returned;
-- 20% Top unshipped orders of a segment
SELECT orders.id, sum(order_line.price * (1 - order_line.discount)) AS revenue, orders.ordered
FROM customer JOIN orders ON orders.customer = customer.id
JOIN order_line ON order_line.order_id = orders.id
WHERE customer.segment = {segment}
  AND orders.ordered < date('1995-03-01', '+' || {day} || ' days')
  AND order_line.shipped > date('1995-03-01', '+' || {day} || ' days')
GROUP BY orders.id, orders.ordered ORDER BY revenue DESC, orders.ordered LIMIT 10;
-- 20% Late orders by priority in a quarter
SELECT priority, count(*) FROM orders
WHERE ordered >= date('1993-01-01', '+' || {quarter} || ' months')
  AND ordered < date('1993-01-01', '+' || ({quarter} + 3) || ' months')
  AND EXISTS (SELECT 1 FROM order_line
              WHERE order_line.order_id = orders.id AND committed < received)
GROUP BY priority ORDER BY priority;
-- 20% Discount revenue in a year
SELECT sum(price * discount) FROM order_line
WHERE shipped >= {year} || '-01-01' AND shipped < ({year} + 1) || '-01-01'
  AND discount BETWEEN {discount} - 0.01 AND {discount} + 0.01 AND quantity < {quantity};
-- 20% Promotional share of a month's revenue
SELECT 100.0 * sum(CASE WHEN part.kind LIKE 'PROMO%'
                        THEN order_line.price * (1 - order_line.discount) ELSE 0 END)
       / sum(order_line.price * (1 - order_line.discount))
FROM order_line JOIN part ON part.id = order_line.part
WHERE order_line.shipped >= date('1993-01-01', '+' || {month} || ' months')
  AND order_line.shipped < date('1993-01-01', '+' || ({month} + 1) || ' months');

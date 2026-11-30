-- Order processing for one warehouse with ten districts: new orders,
-- payments, order status, deliveries and stock checks. Loaded orders have 5 to
-- 15 lines; a new one gets 10 on average. Customers, items and last names are
-- drawn with nurand, a non-uniform random function (see capture/workload.py);
-- last names use one constant when the data is loaded and another, 86 apart,
-- when it runs. Rows come from arithmetic, so every capture builds a
-- byte-identical database.
--
-- Each statement is drawn on its own, weighted by its share of the statements
-- the five kinds of work run (new orders 45%, payments 43%, the other three 4%
-- each; a new order runs about 32 statements, a delivery 40), so the
-- statements of one piece of work don't share their rows. No think time, no
-- rollbacks, one connection.
--
-- python capture/capture.py capture/scenarios/warehouse.sql --no-rows \
--   --max-pages 30000 -o traces/warehouse.trace.json.gz

-- setup
PRAGMA page_size = 4096;

CREATE TABLE warehouse(id INTEGER PRIMARY KEY, ytd REAL NOT NULL, info TEXT NOT NULL);
CREATE TABLE district(
    id INTEGER PRIMARY KEY,
    next_order INTEGER NOT NULL,
    ytd REAL NOT NULL,
    info TEXT NOT NULL
);
CREATE TABLE customer(
    id INTEGER PRIMARY KEY,
    district INTEGER NOT NULL,
    last_name TEXT NOT NULL,
    first_name TEXT NOT NULL,
    balance REAL NOT NULL,
    payments INTEGER NOT NULL,
    deliveries INTEGER NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE payment(
    id INTEGER PRIMARY KEY,
    customer INTEGER NOT NULL,
    amount REAL NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE item(id INTEGER PRIMARY KEY, name TEXT NOT NULL, price REAL NOT NULL,
    notes TEXT NOT NULL);
CREATE TABLE stock(
    item INTEGER PRIMARY KEY,
    quantity INTEGER NOT NULL,
    ytd INTEGER NOT NULL,
    orders INTEGER NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE orders(
    id INTEGER PRIMARY KEY,
    customer INTEGER NOT NULL,
    district INTEGER NOT NULL,
    entered TEXT NOT NULL,
    carrier INTEGER,
    lines INTEGER NOT NULL
);
CREATE TABLE pending_order(id INTEGER PRIMARY KEY, district INTEGER NOT NULL);
CREATE TABLE order_line(
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    item INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    amount REAL NOT NULL,
    delivered TEXT,
    notes TEXT NOT NULL
);

INSERT INTO warehouse VALUES (1, 300000, printf('%.80c', 'w'));

WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 10)
INSERT INTO district SELECT i, 3001, 30000, printf('%.80c', 'd') FROM n;

-- 3,000 customers per district. The first 1,000 in each get last names 0 to
-- 999 in order; the rest nurand(255, 0..999, 157), from fixed
-- arithmetic instead of a random generator.
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 30000)
INSERT INTO customer
SELECT i, (i - 1) / 3000 + 1,
       'NAME' || CASE WHEN (i - 1) % 3000 < 1000 THEN (i - 1) % 3000
                      ELSE ((((i * 2654435761) % 256) | ((i * 40503) % 1000)) + 157) % 1000 END,
       printf('first%05d', i), -10, 1, 0, printf('%.300c', 'c')
FROM n;

WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 30000)
INSERT INTO payment SELECT i, i, 10, printf('%.24c', 'h') FROM n;

WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 100000)
INSERT INTO item SELECT i, printf('item%06d', i), 1 + (i % 9999) / 100.0, printf('%.40c', 'i')
FROM n;

WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 100000)
INSERT INTO stock SELECT i, 10 + (i % 91), 0, 0, printf('%.60c', 's') FROM n;

-- 3,000 orders per district, each by one of that district's customers; the
-- last 900 per district not yet delivered; 5 to 15 lines each
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 30000)
INSERT INTO orders
SELECT i, ((i - 1) % 10) * 3000 + (i * 7919) % 3000 + 1, (i - 1) % 10 + 1, '2025-01-01',
       CASE WHEN i <= 21000 THEN 1 + i % 10 END, 5 + (i * 7) % 11
FROM n;

INSERT INTO pending_order SELECT id, district FROM orders WHERE id > 21000;

WITH RECURSIVE n(k) AS (SELECT 1 UNION ALL SELECT k + 1 FROM n WHERE k < 15)
INSERT INTO order_line(order_id, item, quantity, amount, delivered, notes)
SELECT o.id, (o.id * 104729 + n.k * 7919) % 100000 + 1, 5, ((o.id + n.k) % 9999) / 100.0,
       CASE WHEN o.id <= 21000 THEN '2025-01-02' END, printf('%.24c', 'o')
FROM orders AS o JOIN n ON n.k <= o.lines
ORDER BY o.id, n.k;

CREATE INDEX customer_name ON customer(district, last_name, first_name);
CREATE INDEX orders_customer ON orders(customer, id);
CREATE INDEX orders_district ON orders(district, id);
CREATE INDEX pending_district ON pending_order(district, id);
CREATE INDEX order_line_order ON order_line(order_id);

-- a new order is pending until it is delivered
CREATE TRIGGER orders_pending AFTER INSERT ON orders WHEN NEW.carrier IS NULL
BEGIN
    INSERT INTO pending_order VALUES (NEW.id, NEW.district);
END;

-- workload: 30000 queries, seed 7
-- param item = nurand(8191, 1..100000)
-- param customer = nurand(1023, 1..3000)
-- param last = nurand(255, 0..999, 243)
-- param district = uniform(1..10)
-- param quantity = uniform(1..10)
-- param amount = uniform(1..5000)
-- param carrier = uniform(1..10)
-- param threshold = uniform(10..20)
-- param order = seq(30001..130000)
-- param payment = seq(30001..130000)
-- 24.9% New order: read an item
SELECT price, name, notes FROM item WHERE id = {item};
-- 24.9% New order: take it from stock
UPDATE stock SET quantity = quantity - {quantity}, ytd = ytd + {quantity},
    orders = orders + 1 WHERE item = {item};
-- 24.9% New order: add a line to the newest order
INSERT INTO order_line(order_id, item, quantity, amount, delivered, notes)
SELECT max(id), {item}, {quantity}, {quantity} * 12.5, NULL, 'oooooooooooooooooooooooo'
FROM orders;
-- 2.5% New order: next order number
UPDATE district SET next_order = next_order + 1 WHERE id = {district};
-- 2.5% New order: the order (pending until delivered)
INSERT INTO orders VALUES ({order}, ({district} - 1) * 3000 + {customer}, {district},
    '2026-01-01', NULL, 10);
-- 2.4% Payment: warehouse
UPDATE warehouse SET ytd = ytd + {amount} WHERE id = 1;
-- 2.4% Payment: district
UPDATE district SET ytd = ytd + {amount} WHERE id = {district};
-- 1.5% Payment or order status: find the customer by last name
SELECT id, first_name, balance FROM customer
WHERE district = {district} AND last_name = 'NAME' || {last} ORDER BY first_name;
-- 2.4% Payment: the customer
UPDATE customer SET balance = balance - {amount}, payments = payments + 1
WHERE id = ({district} - 1) * 3000 + {customer};
-- 2.4% Payment: record it
INSERT INTO payment VALUES ({payment}, ({district} - 1) * 3000 + {customer}, {amount},
    'hhhhhhhhhhhhhhhhhhhhhhhh');
-- 0.2% Order status: the customer's last order
SELECT item, quantity, amount, delivered FROM order_line
WHERE order_id = (SELECT max(id) FROM orders WHERE customer = ({district} - 1) * 3000 + {customer});
-- 2.2% Delivery: take the district's oldest pending order
DELETE FROM pending_order
WHERE id = (SELECT min(id) FROM pending_order WHERE district = {district});
-- 2.2% Delivery: mark the oldest pending order
UPDATE orders SET carrier = {carrier}
WHERE id = (SELECT min(id) FROM pending_order WHERE district = {district});
-- 2.2% Delivery: date its lines
UPDATE order_line SET delivered = '2026-01-02'
WHERE order_id = (SELECT min(id) FROM pending_order WHERE district = {district});
-- 2.2% Delivery: credit its customer
UPDATE customer SET balance = balance + {amount}, deliveries = deliveries + 1
WHERE id = (SELECT customer FROM orders
            WHERE id = (SELECT min(id) FROM pending_order WHERE district = {district}));
-- 0.2% Stock check: items of the district's last 20 orders running low
SELECT count(DISTINCT stock.item) FROM order_line JOIN stock ON stock.item = order_line.item
WHERE order_line.order_id IN (SELECT id FROM orders WHERE district = {district}
                              ORDER BY id DESC LIMIT 20)
  AND stock.quantity < {threshold};

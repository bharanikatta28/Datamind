DROP SCHEMA IF EXISTS dm_biz_test CASCADE;
CREATE SCHEMA dm_biz_test;
CREATE TYPE dm_biz_test.order_status AS ENUM ('completed','cancelled');
CREATE TABLE dm_biz_test.departments (department_id int PRIMARY KEY, department_name text NOT NULL);
CREATE TABLE dm_biz_test.products (product_id int PRIMARY KEY, product_name text NOT NULL,
  department_id int REFERENCES dm_biz_test.departments, unit_price numeric(10,2), unit_cost numeric(10,2), attributes jsonb);
COMMENT ON COLUMN dm_biz_test.products.unit_cost IS 'Current purchase cost per unit';
CREATE TABLE dm_biz_test.orders (order_id int PRIMARY KEY, order_date timestamptz NOT NULL, status dm_biz_test.order_status NOT NULL);
CREATE TABLE dm_biz_test.order_items (order_item_id int PRIMARY KEY, order_id int NOT NULL REFERENCES dm_biz_test.orders,
  product_id int NOT NULL REFERENCES dm_biz_test.products, quantity int NOT NULL, line_total numeric(12,2) NOT NULL);
CREATE TABLE dm_biz_test.refunds (refund_id int PRIMARY KEY, order_id int REFERENCES dm_biz_test.orders,
  refund_date date NOT NULL, refund_amount numeric(12,2) NOT NULL);
CREATE TABLE dm_biz_test.expenses (expense_id int PRIMARY KEY, expense_date date NOT NULL, category text, amount numeric(12,2));
INSERT INTO dm_biz_test.departments VALUES (1,'Electronics'),(2,'Furniture');
INSERT INTO dm_biz_test.products VALUES (1,'Laptop',1,1000,600,'{"brand":"Acme","warranty":{"years":2}}'),
  (2,'Chair',2,100,40,'{"brand":"Oak"}'),(3,'Desk',2,300,150,NULL);
INSERT INTO dm_biz_test.orders VALUES (1,'2026-01-10 10:00+00','completed'),(2,'2026-02-15 10:00+00','completed'),
  (3,'2026-04-05 10:00+00','completed');
INSERT INTO dm_biz_test.order_items VALUES (1,1,1,2,2000),(2,1,2,5,500),(3,2,3,2,600),(4,3,1,1,1000);
INSERT INTO dm_biz_test.refunds VALUES (1,1,'2026-02-01',100);
INSERT INTO dm_biz_test.expenses VALUES (1,'2026-01-31','rent',300),(2,'2026-02-28','rent',300),(3,'2026-04-30',NULL,NULL);
CREATE VIEW dm_biz_test.product_sales AS SELECT p.product_name, sum(i.line_total) AS total_sales
  FROM dm_biz_test.order_items i JOIN dm_biz_test.products p USING (product_id) GROUP BY 1;

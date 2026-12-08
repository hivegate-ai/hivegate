-- PostgreSQL initialization for HiveGate MCP Toolbox example
-- Demonstrates least-privilege read-only role and Row-Level Security (RLS).

CREATE TABLE IF NOT EXISTS customers (
    id SERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS orders (
    id SERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL,
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    amount NUMERIC(10, 2) NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Seed data for Alice and Bob
INSERT INTO customers (owner_id, name, email) VALUES
    ('alice', 'Alice Customer 1', 'c1@alice.example.com'),
    ('alice', 'Alice Customer 2', 'c2@alice.example.com'),
    ('bob', 'Bob Customer 1', 'c1@bob.example.com'),
    ('bob', 'Bob Customer 2', 'c2@bob.example.com');

INSERT INTO orders (owner_id, customer_id, amount, status) VALUES
    ('alice', 1, 120.50, 'paid'),
    ('alice', 2, 75.00, 'pending'),
    ('bob', 3, 250.00, 'paid'),
    ('bob', 4, 40.00, 'shipped');

-- Least-privilege read-only role (cannot bypass RLS, cannot mutate data)
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hivegate_ro') THEN
        CREATE ROLE hivegate_ro WITH LOGIN PASSWORD 'hivegate_ro_password' NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO hivegate_ro;
GRANT SELECT ON customers, orders TO hivegate_ro;

-- Enable Row-Level Security as defense-in-depth
ALTER TABLE customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE orders ENABLE ROW LEVEL SECURITY;

CREATE POLICY customers_owner_isolation ON customers
    FOR SELECT
    TO hivegate_ro
    USING (owner_id = current_setting('app.current_user_id', true) OR current_setting('app.current_user_id', true) IS NULL);

CREATE POLICY orders_owner_isolation ON orders
    FOR SELECT
    TO hivegate_ro
    USING (owner_id = current_setting('app.current_user_id', true) OR current_setting('app.current_user_id', true) IS NULL);

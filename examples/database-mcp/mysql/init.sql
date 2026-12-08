-- MySQL initialization for HiveGate MCP Toolbox example
-- Demonstrates least-privilege read-only account.

CREATE TABLE IF NOT EXISTS customers (
    id INT AUTO_INCREMENT PRIMARY KEY,
    owner_id VARCHAR(255) NOT NULL,
    name VARCHAR(255) NOT NULL,
    email VARCHAR(255) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_customers_owner (owner_id)
);

CREATE TABLE IF NOT EXISTS orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    owner_id VARCHAR(255) NOT NULL,
    customer_id INT NOT NULL,
    amount DECIMAL(10, 2) NOT NULL,
    status VARCHAR(64) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_orders_owner (owner_id),
    CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE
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

-- Least-privilege read-only account
CREATE USER IF NOT EXISTS 'hivegate_ro'@'%' IDENTIFIED BY 'hivegate_ro_password';
GRANT SELECT ON appdb.customers TO 'hivegate_ro'@'%';
GRANT SELECT ON appdb.orders TO 'hivegate_ro'@'%';
FLUSH PRIVILEGES;

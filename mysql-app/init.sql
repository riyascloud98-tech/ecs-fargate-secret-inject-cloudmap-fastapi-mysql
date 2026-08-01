CREATE TABLE IF NOT EXISTS items (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    description VARCHAR(500),
    price DECIMAL(10, 2) NOT NULL DEFAULT 0
);

INSERT INTO items (name, description, price) VALUES
    ('Sample Widget', 'Seed data created by mysql-app init.sql', 9.99),
    ('Sample Gadget', 'Second seed row for demo purposes', 19.99);

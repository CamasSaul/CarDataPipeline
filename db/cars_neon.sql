-- Processed cars table for Neon cloud database.
-- id_raw_car_data references the local raw_car_data row by convention; the
-- databases are separate, so this cannot be enforced as a PostgreSQL FK.

CREATE TABLE IF NOT EXISTS cars (
   id_car SERIAL PRIMARY KEY,
   id_raw_car_data INTEGER NOT NULL UNIQUE,
   make TEXT,
   model TEXT,
   trim TEXT,
   body_type TEXT,
   year INTEGER
      CHECK (year IS NULL OR year > 0),
   price INTEGER
      CHECK (price IS NULL OR price >= 0),
   mileage INTEGER
      CHECK (mileage IS NULL OR mileage >= 0),
   fuel_type TEXT,
   transmission TEXT,
   color TEXT,
   location TEXT,
   created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cars_year ON cars(year);
CREATE INDEX IF NOT EXISTS idx_cars_price ON cars(price);
CREATE INDEX IF NOT EXISTS idx_cars_make_model ON cars(make, model);

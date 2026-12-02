-- CardataScraper database schema
-- Complete local schema: scraping, processing, normalization, and metrics.
-- Tables: web_sources, raw_posts, raw_car_data, field_validations,
--         metrics_processor, metrics_scraper
-- Processed cars are stored in Neon cloud only (db/cars_neon.sql).

-- ============================================================
-- Data sources (Facebook groups, etc.)
-- ============================================================

CREATE TABLE IF NOT EXISTS web_sources (
   id_web_src SERIAL PRIMARY KEY,
   url TEXT UNIQUE NOT NULL,
   title TEXT,
   last_scraped_at TIMESTAMPTZ,
   status TEXT NOT NULL DEFAULT 'active'
      CHECK (status IN ('active', 'paused', 'blocked')),
   scrape_interval INTEGER NOT NULL DEFAULT 3600
      CHECK (scrape_interval > 0)
);

-- ============================================================
-- Raw posts extracted by the scraper
-- ============================================================

CREATE TABLE IF NOT EXISTS raw_posts (
   id_raw_post SERIAL PRIMARY KEY,
   id_web_source INTEGER NOT NULL
      REFERENCES web_sources(id_web_src),
   raw_text TEXT,
   hash TEXT UNIQUE,
   scraped_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
   process_status TEXT NOT NULL DEFAULT 'raw'
      CHECK (process_status IN ('raw', 'invalid', 'error', 'processed', 'pending')),
   invalid_count INTEGER NOT NULL DEFAULT 0
      CHECK (invalid_count >= 0),
   last_processed_at TIMESTAMPTZ
);

-- ============================================================
-- Raw car data from Ollama before Kev normalization
-- ============================================================

CREATE TABLE IF NOT EXISTS raw_car_data (
    id_raw_car_data SERIAL PRIMARY KEY,
    id_raw_post INTEGER NOT NULL REFERENCES raw_posts(id_raw_post) ON DELETE CASCADE,
    ollama_json JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'normalized', 'failed', 'skipped', 'invalid')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    process_at TIMESTAMPTZ,
    skipped_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_raw_car_data_status ON raw_car_data(status);
CREATE INDEX IF NOT EXISTS idx_raw_car_data_id_raw_post ON raw_car_data(id_raw_post);

-- ============================================================
-- Field validations for Kev normalization
-- Stores valid values per field in JSONB format
-- general_normalization.json overrides these rules for its fields
-- ============================================================

CREATE TABLE IF NOT EXISTS field_validations (
    id SERIAL PRIMARY KEY,
    field_name TEXT NOT NULL UNIQUE,
    validation_rules JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO field_validations (field_name, validation_rules) VALUES
(
    'fuel_type',
    '{"valid":["Gasolina","Diésel","Híbrido","Eléctrico","Gas","No especificado"],"invalid":[]}'
),
(
    'body_type',
    '{"valid":["Sedan","SUV","Pickup","Hatchback","Coupe","Convertible","Wagon","Minivan","Van","Crossover","Off-road vehicle","Other","Unspecified"],"aliases":{"Pick-up":"Pickup","Pick up":"Pickup","Sport utility vehicle":"SUV","Station wagon":"Wagon"},"candidates":{"Sedan":"Passenger car with a separate trunk","SUV":"Sport utility vehicle","Pickup":"Vehicle with an open cargo bed","Hatchback":"Passenger car with a rear hatch door","Coupe":"Two-door passenger car with a fixed roof","Convertible":"Vehicle with a retractable or removable roof","Wagon":"Passenger car with an extended rear cargo area","Minivan":"Van designed for passengers","Van":"Van-style vehicle","Crossover":"Crossover utility vehicle","Off-road vehicle":"Vehicle primarily designed for off-road use","Other":"Another body style not listed","Unspecified":"Body style not specified"}}'
),
(
    'transmission',
    '{"valid":["Automática","Manual","CVT","No especificado"],"invalid":[]}'
),
(
    'location',
    '{"country":["México","EE.UU."],"state":["Jalisco","CDMX","EdoMex","Querétaro"],"city":["Guadalajara","Querétaro"],"locality":["Ciudad del Sol"]}'
),
(
    'color',
    '{"finishes":["metallic","mate","pearl","satin"],"base_colors":["black","red","blue","white","gray","silver"],"examples":["metallic black","mate red"]}'
)
ON CONFLICT (field_name) DO NOTHING;

-- ============================================================
-- Metrics for each batch processing run (processor worker)
-- ============================================================

CREATE TABLE IF NOT EXISTS metrics_processor (
   id_metric_processor SERIAL PRIMARY KEY,
   created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
   batch_id TEXT NOT NULL,
   posts_queued INTEGER NOT NULL DEFAULT 0
      CHECK (posts_queued >= 0),
   posts_processed INTEGER NOT NULL DEFAULT 0
      CHECK (posts_processed >= 0),
   posts_failed INTEGER NOT NULL DEFAULT 0
      CHECK (posts_failed >= 0),
   posts_no_car INTEGER NOT NULL DEFAULT 0
      CHECK (posts_no_car >= 0),
   processing_time_seconds NUMERIC(10,4) NOT NULL DEFAULT 0
      CHECK (processing_time_seconds >= 0),
   error_message TEXT,
   CHECK (
      posts_queued = posts_processed + posts_failed + posts_no_car
   )
);

CREATE INDEX IF NOT EXISTS idx_metrics_processor_created_at ON metrics_processor(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_metrics_processor_batch_id ON metrics_processor(batch_id);

-- ============================================================
-- Metrics for each scrape process (one row per worker per task)
-- ============================================================

CREATE TABLE IF NOT EXISTS metrics_scraper (
   id_metric_scraper SERIAL PRIMARY KEY,
   created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
   id_web_source INTEGER NOT NULL
      REFERENCES web_sources(id_web_src),
   task_id TEXT NOT NULL,
   worker_id TEXT NOT NULL,
   process_status TEXT NOT NULL
      CHECK (process_status IN ('success', 'partial', 'failed')),
   scraping_time_seconds NUMERIC(10,4) NOT NULL
      CHECK (scraping_time_seconds >= 0),
   db_insert_time_seconds NUMERIC(10,4) NOT NULL DEFAULT 0
      CHECK (db_insert_time_seconds >= 0),
   scraped_posts_count INTEGER NOT NULL
      CHECK (scraped_posts_count >= 0),
   new_rows_count INTEGER NOT NULL
      CHECK (new_rows_count >= 0),
   invalid_rows_count INTEGER NOT NULL
      CHECK (invalid_rows_count >= 0),
   duplicated_rows_count INTEGER NOT NULL
      CHECK (duplicated_rows_count >= 0),
   error_message TEXT,
   CHECK (
      scraped_posts_count =
      new_rows_count + invalid_rows_count
   )
);

-- ============================================================
-- Seed data: pre-configured Facebook group sources
-- ============================================================

INSERT INTO web_sources (url, title) VALUES
('https://www.facebook.com/groups/2802491423342198', 'Autos en Venta Querétaro'),
('https://www.facebook.com/groups/1712927538960670', 'venta y cambio de autos Querétaro (particulares). no coyotes .'),
('https://www.facebook.com/groups/AUTOSencalientequeretaro', 'TIANGUIS DE AUTOS QUERETARO'),
('https://www.facebook.com/groups/716816581684989', 'Venta de autos Querétaro'),
('https://www.facebook.com/groups/1622108988029969', 'Autos Baratos Qro'),
('https://www.facebook.com/groups/1854186328370166', 'TIANGUIS DE AUTOS BORDO DE XOCHIACA estado de México cdmx y área metropolit'),
('https://www.facebook.com/groups/133600087369870', 'Compra venta AUTOS, MOTOS y mas, CDMX y Edo Mex'),
('https://www.facebook.com/groups/2378756642204014', 'Compra Venta De Autos DF (CDMX)'),
('https://www.facebook.com/groups/1248399402506400', 'Compra y Venta De Autos CDMX'),
('https://www.facebook.com/groups/269312889919304', 'Venta Autos Usados Ciudad de México y Área Metropolitana.'),
('https://www.facebook.com/groups/331799897583115', 'Compra, Venta y Cambio de autos en Naucalpan, México y CDMX'),
('https://www.facebook.com/groups/363575315587026', 'compra venta y cambio de autos baratos de maximo $40, 000 cdmx y edomex'),
('https://www.facebook.com/groups/1689516407780071', 'AUTOS USADOS CDMX'),
('https://www.facebook.com/groups/162220307170376', 'compra venta y trueke de carros motos y mas cdmx'),
('https://www.facebook.com/groups/920844447967954', 'VENTA DE AUTOS EN ZONA NORTE DEL ESTADO DE MÉXICO.....'),
('https://www.facebook.com/groups/324312935374796', 'Ventas de Carros CDMX Y EDO de Mexico'),
('https://www.facebook.com/groups/9442059612583069', 'Autos Legalizados CDMX | Compra y Venta 🇲🇽🇺🇸'),
('https://www.facebook.com/groups/1510226229630652', 'VENTA AUTOS Y CAMIONETAS CDMX Y EDOMEX'),
('https://www.facebook.com/groups/1317881745658656', 'COMPRA VENTA SEMINUEVOS PREMIUM CDMX-CUERNAVACA'),
('https://www.facebook.com/groups/1113891612067211', 'Compra Venta Autos y motos CDMX'),
('https://www.facebook.com/groups/934015853335604', 'Auto Ventas Mexico'),
('https://www.facebook.com/groups/1870727979913955', 'COMPRA Y VENTA DE SEMINUEVOS CDMX Y EDOMEX.'),
('https://www.facebook.com/groups/198991464363835', 'Compra/Venta de autos y motos - CDMX y alrededores.'),
('https://www.facebook.com/groups/1789109708037430', 'Compra-venta de autos con fallas y refacciones CDMX-Edo.Mex'),
('https://www.facebook.com/groups/5716309508382001', 'Venta de Autos CDMX zona oriente'),
('https://www.facebook.com/groups/mercadolibredfyestadodemexico', 'Mercado libre df y estado de mexico compra venta cambia donaciones de todo'),
('https://www.facebook.com/groups/1442004119392009', 'OUTLET VENTA DE AUTOS Y MOTOS CDMX Y EDO DE MEX'),
('https://www.facebook.com/groups/727490244000161', 'Compra, venta y cambios de autos en DF y colindantes.'),
('https://www.facebook.com/groups/4904935302967400', '🏴AUTOS DE SEGURO Y SEMINUEVOS 🏴'),
('https://www.facebook.com/groups/autosjaliscocompraventa/', 'Autos Jalisco Compra / Venta'),
('https://www.facebook.com/groups/1078229908938523/', 'Autos Guadalajara compra venta'),
('https://www.facebook.com/groups/tianguisdelautogdl/', 'tianguis del auto guadalajara jalisco'),
('https://www.facebook.com/groups/551369098244105/', 'Compra Venta De Autos GDL'),
('https://www.facebook.com/groups/794036727298043/', 'Autos, Camionetas y Motos a la venta en Jalisco.'),
('https://www.facebook.com/groups/367088049202704/', 'Compra Venta de Autos en Guadalajara'),
('https://www.facebook.com/groups/autosamericanos/', 'AUTOS AMERICANOS Y MEXICANOS.'),
('https://www.facebook.com/groups/327897201413542/', 'Solo autos segunda mano GDL'),
('https://www.facebook.com/groups/104020753101865/', 'COMPRA-VENDE AUTOS (GDL)'),
('https://www.facebook.com/groups/soloautosguadalajara/', 'solo autos tianguis guadalajara venta & compra'),
('https://www.facebook.com/groups/autosencolima/', 'Colima Autos Usados Compra-Venta'),
('https://www.facebook.com/groups/AutosUsadosGuadalajara/', 'Autos Usados Guadalajara'),
('https://www.facebook.com/groups/603634218519378/', 'COMPRA Y VENTA DE AUTOS PREMIUM GUADALAJARA'),
('https://www.facebook.com/groups/462942363875320/', 'SOLO AUTOS (GDL-ZMG) (COMPRA-VENTA)'),
('https://www.facebook.com/groups/587615601399389/', 'Compra y venta de autos camiones y camionetas en Guadalajara'),
('https://www.facebook.com/groups/188505073053780/', 'Venta de autos Guadalajara'),
('https://www.facebook.com/groups/479753455481580/', 'compra-venta SOLO AUTOS en Zapopan y zonas cercanas.'),
('https://www.facebook.com/groups/226552617001880/', 'carros en venta Guadalajara y alrrededores'),
('https://www.facebook.com/groups/1447253595507913/', '🇲🇽 Compra y venta Chevrolet Silverado Guadalajara'),
('https://www.facebook.com/groups/457261592455902/', 'Venta de vehículos seminuevos en Guadalajara Jalisco'),
('https://www.facebook.com/groups/808850166658710/', 'COMPRA-VENTA DE SEMINUEVOS GUADALAJARA-JAL'),
('https://www.facebook.com/groups/656268335617031/', 'compra y venta de vehículos Guadalajara'),
('https://www.facebook.com/groups/611848495665628/', 'Autos compra venta GDL'),
('https://www.facebook.com/groups/586623906994613/', 'AUTOS EN VENTA TODO GUADALAJARA'),
('https://www.facebook.com/groups/719483098924112/', 'Autos Guadalajara'),
('https://www.facebook.com/groups/626957494429994/', 'AUTOS USADOS GUADALAJARA (ZMG)'),
('https://www.facebook.com/groups/1592677814372217/', 'GDL AutoVentas (menos de 60,000)'),
('https://www.facebook.com/groups/227077470809145/', 'Compra y vende autos En Guadalajara'),
('https://www.facebook.com/groups/1046280152160959/', 'Vende Tu Carro Guadalajara'),
('https://www.facebook.com/groups/781271768553007/', 'Compra Venta de Autos en Guadalajara'),
('https://www.facebook.com/groups/296679321191798/', 'AUTOS BARATOS MONTERREY!!'),
('https://www.facebook.com/groups/219267166431385/', 'autos usados y baratos monterrey'),
('https://www.facebook.com/groups/1328135038406883/', 'Compra y Venta de Autos N.L.'),
('https://www.facebook.com/groups/516226663001994/', 'Carros en Venta Monterrey N.L.'),
('https://www.facebook.com/groups/comprayventadeautosenmonterrey2022/', 'Compra y Venta de Autos en Monterrey'),
('https://www.facebook.com/groups/173659566164621/', 'Compra y venta de autos en Monterrey'),
('https://www.facebook.com/groups/755492565141077/', 'Tianguis de Autos Monterrey y alrededores'),
('https://www.facebook.com/groups/245776645976960/', 'Compra y venta de carros mty 🚘🚐'),
('https://www.facebook.com/groups/AUTOTIANGUISS/', 'Autos baratos Monterrey y área metropolitana'),
('https://www.facebook.com/groups/COMPRAVENTADEAUTOSMTYAREAMETROPOLITANA/', 'COMPRA VENTA DE AUTOS Y DE TODO EN MONTERREY Y SU AREA METROPOLITANA'),
('https://www.facebook.com/groups/715810595558351/', 'COMPRA Y VENTA DE AUTOS, CAMIONETAS Y MOTOS EN MONTERREY N.L'),
('https://www.facebook.com/groups/171592963574495/', 'Compra y venta de autos usados en mty'),
('https://www.facebook.com/groups/2302734949815437/', 'autos de 15 mil a 25 mil Monterrey'),
('https://www.facebook.com/groups/881456749392024/', 'Vende tu auto monterrey'),
('https://www.facebook.com/groups/1070946847616993/', 'Compra y venta de Carros!🚘'),
('https://www.facebook.com/groups/546623149964500/', 'compra venta de autos de oportunidad en Monterrey y sus alrededores'),
('https://www.facebook.com/groups/1461585637425906/', 'Compra y venta de autos y camionetas san Nicolás'),
('https://www.facebook.com/groups/1292945895776706/', 'EL TIANGUIS DEL AUTOMOVIL 2 DE NUEVO LEÓN'),
('https://www.facebook.com/groups/1970609319968809/', 'carros baratos monterrey'),
('https://www.facebook.com/groups/468218536593269/', 'Compra - Venta de Autos Monterrey'),
('https://www.facebook.com/groups/1655375261180118/', 'SIN COYOTES MONTERREY (compra y venta de autos en Monterrey)'),
('https://www.facebook.com/groups/419639015239130/', 'EL TIANGUIS DEL AUTOMOVIL DE NUEVO LEON'),
('https://www.facebook.com/groups/1785963508350629/', 'Autos Monterrey Compra y Venta'),
('https://www.facebook.com/groups/117466205626409/', 'AUTOS MONTERREY COMPRA-VENTA'),
('https://www.facebook.com/groups/412089900589835/', 'COMPRA-VENTA DE AUTOS Y CAMIONETAS EN APODACA'),
('https://www.facebook.com/groups/768455760200286/', 'Compra y venta de Autos y Camiones 3 1/2 Monterrey N.L'),
('https://www.facebook.com/groups/1406652866246930/', 'Compra Venta De Autos Monterrey'),
('https://www.facebook.com/groups/615334435165777/', 'Compra y Venta de autos Monterrey'),
('https://www.facebook.com/groups/1171879760658421/', 'Autos Monterrey Compra Venta'),
('https://www.facebook.com/groups/585152908284524/', 'Compra y venta de autos baratos en Monterrey'),
('https://www.facebook.com/groups/1585332178248830/', 'compra y venta de autos de oportunidad monterrey nuevoleon 🚘 2.o'),
('https://www.facebook.com/groups/391208857927333/', 'Autos baratos en Monterrey'),
('https://www.facebook.com/groups/800024116782293/', 'Compra y Venta de Autos Monterrey'),
('https://www.facebook.com/groups/1848066582015467/', 'compra y venta de autos baratos monterrey'),
('https://www.facebook.com/groups/745441348929289/', 'compra y venta de autos en Nuevo leon'),
('https://www.facebook.com/groups/2865519516812571/', 'carros baratos Monterrey'),
('https://www.facebook.com/groups/767795708365359/', 'Autos Monterrey'),
('https://www.facebook.com/groups/1710304245863400/', 'compra y venta de autos monterrey'),
('https://www.facebook.com/groups/1485161035086088/', 'Compra y Venta de Autos en Monterrey'),
('https://www.facebook.com/groups/1227145674361244/', 'Venta de autos Monterrey'),
('https://www.facebook.com/groups/autosenmonterrey/', 'VENDE TU AUTO EN MONTERREY (regiomotor.com.mx)'),
('https://www.facebook.com/groups/418509641949589/', 'Compra Y Venta De Autos En Monterrey'),
('https://www.facebook.com/groups/3896231893961494/', 'Monterrey Compra Y Venta 🛒'),
('https://www.facebook.com/groups/2964630977051006/', 'Compra y Venta De Autos Usados Juárez -Gpe-Mty'),
('https://www.facebook.com/groups/233371193446710/', 'Sólo Venta de autos en Monterrey'),
('https://www.facebook.com/groups/956235551153696/', 'Solo Honda monterrey compra y venta de autos y piezas en Monterrey'),
('https://www.facebook.com/groups/1554533384720942/', 'AUTOS USADOS COMPRA Y VENTA MONTERREY Y AREA METROPOLITANA OFICIAL'),
('https://www.facebook.com/groups/2485497911779986/', 'autos comerciales monterrey compra y venta'),
('https://www.facebook.com/groups/130955860935189/', 'Autos Baratos Monterrey'),
('https://www.facebook.com/groups/2090591714437634/', 'Autos en Guadalupe y Juárez máximo 30 mil'),
('https://www.facebook.com/groups/1786365234971890/', 'VENTA DE AUTOS , CAMIONETAS Y MAS MONTERREY'),
('https://www.facebook.com/groups/1325605664184499/', '�Autos En Venta Monterrey �'),
('https://www.facebook.com/groups/752000208271396/', 'Venta de Autos Nuevos y Seminuevos Monterrey'),
('https://www.facebook.com/groups/411099926587117/', 'Ventas de autos en monterrey'),
('https://www.facebook.com/groups/749469438728805/', 'VENTA DE CARROS Y MOTOS EN MONTERREY Y ALREDEDORES'),
('https://www.facebook.com/groups/640803166080920/', 'Tianguis de Automóviles Monterrey N. L.'),
('https://www.facebook.com/groups/1647570145498799/', 'COMPRA VENTA DE AUTOS MONTERREY'),
('https://www.facebook.com/groups/874548227467268/', 'AUTOS DE OPORTUNIDAD BUENOS, BONITOS, BARATOS MONTERREY N.L. Y SUS ALREDEDO')
ON CONFLICT (url) DO NOTHING;

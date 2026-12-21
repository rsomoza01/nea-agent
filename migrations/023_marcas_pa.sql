-- 023_marcas_pa.sql — Marcas comerciales → principio activo.
--
-- POR QUÉ EXISTE. El registro del INHRR (`medicamentos_inhrr`) NO trae el nombre comercial de
-- forma fiable: en unos productos el `nombre` es la marca (NEBLUM, ASPIRINA, LOSEC, AUGMENTIN,
-- CLARITYNE) y en otros es el genérico con la forma farmacéutica (LEVOTIROXINA SODICA 100 mcg
-- TABLETAS). Medido el 2026-12-21 sobre 15 marcas conocidas: **10 resuelven y 5 no**
-- (Eutirox, Amoxidal, Tapsin, Dolocordralan, Glucophage). Para esas no hay prefijo que buscar:
-- la marca no está en el documento.
--
-- Esta tabla cubre justo ese hueco: se consulta SOLO cuando el registro no resolvió nada, y solo
-- para poder decirle al cliente qué principio activo es y qué hay de eso en el inventario.
--
-- REGLAS DE LA SEMILLA:
--   1. Solo marcas con principio activo INEQUÍVOCO. Nada de combinaciones dudosas (por eso no
--      están Tapsin ni Dolocordralan: sus variantes llevan composiciones distintas).
--   2. El valor es el principio activo en la grafía del catálogo (sin sal, en minúsculas), que es
--      con la que se busca en `products-providers`.
--   3. Un par equivocado aquí SÍ puede engañar al cliente (a diferencia de `med_aliases`, que solo
--      cubre erratas y nunca esconde un resultado). Ante la duda, no se siembra.
--
-- Idempotente: ON CONFLICT DO NOTHING, para no pisotear lo que el equipo ajuste.

CREATE TABLE IF NOT EXISTS marcas_pa (
    marca           TEXT PRIMARY KEY,          -- marca comercial (normalizada, minúsculas)
    principio_activo TEXT NOT NULL,            -- principio activo en la grafía del catálogo
    nota            TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_marcas_pa_pa ON marcas_pa (principio_activo);

INSERT INTO marcas_pa (marca, principio_activo, nota) VALUES
    ('eutirox',     'levotiroxina',              'Merck; el registro solo lo tiene como LEVOTIROXINA SODICA'),
    ('glucophage',  'metformina',                'Merck; registrado como METFORMINA'),
    ('amoxidal',    'amoxicilina',               'Roemmers; registrado como AMOXICILINA'),
    ('novalgina',   'metamizol',                 'dipirona (metamizol sódico)'),
    ('buscapina',   'butilescopolamina',         'Boehringer'),
    ('ventolin',    'salbutamol',                'GSK'),
    ('lasix',       'furosemida',                'sanofi'),
    ('aldactone',   'espironolactona',           'Pfizer'),
    ('flagyl',      'metronidazol',              'sanofi'),
    ('lipitor',     'atorvastatina',             'Pfizer'),
    ('norvasc',     'amlodipina',                'Pfizer'),
    ('zocor',       'simvastatina',              'MSD'),
    ('crestor',     'rosuvastatina',             'AstraZeneca'),
    ('cozaar',      'losartan',                  'MSD'),
    ('januvia',     'sitagliptina',              'MSD'),
    ('xarelto',     'rivaroxaban',               'Bayer'),
    ('eliquis',     'apixaban',                  'BMS/Pfizer'),
    ('plavix',      'clopidogrel',               'sanofi'),
    ('ezetrol',     'ezetimiba',                 'MSD')
ON CONFLICT (marca) DO NOTHING;

-- Ejecutar en Supabase SQL Editor
-- Tabla para registrar pronosticos y resultados reales

CREATE TABLE IF NOT EXISTS pronosticos (
    id              BIGSERIAL PRIMARY KEY,
    usuario_id      INTEGER,
    local           TEXT NOT NULL,
    visitante       TEXT NOT NULL,
    liga            TEXT NOT NULL,
    fecha           DATE NOT NULL,
    p_local         FLOAT NOT NULL,
    p_empate        FLOAT NOT NULL,
    p_visitante     FLOAT NOT NULL,
    p_over25        FLOAT,
    p_btts          FLOAT,
    peso_elo        FLOAT,
    prediccion      TEXT NOT NULL,  -- 'LOCAL', 'EMPATE', 'VISITANTE'
    resultado_real  TEXT,           -- NULL hasta que se actualice, luego 'LOCAL'/'EMPATE'/'VISITANTE'
    correcto        BOOLEAN,        -- NULL hasta conocer resultado
    match_id_api    INTEGER,        -- ID del partido en football-data.org para buscar resultado
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- Indice para buscar partidos por fecha
CREATE INDEX IF NOT EXISTS idx_pronosticos_fecha ON pronosticos(fecha);
-- Indice para buscar partidos sin resultado aun
CREATE INDEX IF NOT EXISTS idx_pronosticos_sin_resultado ON pronosticos(resultado_real) WHERE resultado_real IS NULL;

-- Catálogo de Productos (producto terminado).
-- Ejecutar UNA VEZ en Supabase Studio (SQL Editor). Es seguro volver a correrlo.
--
-- La foto va en su propia columna y la lista no la descarga (se pide aparte
-- por /api/productos/<id>/foto); tiene_foto indica si hay una.

create table if not exists productos (
  id            bigserial primary key,
  numero_parte  text default '',
  descripcion   text not null,
  cantidad      numeric default 0,
  costo         numeric default 0,
  referencia    text default '',
  extras        jsonb default '[]'::jsonb,   -- campos libres: [{"campo": "X", "valor": "..."}]
  notas         text default '',
  foto_b64      text default '',
  tiene_foto    boolean default false,
  creado_por    text default '',
  creado        timestamptz default now(),
  actualizado   timestamptz default now()
);

-- Número de parte único (los vacíos se permiten repetidos)
create unique index if not exists productos_numero_parte_uk
  on productos (upper(numero_parte)) where numero_parte <> '';

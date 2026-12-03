-- Modulo "Alta de nuevos materiales" (formato Anexo 1).
-- Ejecutar UNA VEZ en Supabase Studio (SQL Editor). Es seguro volver a correrlo.

create table if not exists altas_producto (
  id          text primary key,             -- ALT0001
  folio       integer,
  data        text,                          -- JSON con el formulario y las firmas
  created_at  timestamptz default now()
);

create index if not exists ix_altas_producto_folio on altas_producto (folio desc);

notify pgrst, 'reload schema';

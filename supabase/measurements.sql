-- Shared table for angle-deviation measurements submitted by web viewers.
-- Run once in the Supabase SQL Editor (project → SQL Editor → New query).
--
-- The viewer calls PostgREST with the anon/publishable key, so RLS is what
-- keeps this safe: browsers can INSERT and SELECT measurements, but cannot
-- UPDATE or DELETE them. The service-role key used by the upload scripts is
-- never sent to the browser.

create table if not exists public.synagogue_measurements (
  id                     uuid primary key default gen_random_uuid(), -- client-generated; retries reuse it
  contributor_id         uuid not null,                              -- random per-browser id, no personal data
  osm_type               text not null default 'osm',
  osm_id                 text not null,
  name                   text,
  city                   text,
  latitude               double precision,
  longitude              double precision,
  target_azimuth_deg     double precision,
  measured_azimuth_deg   double precision not null,
  deviation_deg          double precision not null,
  start_x_fraction       double precision not null,
  start_y_fraction       double precision not null,
  end_x_fraction         double precision not null,
  end_y_fraction         double precision not null,
  image_width_px         integer,
  image_height_px        integer,
  measured_at            timestamptz not null,
  created_at             timestamptz not null default now(),
  constraint synagogue_measurements_osm_id_not_empty check (osm_id <> '')
);

create index if not exists synagogue_measurements_osm_idx
  on public.synagogue_measurements (osm_type, osm_id);

create index if not exists synagogue_measurements_measured_at_idx
  on public.synagogue_measurements (measured_at desc);

alter table public.synagogue_measurements enable row level security;

drop policy if exists "measurements_insert_public" on public.synagogue_measurements;
create policy "measurements_insert_public" on public.synagogue_measurements
  for insert to anon, authenticated
  with check (true);

drop policy if exists "measurements_select_public" on public.synagogue_measurements;
create policy "measurements_select_public" on public.synagogue_measurements
  for select to anon, authenticated
  using (true);

-- No UPDATE/DELETE policy for anon/authenticated: only the service role can
-- edit or remove rows. The viewer sends `Prefer: resolution=ignore-duplicates`
-- with its client-generated id, so repeated syncs do not create duplicates.

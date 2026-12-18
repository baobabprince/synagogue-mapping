// Browser-safe configuration for the synagogue viewer.
//
// Copy the project's anon / publishable key from Supabase Dashboard →
// Project Settings → API into `supabaseKey` below. NEVER put a service-role
// key (sb_secret_...) here: this file is public and is served to every visitor.
// Row Level Security in supabase/measurements.sql controls what browsers can do.
//
// Leave the values empty to keep measurements in this browser only.
window.SYNAGOGUE_CONFIG = {
  supabaseUrl: '',                       // e.g. https://xxxx.supabase.co
  supabaseKey: '',                       // anon / sb_publishable_... key
  measurementsTable: 'synagogue_measurements',
};

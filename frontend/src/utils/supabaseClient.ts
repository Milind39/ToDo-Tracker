import { createClient } from '@supabase/supabase-js';

const supabaseUrl = "REDACTED_SECRET";
const supabaseAnonKey = 'REDACTED_SECRET';

export const supabase = createClient(supabaseUrl, supabaseAnonKey);

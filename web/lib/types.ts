export type Provider = {
  id: string;
  name: string;
  provider: string;
  status: string;
  secret_ref: string | null;
  secret_configured: boolean | null;
  allowed_models: string[];
  created_at: string;
  health: string;
  reason?: string;
  circuit?: string;
};

export const API_BASE: string = (
  import.meta.env.VITE_API_BASE || 'https://pms-zeta-livid.vercel.app'
).replace(/\/+$/, '');

export const STATUS_POLL_INTERVAL_MS = 4000;
export const APP_PHASE_LABEL = 'Phase 1 · Read-Only';

-- Add a non-retryable in-flight state for atomic SMS dispatch claims.
-- A worker must win PENDING -> PROCESSING before calling the SMS provider.
ALTER TYPE public.notification_status ADD VALUE IF NOT EXISTS 'PROCESSING';

-- Atomically claim a single pending SMS notification for one dispatcher.
CREATE OR REPLACE FUNCTION public.claim_pending_notification(p_notification_id uuid)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    UPDATE public.notifications
       SET status = 'PROCESSING',
           updated_at = now(),
           failure_reason = 'Dispatch claimed; provider outcome pending.'
     WHERE id = p_notification_id
       AND channel = 'SMS'
       AND status = 'PENDING';

    RETURN FOUND;
END;
$$;

REVOKE ALL ON FUNCTION public.claim_pending_notification(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.claim_pending_notification(uuid) TO service_role;

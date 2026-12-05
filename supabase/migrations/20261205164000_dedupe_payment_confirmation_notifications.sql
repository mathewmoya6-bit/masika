-- A payment can have only one confirmation SMS notification, even if Safaricom retries callbacks.
CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_payment_confirmation
    ON public.notifications (payment_id)
    WHERE payment_id IS NOT NULL
      AND notification_type = 'PAYMENT_CONFIRMATION';

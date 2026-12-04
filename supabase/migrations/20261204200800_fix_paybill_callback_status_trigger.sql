-- Fix server-side PayBill processing without weakening staff-only member APIs.
-- The payment trigger runs for Safaricom callbacks (service role, no auth.uid()).
-- It must not call calculate_member_status(), which intentionally requires staff auth.

CREATE OR REPLACE FUNCTION public.refresh_member_status_after_payment(p_member_id uuid)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
    v_registration_paid boolean;
    v_existing_status text;
    v_status text;
    v_consecutive_missed integer := 0;
    v_period record;
BEGIN
    IF p_member_id IS NULL THEN
        RETURN NULL;
    END IF;

    SELECT COALESCE(m.registration_fee_paid, false), upper(COALESCE(m.status, ''))
      INTO v_registration_paid, v_existing_status
      FROM public.members AS m
     WHERE m.id = p_member_id;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    -- Payment events must never reactivate a manually suspended or cancelled member.
    IF v_existing_status IN ('SUSPENDED', 'CANCELLED') THEN
        RETURN v_existing_status;
    END IF;

    IF NOT v_registration_paid THEN
        v_status := 'PENDING';
    ELSE
        FOR v_period IN
            SELECT mp.amount_due, mp.amount_paid
              FROM public.member_payment_periods AS mp
             WHERE mp.member_id = p_member_id
               AND COALESCE(mp.period_start_date, mp.period_month)
                   <= date_trunc('month', CURRENT_DATE)::date
             ORDER BY COALESCE(mp.period_start_date, mp.period_month) DESC
        LOOP
            EXIT WHEN COALESCE(v_period.amount_paid, 0) >= COALESCE(v_period.amount_due, 0);
            v_consecutive_missed := v_consecutive_missed + 1;
        END LOOP;

        v_status := CASE
            WHEN v_consecutive_missed >= 2 THEN 'DORMANT'
            ELSE 'ACTIVE'
        END;
    END IF;

    UPDATE public.members
       SET status = v_status,
           member_status = v_status::public.member_status,
           updated_at = now()
     WHERE id = p_member_id;

    RETURN v_status;
END;
$function$;

REVOKE ALL ON FUNCTION public.refresh_member_status_after_payment(uuid)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.refresh_member_status_after_payment(uuid)
    TO service_role;

-- Replace the old trigger handler which called refresh_member_status() and
-- calculate_member_status(), both of which require an interactive staff session.
CREATE OR REPLACE FUNCTION public.payment_status_update_member()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
    IF NEW.member_id IS NOT NULL THEN
        PERFORM public.refresh_member_status_after_payment(NEW.member_id);
    END IF;

    -- If a payment is reassigned, refresh the previous member as well.
    IF TG_OP = 'UPDATE' THEN
        IF OLD.member_id IS NOT NULL
           AND OLD.member_id IS DISTINCT FROM NEW.member_id
        THEN
            PERFORM public.refresh_member_status_after_payment(OLD.member_id);
        END IF;
    END IF;

    RETURN NEW;
END;
$function$;

-- No direct client execution: this function is intended to run as the
-- payments-table trigger under its SECURITY DEFINER owner.
REVOKE ALL ON FUNCTION public.payment_status_update_member()
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.payment_status_update_member()
    TO service_role;

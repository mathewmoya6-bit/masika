-- Make scheduled renewal reconciliation independent of interactive staff sessions
-- and run it immediately whenever a payment becomes credit-eligible.

CREATE OR REPLACE FUNCTION public.refresh_all_member_statuses()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
    r record;
BEGIN
    FOR r IN SELECT m.id FROM public.members AS m LOOP
        PERFORM public.refresh_member_status_after_payment(r.id);
    END LOOP;
END;
$function$;

REVOKE ALL ON FUNCTION public.refresh_all_member_statuses()
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.refresh_all_member_statuses()
    TO service_role;

CREATE OR REPLACE FUNCTION public.reconcile_renewal_payments()
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
DECLARE
  v_membership record;
  v_payment record;
  v_renewal record;
  v_remaining numeric(14,2);
  v_apply numeric(14,2);
  v_count integer := 0;
BEGIN
  -- Serialize the full-ledger rebuild so concurrent callbacks cannot overwrite allocations.
  PERFORM pg_advisory_xact_lock(1740390211);
  PERFORM public.ensure_renewal_periods_for_advance_credit();
  FOR v_membership IN SELECT id, member_id FROM public.memberships WHERE status <> 'CANCELLED'
  LOOP
    DELETE FROM public.renewal_payment_allocations WHERE membership_id = v_membership.id;
    UPDATE public.renewals SET amount_paid = 0, payment_id = NULL, paid_date = NULL, updated_at = now()
     WHERE membership_id = v_membership.id;

    FOR v_payment IN
      SELECT pp.id,
             LEAST(GREATEST(COALESCE(pp.amount,0),0),
               GREATEST(0,COALESCE(NULLIF(pp.monthly_amount,0),
                 CASE
                   WHEN upper(COALESCE(pp.payment_type::text,'')) IN ('MONTHLY','ADVANCE','TOPUP')
                    AND COALESCE(pp.counts_toward_membership,false)
                    AND COALESCE(pp.registration_amount,0)=0
                    AND COALESCE(pp.registration_paid,false)=false
                   THEN pp.amount ELSE 0
                 END)))::numeric(14,2) AS credit
      FROM public.payments pp
      WHERE (pp.membership_id = v_membership.id OR (pp.membership_id IS NULL AND pp.member_id = v_membership.member_id))
        AND pp.amount <> 1
        AND public.payment_is_credit_eligible(pp)
      ORDER BY COALESCE(pp.payment_date,pp.created_at),pp.id
    LOOP
      v_remaining := v_payment.credit;
      WHILE v_remaining > 0 LOOP
        SELECT rn.id,rn.amount_due,rn.amount_paid INTO v_renewal
        FROM public.renewals rn
        WHERE rn.membership_id = v_membership.id
          AND rn.amount_paid < rn.amount_due
          AND rn.status <> 'CANCELLED'
        ORDER BY rn.period_start_date LIMIT 1 FOR UPDATE;
        EXIT WHEN NOT FOUND;
        v_apply := LEAST(v_remaining,v_renewal.amount_due-v_renewal.amount_paid);
        EXIT WHEN v_apply <= 0;
        INSERT INTO public.renewal_payment_allocations (renewal_id,payment_id,membership_id,amount)
        VALUES (v_renewal.id,v_payment.id,v_membership.id,v_apply);
        UPDATE public.renewals
           SET amount_paid = amount_paid + v_apply,
               payment_id = v_payment.id,
               paid_date = CASE WHEN amount_paid + v_apply >= amount_due THEN COALESCE(paid_date,now()) ELSE paid_date END,
               updated_at = now()
         WHERE id = v_renewal.id;
        v_remaining := v_remaining-v_apply;
        v_count := v_count+1;
      END LOOP;
    END LOOP;
  END LOOP;

  PERFORM public.refresh_all_member_statuses();

  UPDATE public.memberships ms
     SET status = mem.member_status,
         monthly_equivalent_units = CASE
           WHEN COALESCE(ms.monthly_premium,0) > 0 THEN
             ROUND(COALESCE((SELECT SUM(pp.amount_paid) FROM public.member_payment_periods pp WHERE pp.member_id=mem.id),0) / ms.monthly_premium,4)
           ELSE COALESCE(ms.monthly_equivalent_units,0)
         END,
         updated_at = now()
    FROM public.members mem
   WHERE mem.id = ms.member_id
     AND (
       ms.status IS DISTINCT FROM mem.member_status
       OR (COALESCE(ms.monthly_premium,0)>0 AND ms.monthly_equivalent_units IS DISTINCT FROM
           ROUND(COALESCE((SELECT SUM(pp.amount_paid) FROM public.member_payment_periods pp WHERE pp.member_id=mem.id),0) / NULLIF(ms.monthly_premium,0),4))
     );

  UPDATE public.coverage_periods cp
     SET amount_due = rn.amount_due,
         amount_paid = rn.amount_paid,
         payment_id = rn.payment_id,
         due_date = rn.due_date,
         grace_period_end_date = rn.grace_period_end_date,
         waiting_period_start_date = ms.membership_start_date,
         waiting_period_end_date = ms.waiting_period_end_date,
         status = CASE
           WHEN ms.status IN ('SUSPENDED','CANCELLED') THEN 'SUSPENDED'::public.coverage_status
           WHEN cp.period_end_date < current_date THEN 'EXPIRED'::public.coverage_status
           WHEN COALESCE(ms.waiting_period_end_date,ms.membership_start_date)>current_date THEN 'WAITING_PERIOD'::public.coverage_status
           WHEN ms.status='ACTIVE' AND current_date>=cp.due_date AND rn.amount_paid<rn.amount_due THEN 'DUE_FOR_RENEWAL'::public.coverage_status
           WHEN ms.status='ACTIVE' THEN 'COVERED'::public.coverage_status
           ELSE 'NOT_COVERED'::public.coverage_status
         END,
         updated_at=now()
    FROM public.renewals rn
    JOIN public.memberships ms ON ms.id=rn.membership_id
   WHERE cp.membership_id=rn.membership_id
     AND cp.period_start_date=rn.period_start_date
     AND cp.period_end_date=rn.period_end_date;

  UPDATE public.coverage c
     SET coverage_start_date=ms.current_period_start,
         coverage_end_date=ms.current_period_end,
         waiting_period_start_date=ms.membership_start_date,
         waiting_period_end_date=ms.waiting_period_end_date,
         grace_period_end_date=cp.grace_period_end_date,
         last_successful_payment_id=cp.payment_id,
         status=CASE
           WHEN ms.status IN ('SUSPENDED','CANCELLED') THEN 'SUSPENDED'::public.coverage_status
           WHEN ms.current_period_end<current_date THEN 'EXPIRED'::public.coverage_status
           WHEN COALESCE(ms.waiting_period_end_date,ms.membership_start_date)>current_date THEN 'WAITING_PERIOD'::public.coverage_status
           WHEN ms.status='ACTIVE' AND current_date>=ms.current_period_end AND COALESCE(cp.amount_paid,0)<COALESCE(cp.amount_due,0) THEN 'DUE_FOR_RENEWAL'::public.coverage_status
           WHEN ms.status='ACTIVE' THEN 'COVERED'::public.coverage_status
           ELSE 'NOT_COVERED'::public.coverage_status
         END,
         evaluated_at=now(),
         updated_at=now()
    FROM public.memberships ms
    LEFT JOIN LATERAL (
      SELECT cp2.grace_period_end_date,cp2.payment_id,cp2.amount_paid,cp2.amount_due
      FROM public.coverage_periods cp2
      WHERE cp2.membership_id=ms.id
      ORDER BY (current_date BETWEEN cp2.period_start_date AND cp2.period_end_date) DESC,cp2.period_start_date DESC
      LIMIT 1
    ) cp ON true
   WHERE c.membership_id=ms.id;

  PERFORM public.evaluate_renewals();
  RETURN v_count;
END;
$function$;

REVOKE ALL ON FUNCTION public.reconcile_renewal_payments()
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reconcile_renewal_payments()
    TO service_role;

CREATE OR REPLACE FUNCTION public.process_new_successful_payment()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
    IF public.payment_is_credit_eligible(NEW)
       AND (NEW.member_id IS NOT NULL OR NEW.membership_id IS NOT NULL)
    THEN
        PERFORM public.reconcile_renewal_payments();
    END IF;
    RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION public.process_successful_payment()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
    IF public.payment_is_credit_eligible(NEW)
       AND (NEW.member_id IS NOT NULL OR NEW.membership_id IS NOT NULL)
       AND (
           NOT public.payment_is_credit_eligible(OLD)
           OR OLD.member_id IS DISTINCT FROM NEW.member_id
           OR OLD.membership_id IS DISTINCT FROM NEW.membership_id
           OR OLD.amount IS DISTINCT FROM NEW.amount
           OR OLD.payment_type IS DISTINCT FROM NEW.payment_type
           OR OLD.counts_toward_membership IS DISTINCT FROM NEW.counts_toward_membership
           OR OLD.monthly_amount IS DISTINCT FROM NEW.monthly_amount
           OR OLD.registration_amount IS DISTINCT FROM NEW.registration_amount
           OR OLD.registration_paid IS DISTINCT FROM NEW.registration_paid
       )
    THEN
        PERFORM public.reconcile_renewal_payments();
    END IF;
    RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION public.process_new_successful_payment()
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.process_new_successful_payment()
    TO service_role;

REVOKE ALL ON FUNCTION public.process_successful_payment()
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.process_successful_payment()
    TO service_role;

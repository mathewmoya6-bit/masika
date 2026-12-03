CREATE OR REPLACE FUNCTION private.enforce_claim_benefit_eligibility()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_membership public.memberships%ROWTYPE;
    v_incident_date date;
    v_waiting_end date;
    v_eligible boolean;
BEGIN
    IF TG_OP = 'UPDATE'
       AND NEW.status::text NOT IN ('SUBMITTED','UNDER_REVIEW','APPROVED','PAID') THEN
        RETURN NEW;
    END IF;

    v_incident_date := COALESCE(NEW.incident_date, NEW.submission_date::date, CURRENT_DATE);

    IF NEW.membership_id IS NOT NULL THEN
        SELECT * INTO v_membership
        FROM public.memberships
        WHERE id = NEW.membership_id
          AND member_id = NEW.member_id;
    ELSE
        SELECT * INTO v_membership
        FROM public.memberships
        WHERE member_id = NEW.member_id
          AND status::text = 'ACTIVE'
        ORDER BY membership_start_date DESC, created_at DESC
        LIMIT 1;
        IF FOUND THEN
            NEW.membership_id := v_membership.id;
        END IF;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Claim rejected: no matching membership exists for this member'
            USING ERRCODE = '23514';
    END IF;

    IF v_membership.status::text <> 'ACTIVE' THEN
        RAISE EXCEPTION 'Claim rejected: membership is not active'
            USING ERRCODE = '23514';
    END IF;

    v_waiting_end := COALESCE(
        v_membership.waiting_period_end_date,
        (v_membership.membership_start_date
            + make_interval(months => v_membership.waiting_period_months))::date
    );

    IF v_waiting_end IS NOT NULL AND v_incident_date < v_waiting_end THEN
        RAISE EXCEPTION 'Claim rejected: benefit waiting period had not ended on the incident date'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.dependant_id IS NOT NULL AND NOT EXISTS (
        SELECT 1
        FROM public.dependants d
        WHERE d.id = NEW.dependant_id
          AND d.principal_member_id = NEW.member_id
          AND upper(d.status) = 'ACTIVE'
    ) THEN
        RAISE EXCEPTION 'Claim rejected: dependant is not active under this member'
            USING ERRCODE = '23514';
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM public.coverage_periods cp
        WHERE cp.membership_id = v_membership.id
          AND cp.period_start_date <= v_incident_date
          AND cp.period_end_date >= v_incident_date
          AND cp.amount_due > 0
          AND cp.amount_paid >= cp.amount_due
          AND (cp.waiting_period_end_date IS NULL OR cp.waiting_period_end_date <= v_incident_date)
          AND cp.status::text NOT IN ('SUSPENDED','NOT_COVERED','WAITING_PERIOD')
    ) INTO v_eligible;

    IF NOT v_eligible THEN
        RAISE EXCEPTION 'Claim rejected: no fully paid eligible coverage period includes the incident date'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION private.enforce_claim_benefit_eligibility() FROM PUBLIC, anon, authenticated, service_role;

DROP TRIGGER IF EXISTS trg_enforce_claim_benefit_eligibility ON public.claims;
CREATE TRIGGER trg_enforce_claim_benefit_eligibility
BEFORE INSERT OR UPDATE OF member_id, membership_id, dependant_id, incident_date, status
ON public.claims
FOR EACH ROW
EXECUTE FUNCTION private.enforce_claim_benefit_eligibility();

-- The dropdown added eight more company types (pool, landscape, outdoor, ADU, commercial/residential
-- contractor, architectural firm, structural engineering), but the CHECK constraint on
-- prospect_companies.company_type still only allowed the original twelve, so saving a company of a new
-- type failed the whole agent run at the "save" step.

alter table prospect_companies drop constraint if exists prospect_companies_company_type_check;

alter table prospect_companies add constraint prospect_companies_company_type_check
  check (company_type in (
    'gc', 'sub', 'design_build', 'cm', 'developer', 'home_builder',
    'remodeler', 'architect', 'engineer', 'interior', 'supplier', 'other',
    'commercial_contractor', 'residential_contractor', 'adu_builder',
    'pool_contractor', 'landscape_contractor', 'outdoor_contractor',
    'architectural_firm', 'structural_engineering'
  ));

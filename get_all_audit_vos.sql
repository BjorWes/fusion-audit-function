-- ============================================================================
-- Complete Audit VO Extraction with Product Mapping
-- Uses only real WEBAPP names from FND_AUDIT_WEBAPP_AM
-- Expected result: 94 rows (all enabled audit attributes, NO DUPLICATES)
-- ============================================================================
 
WITH enabled_vos AS (
  SELECT DISTINCT a.VIEW_OBJECT
  FROM FND_AUDIT_ATTRIBUTES a
  WHERE a.ENABLED_FLAG = 'Y'
    AND a.AUDIT_SWITCH = 'ON'
),
normalized_vos AS (
  SELECT
    e.VIEW_OBJECT,
    LOWER(e.VIEW_OBJECT) AS view_object_lc,
    CASE
      WHEN INSTR(LOWER(e.VIEW_OBJECT), '.view.') > 0 THEN
        SUBSTR(LOWER(e.VIEW_OBJECT), 1, INSTR(LOWER(e.VIEW_OBJECT), '.view.') - 1)
      ELSE NULL
    END AS vo_stem,
    REGEXP_SUBSTR(LOWER(e.VIEW_OBJECT), '^([^.]+\.){3}[^.]+') AS vo_family4
  FROM enabled_vos e
),
matched_webapp_token AS (
  -- PART 1: Direct match when WEBAPP token appears in VIEW_OBJECT
  SELECT DISTINCT
    wam.WEBAPP AS product,
    v.VIEW_OBJECT AS businessObjectType,
    'MATCHED_WEBAPP_TOKEN' AS match_type
  FROM normalized_vos v
  JOIN FND_AUDIT_WEBAPP_AM wam
    ON REGEXP_LIKE(
      v.view_object_lc,
      '(^|[._])' || LOWER(wam.WEBAPP) || '([._]|$)'
    )
),
remaining_after_token AS (
  SELECT v.*
  FROM normalized_vos v
  WHERE NOT EXISTS (
    SELECT 1
    FROM matched_webapp_token m
    WHERE m.businessObjectType = v.VIEW_OBJECT
  )
),
webapp_module_stems AS (
  -- Derive deterministic stems/families from APPLICATION_MODULE
  SELECT DISTINCT
    wam.WEBAPP,
    SUBSTR(
      LOWER(wam.APPLICATION_MODULE),
      1,
      INSTR(LOWER(wam.APPLICATION_MODULE), '.applicationmodule.') - 1
    ) AS app_stem,
    REGEXP_SUBSTR(
      LOWER(wam.APPLICATION_MODULE),
      '^([^.]+\.){3}[^.]+'
    ) AS app_family4
  FROM FND_AUDIT_WEBAPP_AM wam
  WHERE wam.APPLICATION_MODULE IS NOT NULL
    AND INSTR(LOWER(wam.APPLICATION_MODULE), '.applicationmodule.') > 0
),
stem_candidates AS (
  -- PART 2: Exact technical stem match (before .view vs before .applicationModule)
  SELECT
    r.VIEW_OBJECT,
    s.WEBAPP,
    ROW_NUMBER() OVER (
      PARTITION BY r.VIEW_OBJECT
      ORDER BY s.WEBAPP
    ) AS rn
  FROM remaining_after_token r
  JOIN webapp_module_stems s
    ON r.vo_stem = s.app_stem
),
matched_app_stem AS (
  SELECT
    WEBAPP AS product,
    VIEW_OBJECT AS businessObjectType,
    'MATCHED_APP_MODULE_STEM' AS match_type
  FROM stem_candidates
  WHERE rn = 1
),
remaining_after_stem AS (
  SELECT r.*
  FROM remaining_after_token r
  WHERE NOT EXISTS (
    SELECT 1
    FROM matched_app_stem m
    WHERE m.businessObjectType = r.VIEW_OBJECT
  )
),
unique_family_to_webapp AS (
  -- PART 3: Safe fallback only when family maps to exactly one WEBAPP
  SELECT
    s.app_family4,
    MIN(s.WEBAPP) AS WEBAPP
  FROM webapp_module_stems s
  WHERE s.app_family4 IS NOT NULL
  GROUP BY s.app_family4
  HAVING COUNT(DISTINCT s.WEBAPP) = 1
),
matched_unique_family AS (
  SELECT
    f.WEBAPP AS product,
    r.VIEW_OBJECT AS businessObjectType,
    'MATCHED_UNIQUE_MODULE_FAMILY' AS match_type
  FROM remaining_after_stem r
  JOIN unique_family_to_webapp f
    ON r.vo_family4 = f.app_family4
),
unmapped_unmatched AS (
  -- Any leftovers need manual mapping.
  SELECT
    'UNMAPPED' AS product,
    r.VIEW_OBJECT AS businessObjectType,
    'UNRESOLVED_NEEDS_MANUAL_MAPPING' AS match_type
  FROM remaining_after_stem r
  WHERE NOT EXISTS (
    SELECT 1
    FROM matched_unique_family m
    WHERE m.businessObjectType = r.VIEW_OBJECT
  )
)
SELECT product, businessObjectType, match_type
FROM matched_webapp_token
 
UNION ALL
 
SELECT product, businessObjectType, match_type
FROM matched_app_stem
 
UNION ALL
 
SELECT product, businessObjectType, match_type
FROM matched_unique_family
 
UNION ALL
 
SELECT product, businessObjectType, match_type
FROM unmapped_unmatched
 
ORDER BY 1, 2;
